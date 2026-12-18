"""The season engine: every event in the world, every week, every shot.

Each week:
  1. Special fields are set first: the major (by its qualification rules), the Premier Tour Finals
     (top 30 on the points list), college post-season, elite and national amateur championships, the
     Club Professional Championship and the Q-School stages.
  2. Everyone else chooses where to play. Each golfer scores every event they may enter:
         event prestige + home country / region - travel - fatigue + catching up on their schedule
     and only enters events worth more than their own bar, which rises with their prestige (a star
     skips an "opportunity" event an average tour player is glad to play). Events take entries in
     priority order (members first, then by world ranking), golfers who miss out try their next
     choice (deferred acceptance), and spare places are filled by willing players from lower levels.
  3. Monday/Tuesday qualifiers (USA Open local and final, Britannia regional and final) run alongside.
  4. All events of the week are played in parallel, every shot simulated.
  5. Results update: world and amateur rankings, money lists, fame and player prestige, event
     prestige, course records per layout, familiarity, and the champions' history.

At the end of the season `cards.py` moves players between tours (promotion, relegation, Q-School).
`development=False` keeps every golfer's attributes fixed (for testing the world's machinery).
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import statistics as S
from bisect import insort
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace

from . import access as ACC
from . import career as CA
from . import amateur_support as AS
from . import decision_evidence as DE
from . import development as D
from . import golfstats as GS
from . import finance as FIN
from . import staff as ST
from . import participation as PT
from . import prestige as PR
from . import qualification as Q
from . import residence as RES
from . import familiarity as FAM
from . import course_fit as CF
from . import home_clubs as HC
from . import invitations as INV
from .calendar import LOCAL_CIRCUITS, TOUR_BY_KEY, _in_window
from . import schedule as SCH
from . import upsets as UP
from . import work_pathway as WP
from .course_library import Venue, course_place, default_library, event_level, library_version
from .engine import Conditions
from . import weather as WX
from . import realism as RZ
from .golfer import Caddie
from .geography import CITY_BY_NAME, COUNTRIES
from .population import CHALLENGER_BY_COUNTRY, CHALLENGER_BY_REGION
from .records import Mark, RecordBook
from .tournament import knockout_days, play_event, play_stroke_and_match

PREMIER_TOURS = ('PT_AMERICAS', 'PT_EUROPE', 'PT_ASIA_PACIFIC')
FATIGUE_PER_ROUND = 0.03          # a four-round week adds ~0.12 for an average-stamina golfer
INJURY_BASE = 0.0045              # chance of an injury per four-round event for a fresh, average golfer
INJURIES = ('back', 'wrist', 'shoulder', 'elbow', 'knee', 'hip', 'neck', 'rib', 'hand', 'ankle', 'thumb',
            'oblique')
STAT_KEYS = ('drive_yards', 'drives', 'fairways', 'fairway_att', 'gir', 'putts', 'sg_ott', 'sg_app', 'sg_arg',
             'sg_putt')
# the season's summed round statistics (pstats) from the golfstats counters: (key, counter index, scale)
RANK_KEEP = 200                  # world ranking snapshot kept each week for the archive (and every counted start's points)
PSTAT_FROM = tuple((k, GS.IDX[src], scale) for k, src, scale in (
    ('drive_yards', 'drive_tenths', 0.1), ('drives', 'drives', 1), ('fairways', 'fairways', 1),
    ('fairway_att', 'fairway_att', 1), ('gir', 'gir', 1), ('putts', 'putts', 1), ('sg_ott', 'sg_ott', 0.01),
    ('sg_app', 'sg_app', 0.01), ('sg_arg', 'sg_arg', 0.01), ('sg_putt', 'sg_putt', 0.01)))
AMATEUR_CAP = {1: 4, 2: 8, 3: 8, 4: 8}          # most amateurs (sponsor invitations) in a pro event
COLLEGE_WINDOWS = {k: TOUR_BY_KEY[k].weeks for k in ('CO_US_D1', 'CO_US_SMALL', 'CO_INTL')}
# golfers at college in the USA (wherever they are from) can play that country's amateur events
COLLEGE_AMATEUR_SERIES = {'CO_US_D1': 'AM_NORTH_AMERICA', 'CO_US_SMALL': 'AM_NORTH_AMERICA'}
TOUR_COUNTRIES = {k: frozenset(c for c, _ in t.countries) for k, t in TOUR_BY_KEY.items()}
# Ordinary open amateur events (rules 2026-11-11): the regular events of a regional amateur series (tier 6,
# category 'regular', open amateur entry) -- not its closed championship (circuit_championship), the national
# and elite amateur championships, qualifiers, college (tier 5) or professional events. Each series' region is
# the region(s) its circuit covers (calendar.LOCAL_CIRCUITS: the Asian series covers Asia and the Middle East).
OPEN_AMATEUR_REGIONS = {k: regions for k, (regions, kind) in LOCAL_CIRCUITS.items() if kind == 'amateur'}


def ordinary_open_amateur(s):
    """Whether an event is an ordinary open amateur event (see OPEN_AMATEUR_REGIONS)."""
    return s.tier == 6 and s.category == 'regular' and s.eligibility == 'amateur' and s.tour in OPEN_AMATEUR_REGIONS


ELITE_AMATEUR_REGIONS = {'LATIN_AMERICA_AMATEUR': ('Latin America',), 'AFRICA_AMATEUR': ('Africa',),
                         'EUROPEAN_AMATEUR': ('Europe',), 'ASIA_PACIFIC_AMATEUR': ('Asia', 'Oceania')}
QS_AMERICAS = ('North America', 'Latin America')
QS_EUROPE = ('Europe', 'Africa', 'Middle East')


def _seed(*parts):
    return int.from_bytes(hashlib.blake2b(':'.join(map(str, parts)).encode(), digest_size=8).digest(), 'big')


def playoff_evidence(finish, out):
    """A site's playoff as recorded: {'players': everyone tied after regulation (in finishing order), 'winner',
    'holes': [[playoff hole number, course hole (1-18), {gid: strokes}] ...]}. A golfer drops out of the holes
    once beaten (sudden death); the holes come from the shots actually played (the hole callbacks), nothing
    is recomputed."""
    best = finish[0][2] if finish else None
    players = [g for g, p, t in finish if t is not None and t == best and p in (1, 2)]
    holes = {}
    for gid, idx, strokes, stage in out.get('holes', ()):
        if stage.startswith('playoff hole '):
            n = int(stage.rsplit(' ', 1)[1])
            holes.setdefault(n, [n, idx + 1, {}])[2][gid] = strokes
    return {'players': players, 'winner': finish[0][0] if finish else None,
            'holes': [holes[n] for n in sorted(holes)]}


def plan_search(weeks, now, inj_until, slot, playable, costs, base, pace0, major, bar, dp, inj0, inj_b, inj_c, inj_d,
                net, load4, rest_rec, work_v, dt, can_work, f0, played0, money0, WAGE=None):
    """The planner's choice for a block of weeks: (value, activities) of the best combination of playable weeks
    (mask bit j: playable week j), valued week by week. Combinations that agree on their first weeks share
    that part of the work -- the same arithmetic in the same order for each -- and the best is the first
    maximum in mask order, exactly as valuing every mask from the first week did (tests:
    test_performance_equivalence). An unaffordable trip rules its combinations out."""
    wage = FIN.WORK_WAGE if WAGE is None else WAGE
    best_val, best_acts = None, None
    nodes = [(0, f0, 0.0, played0, money0, ())]          # (mask, fatigue, value, events, money, acts)
    for i, w in enumerate(weeks):
        grown = []
        if now + w < inj_until:                          # injured: recovering, and earning if they must
            act = 'work' if can_work else 'rest'
            earn = wage if can_work else 0.0
            for mask, f, val, n, money, acts in nodes:
                grown.append((mask, f * rest_rec, val, n, money + earn, acts + (act,)))
            nodes = grown
            continue
        j = slot.get(i, -1)
        for mask, f, val, n, money, acts in nodes:
            if f > 0.25:                                 # not playing this week
                grown.append((mask, f * rest_rec, val, n, money, acts + ('rest',)))
            elif work_v > dt:
                grown.append((mask, f * 0.8, val + work_v, n, money + wage, acts + ('work',)))
            else:
                grown.append((mask, 0.85 * f + 0.02, val + dt, n, money, acts + ('train',)))
            if j >= 0:                                   # playing it (mask bit j)
                if costs[i] > 0 and costs[i] > money:
                    continue                             # they cannot pay for this trip (school-paid: free)
                pace = pace0[i] - n
                v = base[i][0] + max(-25.0, min(6.0, 3.5 * pace)) - major[i]
                eff = max(0.0, f - 0.2) * 1.25
                grown.append((mask | 1 << j, 1 - (1 - 0.9 * f) * (1 - load4),
                              val + ((v - bar) + dp - 12 * eff - 400 * (inj0 * (1 + 6 * f * f) * inj_b * inj_c * inj_d)
                                     - net[i]),
                              n + 1, money - costs[i], acts + ('play',)))
        nodes = grown
    for mask, f, val, n, money, acts in sorted(nodes, key=lambda x: x[0]):
        if best_val is None or val > best_val:
            best_val, best_acts = val, list(acts)
    return best_val, best_acts


CLUB_PRO_DRIVING_REGIONS = ('Europe', 'North America')   # neighbouring countries' section events are a drive


def allocate_places(total, weights, key, caps=None):
    """Split exactly min(total, sum(caps)) places between sites in proportion to `weights` (largest
    remainders). Equal remainders go by a fair draw keyed by `key` and the site, never by the order the
    sites are listed in. No site gets more than its cap (default: its weight); places a site cannot use
    go to the others by the same rule."""
    caps = list(weights) if caps is None else list(caps)
    q = [0] * len(weights)
    left = min(total, sum(caps))
    while left > 0:
        room = [k for k in range(len(q)) if q[k] < caps[k]]
        w = sum(weights[k] for k in room)
        share = {k: left * (weights[k] / w if w else 1 / len(room)) for k in room}
        base = {k: min(int(share[k]), caps[k] - q[k]) for k in room}
        for k in room:
            q[k] += base[k]
        extra = left - sum(base.values())
        for k in sorted(room, key=lambda k: (-(share[k] - int(share[k])), _seed(*key, 'place', k))):
            if extra and q[k] < caps[k]:
                q[k] += 1
                extra -= 1
        left = extra                                         # what capped sites could not take
    return q


ARRIVAL_LOGS = ('Arrived on the scene', 'Turned professional at ')   # history lines written on arrival


def move_in_force(history, year):
    """The venue move that applies in `year`: the latest (by effective season, then decision) whose effective
    season is not after `year`; None before the first takes effect."""
    m = None
    for x in history:
        if x['from'] <= year:
            m = x
        else:
            break
    return m


def migrate_venue_moves(venue_moves):
    """Saves written at ace3b2e kept one move per (series, planned course): each becomes a history of one."""
    return {k: (sorted(v, key=lambda x: (x['from'], x['decided'])) if isinstance(v, list) else [v])
            for k, v in venue_moves.items()}


def all_moves(venue_moves):
    """Every venue move ever decided, as plain records (series id, planned course, then effective order)."""
    return [dict(m) for _, history in sorted(venue_moves.items()) for m in history]


def _migrate_event_years(state):
    """Saves from before rules 2026-11-05 kept each event's factors as a list (the four assumed starting
    editions, then one per edition played): the played editions take their years from the prestige history,
    the assumed ones the years before the world began; the five-year window reads them from now on."""
    out = {}
    first = state.get('first_year') or 0
    hist = state.get('prestige_history', {})
    for sid, rows in state.get('event_factors', {}).items():
        years = [y for y, _, _ in hist.get(sid, [])]
        n = min(len(years), max(0, len(rows) - PR.WARMUP_YEARS))
        by = {}
        for k, f in enumerate(reversed(rows[:len(rows) - n][-PR.WARMUP_YEARS:]), 1):
            by.setdefault(first - k, []).append(tuple(f))
        for y, f in zip(years[len(years) - n:], rows[len(rows) - n:]):
            by.setdefault(y, []).append(tuple(f))
        last = max(by, default=first)
        out[sid] = {y: v for y, v in by.items() if y > last - PR.EVENT_YEARS}
    return out


def _migrate_prior_rounds(state):
    """Saves from before prior_rounds recorded assumed experience as rounds played: the starting world's
    in the season before the first, each arrival's (EXPERIENCE_ROUNDS) in their first season. Move both
    out of season_rounds, leaving only rounds actually played."""
    prior, rounds = {}, state['season_rounds']
    first = state.get('first_year')
    before = rounds.pop(first - 1, None) if first is not None else None
    for gid, r in (before or {}).items():
        prior[gid] = (first, r)
    for gid, lines in state.get('history', {}).items():
        for y, w, text in lines:
            if w == 1 and text.startswith(ARRIVAL_LOGS) and rounds.get(y, {}).get(gid, 0) >= D.EXPERIENCE_ROUNDS:
                rounds[y][gid] -= D.EXPERIENCE_ROUNDS
                prior[gid] = (y, D.EXPERIENCE_ROUNDS)
    return prior


def _faded(rec, year):
    """Events of prize evidence at a level, faded by FIN.EVIDENCE_DECAY for every full season since they
    last played at that level (records from before evidence was dated count as current)."""
    if len(rec) < 3 or year is None:
        return rec[1]
    return rec[1] * FIN.EVIDENCE_DECAY ** max(0, year - rec[2] - 1)


def region_of(g):
    return COUNTRIES[g.country].region


# What happened in each golfer's week (Season.week_access), most to least successful
ACCESS = ('played: first choice', 'played: alternative', 'played: selected field', 'injured',
          'shut out: every acceptable field full', 'not selected for the college lineup', 'no suitable event scheduled',
          'not eligible for the events scheduled', 'could not afford any event', 'declined the events on offer',
          'chose to train', 'chose to rest', 'chose to work')
# Premier Tour playing rights (Season.premier_rights), in priority order for Premier events. Full status
# is sized so every fully exempt member fits the smallest ordinary Premier field (144) in the weeks with
# only one Premier event in the world; conditional members get the places left and look elsewhere too.
RIGHTS = ('exempt', 'full', 'graduate', 'conditional')
FULL_STATUS = 125                 # top of last season's Premier money list with full status
PREMIER_VISITOR_SHARE = 0.10      # places in a Challenger event Premier members may take ahead of residents
COURSE_RECORD_ROUNDS = 300       # a new course record is a moment once the layout had this many earlier rounds
ROTATION_RANK_STARTS = 3          # college/amateur lineups: ranking is worth a head start of this many starts
MID_AMATEUR_MIN_AGE = 25         # the mid-amateur championships' field: amateurs of this age or older
AMATEUR_OPEN_EXPANSION = 1.5      # open amateur events can take this many times their usual field


# named factories (not lambdas) so a Season can be saved and resumed (savegame.py)
def _dd_float():
    return defaultdict(float)


def _dd_list():
    return defaultdict(list)


def _dd_counter():
    return defaultdict(Counter)


# ---------------------------------------------------------------------------------------------
# Worker: plays one event site. Top-level so it can run in another process.
# ---------------------------------------------------------------------------------------------
def _for_course(x, fk, base=0.0):
    """What a worker needs of a golfer or caddie to play one course: the same person with only that
    course's familiarity (and no hidden ceilings), so what is sent to the worker stays small however
    long the career. `base`: a golfer's regional baseline for this course in rounds (familiarity.baseline;
    rules 2026-11-08): the engine is given max(rounds played, base), a floor, never a sum. The golfer's own
    record of rounds played is not changed."""
    fam = x.familiarity.get(fk)
    if isinstance(x, Caddie):
        return x if not x.familiarity else Caddie(x.name, x.skills, {fk: fam} if fam else {})
    eff = FAM.effective_rounds(fam, base)
    return replace(x, familiarity={fk: eff} if eff else {}, ceilings={})

def play_site(task):
    rng = random.Random(task['seed'])
    course, golfers = task['course'], task['golfers']
    caddies = {id(g): k for g, k in zip(golfers, task.get('caddies') or ())}
    rounds_data, holes_data, matches = [], [], []
    def on_round(g, rd, st):
        rounds_data.append((g.id, rd, st.score, tuple(st.holes), GS.round_counters(st)))
    def on_hole(g, idx, strokes, stage=''):
        holes_data.append((g.id, idx, strokes, stage))
    def on_match(stage, w, l, text, scheduled):
        matches.append([stage, w.id, l.id, text, scheduled])
    out = {'event_id': task['event_id'], 'site': task['site'], 'rounds': rounds_data, 'holes': holes_data}
    if task.get('estimate'):                 # Biggest Upsets: the pre-event estimate, from the field as set and
        # before any shot (no random numbers: the event's own draws are untouched; golfsim/upsets.py)
        out['estimate'] = UP.estimate([(g.id, g.overall) for g in golfers], task['rounds'], task['match_play'])
    if not golfers:
        out.update(finish=[], playoff=0)
        return out
    if task['match_play']:
        cond = None
        if task.get('weather') == WX.MODEL:          # two stroke-play rounds, then one draw per knockout day
            cond = WX.draw_conditions(course, task['week'], 2 + knockout_days(len(golfers), 64),
                                      0.3 + 0.4 * task['prestige'] / 100, task['seed'])
            out['conditions'] = [WX.archived(c) for _, c in sorted(cond.items())]
        res = play_stroke_and_match(golfers, course, rng, stroke_holes=36, bracket=64, final_holes=36,
                                    on_round=on_round, on_hole=on_hole, caddies=caddies, on_match=on_match,
                                    cond_by_round=cond)
        out.update(finish=[(g.id, pos, None) for g, pos in res], playoff=0, matches=matches)
        return out
    pins = 0.3 + 0.4 * task['prestige'] / 100
    if task.get('weather') == WX.MODEL:
        # seasonal climate for this course and week, from the site's own seed (never the shot stream)
        cond = WX.draw_conditions(course, task['week'], task['rounds'], pins, task['seed'])
    else:                                    # classic model (worlds started before seasonal weather)
        wind = max(0.0, rng.gauss(course.typical_wind, 3.0))
        cond = {r: Conditions(wind_mph=max(0.0, wind + rng.gauss(0, 2.5)), rain=rng.random() < 0.08,
                              pin_difficulty=pins) for r in range(1, task['rounds'] + 1)}
    out['conditions'] = [WX.archived(c) for _, c in sorted(cond.items())]   # each round's weather and pins
    cut_after = 2 if task['cut_top'] and task['rounds'] > 2 else None
    board, playoff = play_event(golfers, course, rng, cut_top=task['cut_top'] or len(golfers),
                                prestige=task['prestige'] / 100, cond_by_round=cond, rounds_n=task['rounds'],
                                cut_after=cut_after, on_round=on_round, on_hole=on_hole, caddies=caddies)
    finish, totals = [], [t for _, t, _ in board]
    for i, (g, total, rds) in enumerate(board):
        pos = 1 if i == 0 else 1 + sum(1 for t in totals if t < total)
        if i > 0 and total == totals[0]:
            pos = 2                                              # lost the playoff
        finish.append((g.id, pos, total))
    made = {gid for gid, _, _ in finish}
    finish += [(g.id, None, None) for g in golfers if g.id not in made]
    out.update(finish=finish, playoff=playoff)
    return out


@dataclass
class EventResult:
    event_id: str
    series_id: str
    year: int
    week: int
    sites: list                      # [(course_id, layout, city)]
    finish: list                     # per site: [(gid, pos, total)]
    prestige: float
    field_strength: float = 0.0
    playoff: int = 0
    team: dict = field(default_factory=dict)   # gid -> (coach id, caddie id) that week (0 = none)
    # Kept for the archive (results from saves before these were kept have none: see edition_record)
    scores: list = field(default_factory=list)       # per site: {gid: [stroke-play round scores, in order]}
    prizes: list = field(default_factory=list)       # per site: {gid: prize money paid} (paid golfers only)
    conditions: list = field(default_factory=list)   # per site: [[wind mph, rain 0/1, pin difficulty(, wind from
                                                     # degrees, gustiness: seasonal weather)] per round; match play (seasonal
                                                     # weather only): the stroke rounds, then each knockout day]
    holes: list = field(default_factory=list)        # majors, per site: {gid: [[strokes per hole] per round]}
    pars: list = field(default_factory=list)         # majors, per site: each hole's par (for the scorecards)
    golf: list = field(default_factory=list)         # per site: {gid: golfstats counters + longest drive}
    matches: list = field(default_factory=list)      # match play, per site: [[stage, winner, loser, result, holes]]
    points: list = field(default_factory=list)       # per site: {gid: world ranking points awarded}
    playoffs: list = field(default_factory=list)     # per site: None, or the playoff (see playoff_evidence)
    upset: dict = None                               # the pre-event estimate's record (golfsim/upsets.py; None:
                                                     # not recorded -- results from before it was kept)

    def winner(self, site=0):
        rows = self.finish[site] if self.finish else []
        return next((g for g, p, _ in rows if p == 1), None)


class Season:
    """The living world: population, calendar, courses and everything that has happened."""

    def __init__(self, world, library=None, seed=2027, first_year=None, development=False, workers=None,
                 calendar=None, amateur_support=True):
        self.world = world
        # amateur support is on in every new world; off only for a diagnostic comparison arm (the same rules
        # otherwise, so support is the one difference: docs/LONG_RUN_PLAN.md)
        self.amateur_support_on = amateur_support
        self.work_pathway_on = True                          # cash-blocked adult amateurs can take work (WP)
        self.career = None                                   # career mode (golfsim/career.py): None = all AI
        self.amateur_return_on = True                        # ... and working amateurs can return (amateur_return)
        # college amateurs aged 18-21 with a winner's exemption or ranked in the amateur top 15 may turn professional
        # before graduation (rules 2026-11-15, careers.early_pro_gate); worlds saved before it never decide early
        self.college_early_pro = True
        # college amateurs at home in ordinary open amateur events (rules 2026-11-11): the members' class, and
        # the rotation there counts open amateur (tier 6) starts; worlds saved before it keep the old order
        self.college_open_access = True
        # college national championship (rules 2026-11-12): a regional qualifier who cannot play that week withdraws
        self.college_nationals_availability = True
        self.nationals_withdrawn = defaultdict(dict)         # year -> gid -> why an earned national place went unplayed
        self.amateur_work_from = {}                          # gid -> (year, week) they started working as amateurs
        self.weather = WX.MODEL                              # seasonal climate with wind direction (weather.py)
        # development rules (realism.py): the world's own, fixed when it was created (dev-2 for new worlds)
        self.dev_rules = getattr(world, 'dev_rules', RZ.LEGACY)
        self.lib = library or default_library(calendar or SCH.DEFAULT)   # new worlds: the reference calendar
        self.cal = self.lib.calendar
        self.calendar_version = self.cal.version
        self.seed = seed
        self.development = development
        self.first_year = first_year or world.year
        self.g = world.by_id
        self.workers = workers or os.cpu_count() or 2
        self.ctx = Q.QualificationContext.from_calendar(self.cal)
        self.refresh_people(self.first_year)
        self.records = RecordBook()
        self.results = {}                                    # event_id -> EventResult
        self.champions = defaultdict(list)                   # series_id -> [(year, gid, to_par)]
        self.event_prestige = {}                             # series_id -> prestige now
        self.prestige_history = defaultdict(list)            # series_id -> [(year, prestige, field)]
        self.fame = {}                                       # gid -> fame over the last 52 weeks
        self.fame_log = defaultdict(list)                    # gid -> [(abs_week, fame points)]
        self.legacy = defaultdict(float)
        # five-year prestige (rules 2026-11-05): each event's factors by calendar year (the window: prestige.py),
        # its prestige as each calendar year began (the annual movement limit), what each course hosted by season
        # and its prestige (lagged: completed seasons only), and national prestige with the cohort shares
        self.event_years = {}                                # series_id -> {year: [(tour, field, purse, course)]}
        self.event_year_start = {}                           # series_id -> (year, prestige as that year began)
        self.course_hosted = {}                              # course_id -> {season: best prestige hosted}
        self.course_prestige = {}                            # course_id -> prestige this season
        # this world's venue moves (review_venues): an overlay on the shared course plan, read by venues()
        self.venue_moves = {}                                # (series_id, planned course_id) -> [every move, in
                                                             # effective order]: the latest in force applies
        self.venue_watch = {}                                # series_id -> consecutive season ends above the gap
        self.venue_moved = {}                                # series_id -> season end its last move was decided
        self.venue_log = defaultdict(list)                   # season -> [moves decided at its end]
        self.participation = PT.Participation(world.nations, self.first_year)
        self.fatigue = defaultdict(float)                    # gid -> season fatigue, 0 (fresh) .. 1 (exhausted)
        self.injured = {}                                    # gid -> (first abs week they can enter again, injury, weeks)
        self.injuries = defaultdict(list)                    # year -> [(week, gid, injury, weeks out, event_id)]
        self._week_load = defaultdict(float)
        self._week_event = {}
        self.wr = defaultdict(list)                          # gid -> [(abs_week, points)]
        self.am = defaultdict(list)
        self.wr_pos, self.am_pos = {}, {}
        self.money = defaultdict(_dd_float)                  # (tour key, year) -> gid -> $
        self.earnings = defaultdict(_dd_float)               # year -> gid -> $ prize money
        self.level_earnings = defaultdict(dict)              # year -> gid -> {tier: [prize, events]} (professionals)
        self.career_prize = Counter()                        # gid -> $ prize money over the whole career
        self.played = defaultdict(_dd_list)                  # year -> gid -> [weeks]
        self.open_am_starts = defaultdict(Counter)           # year -> gid -> amateur (tier 6) starts (rules 2026-11-11)
        self.stage_log = defaultdict(list)
        self.card_log = defaultdict(list)                    # year -> [(gid, from, to, reason)]
        self.holes_played = Counter()                        # year -> holes
        self.stats = defaultdict(Counter)
        self.pstats = defaultdict(_dd_counter)               # year -> gid -> summed round stats
        self.plans = {}                                      # gid -> {week: (action, training category)}
        self.week_rounds = defaultdict(float)                # gid -> rounds played this week
        self.week_activity = {}                              # gid -> 'play' / 'train' / 'rest' this week
        self.ledgers = defaultdict(dict)                     # year -> gid -> finance.Ledger
        self.history = defaultdict(list)                     # gid -> [(year, week, text)]: career log
        self.career_counts = {}                              # year -> {decision: count}
        self.contracts = {}                                  # gid -> this season's sponsor income
        self.cash_start = {}                                 # year -> gid -> cash on 1 January
        self.support_start = {}                              # year -> gid -> (family money, backers' money) then
        self.prize_share = {}                                # gid -> share of a purse they tend to win (all levels)
        self.prize_record = {}                               # (changed only by learn_prize: forecasts are remembered)
                                                             # gid -> {tier: [share of purse they tend to win
                                                             #   at that level of competition, events]}
        self.snapshots = {}                                  # year -> gid -> completed-season evidence
        self.rank_start, self.am_start = {}, {}              # year -> world / amateur ranking on 1 January
        self.unpaid = Counter()                              # year -> purse money not paid out (small fields)
        self.juniors_added = {}                              # year -> number of new golfers
        self.new_pros_added = {}                             # year -> new professionals from outside the amateur game
        self.entry_routes = {}                               # (year, series) -> {gid: route code}
        self.staff = ST.initial_staff(world, seed)           # coaches and caddies
        self.places = RES.Places()                           # birthplace, residence and moves of every person
        self.move_log = {}                                   # year -> [moves recorded that winter]
        self.move_blocked = {}                               # year -> career moves not made for lack of money
        self.familiar_base = defaultdict(Counter)            # year -> gid -> starts the regional familiarity
                                                             #   baseline raised (rules 2026-11-08)
        self.familiar_base_on = True                         # off only for a diagnostic comparison arm
        self.staff_receipts = defaultdict(Counter)            # year -> ('coach'|'caddie', id) -> $ received
        self.overall_start = {}                              # year -> gid -> overall on 1 January
        self._teams = {}                                     # event id -> {gid: (coach, caddie)} this week
        # Biggest Upsets: each stroke-play edition's pre-event win estimate (recording only: no outcome reads it)
        self.upset_estimates = True
        self._upset_facts = {}                               # event id -> {gid: (status, age, world, amateur rank)}
        self.entry_misses = defaultdict(Counter)             # year -> gid -> weeks shut out of full fields
        self.field_cutoffs = {}                              # year -> series id -> how its field closed (history)
        self.entry_wants = defaultdict(Counter)              # year -> gid -> weeks they wanted to play
        self.season_rounds = defaultdict(Counter)            # year -> gid -> competitive rounds played
        # assumed competitive experience from before a golfer entered the world (gid -> (year, rounds)):
        # it stands for the season before `year` and fades through `year` like a real previous season,
        # but it is never a round played (season_rounds and every statistic hold only real rounds)
        self.prior_rounds = {}
        self.declined = defaultdict(_dd_list)                # year -> gid -> [series they could not pay to play]
        self.school_trips = defaultdict(Counter)             # year -> gid -> events their school paid for
        self.club_trips = defaultdict(Counter)               # year -> gid -> events their club paid for
        self.backer_flows = defaultdict(Counter)             # year -> (gid, 'put_up'|'returned') -> dollars
        self.backer_ended = {}                               # gid -> year their last backing deal ended
        self._reserved = Counter()                           # gid -> cost of entries accepted this week, not yet paid
        self._caddie_week = set()                            # gids whose caddie's weekly fee is booked this week
        self._caddie_paid = set()                            # ... and already paid this week
        self._week_grants = set()                            # (series, gid): a major trip the organizer pays this week
        self.travel_grants = defaultdict(list)               # year -> [major trips paid by the organizer, in kind]
        self.dev_acc = defaultdict(dict)                     # year -> gid -> development evidence (D.ACC_LEN numbers)
        self.creations = defaultdict(dict)                   # year -> gid -> how a golfer started (hidden facts too)
        self.injury_lasting = defaultdict(dict)              # year -> 'week:gid' -> lasting losses of that injury
        # decision evidence (recording only, golfsim.decision_evidence): year -> gid -> the monthly plans' inputs,
        # and year -> gid -> the winter's career evaluations; `record_decisions` False keeps nothing
        self.record_decisions = True
        self.plan_ev, self.career_ev = DE.new_tables()
        self.mortality_ev = DE.new_tables()[0]               # year -> the winter's mortality draws (bounded)
        self.week = 0                                        # the week being played (0 between seasons)
        self.am_support = {}                                 # gid -> this season's amateur support (amateur_support)
        self.am_support_log = defaultdict(list)              # year -> [each payment it made]
        self.am_support_seasons = {}                         # year -> gid -> the season's contract as it ended
        self.am_support_held = {}                            # year -> gid -> band held at the season's end (renewal)
        for g in world.golfers:                              # the world starts mid-history: assume the season
            if g.lifestyle != 'retired':                     # before it was a typical one for their lifestyle
                self.prior_rounds[g.id] = (self.first_year, D.EXPERIENCE_ROUNDS * (1.0 if g.lifestyle == 'full_time' else 0.5))
        self.entry_stats = defaultdict(_dd_counter)          # year -> first-choice tour -> wanted/placed/shut out
        self.card_reasons = {}                               # year -> gid -> why they hold that season's card
        self.unheld = defaultdict(list)                      # year -> event ids with no entrants
        self.moments = defaultdict(list)                     # year -> special moments (aces, playoffs, records)
        self.rights = {}                                     # year -> gid -> (Premier playing rights, why)
        self.earned = {}                                     # year -> gid -> winner's exemption held (why)
        self.rank_top = defaultdict(dict)                    # year -> week -> [[gid, average, events]] (top RANK_KEEP)
        self.college = {}                                    # gid -> [seasons enrolled in college] (ledger)
        self.week_access = defaultdict(_dd_counter)          # year -> gid -> weeks by access outcome (ACCESS)
        self.denied_run = Counter()                          # gid -> consecutive weeks shut out of full fields
        self.max_denied_run = defaultdict(Counter)           # year -> gid -> longest such run
        self.denied_behind = defaultdict(Counter)            # year -> gid -> shut-out weeks while behind schedule
        self.week_avail = {}                                 # gid -> {week: 'ok'|'none'|'inelig'|'unaff'} (plan)
        self.access_log = defaultdict(_dd_list)              # year -> gid -> [(week, outcome, wanted, played)]
        self.event_routes = defaultdict(dict)                # year -> event id -> {gid: entry route} (regular)
        self._week_entered = {}                              # gid -> (event id, how) this week
        self._week_first = {}                                # gid -> first-choice event id this week
        self._week_shut = set()                              # gids shut out of every field they tried
        self.transitions = {}                                # year -> [career decisions with their reasons]
        self.activity_counts = defaultdict(_dd_counter)      # year -> gid -> weeks per activity
        self.assignments = {}                                # year -> staff assignments at the season's start
        self.staff_year = {}                                 # year -> staff id -> that season's work
        self.stuck_blocks = Counter()                        # gid -> consecutive months unable to afford a trip
        self.block_flags = defaultdict(_dd_counter)          # year -> gid -> monthly money state
        WP.init(self)                                        # the work pathway's evidence, records and
                                                             # minimum age (new worlds: 18, rules 2026-11-10)
        self.mortality_on = True                             # deaths after retirement (mortality.py, D6)
        self.deaths = {}                                     # person id -> {year, week (53), age, roles}
        self.mortality_done = set()                          # winters (season years) already processed
        self.year = self.first_year
        from .cards import tour_target
        for k, t in TOUR_BY_KEY.items():
            if t.tier in (2, 3):
                tour_target(self, k)                         # remember each tour's starting size
        self.wr_seed = {}                                    # gid -> [[abs week, points]]: pre-history (archived once)
        self._seed_world()
        RES.settle(self, self.first_year, 0)                 # everyone's birthplace and where they live
        self.home_clubs = {}                                 # gid -> [[year, week, course, basis, place]] (HC)
        HC.assign(self, self.first_year, 0)                  # each golfer's home club where they live
        self.major_rights = defaultdict(dict)                # year -> major -> gid -> right (note_right)
        self.peak_overall = {}                               # gid -> (highest Overall, year, week): note_peaks
        self.peak_since = self.first_year
        self.note_peaks(self.first_year, 0, [g for g in self.world.golfers if g.lifestyle != 'retired'])

    def note_peaks(self, year, week, golfers=None):
        """Record each golfer's highest Overall (the base rating, no form or staff effect) with when it was first
        reached (an Overall equal to one decimal keeps the earliest). Within a season ratings only rise, except
        at a lasting injury; the season-end aging can move them either way. So noting them when the world
        begins, just before every lasting injury, at every season's end (before retirements and aging) and again
        after aging (the next season's start) keeps the exact peak: between those moments ratings only rise, and
        the current rating covers the rest. Observation only: no random draw, no effect on the simulation."""
        peaks = self.peak_overall
        for g in (golfers if golfers is not None else self.active_golfers()):
            if g.lifestyle == 'retired' and golfers is None:
                continue
            v = g.overall
            p = peaks.get(g.id)
            if p is None or round(v, 1) > round(p[0], 1):     # (as shown: an equal Overall keeps the earlier date)
                peaks[g.id] = (v, year, week)

    # ---- people and starting state --------------------------------------------------------------
    def refresh_people(self, year):
        for g in self.world.golfers:
            self.ctx.people[g.id] = Q.Person(g.id, g.name, g.status, g.age(year), g.country,
                                             g.lifestyle != 'retired')

    def abs_week(self, year, week):
        return (year - self.first_year) * 52 + week

    def _seed_world(self):
        """Pre-history: world/amateur ranking points, fame and last season's standings, from reputation."""
        rng = random.Random(_seed(self.seed, 'seed-world'))
        # fame (prestige, then sponsors) is seeded money: dev-3 judges it on standing in the professional pool
        # (finance.MoneyStanding), earlier rules on the absolute Overall
        standing = FIN.MoneyStanding(g.overall for g in self.world.golfers if FIN.in_money_pool(g)) \
            if self.dev_rules in RZ.ELITE_RULES else None
        for g in self.world.golfers:
            u = rng.random()
            last_year = PR.seeded_fame(FIN.money_overall(g, standing), u) * (1.0 if g.status == 'pro' else 0.2)
            for k in range(6):
                self.fame_log[g.id].append((-k * 9, last_year / 6))
            for k in range(16):
                aw = -rng.randint(1, 100)
                if g.status == 'pro':
                    self.wr[g.id].append((aw, 0.08 * math.exp((g.overall - 60) / 6) * (0.5 + u)))
                    self.wr_seed.setdefault(g.id, []).append([aw, self.wr[g.id][-1][1]])
                elif g.status == 'amateur':
                    self.am[g.id].append((aw, 0.3 * math.exp((g.overall - 40) / 9) * (0.5 + u)))
        self.update_rankings(self.first_year - 1, 52)
        for t in TOUR_BY_KEY:
            members = [g for g in self.world.golfers if g.tour == t]
            members.sort(key=lambda g: self.wr_pos.get(g.id, 10 ** 6))
            self.ctx.standings[(t, self.first_year - 1)] = [g.id for g in members]
        prem = [g for g in self.world.golfers if g.tour in PREMIER_TOURS]
        prem.sort(key=lambda g: self.wr_pos.get(g.id, 10 ** 6))
        self.ctx.standings[('PREMIER', self.first_year - 1)] = [g.id for g in prem]
        self.update_fame(self.first_year - 1, 52)
        for ed in self.cal.editions(self.first_year):
            sid = ed.series.series_id
            f0 = PR.initial_factors(ed.series, self.course_quality(ed, 0))
            self.event_years[sid] = PR.seeded_years(f0, self.first_year)   # warm-up: assumed years at expected values
            self.event_prestige[sid] = PR.prestige_from([f0])
        # courses: the seasons before the world began are assumed to have hosted what the first season's plan
        # gives them, at the events' starting prestige (the same warm-up as the events')
        best = {}
        for eid, vs in self.venues(self.first_year).items():
            p = self.event_prestige.get(eid.split(':', 1)[1])
            for v in vs:
                if p is not None and p > best.get(v.course_id, -1.0):
                    best[v.course_id] = p
        for cid, p in best.items():
            self.course_hosted[cid] = {self.first_year - k: p for k in range(1, PR.WARMUP_YEARS + 1)}
            self.course_prestige[cid] = PR.course_prestige(self.course_hosted[cid], self.first_year, None)
        tours = defaultdict(list)
        for s in self.cal.series:
            if s.category == 'regular' or s.tier == 1:
                tours[s.tour].append(self.event_prestige[s.series_id])
        self.home_level = {t: S.median(v) for t, v in tours.items()}

    def venues(self, year):
        """{event_id: [Venue per site]} actually used this world in `year`: the shared course plan
        (CourseLibrary.venues, never changed) with this world's venue moves laid over it (review_venues). A move
        applies to an edition planned on the course it replaces, from its first season on, unless the new course
        is already booked that week (then the planned course is used: never two events on one course in a week).
        Moves are applied in a fixed order (series id), so the result is the same however often it is asked."""
        cache = self.__dict__.get('_venue_cache')
        if cache is not None and year in cache:
            return cache[year]
        base = self.lib.venues(year)
        moves = []
        for k, history in sorted(self.__dict__.get('venue_moves', {}).items()):
            m = move_in_force(history, year)
            if m is not None:
                moves.append((k, m))
        out = base
        if moves:
            week_of = {ed.event_id: ed.week for ed in self.cal.editions(year)}
            busy = defaultdict(set)
            for eid, vs in base.items():
                for v in vs:
                    busy[week_of.get(eid)].add(v.course_id)
            out = dict(base)
            for (sid, planned), m in moves:
                eid = f'{year}:{sid}'
                vs = out.get(eid)
                if not vs or len(vs) != 1 or vs[0].course_id != planned:
                    continue
                wk = week_of[eid]
                if m['course'] in busy[wk]:
                    continue
                busy[wk].discard(planned)
                busy[wk].add(m['course'])
                out[eid] = [Venue(eid, 0, m['course'], m['layout'], m['city'])]
        if cache is None:
            cache = self._venue_cache = {}
        cache[year] = out
        return out

    def review_venues(self, year):
        """The season's end: events that have outgrown their venue move to a better one in the same city, from
        season year + VENUE_LAG (rules 'venue-moves'). An event qualifies when its prestige (five calendar years,
        as the season ended) has been at least VENUE_GAP above its venue's course prestige (set for the next season
        from completed seasons) at VENUE_SUSTAIN consecutive season ends, and it has not moved in VENUE_MIN_SEASONS
        seasons. Single-site events only; never majors (their venues are fixed) or qualifying stages. The new course:
        in the same city (geography), of a class and layout the event's level may use (capacity:
        course_library.LEVEL_LAYOUTS), physically better than the current one (COURSE_QUALITY), free that week in
        the season it takes effect (availability), and never an elite course in a major's week for another event.
        Best by physical quality, then course prestige, then course id. No random draw."""
        moved = []
        target = year + PR.VENUE_LAG
        later = None
        for sid in sorted(self.event_prestige):
            eid = f'{year}:{sid}'
            r = self.results.get(eid)
            s = self.cal.by_id.get(sid)
            if r is None or s is None or s.kind in ('major', 'qualifying') or s.sites != 1 or len(r.sites) != 1:
                if r is not None:                            # (not held this season: the count waits)
                    self.venue_watch.pop(sid, None)
                continue
            cur, cur_layout, city = r.sites[0]
            gap = self.event_prestige[sid] - (self.course_prestige.get(cur) or 0.0)
            n = self.venue_watch[sid] = self.venue_watch.get(sid, 0) + 1 if gap >= PR.VENUE_GAP else 0
            if n < PR.VENUE_SUSTAIN or year - self.venue_moved.get(sid, -10 ** 6) < PR.VENUE_MIN_SEASONS:
                continue
            if later is None:
                later = self.venues(target)
                week_of = {ed.event_id: ed.week for ed in self.cal.editions(target)}
                busy = defaultdict(set)
                for e2, vs in later.items():
                    for v in vs:
                        busy[week_of.get(e2)].add(v.course_id)
            e_t = f'{target}:{sid}'
            planned = self.lib.venues(target).get(e_t)
            now_t = later.get(e_t)
            if not planned or not now_t or len(planned) != 1 or now_t[0].course_id != cur or now_t[0].city != city:
                continue                                     # not at this course that season (another host city)
            wk = week_of[e_t]
            level = event_level(s)
            cur_q = PR.COURSE_QUALITY[(self.lib.sites[cur]['cls'], cur_layout)]
            best = None
            for cid in self.lib.by_city.get(city, ()):
                if cid == cur or cid in busy[wk]:
                    continue
                ok = self.lib._eligible(cid, level)
                if not ok:
                    continue
                cls = self.lib.sites[cid]['cls']
                q = PR.COURSE_QUALITY[(cls, ok[1])]
                if q <= cur_q or (cls == 'elite' and wk in self.cal.major_weeks):
                    continue
                key = (-q, -(self.course_prestige.get(cid) or 0.0), cid)
                if best is None or key < best[0]:
                    best = (key, cid, ok[1])
            if best is None:
                continue
            _, cid, layout = best
            m = {'series': sid, 'course': cid, 'layout': layout, 'city': city, 'from': target, 'decided': year,
                 'planned': planned[0].course_id, 'replaces': cur, 'replaces_layout': cur_layout, 'event_prestige': round(self.event_prestige[sid], 2),
                 'course_prestige_before': round(self.course_prestige.get(cur) or 0.0, 2)}
            history = self.venue_moves.setdefault((sid, planned[0].course_id), [])
            history.append(m)                                # every move kept: earlier seasons keep theirs
            history.sort(key=lambda x: (x['from'], x['decided']))
            self.venue_moved[sid] = year
            self.venue_watch[sid] = 0
            busy[wk].discard(cur)
            busy[wk].add(cid)
            moved.append(m)
        if moved:
            self.venue_log[year].extend(moved)
            self._venue_cache = {}                           # (the overlay is worked out again when next asked)
        return moved

    def course_quality(self, ed, site):
        v = self.venues(ed.year)[ed.event_id][site]
        return PR.COURSE_QUALITY[(self.lib.sites[v.course_id]['cls'], v.layout)]

    # ---- rankings -------------------------------------------------------------------------------
    def update_rankings(self, year, week):
        now = self.abs_week(year, week)
        weeks, full = PR.RANK_WEEKS, PR.RANK_FULL
        span = weeks - full

        def table(entries, divisor, counts=None):
            # prestige.ranking_total, in one pass that also drops expired rows: the same rows in the same
            # order with the same arithmetic, so exactly the same totals
            lo, hi = divisor
            out = {}
            for gid, rows in entries.items():
                if not rows:
                    continue                                 # every point expired: no average
                tot, n, expired = 0.0, 0, False
                for aw, pts in rows:
                    age = now - aw
                    if age >= weeks:
                        expired = True
                        continue
                    n += 1
                    tot += pts * (1.0 if age < full else 1 - (age - full) / span)
                if expired:
                    rows[:] = [r for r in rows if now - r[0] < weeks]
                if tot > 0:
                    out[gid] = tot / min(hi, max(lo, n))
                    if counts is not None:
                        counts[gid] = n
            return out
        events = {}
        wr = table(self.wr, PR.WORLD_DIVISOR, events)
        am = table(self.am, PR.AMATEUR_DIVISOR)
        am = {g: v for g, v in am.items() if self.g[g].status == 'amateur'}
        wr_ids = sorted(wr, key=wr.get, reverse=True)
        am_ids = sorted(am, key=am.get, reverse=True)
        self.wr_avg = wr
        self.wr_pos = {g: i + 1 for i, g in enumerate(wr_ids)}
        self.am_pos = {g: i + 1 for i, g in enumerate(am_ids)}
        self.ctx.world_rankings[(year, week)] = wr_ids[:2000]
        if year >= self.first_year:                          # kept for the archive: who led, on what
            self.rank_top[year][week] = [[g, wr[g], events[g]] for g in wr_ids[:RANK_KEEP]]
        self.ctx.amateur_rankings[(year, week)] = am_ids[:1000]

    def update_fame(self, year, week):
        """Fame: the points of the last FAME_WEEKS weeks. A golfer's sum is worked out again only when their
        rows changed since it was last worked out (a row added, or the oldest one expiring); otherwise it
        is the same sum of the same rows (the remembered state is derived, never saved)."""
        now = self.abs_week(year, week)
        seen = self.__dict__.get('_fame_seen')
        if seen is None:
            seen = self._fame_seen = {}                      # gid -> (rows, oldest week) when last summed
        W = PR.FAME_WEEKS
        for gid, rows in self.fame_log.items():
            if not rows:
                continue                                     # long expired (fame already 0)
            last = seen.get(gid)
            if last is not None and last[0] == len(rows) and now - last[1] < W and gid in self.fame:
                continue                                     # nothing added, nothing expired
            rows[:] = [(aw, pts) for aw, pts in rows if now - aw < W]
            self.fame[gid] = sum(pts for _, pts in rows)
            seen[gid] = (len(rows), min((aw for aw, _ in rows), default=now))

    def player_prestige(self, gid):
        return PR.player_prestige(self.fame.get(gid, 0.0), self.legacy[gid])

    # ---- eligibility and priority ---------------------------------------------------------------
    def eligible(self, g, s, week):
        tier, st = s.tier, g.status
        mt = TOUR_BY_KEY.get(g.tour)
        mtier = mt.tier if mt else 9
        countries = TOUR_COUNTRIES.get(s.tour, frozenset())   # (the same countries, worked out once per tour)
        if s.category == 'national_open' and tier >= 2:
            return st == 'pro' or (st == 'amateur' and g.country == s.host_country and self.am_pos.get(g.id, 9999) <= 300)
        if tier == 1:
            if st == 'pro':
                return mtier <= 2 or self.wr_pos.get(g.id, 9999) <= 500 or g.id in self.winners_now()
            return st == 'amateur' and self.am_pos.get(g.id, 9999) <= 25
        if tier == 2:
            return st == 'pro' and (mtier <= 2 or (mtier <= 4 and g.country in countries))
        if tier == 3:
            return st == 'pro' and (mtier <= 3 or g.country in countries)
        if tier == 4:
            return st == 'pro' and (g.tour == s.tour or g.country in countries or mtier == 4 and region_of(g) ==
                                    COUNTRIES[s.host_country].region)
        if tier == 5:
            return g.tour == s.tour
        if tier == 6:                                         # college golfers too, around their college events
            return self.series_amateur(g, s.tour)
        if tier == 8:                                         # club professionals of the circuit's region
            return st == 'club_pro' and (g.country in countries or region_of(g) == COUNTRIES[s.host_country].region)
        return False

    def series_amateur(self, g, tour):
        """Whether an amateur belongs to an amateur series (tier 6) -- for its ordinary events and its
        championship alike: its members, amateurs from its countries, amateurs living in them, and
        college golfers studying in them (a Swede at a US college plays North American amateur golf, and
        still does after graduating if they stay). National championships follow nationality instead
        (special_field); see rules 'open-amateur'."""
        if g.status != 'amateur':
            return False
        countries = TOUR_COUNTRIES[tour]
        return (g.tour == tour or g.country in countries or COLLEGE_AMATEUR_SERIES.get(g.tour) == tour
                or self.home_country(g) in countries)

    def home_college_amateur(self, g, mt, s):
        """A college amateur (on a college tour, tier 5) whose home region -- where they live (residence.Places,
        their college base while at college; nationality for legacy golfers never given a residence:
        home_region) -- is a region the amateur series of `s` covers (OPEN_AMATEUR_REGIONS). Rules 2026-11-11."""
        return (g.status == 'amateur' and mt is not None and mt.tier == 5
                and self.home_region(g) in OPEN_AMATEUR_REGIONS[s.tour])

    def entry_ticket(self, g, s):
        """A golfer's place in the entry queue for this season's edition of an event (a fair draw: it
        never depends on how the population happens to be numbered)."""
        return _seed(self.seed, self.year, s.series_id, 'entry', g.id)

    def priority(self, g, s):
        """Lower sorts first: (class, strength, entry draw). Mini tours are open entry: their members
        get in by the draw, not by world ranking. Elsewhere ranking decides and the draw breaks ties
        (so unranked golfers are not ordered by id). College and amateur fields rotate by starts; in
        ordinary open amateur events (rules 2026-11-11, `college_open_access`) college amateurs at home
        in the series' region share the members' class and both rotate by amateur (tier 6) starts."""
        mt = TOUR_BY_KEY.get(g.tour)
        mtier = mt.tier if mt else 9
        amateur_event = s.tier >= 5
        strength = self.am_pos.get(g.id, 99999) if amateur_event or g.status == 'amateur' else self.wr_pos.get(g.id, 99999)
        if g.status == 'amateur' and s.tier <= 4:
            return (19, strength)
        if s.tier == 1 and g.tour in PREMIER_TOURS:
            # Premier events: playing rights first, home circuit next; the conditional categories are
            # reordered by this season's Premier money (a reshuffle), the exempt ones by world ranking.
            # A win during the season is an exemption from that week on.
            r = self.rights.get(self.year, {}).get(g.id, ('conditional',))[0]
            if r != 'exempt' and g.id in self.winners_now():
                r = 'exempt'
            cls = 2 * RIGHTS.index(r) + (0 if g.tour == s.tour else 1)
            if r in ('graduate', 'conditional'):
                m = self.money.get(('PREMIER', self.year), {})
                strength = (-m.get(g.id, 0.0), strength)
            else:
                strength = (0.0, strength)
            return (cls, strength, self.entry_ticket(g, s))
        if s.tier == 1 and g.status == 'pro' and g.id in self.winners_now():
            # a winner's exemption held without a Premier card (not yet a member, or a card earned at
            # the season's end): exempt, as a member from another circuit is
            return (1, (0.0, strength), self.entry_ticket(g, s))
        if self._visitor(g.id, s):
            # a Premier member not in a Premier field: a bounded number of places alongside the residents
            # (PREMIER_VISITOR_SHARE; _bump keeps the bound), by world ranking
            return (10, strength, self.entry_ticket(g, s))
        # rules 2026-11-11: in an ordinary open amateur event a college amateur living in the series' region
        # enters at the members' class, and members and these college players rotate by amateur starts
        home_open = self.college_open_access and ordinary_open_amateur(s) and (
            g.tour == s.tour or self.home_college_amateur(g, mt, s))
        if g.tour == s.tour or home_open:
            cls = 10
        elif s.category == 'national_open' and g.country == s.host_country:
            cls = 11
        elif mtier < s.tier:
            cls = 12
        elif mtier == s.tier:
            cls = 13
        else:
            cls = 14
        if s.tier == 4:
            strength = 0
        elif s.tier >= 5:
            # college and amateur fields rotate like team lineups: who has had fewest starts this
            # season goes first, with ranking a head start of a few starts — so the best play most,
            # and an unranked newcomer still gets starts (and with them, a ranking)
            if home_open:                                   # amateur (tier 6) starts only: school starts
                starts = self.open_am_starts.get(self.year, {}).get(g.id, 0)    # do not push them back
            else:
                starts = len(self.played.get(self.year, {}).get(g.id, ()))
            rank = self.am_pos.get(g.id)
            strength = starts + ROTATION_RANK_STARTS * (min(1.0, rank / 1500) if rank else 1.0)
        if s.tier == 1:
            strength = (0.0, strength)                      # comparable with the Premier members' keys
        return (cls, strength, self.entry_ticket(g, s))

    # ---- the AI's choice of events --------------------------------------------------------------
    def log(self, gid, year, week, text):
        """Add a line to a golfer's career history."""
        self.history[gid].append((year, week, text))

    def ledger(self, year, gid):
        led = self.ledgers[year].get(gid)
        if led is None:
            led = self.ledgers[year][gid] = FIN.Ledger()
        return led

    def target_events(self, g):
        if g.lifestyle == 'retired':
            return 0
        # intended schedules (owner): college golfers play a lot, other amateurs a little less; club
        # professionals have plenty of local events and choose a handful around their job
        if g.lifestyle == 'part_time' and g.status in ('pro', 'amateur'):
            return 6 if g.status == 'pro' else 8               # a job comes first
        if g.status == 'club_pro':
            return 12
        if g.tour.startswith('CO_'):
            return 24                                         # college events plus amateur events around them
        if g.status == 'amateur':
            return 16
        if g.tour in PREMIER_TOURS:                             # Premier players pick their spots
            return 15 + 8 * g.attrs['stamina'] / 100 - (4 if self.player_prestige(g.id) >= 65 else 0)
        return 19 + 8 * g.attrs['stamina'] / 100

    def bar(self, g):
        """The minimum event value worth playing for this golfer."""
        if g.status == 'club_pro':
            # their section events are all worth playing; the job decides how many: a bar near the
            # events' value keeps them close to their intended pace through the year (a low bar would
            # have every club pro play every early-season event, then sit out the rest of the year)
            return 19.0
        if g.lifestyle == 'part_time':
            return 12.0
        home = self.home_level.get(g.tour, 20.0)
        if g.tour in PREMIER_TOURS and self.rights_of(g.id, self.year) in ('graduate', 'conditional'):
            # uncertain access: a Challenger event is a real alternative when the Premier field is full
            near = self.home_country(g)                      # the Challenger tour nearest where they live
            home = self.home_level.get(CHALLENGER_BY_COUNTRY.get(near, CHALLENGER_BY_REGION[COUNTRIES[near].region])[0], home)
        return max(home - 20, 0.9 * self.player_prestige(g.id) + 3, 8.0)

    def base_value(self, g, ed, venue_country):
        """An event's appeal before personal circumstances: prestige, closeness to where they live,
        travel (residence, not nationality: callers' caches are keyed by the country of residence)."""
        v = self.event_prestige[ed.series.series_id]
        home = self.home_country(g)
        region = COUNTRIES[home].region
        if venue_country == home:
            v += 6
        elif COUNTRIES[venue_country].region == region:
            v += 2
        else:
            v -= 6 if ed.series.tier >= 2 else 2
        if g.lifestyle == 'part_time':                       # they have a job: local events only
            if venue_country == home:
                v += 8
            elif g.status == 'club_pro' and ed.series.tier == 8 and COUNTRIES[venue_country].region == region:
                # a section event over the border: a drive in Europe and North America, a flight elsewhere
                v += 9 if region in CLUB_PRO_DRIVING_REGIONS else 4
            else:
                v -= 40
        if g.status == 'club_pro' and ed.series.tier == 8:
            v -= self.drive(g, self.venues(ed.year)[ed.event_id][0].city) + self.club_diary(g, ed.year, ed.week)
        return v

    def club_diary(self, g, year, week):
        """How hard a week is to take off from a club professional's job (lessons, member events, the
        shop), against a typical week: a fixed draw per golfer and week, so club pros' free Mondays
        differ instead of the whole section choosing the same ones."""
        return -3.0 + 6.0 * (_seed(self.seed, 'diary', g.id, year, week) % 1000 / 1000)

    def drive(self, g, city):
        """How far a club professional's club is from a section event, against the circuit's typical
        trip (so positive is a longer drive than usual): least from their own town, little in their own
        state or province, a fixed draw per (hometown, venue) pair otherwise, standing in for distance
        (the geography has no coordinates). It only ranks venues: club pros near one venue favour it
        together, and the events of a big country do not all draw the same crowd from everywhere."""
        home = self.places.home.get(g.id)
        if home is None or home == self.places.birth.get(g.id):  # still in the place they grew up in
            if city == g.hometown:
                return -3.0
            near = ', ' in city and city.split(', ', 1)[1] == g.hometown.split(', ', 1)[-1]
            u = _seed(self.seed, 'drive', g.hometown, city) % 1000 / 1000
        else:                                                # living elsewhere now: from where they live
            near = RES.place_of_city(city) == home
            u = _seed(self.seed, 'drive', home[0], home[1], city) % 1000 / 1000
        return -3.0 + 2.0 * u if near else -2.0 + 5.0 * u

    def golfer_week(self, g, year, week):
        """The parts of an event's value that depend only on the golfer and the week (worked out once
        per golfer, not once per event)."""
        weeks = self.played[year][g.id]
        streak = 0
        w = week - 1
        while w in weeks:
            streak += 1
            w -= 1
        # catching up or easing off against the season plan
        pace = self.target_events(g) * week / 52 - len(weeks)
        return {'streak': 5 * (streak - 1) ** 1.4 if streak >= 2 else None,
                'pace': max(-25.0, min(6.0, 3.5 * pace)),
                'before_major': week + 1 in self.cal.major_weeks and self.wr_pos.get(g.id, 9999) <= 100,
                'after_major': week - 1 in self.cal.major_weeks and week - 1 in weeks,
                # tired golfers rest; good course managers plan their rest better
                'tired': (8 + 10 * g.attrs["management"] / 100) * 2 * max(0.0, self.fatigue[g.id] - 0.1),
                'kept': self.prize_kept(g), 'unit': FIN.money_unit(self.funds(g, year))}

    def event_value(self, g, ed, week, rng, venue_country, cost=None, gw=None, base=None):
        s = ed.series
        gw = gw or self.golfer_week(g, ed.year, week)
        v = self.base_value(g, ed, venue_country) if base is None else base
        if gw['streak'] is not None:
            v -= gw['streak']
        v += gw['pace']
        if gw['before_major']:
            v -= 6                                           # resting before a major
        if gw['after_major']:
            v -= 8                                           # resting after a major
        v -= gw['tired']
        champs = self.champions.get(s.series_id)
        if champs and champs[-1][1] == g.id:
            v += 5                                           # defending champion
        if cost is None:
            cost = self.trip_cost(g, s, self.venues(ed.year)[ed.event_id][0].city)
        v -= (cost - self.expected_prize(g, s) * gw['kept']) / gw['unit']
        if self.cal.spec.course_fit:                         # v3: how the course suits them, how well they know it
            v += CF.points(self, g, ed, gw)
        return v + rng.gauss(0, 3)

    # ---- the week ------------------------------------------------------------------------------
    # The season's three steps. A whole season (run_year) and the weekly session (session.py) both use
    # exactly these, so a world advanced week by week is the same world as one run a season at a time.
    def active_golfers(self):
        """Everyone still competing, in the world's order: the weekly work walks this list, not every
        person who has ever lived in the world (retired golfers keep their identity and history in
        world.golfers and the archive). Retirement happens only at the end of a season, so the list is
        rebuilt at each season boundary (and after loading)."""
        n = len(self.world.golfers)
        if self.__dict__.get('_active') is None or self._active_n != n:   # (or golfers were added)
            self._active = [g for g in self.world.golfers if g.lifestyle != 'retired']
            self._active_n = n
        return self._active

    def market_probe(self, year):
        """Run 1 January of `year` on a throwaway copy of this season and return the first staff-market approach to
        the controlled golfer that has no recorded answer (staff.MarketQuestion), or None. This season is untouched
        (career.market_question)."""
        import pickle
        from . import staff as ST
        probe = pickle.loads(pickle.dumps(self, protocol=pickle.HIGHEST_PROTOCOL))
        probe._market_probe = True
        try:
            probe.start_year(year)
        except ST.MarketQuestion as q:
            return q
        return None

    def start_year(self, year):
        """1 January: people refreshed, sponsor contracts, the staff market, playing rights."""
        self._active = None
        self.year = year
        INV.prune(self, year)
        if year == self.first_year:                          # the world's own golfers, as the records begin
            for g in self.world.golfers:
                if g.lifestyle != 'retired' and not any(g.id in c for c in self.creations.values()):
                    self.note_creation(g, year, 'initial')
        self.refresh_people(year)
        self.start_finances(year)

    def advance_week(self, year, week):
        """One week of the season (1-52)."""
        self.year = year
        self.run_week(year, week, [e for e in self.cal.editions(year) if e.week == week])

    def advance_week_prepare(self, year, week):
        """The first part of a week (career mode steps the week in two parts): bookings cleared and, every four
        weeks, the block planned. Nothing is entered, charged or played."""
        self.year = year
        self.prepare_week(year, week)

    def advance_week_play(self, year, week):
        """The rest of a prepared week: fields, charges, results, development, finances, rankings."""
        self.year = year
        self.play_prepared_week(year, week, [e for e in self.cal.editions(year) if e.week == week])

    def finish_year(self, year):
        """After week 52: the season's evidence, tour cards, careers, aging, new juniors."""
        self.year = year
        self.end_of_season(year)

    def run_year(self, year, progress=None):
        self.start_year(year)
        for week in range(1, 53):
            self.advance_week(year, week)
            if progress:
                progress(year, week)
        self.finish_year(year)

    def run_week(self, year, week, eds):
        self.prepare_week(year, week)
        self.play_prepared_week(year, week, eds)

    def prepare_week(self, year, week):
        """The start of a week, before any field: this week's commitments and bookings cleared, then (every four
        weeks) the block planned. Career mode stops after this to check the player's choice again."""
        self.week = week
        self._week_where = defaultdict(list)                 # gid -> [(days, country)] committed this week
        self._reserved.clear()                               # one budget for the week: every accepted entry
        self._caddie_week.clear()                            # books its cost at once (the caddie's weekly
        self._caddie_paid.clear()                            # fee once), so the next entry sees what is left
        self._week_grants.clear()
        if self.development and (week - 1) % 4 == 0:
            self.plan_block(year, week)

    def play_prepared_week(self, year, week, eds):
        feedback_before = CA.begin_week_feedback(self, year, week)
        self.week = week
        rng = random.Random(_seed(self.seed, year, week, 'entries'))
        venues = self.venues(year)
        busy = defaultdict(set)                              # gid -> days committed this week
        where = self.__dict__.get('_week_where')             # (prepared this week; a save does not keep it)
        if where is None:
            where = self._week_where = defaultdict(list)
        fields = {}                                          # event_id -> [per-site golfer lists]

        def commit(ed, ids_by_site, how='selected'):
            fields[ed.event_id] = ids_by_site
            sites = venues[ed.event_id]
            for k, ids in enumerate(ids_by_site):
                city = sites[min(k, len(sites) - 1)].city
                country = CITY_BY_NAME[city].country
                for gid in ids:
                    busy[gid] |= ed.series.day_set
                    where[gid].append((ed.series.day_set, country))
                    self._week_entered.setdefault(gid, (ed.event_id, how))
                    self.reserve(self.g[gid], ed.series, city)

        INV.step(self, year, week)                           # v4: invitations sent / answered this week
        special = [e for e in eds if self.is_special(e.series)]
        regular = [e for e in eds if not self.is_special(e.series)]
        for ed in sorted(special, key=lambda e: (e.series.tier, e.series.series_id)):
            sites = self.special_field(ed, year, week, rng, busy)
            if sites is not None:
                # never two events on the same days, whatever a selection rule produced (v2: nor a trip that
                # cannot be made between them)
                seen = set()
                vs = venues[ed.event_id]
                travel = self.cal.spec.travel
                before = sites
                sites = [[gid for gid in site if not (busy[gid] & ed.series.day_set) and not (gid in seen or seen.add(gid))
                          and (not travel or self.can_travel(gid, ed.series.day_set,
                                                             (CITY_BY_NAME[vs[min(k, len(vs) - 1)].city].country,)))]
                         for k, site in enumerate(sites)]
                car = self.career
                if car is not None and car.status == 'active':
                    hid = car.golfer_id
                    if any(hid in x for x in before) and not any(hid in x for x in sites):
                        self._career_evidence(year, week, clashed=ed.series.series_id)
                sites = self.pay_at_sites(ed, year, sites, venues)
                self._default_routes(ed.series, year, sites)
                commit(ed, sites)
        # Regular events: golfers choose, events accept in priority order (deferred acceptance)
        if regular:
            self.regular_entries(regular, year, week, rng, venues, busy, commit)
        for e in eds:
            if e.event_id not in fields or not any(fields[e.event_id]):
                fields.pop(e.event_id, None)
                self.unheld[year].append(e.event_id)          # nobody entered: not held this year (recorded)
        self._reserved.clear()                               # from here the real costs are charged as played
        self.play_week(year, week, [e for e in eds if e.event_id in fields], fields, venues)
        self.develop_week(year, week)
        self.record_access(year, week)
        self.weekly_finances(year, week)
        self.update_rankings(year, week)
        if self.cal.spec.amateur_award and week == self.cal.spec.amateur_award[0]:
            self.award_amateur(year, week)
        AS.upgrade(self, year, week)                         # a new A or B achievement: more from next week
        self.update_fame(year, week)
        self.snapshot_standings(year, week)
        self.update_fatigue(year, week)
        CA.finish_week_feedback(self, year, week, feedback_before,
                                [e.event_id for e in eds if e.event_id in self.results])

    def is_special(self, s):
        return (s.kind in ('major', 'qualifying') or s.category in ('elite_amateur', 'national_amateur',
                                                                    'college_postseason', 'circuit_championship')
                or s.series_id == 'PT_PREMIER_TOUR_FINALS')

    def regular_entries(self, regular, year, week, rng, venues, busy, commit):
        # open amateur events (club, county, regional) take more entrants when more want to play
        cap = {ed.event_id: int(ed.series.field * (AMATEUR_OPEN_EXPANSION if ed.series.tier == 6 else 1))
               for ed in regular}
        country = {ed.event_id: CITY_BY_NAME[venues[ed.event_id][0].city].country for ed in regular}
        by_id = {ed.event_id: ed for ed in regular}
        city = {ed.event_id: venues[ed.event_id][0].city for ed in regular}
        prefs = {}
        car = self.career
        hid = car.golfer_id if car is not None and car.status == 'active' else None
        open_to = {}                                         # who may enter which events this week (by kind)
        fees = {}                                            # (paid by school?, country of residence, event) -> cost
        bases = {}                                           # (country of residence, lifestyle, event) -> base value
        for g in self.active_golfers():
            if (not g.tour and g.status != 'club_pro') or g.id in self.injured or g.lifestyle == 'retired':
                continue
            if self.development and self.plans.get(g.id, {}).get(week, ('play',))[0] != 'play':
                continue                                     # a training or rest week in their plan
            key = (g.status, g.tour, g.country, self.home_country(g), self.wr_pos.get(g.id, 9999) <= 500,
                   self.am_pos.get(g.id, 9999) <= 25, self.am_pos.get(g.id, 9999) <= 300,
                   g.id if g.status == 'club_pro' else 0,      # club pros: their own diary and drives
                   g.id in self.winners_now())
            evs = open_to.get(key)
            if evs is None:
                evs = open_to[key] = [ed for ed in regular if self.eligible(g, ed.series, week)]
            if not evs:
                if g.id == hid:
                    self._career_entry(car, g, year, week, [], prefs, evs, busy[g.id], self.spendable(g, year))
                continue
            opts = []
            bar = self.bar(g)
            money = self.spendable(g, year)
            days = busy[g.id]
            k = self.staff.caddie(g.id)
            caddie_fee = k.weekly_fee if k is not None and g.id not in self._caddie_week else 0.0
            gw = self.golfer_week(g, year, week)
            home = self.home_country(g)                      # costs and appeal start where they live
            for ed in evs:
                if days & ed.series.day_set:
                    continue
                eid = ed.event_id
                if days and self.cal.spec.travel and not self.can_travel(g.id, ed.series.day_set, (country[eid],)):
                    continue                                 # (v2) cannot get there from this week's other event
                fk = (g.tour.startswith('CO_'), g.status == 'club_pro', home, eid)
                fee = fees.get(fk)
                if fee is None:
                    fee = fees[fk] = FIN.event_cost(g, ed.series, city[eid], home)
                cost = fee + caddie_fee                      # = trip_cost: the can_afford rule
                if not (cost <= 0 or cost <= money):
                    continue                                 # cannot pay for the trip (school-paid trips cost 0)
                bk = (home, g.lifestyle, eid, g.id if g.status == 'club_pro' else 0)
                base = bases.get(bk)
                if base is None:
                    base = bases[bk] = self.base_value(g, ed, country[eid])
                v = self.event_value(g, ed, week, rng, country[eid], cost, gw, base)
                opts.append((v, eid))
            if g.id == hid:                                  # the player's entry: that event or none
                self._career_entry(car, g, year, week, opts, prefs, evs, days, money)
                continue
            if not opts:
                continue
            opts.sort(reverse=True)
            want = [eid for v, eid in opts if v >= bar]
            spare = [eid for v, eid in opts if bar - 15 <= v < bar]   # would fill a place if asked
            prefs[g.id] = (want, spare)
        held = defaultdict(list)                             # event_id -> sorted [(priority, gid)]
        limits = {eid: self._limits(by_id[eid].series) for eid in by_id}   # (amateurs, visitors) allowed
        prio = {}                                            # nothing a priority reads changes during entries

        def priority(gid, s):
            p = prio.get((gid, s.series_id))
            if p is None:
                p = prio[(gid, s.series_id)] = self.priority(self.g[gid], s)
            return p
        counts = defaultdict(lambda: [0, 0])                 # event_id -> [amateurs, visitors] held
        nxt = {gid: 0 for gid in prefs}
        free = [gid for gid, (want, _) in prefs.items() if want]
        hid_eid = prefs[hid][0][0] if hid is not None and prefs.get(hid, ((),))[0] else None
        applied = set()                                      # (career evidence) who asked the player's event
        asked = Counter()                                    # event_id -> golfers who asked it (field history)
        while free:
            gid = free.pop()
            want = prefs[gid][0]
            if nxt[gid] >= len(want):
                continue
            eid = want[nxt[gid]]
            nxt[gid] += 1
            asked[eid] += 1
            if eid == hid_eid:
                applied.add(gid)
            s = by_id[eid].series
            insort(held[eid], (priority(gid, s), gid))
            self._count(counts[eid], gid, s, 1)
            if len(held[eid]) > cap[eid] or self._over(counts[eid], limits[eid]):
                bumped = self._bump(held[eid], s, cap[eid], counts[eid], limits[eid])
                if bumped is not None:
                    free.append(bumped)
        placed = {gid for v in held.values() for _, gid in v}
        if hid_eid is not None:
            s = by_id[hid_eid].series
            order = sorted(applied, key=lambda x: (priority(x, s), x))   # the event's entry order, as decided now
            got = hid in placed
            lineup = self.g[hid].tour.startswith('CO_') and s.tier == 5
            pos = order.index(hid) + 1
            code = self.entry_code(got, lineup, pos, cap[hid_eid])
            self._career_evidence(year, week, event=hid_eid, code=code, position=pos, applicants=len(order),
                                  capacity=cap[hid_eid], admitted=len(held[hid_eid]))
            if not got:
                from .career import ENTRY_TEXT
                car.note(year, week, 'entry', f'Week {week} of {year}: your entry for {s.name} was not accepted '
                         f'({ENTRY_TEXT[code]}); your fallback for the week applies.', key=('shut', year, week))
        late_entries = defaultdict(list)                     # took a spare place below their own bar
        for eid, ed in by_id.items():
            s = ed.series
            if len(held[eid]) < cap[eid]:
                extra = sorted((priority(gid, s), gid) for gid, (_, spare) in prefs.items()
                               if gid not in placed and eid in spare)
                for pr, gid in extra:
                    if len(held[eid]) >= cap[eid]:
                        break
                    self._count(counts[eid], gid, s, 1)
                    if self._over(counts[eid], limits[eid]):
                        self._count(counts[eid], gid, s, -1)
                        continue
                    insort(held[eid], (pr, gid))
                    placed.add(gid)
                    late_entries[eid].append(gid)
            ids = [gid for _, gid in sorted(held[eid])]
            if ids:
                commit(ed, [ids], 'entry')
                late = set(late_entries.get(eid, ()))
                self.event_routes[year][eid] = {gid: self.entry_route(self.g[gid], s, gid in late) for gid in ids}
            self.note_cutoff(year, ed, cap[eid], asked[eid], held[eid], late_entries.get(eid, ()))
        stats = self.entry_stats[year]
        for gid, (want, _) in prefs.items():
            if not want:
                continue
            tour = by_id[want[0]].series.tour                # where they most wanted to play
            self._week_first[gid] = want[0]
            self.entry_wants[year][gid] += 1
            stats[tour]['wanted'] += 1
            if gid in placed:
                stats[tour]['placed'] += 1
            else:
                stats[tour]['shut out'] += 1
                self.entry_misses[year][gid] += 1           # wanted to play; every field they tried was full
                self._week_shut.add(gid)

    def _career_entry(self, car, g, year, week, opts, prefs, evs=(), days=frozenset(), money=None):
        """The controlled golfer's entry: exactly the planned event, if it is among the week's options the same
        checks produced (eligible, no clash with the week's other commitments, affordable); no bar, no alternative.
        When it is not, why -- judged by those same checks, now -- is kept as the week's entry evidence."""
        ch = car.choice(year, week)
        eid = ch.get('event_id') if ch and ch.get('kind') == 'event' else None
        if eid is None:
            return
        if any(e == eid for _, e in opts):
            prefs[g.id] = ([eid], [])
            return
        ed = next((e for e in self.cal.editions(year) if e.event_id == eid), None)
        name = ed.series.name if ed is not None else eid
        sel = self._week_entered.get(g.id)
        if sel is not None and sel[1] == 'selected':
            code, extra = 'superseded', {'by': sel[0]}       # a rule-selected place this week came first
        elif ed is None or not any(e.event_id == eid for e in evs):
            code, extra = 'not_eligible', {}
        elif days & ed.series.day_set:
            code, extra = 'clash', {}
        elif days and self.cal.spec.travel:
            code, extra = 'clash', {'travel': True}
        else:
            code, extra = 'cost', {'money': None if money is None else round(money, 2)}
        self._career_evidence(year, week, event=eid, code=code, **extra)
        from .career import ENTRY_TEXT
        car.note(year, week, 'entry', f'Week {week} of {year}: you could not enter {name} ({ENTRY_TEXT[code]}); your '
                 'fallback for the week applies.', key=('noentry', year, week))

    # The class at which an ordinary field closed (Season.priority's first element), in words
    ENTRY_CLASSES = {1: "a winner's exemption", 10: 'members of the event\'s own tour (or its home amateurs)',
                     11: 'home players at their national open', 12: 'players from a higher tour',
                     13: 'players from another tour of the same level', 14: 'players from a lower tour',
                     19: 'amateurs in a professional event'}

    def entry_class_label(self, cls):
        if cls in self.ENTRY_CLASSES:
            return self.ENTRY_CLASSES[cls]
        if isinstance(cls, int) and cls < 10:
            return f'Premier playing rights: {RIGHTS[cls // 2]}' + ('' if cls % 2 == 0 else ' (another circuit)')
        return None

    def note_cutoff(self, year, ed, capacity, asked, held, late):
        """Field history (observation only; nothing reads it back for selection): how an ordinary event's field
        closed this edition -- how many asked, its size, how many were taken, and the entry class of the last
        golfer taken ahead of the late fills. Kept for this season and the last (prune_history)."""
        taken = [p for p, gid in held if gid not in late]
        last = taken[-1][0] if taken else None
        self.__dict__.setdefault('field_cutoffs', {}).setdefault(year, {})[ed.series.series_id] = {
            'capacity': capacity, 'asked': asked, 'admitted': len(held), 'late_fills': len(late),
            'full': len(held) >= capacity, 'last_class': last if last is None or isinstance(last, int) else None}

    @staticmethod
    def entry_code(got, lineup, position, capacity):
        """The reason code (career.ENTRY_TEXT) for an entry as the field was decided: accepted; a college golfer's
        school event (the lineup rotation decides); inside the field's size yet not taken (an amateur or visitor
        limit); or behind the field's last place in its entry order."""
        if got:
            return 'entered'
        if lineup:
            return 'school_lineup'
        return 'quota' if position <= capacity else 'field_full'

    def _career_evidence(self, year, week, **facts):
        """The controlled golfer's entry evidence for the week, recorded as each decision is made (career.week_entry
        reads it): what was asked, the outcome and only the facts known at that moment. Nothing else is kept."""
        car = self.career
        if car is None or car.status != 'active':
            return
        ev = car.__dict__.setdefault('entry_evidence', {}).setdefault((year, week), {})
        for k, v in facts.items():
            if k == 'declined':
                ev.setdefault('declined', [])
                if v not in ev['declined']:
                    ev['declined'].append(v)
            elif k == 'clashed':
                ev.setdefault('clashed', [])
                if v not in ev['clashed']:
                    ev['clashed'].append(v)
            else:
                ev[k] = v

    def _default_routes(self, s, year, sites):
        """Every selected field explains each entrant: fields whose rule records no routes of its own are
        given the rule's name, with the entrant's standing where a ranking decided it."""
        routes = self.entry_routes.setdefault((year, s.series_id), {})
        for site in sites:
            for gid in site:
                if gid in routes:
                    continue
                g = self.g[gid]
                if s.category == 'national_amateur':
                    routes[gid] = ('HOME AMATEUR' if g.country == s.host_country else 'REGIONAL AMATEUR') + \
                        (f' (amateur ranking {self.am_pos[gid]})' if gid in self.am_pos else ' (unranked)')
                elif s.category == 'elite_amateur':
                    routes[gid] = f'AMATEUR RANKING {self.am_pos[gid]}' if gid in self.am_pos else 'AMATEUR (unranked, by form)'
                elif s.category == 'college_postseason':
                    routes[gid] = 'COLLEGE POST-SEASON'
                elif s.category == 'q_school':
                    routes[gid] = 'Q-SCHOOL ENTRY'
                elif s.series_id == 'PT_PREMIER_TOUR_FINALS':
                    routes[gid] = 'PREMIER POINTS LIST'
                elif s.kind == 'qualifying':
                    routes[gid] = 'QUALIFYING ENTRY'
                else:
                    routes[gid] = 'SELECTED'

    def entry_route(self, g, s, late=False):
        """How a golfer got into a regular event, with their status at entry (kept in history)."""
        if s.tier == 1 and g.tour in PREMIER_TOURS:
            r = self.rights_of(g.id, self.year)
            r = f'PREMIER {"EXEMPT" if g.id in self.winners_now() else r.upper() or "MEMBER"}'
        elif s.tier == 1 and g.status == 'pro' and g.id in self.winners_now():
            r = 'WINNER EXEMPTION (not a member)'
        elif self._visitor(g.id, s):
            r = 'PREMIER MEMBER (visitor places)'
        elif g.status == 'amateur' and s.tier <= 4:
            r = 'AMATEUR INVITATION'
        elif s.tier == 5:
            r = 'COLLEGE LINEUP'
        elif s.tier == 6:
            r = 'OPEN AMATEUR ENTRY'
        elif s.tier == 8:
            r = 'CLUB PROFESSIONAL'
        elif g.tour == s.tour:
            r = 'MEMBER' + (' (draw)' if s.tier == 4 else '')
        elif s.category == 'national_open' and g.country == s.host_country:
            r = 'HOME PLAYER'
        else:
            r = f'{TOUR_BY_KEY[g.tour].name.upper()} MEMBER' if g.tour in TOUR_BY_KEY else 'OPEN ENTRY'
        return r + (' — late entry' if late else '')

    def _visitor(self, gid, s):
        """A Premier member in a Challenger tour's own event (national opens are open to all pros)."""
        return s.tier == 2 and s.category != 'national_open' and self.g[gid].tour in PREMIER_TOURS

    def _limits(self, s):
        """(amateurs, Premier visitors) an event takes at most: sponsor invitations for amateurs in
        professional events (AMATEUR_CAP) and the visitor places in Challenger events; None = no limit."""
        visitors = int(PREMIER_VISITOR_SHARE * s.field) if s.tier == 2 and s.category != 'national_open' else None
        return AMATEUR_CAP.get(s.tier), visitors

    def _count(self, c, gid, s, d):
        if self.g[gid].status == 'amateur':
            c[0] += d
        if self._visitor(gid, s):
            c[1] += d

    @staticmethod
    def _over(c, limits):
        return (limits[0] is not None and c[0] > limits[0]) or (limits[1] is not None and c[1] > limits[1])

    def _bump(self, rows, s, capacity, c, limits):
        """Who loses their place when an event is over a limit: the lowest-priority amateur over the
        sponsor-invitation limit, the lowest-ranked Premier visitor over the visitor places, or else the
        lowest priority entrant over the field size. `rows` is sorted; `c` counts amateurs and visitors."""
        if limits[0] is not None and c[0] > limits[0]:
            i = max(i for i, (_, gid) in enumerate(rows) if self.g[gid].status == 'amateur')
        elif limits[1] is not None and c[1] > limits[1]:
            i = max(i for i, (_, gid) in enumerate(rows) if self._visitor(gid, s))
        elif len(rows) > capacity:
            i = len(rows) - 1
        else:
            return None
        gid = rows.pop(i)[1]
        self._count(c, gid, s, -1)
        return gid

    # ---- special fields --------------------------------------------------------------------------
    def available(self, gid, s, busy, countries=None):
        if busy[gid] & s.day_set or gid in self.injured or self.g[gid].lifestyle == 'retired':
            return False
        c = self.career
        if c is not None and c.controls(gid) and not c.accepts(self.year, self.week, s):
            self._career_evidence(self.year, self.week, declined=s.series_id)
            return False                                     # the player's policy for this period: not taken
        return countries is None or not self.cal.spec.travel or self.can_travel(gid, s.day_set, countries)

    TRAVEL_DAYS = {'country': 0, 'region': 1, 'world': 2}   # free days needed between events this week

    def can_travel(self, gid, days, countries):
        """Whether a golfer committed elsewhere this week can also play days `days` in one of `countries`
        (v2, day-level): the days must not overlap, and between the earlier event's last day and the later one's
        first there must be time to travel and recover -- none within a country, a day within a region, two
        between regions (a Monday qualifier in England and a Thursday start in the USA can both be played; a
        Tuesday final there and a Thursday start here cannot)."""
        for cdays, ccountry in self.__dict__.get('_week_where', {}).get(gid, ()):
            if cdays & days:
                return False
            gap = (min(days) - max(cdays) - 1) if min(days) > max(cdays) else (min(cdays) - max(days) - 1)
            def need(c):
                if c == ccountry:
                    return self.TRAVEL_DAYS['country']
                same = COUNTRIES[c].region == COUNTRIES[ccountry].region
                return self.TRAVEL_DAYS['region' if same else 'world']
            if not any(gap >= need(c) for c in countries):
                return False
        return True

    def observed_form(self, gid):
        """Strokes per round against the field over this and last season (lower is better): what
        selectors can actually see. Golfers with no recorded rounds sort last."""
        rounds = vs = 0.0
        for y in (self.year, self.year - 1):
            ps = self.pstats.get(y, {}).get(gid)
            if ps:
                rounds += ps['rounds']
                vs += ps['vs_field']
        return vs / rounds if rounds else 99.0

    def ranked_amateurs(self, pred):
        ams = [g for g in self.active_golfers() if g.status == 'amateur' and pred(g)]
        return sorted(ams, key=lambda g: (self.am_pos.get(g.id, 99999), self.observed_form(g.id), g.id))

    def special_field(self, ed, year, week, rng, busy):
        """Fields chosen by the event: majors, invitations, championships and qualifiers. Everyone in
        them pays their own way under the same rule as a regular entry (can_afford: school-paid trips
        are free); a golfer who cannot pay declines (recorded in `declined`) and the next in line, or
        the next alternate, takes the place."""
        s = ed.series
        sid = s.series_id
        if INV.applies(self, s) and not INV.late_editions(self, ed):
            return [INV.event_field(self, ed, year, week, busy)]   # v4: offered in advance, checked again now
        cities = {v.city for v in self.venues(year)[ed.event_id]}
        # a golfer who can pay for at least one of the event's sites; the site they are given is checked
        # again before the field is fixed (pay_at_sites)
        pays = lambda g: any(self.can_afford(g, s, c, self.spendable(g, year)) for c in cities)
        countries = tuple(sorted({CITY_BY_NAME[c].country for c in cities}))
        free = lambda g: self.available(g.id, s, busy, countries)
        if s.kind == 'qualifying' or sid == 'CLUB_PRO_SECTIONALS':   # entrants decide, and pay, for themselves
            can_go = free
            free = lambda g: can_go(g) and pays(g)

        def invite(ranked, n):
            """The first `n` of `ranked` (golfers, in order) who can pay their way."""
            take = []
            for g in ranked:
                if len(take) >= n:
                    break
                if pays(g):
                    take.append(g.id)
                else:
                    self.declined[year][g.id].append(sid)
            return take
        if s.kind == 'major':
            return [self.major_field(sid, year, week, pays, ed)]
        if sid == 'PT_PREMIER_TOUR_FINALS':
            rows = self.ctx.standing('PREMIER', year, week - 1)
            return [invite([self.g[gid] for gid in rows if self.g[gid].status == 'pro' and gid not in self.injured],
                           s.field)]
        if sid == 'USA_AMATEUR_QUALIFYING':
            return self.usa_amateur_qualifying(ed, year, week, free)
        if sid == 'USA_AMATEUR':
            return self.usa_amateur_field(ed, year, week, free, invite)
        if s.category == 'elite_amateur':
            regions = ELITE_AMATEUR_REGIONS.get(sid)
            pred = (lambda g: free(g) and region_of(g) in regions) if regions else (lambda g: free(g))
            if s.eligibility == 'mid_amateur':
                pred = lambda g: free(g) and g.age(year) >= MID_AMATEUR_MIN_AGE
            return [invite(self.ranked_amateurs(pred), s.field)]
        if s.category == 'national_amateur':
            take = invite(self.ranked_amateurs(lambda g: free(g) and g.country == s.host_country), s.field)
            take += invite(self.ranked_amateurs(lambda g: free(g) and g.country != s.host_country and
                                                region_of(g) == COUNTRIES[s.host_country].region),
                           max(0, min(s.field - len(take), s.field // 4)))
            return [take]
        if s.category == 'circuit_championship':
            return self.circuit_championship(ed, year, week, free, invite)
        if s.category == 'college_postseason':                  # the school pays: never out of reach
            return self.college_postseason(ed, year, lambda g: free(g) and pays(g))
        if sid == 'CLUB_PRO_SECTIONALS':
            return self.club_pro_sectionals(ed, year, rng, free)
        if sid == 'CLUB_PRO_CHAMPIONSHIP':
            return self.club_pro_championship(ed, year, free)
        if s.category == 'q_school':
            return self.qschool_field(ed, year, week, free)
        if s.category == 'qualifier':
            return self.qualifier_field(ed, year, week, rng, free)
        return None

    # ---- circuit championships ----------------------------------------------------------------------
    CHAMPION_YEARS = 3              # a circuit champion is exempt into the next three editions

    def circuit_order(self, s, year, week, pool):
        """A circuit's order of merit as it stood after last week: prize money on the circuit (ties: world
        ranking, then id); amateur circuits by amateur ranking (ties: observed form, then id) — amateur
        standing never depends on prize money."""
        if s.tier == 6:
            return sorted(pool, key=lambda g: (self.am_pos.get(g.id, 99999), self.observed_form(g.id), g.id))
        m = self.money[(s.tour, year)]
        return sorted(pool, key=lambda g: self.standing_key(m, g.id))

    def circuit_championship(self, ed, year, week, free, invite):
        """A circuit's season-ending championship (see docs/CIRCUIT_FLAGSHIPS.md): the champions of its
        last CHAMPION_YEARS editions who are still on the circuit, then its order of merit as it stood
        after last week, to the field size. Members (amateur series: the series' amateurs; club-pro
        circuits: the region's club professionals) only; anyone injured, busy or unable to pay is passed
        over for the next on the list (declines recorded). Each entrant's route is recorded."""
        s = ed.series
        if s.tier == 6:                                      # the series' amateurs, as for its ordinary events
            pool = [g for g in self.active_golfers() if g.lifestyle != 'retired' and self.series_amateur(g, s.tour)
                    and free(g)]
        elif s.tier == 8:
            pool = [g for g in self.active_golfers() if g.lifestyle != 'retired' and self.eligible(g, s, week) and free(g)]
        elif s.tier == 4:                                    # open circuits: members and everyone who played them
            played = self.circuit_players(s.tour, year)
            pool = [g for g in self.active_golfers() if g.lifestyle != 'retired' and g.status == 'pro' and free(g)
                    and (g.tour == s.tour or g.id in played)]
        else:
            pool = [g for g in self.active_golfers() if g.tour == s.tour and g.lifestyle != 'retired' and free(g)]
        in_pool = {g.id for g in pool}
        past = [gid for y, gid, _ in reversed(self.champions.get(s.series_id, []))
                if y >= year - self.CHAMPION_YEARS and gid in in_pool]
        order = self.circuit_order(s, year, week, pool)
        ranked = list(dict.fromkeys(past + [g.id for g in order]))
        take = invite([self.g[gid] for gid in ranked], s.field)
        pos = {g.id: i + 1 for i, g in enumerate(order)}
        self.entry_routes[(year, s.series_id)] = {gid: 'PAST CHAMPION' if gid in past else f'ORDER OF MERIT {pos[gid]}'
                                                  for gid in take}
        return [take]

    def circuit_players(self, tour, year):
        """Everyone who started an event of the circuit this season (from the recorded results)."""
        return {gid for r in self.results.values() if r.year == year and self.cal.by_id[r.series_id].tour == tour
                for site in r.finish for gid, _, _ in site}

    # ---- the USA Amateur: exemptions, then open qualifying --------------------------------------------
    USA_AMATEUR_EXEMPT = 64          # leading amateurs exempt from qualifying (amateur ranking)
    USA_AMATEUR_ENTRY_STARTS = 3     # the entry standard: an active competitive record this season

    def usa_amateur_exempt(self, year):
        """Exempt from qualifying, deduplicated, in order: the last three champions and last year's
        runner-up (still amateurs), then the top USA_AMATEUR_EXEMPT of the amateur ranking."""
        out = {}
        for y, gid, _ in reversed(self.champions.get('USA_AMATEUR', [])):
            if y >= year - 3 and self.g[gid].status == 'amateur' and self.g[gid].lifestyle != 'retired':
                out.setdefault(gid, f'USA AMATEUR CHAMPION {y}')
        for gid, pos in self.ctx.finishers('USA_AMATEUR', year - 1):
            if pos == 2 and self.g[gid].status == 'amateur':
                out.setdefault(gid, f'RUNNER-UP {year - 1}')
        ranked = [g for g in self.active_golfers() if g.status == 'amateur' and g.lifestyle != 'retired'
                  and g.id in self.am_pos]
        ranked.sort(key=lambda g: (self.am_pos[g.id], g.id))
        for g in ranked[:self.USA_AMATEUR_EXEMPT]:
            out.setdefault(g.id, f'AMATEUR RANKING {self.am_pos[g.id]}')
        return out

    def usa_amateur_qualifying(self, ed, year, week, free):
        """Open to any amateur who is not exempt and meets the entry standard (USA_AMATEUR_ENTRY_STARTS
        events this season — a record of play, not a ranking, so a newcomer can enter), playing North
        American amateur golf (series_amateur: living there, or at college there) or travelling from abroad
        with a world amateur ranking in the top 300; places by a fair draw when oversubscribed; split
        round the sites."""
        s = ed.series
        exempt = self.usa_amateur_exempt(year)
        pool = [g for g in self.active_golfers() if g.status == 'amateur' and g.lifestyle != 'retired'
                and g.id not in exempt and free(g) and len(self.played[year][g.id]) >= self.USA_AMATEUR_ENTRY_STARTS
                and (self.series_amateur(g, 'AM_NORTH_AMERICA') or self.am_pos.get(g.id, 99999) <= 300)]
        pool.sort(key=lambda g: self.entry_ticket(g, s))
        ids = [g.id for g in pool[:s.field * s.sites]]
        self.entry_routes[(year, s.series_id)] = {gid: 'OPEN QUALIFYING ENTRY' for gid in ids}
        return [ids[i::s.sites] for i in range(s.sites)]

    def usa_amateur_field(self, ed, year, week, free, invite):
        """Exempt players first (declines recorded), then qualifiers. The qualifying places are split
        exactly between the sites in proportion to their entrants (allocate_places: largest remainders,
        equal remainders by a fair draw, never by site order). At each site the places go to its best
        finishers (ties: the recorded finishing order, i.e. countback); a finisher who has since become
        exempt does not use one, and one who cannot take it up (busy, injured, cannot pay: recorded) is
        replaced by the next finisher there (an alternate). Places a site cannot fill go to the others
        by the same rule."""
        s = ed.series
        exempt = self.usa_amateur_exempt(year)
        take = invite([self.g[gid] for gid in exempt if free(self.g[gid])], s.field)
        routes = {gid: exempt[gid] for gid in take}
        city = self.venues(year)[ed.event_id][0].city
        sites, entrants = [], []
        for _, rows in sorted(self.ctx.results.get(('USA_AMATEUR_QUALIFYING', year), {}).items()):
            finishers = [gid for gid, pos in rows if pos is not None and gid not in exempt]
            ok = []
            for gid in finishers:
                g = self.g[gid]
                if not free(g):
                    continue
                if not self.can_afford(g, s, city, self.spendable(g, year)):
                    self.declined[year][gid].append(s.series_id)
                    continue
                ok.append(gid)
            sites.append((finishers, ok))
            entrants.append(len(rows))
        quota = allocate_places(s.field - len(take), entrants, (self.seed, year, s.series_id),
                                caps=[len(ok) for _, ok in sites])
        for k, ((finishers, ok), n) in enumerate(zip(sites, quota)):
            place = {gid: i for i, gid in enumerate(finishers)}
            for gid in ok[:n]:
                routes[gid] = f'QUALIFYING SITE {k + 1}' + (' (alternate)' if place[gid] >= n else '')
        self.entry_routes[(year, s.series_id)] = routes
        return [list(routes)]

    # ---- majors: every entrant has a recorded route ------------------------------------------------
    INAUGURAL_MASTERS = 90           # the world's first Masters has no past champions or results to draw on

    def major_field(self, sid, year, week, pays=lambda g: True, ed=None):
        """The major's field from its qualification routes. Each entrant's route is recorded in
        `entry_routes`. Golfers who are injured or retired withdraw and the next alternates (recorded
        as 'ALT') take their places; an invitation-only event without alternates simply plays with a
        smaller field. The only exception is explicit and limited to the world's first season, when
        no past results exist: the Tour Masters then invites the best of the seeded world ranking
        (route 'INIT', 'Inaugural invitation'). Money never ends a place (rules 2026-11-01): an earned
        entrant, a called-up alternate or an inaugural invitee who cannot pay the trip has its travel and
        entry paid by the organizer, in kind (`ok` below; recorded in `travel_grants` when played)."""
        f = Q.build_field(sid, year, self.ctx)
        self.stage_log[(year, sid, 'field')] = f
        can_play = lambda gid: gid in self.g and gid not in self.injured and self.g[gid].lifestyle != 'retired'
        car = self.career
        if car is not None and ed is not None and car.status == 'active':
            plays = can_play
            def can_play(gid):
                if car.controls(gid) and not car.accepts(year, week, ed.series):
                    self._career_evidence(year, week, declined=ed.series.series_id)
                    return False
                return plays(gid)
        cities = sorted({v.city for v in self.venues(year)[ed.event_id]}) if ed is not None else []
        money = {}                               # gid -> the money a place was decided on (observation only)

        def facts(g):
            if not cities or g.id in money:
                return
            committed = FIN.RESERVE_WEEKS * self.committed_weekly(g)
            support = AS.left(self, g) if self.am_support else 0.0
            trip = min(self.trip_cost(g, ed.series, c) for c in cities)
            money[g.id] = {'funds': round(self.funds(g, year)), 'set_aside': round(committed + self._reserved.get(g.id, 0.0)),
                           'spendable': round(self.spendable(g, year)), 'support': round(support),
                           'trip': round(trip),
                           'paid_by': FIN.event_payer(g, ed.series) or (
                               AS.PAYER if support >= trip else f'golfer and {AS.PAYER}' if support > 0 else 'golfer')}

        def ok(gid):
            if not can_play(gid):
                return False
            facts(self.g[gid])
            if not pays(self.g[gid]):
                # An earned major place is never lost for money alone: the organizer pays the trip's travel and
                # entry, in kind (nothing passes through the golfer's books, so nothing can be paid twice); the
                # caddie's week stays the golfer's. Injury, retirement and an expired amateur place still apply.
                self._week_grants.add((sid, gid))
                if gid in money:
                    money[gid]['paid_by'] = 'organizer'
            return True
        routes = {}
        for e in f.entries:
            if ok(e.golfer_id):
                routes[e.golfer_id] = e.primary
        withdrawn = len(f.entries) - len(routes)
        for gid in f.alternates:
            if withdrawn <= 0:
                break
            if ok(gid) and gid not in routes:
                routes[gid] = 'ALT'
                withdrawn -= 1
        if year == self.first_year and sid == 'TOUR_MASTERS':
            for gid in self.ctx.ranking(year, week - 1):
                if len(routes) >= self.INAUGURAL_MASTERS:
                    break
                if ok(gid) and gid not in routes:
                    routes[gid] = 'INIT'
        self.entry_routes[(year, sid)] = routes
        self.lock_rights(sid, year, week, f, routes)
        book = self.major_rights[year].get(sid, {})
        for gid, m in money.items():                 # each place with the money it was decided on
            if gid in book:
                book[gid]['money'] = m
        return list(routes)

    # ---- the rights ledger: every major place, earned, used or lost ----------------------------------------
    RIGHT_ORDER = {'earned': 0, 'conditional': 1}

    def note_right(self, year, major, gid, routes, state, awarded, sources, result=None):
        """A place in the `year` edition of `major` (target edition), earned by `routes` (route codes, one place
        however many routes support it) with its evidence: state 'earned' or 'conditional' (an amateur's place:
        lapses on turning professional), awarded (year, week), sources (source edition and result, ranking or
        list, award), and its resolution once the field is locked (entered, withdrawn, declined, expired).
        Observation only: nothing reads it to decide a field."""
        book = self.major_rights[year].setdefault(major, {})
        r = book.get(gid)
        if r is None:
            book[gid] = {'routes': list(routes), 'state': state, 'awarded': list(awarded) if awarded else None,
                         'sources': list(sources), 'result': result, 'target': f'{year}:{major}',
                         'rule': f'calendar {self.calendar_version}'}
            return
        r['routes'] += [c for c in routes if c not in r['routes']]
        r['sources'] += [x for x in sources if x not in r['sources']]
        if self.RIGHT_ORDER.get(state, 9) < self.RIGHT_ORDER.get(r['state'], 9):
            r['state'] = state
        if awarded and (r['awarded'] is None or list(awarded) < r['awarded']):
            r['awarded'] = list(awarded)
        if result is not None:
            r['result'] = result

    def _route_evidence(self, major, codes, gid, year, view, wins):
        by = {r.code: r for r in Q.rules_for(self.calendar_version)[major]}
        out, when = [], []
        for c in codes:
            if c in by:
                for src, at in Q.evidence(by[c], gid, year, view, wins):
                    out.append(src)
                    when.append(at)
        return out, (min(when) if when else None)

    def lock_rights(self, major, year, week, f, routes):
        """At the field lock: every place the rules gave, with how it was resolved -- entered, withdrawn (injured
        or retired), or expired (an amateur's place after turning professional) -- plus the alternates and
        invitations that took the places given up. 'declined: could not pay the trip' is only found in seasons
        played before rules 2026-11-01 (the organizer pays since; the branch below is unreachable now)."""
        view = self.ctx.as_of(year, week)
        wins = Q.wins_index(view)
        amateur_only = {r.code for r in Q.rules_for(self.calendar_version)[major] if r.amateur_only}
        for e in f.entries:
            gid = e.golfer_id
            srcs, at = self._route_evidence(major, e.sources, gid, year, view, wins)
            state = 'conditional' if all(c in amateur_only for c in e.sources) else 'earned'
            if gid in routes:
                result = 'entered'
            elif gid in self.injured:
                result = 'withdrawn: injured'
            elif gid not in self.g or self.g[gid].lifestyle == 'retired':
                result = 'withdrawn: retired'
            else:
                result = 'declined: could not pay the trip'
            self.note_right(year, major, gid, e.sources, state, at or (year, week), srcs, result)
        for gid, code in routes.items():
            if code in ('ALT', 'INIT'):
                self.note_right(year, major, gid, [code], 'earned', (year, week),
                                ['next alternate when a place was given up' if code == 'ALT' else
                                 'inaugural invitation (seeded world ranking)'], 'entered')
        for gid, r in self.major_rights[year].get(major, {}).items():   # earned earlier, not in the field
            if r['result'] is None:
                g = self.g.get(gid)
                r['result'] = ('withdrawn: retired' if g is None or g.lifestyle == 'retired' else
                               'expired: turned professional' if r['state'] == 'conditional' and g.status != 'amateur'
                               else 'expired: not eligible when the field was set')

    def award_amateur(self, year, week):
        """The season's annual amateur award (v2 calendar): the leading amateur in the amateur ranking published
        after the USA Amateur (week 33), named the week after; it brings places in next season's USA Open and
        Britannia Open while still an amateur (conditional). Nobody is named for a season the world never played."""
        ids = self.ctx.amateur_rankings.get((year, week), [])
        gid = next((g for g in ids if g in self.g and self.g[g].status == 'amateur'
                    and self.g[g].lifestyle != 'retired'), None)
        self.ctx.__dict__.setdefault('awards', {})[('amateur_award', year)] = gid
        if gid is None:
            return
        self.log(gid, year, week + 1, f'Annual amateur award {year}: places in the {year + 1} USA Open and Britannia '
                                      'Open while still an amateur')
        codes = {'USA_OPEN': 'UA', 'BRITANNIA_OPEN': 'B13'}
        for major in self.cal.spec.amateur_award[1]:
            self.note_right(year + 1, major, gid, [codes[major]], 'conditional', (year, week + 1),
                            [f'annual amateur award {year} (amateur ranking after week {week})'])

    # ---- club professionals: sectional qualifying, then their championship --------------------------
    def club_pro_sectionals(self, ed, year, rng, free):
        """36-hole sectionals, open to club professionals who choose to (and can afford to) enter:
        most home-country club pros do, a few from abroad travel. Played and recorded like any event."""
        s = ed.series
        keen = lambda g: (0.9 if self.home_country(g) == s.host_country else 0.4 if self.home_region(g) in QS_AMERICAS
                          else 0.08)                         # how far they live from the sites
        ids = [g.id for g in sorted(self.active_golfers(), key=lambda x: x.id)
               if g.status == 'club_pro' and free(g) and rng.random() < keen(g)]
        rng.shuffle(ids)
        ids = ids[:s.field * s.sites]
        self.entry_routes[(year, s.series_id)] = {gid: 'ENTRY' for gid in ids}
        return [site for site in (ids[i::s.sites] for i in range(s.sites)) if site]

    def club_pro_championship(self, ed, year, free):
        """The field comes from the sectionals: each site's places in proportion to its entrants,
        to its best finishers (ties broken by the recorded finishing order)."""
        s = ed.series
        sites = [[gid for gid, pos in rows if pos is not None]
                 for _, rows in sorted(self.ctx.results.get(('CLUB_PRO_SECTIONALS', year), {}).items())]
        total = sum(len(x) for x in sites)
        routes = {}
        if total:
            for k, rows in enumerate(sites):
                spots = round(s.field * len(rows) / total)
                taken = 0
                for gid in rows:
                    if taken >= spots or len(routes) >= s.field:
                        break
                    if free(self.g[gid]) and gid not in routes:
                        routes[gid] = f'SECTIONAL {k + 1}'
                        taken += 1
        self.entry_routes[(year, s.series_id)] = routes
        return [list(routes)]

    # ---- v3: the college championship's qualifiers (docs/career/COLLEGE_QUALIFIERS.md) -----------------------
    US_COLLEGE = ('CO_US_D1', 'CO_US_SMALL')

    def college_heats(self, sp, entrants):
        """Deal ranked entrants into heats (sites) of at most the heat size: H = ceil(n / size) heats (at most the
        series' sites; with more entrants every heat grows -- nobody is left out), dealt serpentine by rank so every
        heat has the same spread of strength."""
        n = len(entrants)
        if not n:
            return []
        h = min(sp.college_qualifier_max_heats, max(1, -(-n // sp.college_heat_size)))
        heats = [[] for _ in range(h)]
        for i, gid in enumerate(entrants):
            r, k = divmod(i, h)
            heats[k if r % 2 == 0 else h - 1 - k].append(gid)
        return heats

    @staticmethod
    def heat_places(sizes, places):
        """The qualifier's places shared among its heats in proportion to their fields (largest remainder; equal
        remainders to the earlier heat)."""
        total = sum(sizes)
        if not total:
            return [0] * len(sizes)
        quota = [places * n / total for n in sizes]
        out = [int(q) for q in quota]
        for k in sorted(range(len(sizes)), key=lambda k: (-(quota[k] - out[k]), k))[:places - sum(out)]:
            out[k] += 1
        return out

    def college_qualified(self, year, upto=None):
        """{gid: (qualifier number, heat number, finish label)} of the golfers qualified for this season's college
        championship by the qualifiers played (through qualifier `upto`), in order. Each heat's places go to its
        best finishers: a tie at the last place is settled by countback (the final round, then the round before),
        then by id; withdrawals and disqualifications never qualify; places a heat cannot fill lapse."""
        sp = self.cal.spec
        out = {}
        for k, (sid, _, _) in enumerate(sp.college_qualifiers, 1):
            if upto is not None and k > upto:
                break
            res = self.results.get(f'{year}:{sid}')
            if res is None:
                continue
            sizes = [len(site) for site in res.finish]
            for h, (site, n) in enumerate(zip(res.finish, self.heat_places(sizes, sp.college_qualifier_places)), 1):
                rounds = res.scores[h - 1] if h - 1 < len(res.scores) else {}
                done = [(gid, pos, tot) for gid, pos, tot in site if pos is not None and gid not in out]
                key = lambda r: (r[1], tuple(reversed(rounds.get(r[0], ()))), r[0])   # countback: last round first
                for gid, pos, _ in sorted(done, key=key)[:n]:
                    tied = sum(1 for _, p, _ in site if p == pos) > 1
                    out[gid] = (k, h, f'{"T" if tied else ""}{pos}')
        return out

    def college_postseason(self, ed, year, free):
        s = ed.series
        sid = s.series_id
        cal = getattr(self, 'cal', None)                 # (v1/v2: no qualifiers; test stubs may have no calendar)
        sp = cal.spec if cal is not None else None
        if sp is not None and sp.college_qualifiers and sid.startswith('COLLEGE_QUALIFIER_'):
            k = next(i for i, (x, _, _) in enumerate(sp.college_qualifiers, 1) if x == sid)
            done = self.college_qualified(year, k - 1)
            pool = [g for g in self.active_golfers() if g.tour in self.US_COLLEGE and g.id not in done]
            entrants = [g for g in pool if free(g)]
            rank = sorted(entrants, key=lambda g: (self.am_pos.get(g.id, 99999), self.observed_form(g.id), g.id))
            self.stage_log[(year, sid, 'unavailable')] = sorted(g.id for g in pool if not free(g))
            return self.college_heats(sp, [g.id for g in rank])
        if sp is not None and sp.college_qualifiers and sid == 'COLLEGE_NATIONAL_CHAMPIONSHIP':
            got = self.college_qualified(year)
            can = {g.id for g in self.active_golfers() if g.tour in self.US_COLLEGE and free(g)}
            routes = self.entry_routes.setdefault((year, sid), {})
            done = self.nationals_withdrawn.get(year, {})
            ids = []
            for gid, (k, h, fin) in got.items():
                if gid in can:
                    ids.append(gid)
                    routes[gid] = f'QUALIFIER {k}, HEAT {h} ({fin})'
                elif gid not in done:
                    g = self.g.get(gid)
                    why = ('injured' if gid in self.injured else 'retired' if g is None or g.lifestyle == 'retired'
                           else 'no longer a US college golfer' if g.tour not in self.US_COLLEGE
                           else 'could not play that week')
                    self.nationals_withdrawn[year][gid] = why
                    self.log(gid, year, ed.week, f'Withdrew from the {s.name} ({why}); qualified in qualifier {k}')
            return [ids[:s.field]]
        d1 = [g for g in self.active_golfers() if g.tour == 'CO_US_D1' and free(g)]
        rank = lambda gs: sorted(gs, key=lambda g: (self.am_pos.get(g.id, 99999), self.observed_form(g.id), g.id))
        if sid.startswith('CONFERENCE_CHAMPIONSHIP_'):
            k = int(sid.rsplit('_', 1)[1]) - 1
            return [[g.id for g in rank([g for g in d1 if g.id % 8 == k])[:s.field]]]
        if sid.startswith('COLLEGE_REGIONAL_'):
            k = int(sid.rsplit('_', 1)[1]) - 1
            top = rank(d1)[:300]
            return [[g.id for i, g in enumerate(top) if (i // 4 % 2 == 0 and i % 4 == k) or
                     (i // 4 % 2 == 1 and 3 - i % 4 == k)]]
        if sid == 'COLLEGE_NATIONAL_CHAMPIONSHIP':
            ids = []
            for k in range(1, 5):
                ids += [gid for gid, pos in self.ctx.finishers(f'COLLEGE_REGIONAL_{k}', year) if pos is not None][:39]
            ids = ids[:s.field]                          # the places the regionals earned, as before
            if not self.college_nationals_availability:   # worlds saved before rules 2026-11-12: everyone earned plays
                return [ids]
            # rules 2026-11-12: a qualifier who cannot play that week (injured, retired, no longer a D1 golfer,
            # or committed elsewhere) withdraws; the place is not passed down to the next regional finisher
            # (there is no reserve list), so the field is smaller by one
            can = {g.id for g in d1}
            done = self.nationals_withdrawn.get(year, {})    # (one edition a year: a repeated selection records once)
            for gid in ids:
                if gid not in can and gid not in done:
                    g = self.g.get(gid)
                    why = ('injured' if gid in self.injured else 'retired' if g is None or g.lifestyle == 'retired'
                           else 'no longer a D1 college golfer' if g.tour != 'CO_US_D1' else 'could not play that week')
                    self.nationals_withdrawn[year][gid] = why
                    self.log(gid, year, ed.week, f'Withdrew from the {s.name} ({why}); qualified through the regionals')
            return [[gid for gid in ids if gid in can]]
        if sid == 'SMALL_COLLEGE_CHAMPIONSHIP':
            return [[g.id for g in rank([g for g in self.active_golfers() if g.tour == 'CO_US_SMALL' and free(g)])[:s.field]]]
        if sid == 'INTL_UNIVERSITY_CHAMPIONSHIP':
            return [[g.id for g in rank([g for g in self.active_golfers() if g.tour == 'CO_INTL' and free(g)])[:s.field]]]
        return None

    # ---- Q-School ----------------------------------------------------------------------------------
    def _money_rank(self, tour, year):
        m = self.money[(tour, year)]
        members = [g for g in self.active_golfers() if g.tour == tour]
        members.sort(key=lambda g: self.standing_key(m, g.id))
        return [g.id for g in members]

    def _qs_pool(self, regions, exclude, year, free):
        pool = [g for g in self.active_golfers() if g.status == 'pro' and free(g) and g.id not in exclude
                and g.tour not in PREMIER_TOURS and region_of(g) in regions and g.lifestyle == 'full_time']
        pool.sort(key=lambda g: self.wr_pos.get(g.id, 99999))
        return pool

    def qschool_field(self, ed, year, week, free):
        s = ed.series
        sid = s.series_id
        n = s.field * s.sites
        log = self.stage_log
        def split(ids):
            return [ids[i::s.sites] for i in range(s.sites)]
        def advanced(prev, per_site):
            out = []
            for site, rows in sorted(self.ctx.results.get((prev, year), {}).items()):
                out += [gid for gid, pos in rows if pos is not None][:per_site]
            return out
        if sid.startswith('PT_'):
            ch = self._money_rank('CH_AMERICAS', year)
            prem = self._money_rank_premier(year)
            exclude = set(ch[:25])
            pool = [g.id for g in self._qs_pool(QS_AMERICAS, exclude, year, free)]
            final_direct = [gid for gid in ch[25:75] + prem[200:250] if free(self.g[gid])]
            rest = [gid for gid in pool if gid not in final_direct]
            tiers = {'PT_QSCHOOL_SECOND': rest[:100], 'PT_QSCHOOL_FIRST': rest[100:400], 'PT_QSCHOOL_PRE': rest[400:712]}
            if sid == 'PT_QSCHOOL_PRE':
                ids = tiers[sid]
            elif sid == 'PT_QSCHOOL_FIRST':
                ids = advanced('PT_QSCHOOL_PRE', 20) + tiers[sid]
            elif sid == 'PT_QSCHOOL_SECOND':
                ids = advanced('PT_QSCHOOL_FIRST', 22) + tiers[sid]
            else:
                ids = advanced('PT_QSCHOOL_SECOND', 18) + final_direct
        elif sid.startswith('EU_'):
            ch = self._money_rank('CH_EUROPE', year)
            pe = [gid for gid in self._money_rank('PT_EUROPE', year)]
            exclude = set(ch[:45])
            final_direct = [gid for gid in ch[45:90] + pe[60:]]
            final_direct = [gid for gid in final_direct if free(self.g[gid])]
            rest = [g.id for g in self._qs_pool(QS_EUROPE, exclude, year, free) if g.id not in final_direct]
            if sid == 'EU_QSCHOOL_FIRST':
                ids = rest[150:150 + n]
            elif sid == 'EU_QSCHOOL_SECOND':
                ids = advanced('EU_QSCHOOL_FIRST', 20) + rest[:150]
            else:
                ids = advanced('EU_QSCHOOL_SECOND', 18) + final_direct
        elif sid == 'JP_QSCHOOL_FINAL':
            keep = set(self._money_rank('CH_JAPAN', year)[:60])
            ids = [g.id for g in self._qs_pool(('Asia',), keep, year, free) if g.country in ('Japan', 'South Korea')]
        elif week >= 50:  # ASIA_QSCHOOL_FINAL in week 51 (v2): this season's standings, cards for next season
            keep = set(self._money_rank('CH_ASIA', year)[:60])
            ids = [g.id for g in self._qs_pool(('Asia', 'Oceania'), keep, year, free)]
        else:  # ASIA_QSCHOOL_FINAL (week 2: last season's standings)
            keep = set(self.ctx.standing('CH_ASIA', year - 1)[:60])
            ids = [g.id for g in self._qs_pool(('Asia', 'Oceania'), keep, year, free)]
        ids = [gid for gid in dict.fromkeys(ids) if free(self.g[gid])][:n]   # advanced players may be elsewhere
        log[(year, sid)] = ids
        return split(ids) if s.sites > 1 else [ids]

    def _money_rank_premier(self, year):
        m = self.money[('PREMIER', year)]
        members = [g for g in self.active_golfers() if g.tour in PREMIER_TOURS]
        members.sort(key=lambda g: self.standing_key(m, g.id))
        return [g.id for g in members]

    # ---- USA Open and Britannia Open qualifying ----------------------------------------------------
    def _applies(self, g, keen, year, week, s):
        """Whether a golfer applies to qualify: the AI's keenness draw (`keen`, already drawn, so every random
        stream stays as it was), or for the controlled golfer the player's policy for the period."""
        c = self.career
        if c is not None and c.controls(g.id):
            ok = c.accepts(year, week, s)
            if not ok:
                self._career_evidence(year, week, declined=s.series_id)
            return ok
        return keen

    def qualifier_field(self, ed, year, week, rng, free):
        if self.cal.spec.snapshots:                          # v2: waves, one attempt, earned exemptions only
            return self.qualifier_waves(ed, year, week, rng, free)
        s = ed.series
        sid = s.series_id
        major = 'USA_OPEN' if sid.startswith('USA_OPEN') else 'BRITANNIA_OPEN'
        key = (year, major)
        if key not in self.stage_log:
            f = Q.build_field(major, year, self.ctx.as_of(year, week))
            exempt = {e.golfer_id for e in f.entries if e.primary[1:] not in ('Q', 'F')}
            limit = 250 if major == 'USA_OPEN' else 300
            tiers_ok = PREMIER_TOURS if major == 'USA_OPEN' else PREMIER_TOURS + tuple(
                k for k, t in TOUR_BY_KEY.items() if t.tier == 2)
            direct = {g.id for g in self.active_golfers() if g.id not in exempt and g.status != 'club_pro' and
                      g.lifestyle != 'retired' and (self.wr_pos.get(g.id, 9999) <= limit or g.tour in tiers_ok)}
            home = QS_AMERICAS if major == 'USA_OPEN' else QS_EUROPE
            pool = []
            for g in self.active_golfers():
                if g.id in exempt or g.id in direct or g.status == 'club_pro' and major == 'BRITANNIA_OPEN' \
                        or g.lifestyle == 'retired':
                    continue
                good = g.status in ('pro', 'club_pro') or self.am_pos.get(g.id, 9999) <= 400
                keen = 0.75 if self.home_region(g) in home else 0.08   # open to all: proximity decides
                if good and self._applies(g, rng.random() < keen, year, week, s):
                    pool.append(g.id)
            pool.sort(key=lambda gid: (self.wr_pos.get(gid, 9999) if self.g[gid].status != 'amateur'
                                       else self.am_pos.get(gid, 9999) * 3))
            self.stage_log[key] = {'exempt': exempt, 'direct': direct, 'pool': pool, 'advanced': [], 'entered': set()}
        st = self.stage_log[key]
        n = s.field * s.sites
        if sid.startswith(('USA_OPEN_LOCAL', 'BRITANNIA_REGIONAL')):
            ids = [gid for gid in st['pool'] if gid not in st['entered'] and free(self.g[gid])][:n]
            rng.shuffle(ids)
            st['entered'] |= set(ids)
        else:
            per = Q.STAGES['USA_OPEN_FINAL' if major == 'USA_OPEN' else 'BRITANNIA_FINAL']['per_site']
            if not st['advanced']:
                for feeder in Q.STAGES['USA_OPEN_FINAL' if major == 'USA_OPEN' else 'BRITANNIA_FINAL']['feeders']:
                    for site, rows in sorted(self.ctx.results.get((feeder, year), {}).items()):
                        st['advanced'] += [gid for gid, pos in rows if pos is not None][:per]
            direct = [gid for gid in st['direct'] if free(self.g[gid]) and gid not in st['entered']]
            direct.sort(key=lambda gid: self.wr_pos.get(gid, 9999))
            if sid == 'USA_OPEN_FINAL_INTL':
                ids = [gid for gid in direct if self.home_region(self.g[gid]) not in QS_AMERICAS and rng.random() < 0.6][:n]
            elif sid == 'USA_OPEN_FINAL':
                ids = [gid for gid in st['advanced'] if free(self.g[gid])]
                ids += [gid for gid in direct if self.home_region(self.g[gid]) in QS_AMERICAS and rng.random() < 0.7]
                ids = ids[:n]
            else:
                ids = [gid for gid in st['advanced'] if free(self.g[gid])]
                ids += [gid for gid in direct if rng.random() < 0.5]
                ids = ids[:n]
            st['entered'] |= set(ids)
            rng.shuffle(ids)
        if s.sites == 1:
            return [ids]
        if sid == 'USA_OPEN_FINAL_INTL':                        # England site for Europe, Japan for Asia
            eu = [gid for gid in ids if self.home_region(self.g[gid]) in QS_EUROPE]   # the site nearer home
            asia = [gid for gid in ids if gid not in set(eu)]
            return [eu[:s.field], asia[:s.field]]
        return [ids[i::s.sites] for i in range(s.sites)]

    STAGE_RESERVES = 2              # first alternates kept per local site, in finishing order

    def qualifier_waves(self, ed, year, week, rng, free):
        """USA Open and Britannia Open qualifying under the reference calendar (roadmap v14).

        Applying is separate from qualifying: golfers apply once, when the first wave is entered, and each
        applicant chooses one wave (USA local waves weeks 17, 19 and 21; Britannia regional waves 26 and 27) --
        one attempt, never three. Only exemptions already earned count: a ranking cut-off not yet published is
        pending, so a projected place never removes anyone's attempt. Before every stage the earned exemptions
        are checked again; an applicant who has since become exempt, or cannot play that week, withdraws and the
        next applicant for that wave takes the place (never a past score). Local advancers go to the domestic
        final (USA week 24; Britannia final week 28) with first alternates in finishing order for places given
        up there; the USA international final (week 22) is a direct-entry route only. Every step is recorded
        in stage_log (applied, wave, withdrawn with why, advanced, alternates)."""
        s = ed.series
        sid = s.series_id
        major = 'USA_OPEN' if sid.startswith('USA_OPEN') else 'BRITANNIA_OPEN'
        sp = self.cal.spec
        waves = [x[0] for x in (sp.usa_local if major == 'USA_OPEN' else sp.britannia_regional)]
        final = 'USA_OPEN_FINAL' if major == 'USA_OPEN' else 'BRITANNIA_FINAL'
        exempt, pending = Q.earned_exemptions(major, year, self.ctx.as_of(year, week))
        key = (year, major)
        if key not in self.stage_log:
            limit = 250 if major == 'USA_OPEN' else 300
            tiers_ok = PREMIER_TOURS if major == 'USA_OPEN' else PREMIER_TOURS + tuple(
                k for k, t in TOUR_BY_KEY.items() if t.tier == 2)
            direct = {g.id for g in self.active_golfers() if g.id not in exempt and g.status != 'club_pro' and
                      g.lifestyle != 'retired' and (self.wr_pos.get(g.id, 9999) <= limit or g.tour in tiers_ok)}
            home = QS_AMERICAS if major == 'USA_OPEN' else QS_EUROPE
            pool = []
            for g in self.active_golfers():
                if g.id in exempt or g.id in direct or g.status == 'club_pro' and major == 'BRITANNIA_OPEN' \
                        or g.lifestyle == 'retired':
                    continue
                good = g.status in ('pro', 'club_pro') or self.am_pos.get(g.id, 9999) <= 400
                keen = 0.75 if self.home_region(g) in home else 0.08
                if good and self._applies(g, rng.random() < keen, year, week, s):
                    pool.append(g.id)
            pool.sort(key=lambda gid: (self.wr_pos.get(gid, 9999) if self.g[gid].status != 'amateur'
                                       else self.am_pos.get(gid, 9999) * 3))
            choice = {gid: waves[rng.randrange(len(waves))] for gid in pool}   # the wave each applicant picks
            self.stage_log[key] = {'exempt': set(exempt), 'pending': list(pending), 'direct': direct, 'pool': pool,
                                   'choice': choice, 'advanced': [], 'reserves': [], 'entered': set(),
                                   'withdrawn': {}, 'version': sp.version}
        st = self.stage_log[key]
        st['exempt'] |= set(exempt)                          # earned since applying (rechecked every stage)
        st['pending'] = list(pending)
        n = s.field * s.sites
        if sid in waves:
            ids = []
            for gid in st['pool']:
                if st['choice'].get(gid) != sid or gid in st['entered'] or gid in st['withdrawn']:
                    continue
                if len(ids) >= n:
                    break                                    # the rest of this wave's applicants stay unplaced
                if gid in exempt:
                    st['withdrawn'][gid] = (sid, 'exempt before the stage')
                elif not free(self.g[gid]):
                    st['withdrawn'][gid] = (sid, 'could not play that week')
                else:
                    ids.append(gid)
            st['entered'] |= set(ids)
            rng.shuffle(ids)
        else:
            per = Q.stages(sp.version)[final]['per_site']
            if sid == final and not st['advanced']:
                for feeder in waves:
                    for site, rows in sorted(self.ctx.results.get((feeder, year), {}).items()):
                        done = [gid for gid, pos in rows if pos is not None]
                        st['advanced'] += done[:per]
                        st['reserves'] += done[per:per + self.STAGE_RESERVES]
            direct = [gid for gid in st['direct'] if free(self.g[gid]) and gid not in st['entered'] and gid not in exempt]
            direct.sort(key=lambda gid: self.wr_pos.get(gid, 9999))
            if sid == 'USA_OPEN_FINAL_INTL':                 # direct entries from outside the Americas only
                ids = [gid for gid in direct if self.home_region(self.g[gid]) not in QS_AMERICAS and rng.random() < 0.6][:n]
            else:
                ids, given_up = [], 0
                for gid in st['advanced']:
                    if gid in exempt or not free(self.g[gid]):
                        st['withdrawn'][gid] = (sid, 'exempt before the final' if gid in exempt else 'could not play that week')
                        given_up += 1
                    else:
                        ids.append(gid)
                for gid in st['reserves']:                   # only the places given up, in finishing order
                    if given_up <= 0:
                        break
                    if gid not in exempt and free(self.g[gid]) and gid not in ids:
                        ids.append(gid)
                        given_up -= 1
                share = 0.7 if major == 'USA_OPEN' else 0.5
                ids += [gid for gid in direct if (major != 'USA_OPEN' or self.home_region(self.g[gid]) in QS_AMERICAS)
                        and rng.random() < share]
                ids = ids[:n]
            st['entered'] |= set(ids)
            rng.shuffle(ids)
        if s.sites == 1:
            return [ids]
        if sid == 'USA_OPEN_FINAL_INTL':
            eu = [gid for gid in ids if self.home_region(self.g[gid]) in QS_EUROPE]
            asia = [gid for gid in ids if gid not in set(eu)]
            return [eu[:s.field], asia[:s.field]]
        return [ids[i::s.sites] for i in range(s.sites)]

    # ---- playing and recording ----------------------------------------------------------------------
    def play_week(self, year, week, eds, fields, venues):
        tasks = []
        for ed in eds:
            s = ed.series
            # who was in each golfer's team this week (kept with the result: history never relies on
            # later assignments)
            self._teams[ed.event_id] = {gid: self.staff.team(gid) for ids in fields[ed.event_id] for gid in ids}
            estimate = self.upset_estimates and s.kind != 'qualifying' and len(fields[ed.event_id]) == 1
            if estimate:                                     # facts as the field was set (rankings: last week's)
                self._upset_facts[ed.event_id] = {gid: (self.g[gid].status, year - self.g[gid].born,
                                                        self.wr_pos.get(gid), self.am_pos.get(gid))
                                                  for gid in fields[ed.event_id][0]}
            for site, ids in enumerate(fields[ed.event_id]):
                v = venues[ed.event_id][min(site, len(venues[ed.event_id]) - 1)]
                course = self.lib.course(v)
                fk = course.familiarity_key
                golfers = []
                for gid in ids:
                    g = self.g[gid]
                    base = self.course_baseline(gid, v.course_id)[0]
                    if base > g.familiarity.get(fk, 0.0):
                        self.familiar_base[year][gid] += 1   # the baseline, not experience, set this start's value
                    golfers.append(_for_course(g, fk, base))
                tasks.append({'event_id': ed.event_id, 'site': site, 'course': course,
                              'golfers': golfers, 'match_play': s.match_play,
                              'caddies': [_for_course(self.staff.bag(self.g[gid], year), fk) for gid in ids],
                              'rounds': s.rounds, 'cut_top': s.cut_top,
                              'prestige': self.event_prestige[s.series_id],
                              'week': week, 'weather': self.weather,
                              'seed': _seed(self.seed, ed.event_id, site), 'estimate': estimate})
        if not tasks:
            return
        tasks.sort(key=lambda t: -len(t['golfers']) * t['rounds'])
        if self.workers > 1 and len(tasks) > 1:
            if not hasattr(self, '_pool'):
                self._pool = ProcessPoolExecutor(self.workers)
            outs = list(self._pool.map(play_site, tasks))
        else:
            outs = [play_site(t) for t in tasks]
        by_event = defaultdict(dict)
        for o in outs:
            by_event[o['event_id']][o['site']] = o
        for ed in eds:
            self.record_event(ed, year, week, by_event[ed.event_id], venues[ed.event_id])

    def __getstate__(self):
        """Saved without the worker pool, and without the standard course library (rebuilt identically
        from its seed on loading; 40% of a fresh save)."""
        state = self.__dict__.copy()
        state.pop('_pool', None)
        state.pop('_active', None)                           # rebuilt from world.golfers
        state.pop('_pf_memo', None)                          # derived caches (prize_forecast, update_fame):
        state.pop('_fame_seen', None)                        # rebuilt as they are used
        state.pop('_week_where', None)                       # (this week's commitments: empty between weeks)
        state.pop('_venue_cache', None)                      # (derived from the course plan and venue_moves)
        v = library_version(state.get('lib'))
        if v is not None:                                    # a standard library: saved by its version
            state['lib'] = 'default' if v == SCH.LEGACY else f'default:{v}'
            state.pop('cal', None)
        state['_self_view'] = D.self_views([g.id for g in self.world.golfers if g.lifestyle != 'retired'])
        return state

    def __setstate__(self, state):
        D.restore_self_views(state.pop('_self_view', None))  # (derived values: saved only to spare re-deriving)
        state.setdefault('new_pros_added', {})              # saves from before new professionals arrived
        state.setdefault('field_cutoffs', {})                # saves from before field history: none recorded
        state.setdefault('invitations', {})                  # saves from before advance invitations: none sent
        state.setdefault('familiar_base', defaultdict(Counter))  # saves from before the regional baseline: none
        state.setdefault('familiar_base_on', True)
        state.setdefault('home_clubs', {})                   # saves from before home clubs: given at the next winter
        state.setdefault('club_trips', defaultdict(Counter))   # saves from before payers were told apart
        state.setdefault('backer_flows', defaultdict(Counter))
        state.setdefault('support_start', {})
        state.setdefault('backer_ended', {})
        state.setdefault('level_earnings', defaultdict(dict))   # older saves: earnings by level unknown
        for k in ('_caddie_week', '_caddie_paid'):           # this week's bookings (empty between weeks)
            state.setdefault(k, set())
        state.setdefault('_reserved', Counter())
        state.setdefault('_week_grants', set())
        state.setdefault('travel_grants', defaultdict(list))   # major trips before the guarantee: none paid
        state.setdefault('dev_acc', defaultdict(dict))       # development evidence before it was kept: not recorded
        state.setdefault('creations', defaultdict(dict))
        state.setdefault('injury_lasting', defaultdict(dict))   # lasting injury losses before they were kept
        state.setdefault('career', None)                     # saves from before career mode: all AI
        state.setdefault('record_decisions', True)          # decision evidence: kept from now on (not before)
        if 'plan_ev' not in state:
            state['plan_ev'], state['career_ev'] = DE.new_tables()
        state.setdefault('mortality_ev', DE.new_tables()[0])
        state.setdefault('week', 0)
        state.setdefault('upset_estimates', True)          # saves from before: estimates kept from now on
        state.setdefault('_upset_facts', {})
        state.setdefault('am_support', {})                   # saves from before amateur support: none held
        state.setdefault('am_support_log', defaultdict(list))
        state.setdefault('am_support_seasons', {})
        state.setdefault('am_support_held', {})
        state.setdefault('amateur_support_on', True)
        state.setdefault('dev_rules', RZ.LEGACY)             # saves from before rules 2026-11-16: dev-1 unchanged
        state.setdefault('work_pathway_on', False)           # saves from before the pathway: never applied
        state.setdefault('work_pathway_min_age', WP.MIN_AGE_BEFORE)  # saves from before rules 2026-11-10: 21
        state.setdefault('mortality_on', False)              # saves from before deaths: nobody dies (no migration)
        state.setdefault('deaths', {})
        state.setdefault('mortality_done', set())
        state.setdefault('amateur_return_on', False)          # saves from before the return: never applied
        state.setdefault('college_early_pro', False)          # saves from before rules 2026-11-15: no early decision
        state.setdefault('college_open_access', False)        # saves from before rules 2026-11-11: the old order
        state.setdefault('college_nationals_availability', False)   # saves from before rules 2026-11-12: as played
        state.setdefault('nationals_withdrawn', defaultdict(dict))
        state.setdefault('open_am_starts', defaultdict(Counter))   # (read only with college_open_access)
        state.setdefault('amateur_work_from', {})
        state.setdefault('weather', 'classic')               # saves from before seasonal weather keep the classic
                                                             # draws, so a resumed world replays as it would have
        if 'cash_blocked' not in state:
            state['cash_blocked'] = Counter()
            state['cash_blocked_max'] = defaultdict(Counter)
            state['work_pathway'] = defaultdict(list)
        st = state.get('staff')                             # saves from before two-way recruitment (2026-11-04):
        if st is not None:                                  # nothing watched, refused or declined yet
            st.__dict__.setdefault('watched', {})
            st.rel.__dict__.setdefault('refusals', [])
            for s in st.rel.stints:
                s.__dict__.setdefault('declined', [])
        state.setdefault('earned', {})                      # rebuilt from results when first needed
        state.setdefault('college', {})                     # college seasons before the ledger: not recorded
        state.setdefault('wr_seed', {})
        state.setdefault('rank_top', defaultdict(dict))     # ranking snapshots before they were kept: not recorded
        state.setdefault('major_rights', defaultdict(dict))  # major rights before the ledger: not recorded
        if 'peak_overall' not in state:                      # saves from before peaks were kept: kept from now on
            state['peak_overall'] = {}
            state['peak_since'] = state.get('year')
        if 'prize_record' not in state:                     # saves from before earnings kept their level:
            tier = lambda gid: next((TOUR_BY_KEY[g.tour].tier for g in (state['g'].get(gid),)   # their
                                     if g is not None and g.tour in TOUR_BY_KEY), 4)            # tour's
            state['prize_record'] = {gid: {tier(gid): [v, 5]} for gid, v in state.get('prize_share', {}).items()}
        if 'prior_rounds' not in state:
            state['prior_rounds'] = _migrate_prior_rounds(state)
        if isinstance(state.get('lib'), str) and state['lib'].startswith('default'):
            v = state['lib'].partition(':')[2] or SCH.LEGACY  # ('default': saved before calendar versions)
            state['lib'] = default_library(v)
            state['cal'] = state['lib'].calendar
        state.setdefault('calendar_version', state['cal'].version)   # a season is read with its own calendar
        if 'places' not in state:                           # saves from before residence: everyone there now
            places = RES.Places()                            # has unknown geography (never invented)
            places.legacy = {g.id for g in state['world'].golfers} | set(state['staff'].coaches) \
                | set(state['staff'].caddies)
            state['places'], state['move_log'], state['move_blocked'] = places, {}, {}
        if 'event_years' not in state:                      # saves from before rules 2026-11-05 (four editions)
            state['event_years'] = _migrate_event_years(state)
            state['event_year_start'] = {}
        state.pop('event_factors', None)
        state.setdefault('course_hosted', {})                # courses: rated from the first season-end after loading
        state.setdefault('course_prestige', {})
        state.setdefault('venue_moves', {})                  # saves from before venue moves: the course plan as it is
        state['venue_moves'] = migrate_venue_moves(state['venue_moves'])
        state.setdefault('venue_watch', {})
        state.setdefault('venue_moved', {})
        state.setdefault('venue_log', defaultdict(list))
        if 'participation' not in state:                     # nations: shares from the starting profiles, multipliers 1,
            state['participation'] = PT.Participation(state['world'].nations, state['first_year'])   # evidence from now
            state['participation'].carry_on = False            # (and the year-by-year rounding it was played with)
        now = state.get('year') or state.get('first_year')
        for rec in (r for tiers in state['prize_record'].values() for r in tiers.values()):
            if len(rec) == 2:                                # evidence from before it was dated: as of now
                rec.append(now)
        self.__dict__.update(state)

    def close(self):
        if hasattr(self, '_pool'):
            self._pool.shutdown()
            del self._pool

    def _moments_from(self, rec, aces, albs, year, week, event_id, layout):
        """Holes-in-one and albatrosses just added to a layout's records become the season's moments."""
        for kind, rows, before in (('hole-in-one', rec.aces, aces), ('albatross', rec.albatrosses, albs)):
            for hole, _, _, _, stage, gid in rows[before:]:
                self.moments[year].append({'kind': kind, 'person': gid, 'event': event_id, 'week': week,
                                           'layout': layout, 'hole': hole, 'stage': stage})

    def record_event(self, ed, year, week, site_out, venue_list):
        s = ed.series
        sid = s.series_id
        p = self.event_prestige[sid]
        res = EventResult(ed.event_id, sid, year, week,
                          [(v.course_id, v.layout, v.city) for v in venue_list], [], p,
                          team=self._teams.pop(ed.event_id, {}))
        amateur_event = s.tier >= 5
        all_ids = []
        for site in sorted(site_out):
            o = site_out[site]
            v = venue_list[min(site, len(venue_list) - 1)]
            course = self.lib.course(v)
            finish = o['finish']
            res.finish.append(finish)
            res.playoff = max(res.playoff, o['playoff'])
            res.playoffs.append(playoff_evidence(finish, o) if o['playoff'] else None)
            self.ctx.add_result(sid, year, [(gid, pos) for gid, pos, _ in finish], site=site, week=week)
            w = self.ctx.winner(sid, year) if (s.kind == 'major' or s.tier == 1) and year in self.earned else None
            if w is not None and (s.kind == 'major' or w not in self.earned[year]):
                self.earned[year][w] = f'won the {year} {s.name}'   # exempt from this week on (cards.winner_exemptions)
            rec = self.records.get(course)
            prior = rec.rounds                               # rounds on this layout before this event
            pars = [h.par for h in course.holes]
            # scoring relative to the field in the same round (the fair way to compare across courses)
            by_round = defaultdict(list)
            for gid, rd, score, holes, _ in o['rounds']:
                by_round[rd].append(score)
            round_avg = {rd: sum(v) / len(v) for rd, v in by_round.items()}
            golf = {}
            for gid, rd, score, holes, (c, long) in o['rounds']:
                ps = self.pstats[year][gid]
                ps['rounds'] += 1
                ps['strokes'] += score
                ps['vs_field'] += score - round_avg[rd]
                for k, i, scale in PSTAT_FROM:
                    ps[k] += c[i] * scale
                e = golf.get(gid)
                if e is None:
                    e = golf[gid] = GS.empty() + [0, 0, 0]       # counters, then the longest drive (tenths, round, hole)
                GS.add(e, c)
                if long and long[0] > e[GS.N]:
                    e[GS.N:] = [long[0], rd, long[1]]
                aces, albs, cr = len(rec.aces), len(rec.albatrosses), rec.course_record
                mark = Mark(score, score - course.par, self.g[gid].name, ed.event_id, year, week, rd, s.tier, gid)
                rec.add_round(mark, holes, pars)
                self._moments_from(rec, aces, albs, year, week, ed.event_id, course.layout_id)
                if prior >= COURSE_RECORD_ROUNDS and cr is not None and score < cr.score:
                    self.moments[year].append({'kind': 'course record',
                                               'person': gid, 'event': ed.event_id, 'week': week, 'layout': course.layout_id,
                                               'score': score, 'to_par': score - course.par, 'round': rd,
                                               'previous': cr.score, 'previous_holder': cr.golfer_id})
                self.holes_played[year] += len(holes)
                self.g[gid].familiarity[course.familiarity_key] = self.g[gid].familiarity.get(course.familiarity_key, 0) + 1
                k = self.staff.caddie(gid)
                if k is not None:                            # caddies learn the course too
                    k.familiarity[course.familiarity_key] = k.familiarity.get(course.familiarity_key, 0) + 1
            for gid, idx, strokes, stage in o['holes']:
                aces, albs = len(rec.aces), len(rec.albatrosses)
                rec.add_hole(idx, strokes, pars[idx], self.g[gid].name, ed.event_id, year, stage, gid)
                self._moments_from(rec, aces, albs, year, week, ed.event_id, course.layout_id)
                self.holes_played[year] += 1
            if not s.match_play and s.rounds >= 2:            # lowest completed tournament totals, per layout
                self.records.note_totals(year)
                played = defaultdict(list)
                for gid, rd, score, holes, _ in o['rounds']:
                    played[gid].append(score)
                for gid, pos, total in finish:               # in finishing order: on a tie the first holds
                    scores = played.get(gid, ())
                    if total is not None and len(scores) == s.rounds and sum(scores) == total:
                        rec.add_total(s.rounds * 18, Mark(total, total - course.par * s.rounds, self.g[gid].name,
                                                          ed.event_id, year, week, 0, s.tier, gid))
            if o['playoff'] and finish and site == 0:
                losers = [gid for gid, pos, total in finish if pos == 2 and total == finish[0][2]]
                self.moments[year].append({'kind': 'playoff', 'person': finish[0][0], 'event': ed.event_id, 'week': week,
                                           'layout': course.layout_id, 'holes': o['playoff'], 'beat': losers})
            rounds = Counter(gid for gid, *_ in o['rounds'])
            fk = course.familiarity_key
            for gid, n in Counter(gid for gid, *_ in o['holes']).items():
                rounds[gid] += n / 18
                # match-play and playoff holes teach the course too (in rounds' worth)
                g_ = self.g[gid]
                g_.familiarity[fk] = g_.familiarity.get(fk, 0) + n / 18
                k = self.staff.caddie(gid)
                if k is not None:
                    k.familiarity[fk] = k.familiarity.get(fk, 0) + n / 18
            for gid, n in rounds.items():
                self.season_rounds[year][gid] += n                   # competitive experience
                k = self.staff.caddie(gid)
                if k is not None:
                    k.rounds_worked += n
                    self.staff.rel.add_work('caddie', gid, n, year)     # time on the bag together
            host_region = COUNTRIES[CITY_BY_NAME[v.city].country].region
            for gid, n in rounds.items():
                self._week_load[gid] += self.load(self.g[gid], n, self.home_region(self.g[gid]) != host_region, year)
                self._week_event[gid] = ed.event_id
                self.week_rounds[gid] += n
            for gid, _, _ in finish:
                g_ = self.g[gid]
                payer = FIN.event_payer(g_, s)
                if payer == 'school':
                    self.school_trips[year][gid] += 1
                elif payer == 'club':
                    self.club_trips[year][gid] += 1
                else:
                    cost = FIN.event_cost(g_, s, v.city, self.home_country(g_))   # the rule they were priced by
                    if cost and (s.series_id, gid) in self._week_grants:      # in kind: the organizer pays
                        self.travel_grants[year].append({'week': week, 'event': ed.event_id, 'gid': gid,
                                                         'amount': round(cost, 2), 'covers': 'travel and entry',
                                                         'source': 'organizer: an earned major place'})
                    elif cost:
                        self.spend(g_, year, 'events', cost, ed.event_id)
                k = self.staff.caddie(gid)
                if k is not None and gid not in self._caddie_paid:   # a weekly retainer: once a week,
                    self._caddie_paid.add(gid)                        # however many events they play
                    self.pay_staff(g_, year, 'caddie', k, k.weekly_fee)
                    k.weeks_worked += 1
            if s.kind != 'qualifying' and finish and finish[0][1] == 1:
                w = finish[0][0]
                tp = '' if finish[0][2] is None else f' at {finish[0][2] - course.par * s.rounds:+d}'
                self.log(w, year, week, f'Won the {s.name}{tp} ({self.lib.sites[v.course_id]["name"]})')
            if s.rounds and finish and finish[0][2] is not None and site == 0:
                win_total = finish[0][2]
                self.champions[sid].append((year, finish[0][0], win_total - course.par * s.rounds))
            elif s.match_play and site == 0:
                self.champions[sid].append((year, res.winner(0), None))
            won = self.pay_out(s, finish, year)
            scores, holes = defaultdict(list), defaultdict(list)
            for gid, rd, score, hs, _ in sorted(o['rounds'], key=lambda x: x[1]):
                scores[gid].append(score)
                if s.kind == 'major':
                    holes[gid].append(list(hs))
            res.scores.append(dict(scores))
            res.golf.append(golf)
            res.matches.append(o.get('matches') or [])
            res.prizes.append({gid: round(x, 2) for gid, x in won.items()})
            res.conditions.append(o.get('conditions'))
            if s.kind == 'major':
                res.holes.append(dict(holes))
                res.pars.append(pars)
            if s.purse:
                for gid, pos, _ in finish:
                    if self.g[gid].status == 'pro':           # learn what this player tends to win
                        old = self.prize_share.get(gid, FIN.PRIOR_PRIZE_SHARE)
                        self.prize_share[gid] = 0.8 * old + 0.2 * won.get(gid, 0.0) / s.purse
                        self.learn_prize(gid, s.tier, won.get(gid, 0.0) / s.purse, year)
                        lv = self.level_earnings[year].setdefault(gid, {}).setdefault(s.tier, [0.0, 0])
                        lv[0] += won.get(gid, 0.0)
                        lv[1] += 1
            points = {}
            res.points.append(points)
            for gid, pos, _ in finish:
                all_ids.append(gid)
                self.played[year][gid].append(week)
                if s.tier == 6:
                    self.open_am_starts[year][gid] += 1      # the open amateur rotation's count (2026-11-11)
                aw = self.abs_week(year, week)
                if s.kind != 'qualifying':
                    g = self.g[gid]
                    if g.status == 'amateur':
                        self.am[gid].append((aw, PR.amateur_points(p, pos)))
                    if s.tier <= 4:
                        points[gid] = PR.world_points(p, pos)        # every counted start, zero points included
                        self.wr[gid].append((aw, points[gid]))
                    self.fame_log[gid].append((aw, PR.fame_points(p, pos)))
                    if pos == 1:
                        kind = 'major' if s.kind == 'major' else 'flagship' if s.category == 'flagship' else \
                            'premier' if s.tier == 1 else None
                        if kind:
                            self.legacy[gid] += PR.LEGACY[kind]
            if s.kind != 'qualifying':                       # national prestige: the site's fame against what each
                gs = [self.g[gid] for gid, _, _ in finish]   # nation's starters were expected to take (participation)
                self.participation.note_site(year, [(g_.country, g_.overall, PR.fame_points(p, pos))
                                                    for g_, (_, pos, _) in zip(gs, finish)])
        # field strength and the event's prestige for next year
        ranks = [self.am_pos.get(gid) if amateur_event else self.wr_pos.get(gid) for gid in all_ids]
        res.field_strength = PR.field_strength(ranks, amateur=amateur_event)
        quality = S.mean(PR.COURSE_QUALITY[(self.lib.sites[v.course_id]['cls'], v.layout)] for v in venue_list)
        if s.kind not in ('qualifying',):                    # the five calendar years' window (prestige.py)
            by_year = self.event_years.setdefault(sid, {})
            by_year.setdefault(year, []).append(PR.factors(s, res.field_strength, quality))
            for y in [y for y in by_year if y <= year - PR.EVENT_YEARS]:
                del by_year[y]
            if self.event_year_start.get(sid, (None,))[0] != year:
                self.event_year_start[sid] = (year, p)       # (p: its prestige as the calendar year began)
            self.event_prestige[sid] = PR.event_prestige_after(by_year, year, self.event_year_start[sid][1])
        for v in venue_list:                                 # what each course hosted (its prestige: next season)
            hosted = self.course_hosted.setdefault(v.course_id, {})
            hosted[year] = max(hosted.get(year, 0.0), p)
        self.prestige_history[sid].append((year, p, res.field_strength))
        self.record_upset(ed, res, site_out)
        self.results[ed.event_id] = res
        self.stats[year]['events'] += 1

    def record_upset(self, ed, res, site_out):
        """Biggest Upsets: the edition's pre-event estimate (worked out before the event, unchanged here) with its
        winner looked up afterwards, and the facts as the field was set. Reads only; changes nothing else."""
        facts = self._upset_facts.pop(ed.event_id, None)
        pre = (site_out.get(0) or {}).get('estimate')
        if pre is None:
            if ed.series.kind != 'qualifying' and self.upset_estimates and len(site_out) > 1:
                res.upset = {'model': UP.VERSION, 'estimated': False, 'why': 'several sites (no single field)'}
            return
        def fact(gid):
            st, age, wr, ar = facts.get(gid, (None, None, None, None)) if facts else (None, None, None, None)
            return {'status': st, 'age': age, 'wr': wr, 'ar': ar}
        res.upset = UP.record(pre, res.winner(0), fact)

    # ---- fatigue and injuries ------------------------------------------------------------------
    def load(self, g, rounds, travelled, year):
        """Fatigue from playing: rounds, travel and age, eased by stamina."""
        stam = g.attrs['stamina'] / 100
        return (rounds * FATIGUE_PER_ROUND * (1.4 - 0.8 * stam) * (1.15 if travelled else 1.0)
                * (1 + 0.02 * max(0, g.age(year) - 30)))

    def injury_chance(self, g, rounds, year, f=None):
        """Chance of an injury from one event: tiredness, injury resistance, age and stamina."""
        f = self.fatigue[g.id] if f is None else f
        return (INJURY_BASE * rounds / 4 * (1 + 6 * f * f) * (1.8 - 1.6 * g.attrs['injury_resistance'] / 100)
                * (1 + 0.05 * max(0, g.age(year) - 30)) * (1 + 0.5 * (1 - g.attrs['stamina'] / 100)))

    def update_fatigue(self, year, week):
        """After the week: players who played get more tired (and may get hurt); the rest recover."""
        rng = random.Random(_seed(self.seed, year, week, 'injury'))
        now = self.abs_week(year, week)
        for gid in [gid for gid, (back, _, _) in self.injured.items() if back <= now + 1]:
            del self.injured[gid]                            # (fit for next week's entries)
        played = set(self._week_load)
        for g in self.active_golfers():                      # (retired golfers' fatigue was reset to 0)
            if g.lifestyle == 'retired':
                continue                                    # stale plans must not train retired golfers, even in a full-world walk
            f = self.fatigue[g.id]
            if g.id in played:
                load = self._week_load[g.id]
                rounds = load / max(1e-9, self.load(g, 1, False, year))
                if rng.random() < self.injury_chance(g, rounds, year):
                    weeks = max(1, min(40, round(math.exp(rng.gauss(math.log(3), 0.9))
                                                 * (1 + 0.03 * max(0, g.age(year) - 30)))))
                    kind = rng.choice(INJURIES)
                    self.injure(g.id, year, week, weeks, kind, self._week_event.get(g.id))
                    text = f'Injured ({kind}), out for {weeks} week{"s" if weeks > 1 else ""}'
                    if self.development:
                        self.note_peaks(year, week, (g,))     # (a lasting injury can lower the ratings)
                        lost = D.serious_injury(g, weeks, rng, acc=self.dev_record(year, g.id))
                        if lost:
                            self.injury_lasting[year][f'{week}:{g.id}'] = dict(lost)
                            text += ' — lasting damage: ' + ', '.join(f'{k.replace("_", " ")} −{v}' for k, v in lost.items())
                    self.log(g.id, year, week, text)
                    f = 0.0                                  # the time off rests them
                else:
                    f = 1 - (1 - 0.9 * f) * (1 - min(0.9, load))
            elif f and self.week_activity.get(g.id) == 'work':
                f *= 0.8
            elif self.week_activity.get(g.id) == 'train':
                f = 0.85 * f + 0.02 * (1.4 - 0.8 * g.attrs['stamina'] / 100)    # practice is lighter work
            elif f:
                f *= 0.40 + 0.30 * (1 - g.attrs['recovery_rate'] / 100)
            self.fatigue[g.id] = f if f > 0.005 else 0.0
            g.fatigue = self.fatigue[g.id]
        self._week_load.clear()
        self._week_event.clear()
        self.week_rounds.clear()

    def is_injured(self, gid):
        return gid in self.injured

    def injure(self, gid, year, week, weeks, kind, event=None):
        """An injury at the end of week W announced as n weeks: the golfer cannot enter the events of weeks W+1 .. W+n
        (counted on across the year end: the next season's week 1 follows week 52) and can enter again from week
        W+n+1; the end of week W+n clears it (update_fatigue). Rules 2026-11-02; earlier rules kept them out one
        week longer than announced."""
        self.injured[gid] = (self.abs_week(year, week) + weeks + 1, kind, weeks)
        self.injuries[year].append((week, gid, kind, weeks, event))

    def pay_out(self, s, finish, year):
        """Pay the purse to professionals who made the cut, by the payout table (ties share the
        positions' money). Amateurs take nothing; the professionals behind them move up the table.

        The table is sized by the event's intended paid places (the cut within the intended field, or
        every starter in a no-cut event), not by however many professionals happen to be paid: when
        amateurs, a small cut or an undersized field leave places without a professional to fill them,
        the money for those places is not paid out (it is recorded in `unpaid`) rather than inflating
        everyone else's share.
        Returns {gid: prize}."""
        won = {}
        if not s.purse:
            return won
        paid = [(gid, pos) for gid, pos, _ in finish if pos is not None and self.g[gid].status != 'amateur']
        # cut events pay their intended places (the cut, within the intended field size) even when fewer
        # start; a no-cut event pays every starter
        places = min(s.cut_top, s.field) if s.cut_top else len(finish)
        shares = PR.payout_shares(max(places, len(paid)))
        i = 0
        while i < len(paid):
            pos = paid[i][1]
            j = i
            while j < len(paid) and paid[j][1] == pos:
                j += 1
            each = sum(shares[i:j]) / (j - i) * s.purse
            for gid, _ in paid[i:j]:
                g = self.g[gid]
                won[gid] = each
                self.earnings[year][gid] += each
                self.career_prize[gid] += each
                self.earn(g, year, 'prize', each)
                k = self.staff.caddie(gid)
                if k is not None:
                    self.pay_staff(g, year, 'caddie_share', k, FIN.CADDIE_SHARE * each)
                if self.staff.deal.get(gid) == 'share':      # the coach who approached them
                    self.pay_staff(g, year, 'coach_share', self.staff.coach(gid), ST.SCOUT_SHARE * each)
                if g.backer:                                  # the backers' share
                    self.spend(g, year, 'backer_share', FIN.BACKER_SHARE * each)
                keys = [s.tour] if s.tour in TOUR_BY_KEY else []
                if s.kind == 'major':
                    keys = list(PREMIER_TOURS)
                if s.tier <= 1:
                    keys.append('PREMIER')
                for k in keys:
                    self.money[(k, year)][gid] += each
            i = j
        self.unpaid[year] += s.purse - sum(won.values())
        return won

    def snapshot_standings(self, year, week):
        for (tour, y), m in self.money.items():
            if y == year:
                self.ctx.standings[(tour, year, week)] = sorted(m, key=lambda gid: self.standing_key(m, gid))

    # ---- end of season -----------------------------------------------------------------------------
    def prune_history(self, year):
        """Weekly detail older than last season leaves the live simulation (the archive keeps it), so what
        the simulation holds week by week does not grow with the years."""
        for d in (self.week_access, self.max_denied_run, self.access_log, self.event_routes, self.denied_behind):
            for y in [y for y in d if y < year - 1]:
                del d[y]
        # weekly ranking and in-season standings snapshots: the rules look back at most a season (the
        # archive keeps each week's top of the rankings); final standings and every result stay
        for table in (self.ctx.world_rankings, self.ctx.amateur_rankings):
            for k in [k for k in table if k[0] < year - 1]:
                del table[k]
        for k in [k for k in self.ctx.standings if len(k) == 3 and k[1] < year - 1]:
            del self.ctx.standings[k]
        for d in (self.ctx.__dict__.get('edition_weeks', {}), self.ctx.__dict__.get('awards', {})):
            for k in [k for k in d if k[1] < year - 1]:
                del d[k]
        # Per-season working tables: the rules read this season and last at most; older seasons are in the
        # archive. Results older than last season keep only their winners (champions, exemptions and the
        # Masters' lifetime winners are the only rules that look further back).
        old = lambda y: y < year - 1
        for gid in [gid for gid, (y, _) in self.prior_rounds.items() if y < year]:
            del self.prior_rounds[gid]                       # their first season is over
        for y in [y for y in self.field_cutoffs if old(y)]:
            del self.field_cutoffs[y]
        for d in (self.earnings, self.level_earnings, self.played, self.open_am_starts, self.pstats, self.ledgers, self.season_rounds, self.entry_wants,
                  self.entry_misses, self.entry_stats, self.declined, self.nationals_withdrawn, self.school_trips, self.club_trips,
                  self.backer_flows, self.move_log, self.move_blocked, self.familiar_base, self.activity_counts,
                  self.block_flags, self.cash_start, self.support_start, self.overall_start, self.rank_start, self.am_start,
                  self.staff_receipts, self.injuries, self.card_log, self.career_counts, self.transitions,
                  self.assignments, self.staff_year, self.unheld, self.rights, self.earned, self.card_reasons, self.snapshots,
                  self.major_rights, self.travel_grants, self.dev_acc, self.creations, self.injury_lasting,
                  self.plan_ev, self.career_ev, self.mortality_ev,
                  self.rank_top, self.am_support_log, self.am_support_seasons, self.am_support_held,
                  self.cash_blocked_max, self.work_pathway, self.juniors_added, self.new_pros_added, self.stats, self.moments):
            for y in [y for y in d if isinstance(y, int) and old(y)]:
                del d[y]
        for k in [k for k in self.money if old(k[1])]:
            del self.money[k]
        if old(self.first_year):
            self.wr_seed = {}                                # archived with the first season
        for k in [k for k in self.entry_routes if old(k[0])]:
            del self.entry_routes[k]
        for k in [k for k in self.stage_log if old(k[0])]:
            del self.stage_log[k]
        for eid in [eid for eid, r in self.results.items() if old(r.year)]:
            del self.results[eid]
        for (sid, y), sites in self.ctx.results.items():
            if old(y):
                for site, rows in sites.items():
                    if any(pos != 1 for _, pos in rows):
                        sites[site] = [(gid, pos) for gid, pos in rows if pos == 1]

    # The winter in three parts (career year-end, docs/career/YEAR_END.md): the season closed; the career decisions,
    # aging, new entrants and the staff year; residence and settling. An all-AI world runs them back to back here, in
    # this order, exactly as before; a career world runs them one at a time (Session), with the player's own stages in
    # between, and the controlled golfer's choices taken from the career (never made by the AI).
    WINTER_PARTS = 3

    def end_of_season(self, year):
        for part in range(self.WINTER_PARTS):
            self.winter_part(year, part)

    def winter_part(self, year, part):
        """Run one part of the winter after week 52 (0: the season closed; 1: career decisions, aging, new entrants,
        the staff year; 2: residence and settling). Each part runs once and in order."""
        done = self.__dict__.setdefault('winter_done', {})
        if done.get(year, 0) != part:
            raise RuntimeError(f'winter part {part} of {year} out of order (done: {done.get(year, 0)})')
        (self._winter_close, self._winter_decide, self._winter_settle)[part](year)
        done[year] = part + 1
        for y in [y for y in done if y < year]:
            del done[y]

    def winter_parts_done(self, year):
        return self.__dict__.get('winter_done', {}).get(year, 0)

    def _winter_close(self, year):
        self.prune_history(year)
        for (tour, y), m in list(self.money.items()):
            if y != year:
                continue
            if tour == 'PREMIER':
                members = [g.id for g in self.world.golfers if g.tour in PREMIER_TOURS]
            else:
                members = [g.id for g in self.world.golfers if g.tour == tour]
            order = sorted(set(members) | set(m), key=lambda gid: self.standing_key(m, gid))
            self.ctx.standings[(tour, year)] = order
        for t in TOUR_BY_KEY:
            if (t, year) not in self.ctx.standings:
                self.ctx.standings[(t, year)] = []
        for gid in self.legacy:
            self.legacy[gid] *= PR.LEGACY_DECAY
        self.snapshots[year] = snap = self.season_snapshot(year)
        self.record_college(year, snap)
        for gid, row in snap.items():                        # what they have earned for next season, in their history
            places = row['secured'] + row.get('secured_if', [])
            if places:
                self.log(gid, year, 53, 'Secured for next season: ' + '; '.join(places))
        from .cards import apply_cards
        apply_cards(self, year)
        for gid, row in snap.items():                        # promotion: a separate fact from money rank
            g = self.g[gid]
            new_tier = TOUR_BY_KEY[g.tour].tier if g.tour in TOUR_BY_KEY else 9
            row['next_tour'] = g.tour
            row['promoted'] = new_tier < row['tier']
            row['demoted'] = new_tier > row['tier'] and row['tier'] <= 4
        for gid, frm, to, why in self.card_log[year]:
            self.log(gid, year, 53, f'{TOUR_BY_KEY[frm].name if frm in TOUR_BY_KEY else "—"} → {TOUR_BY_KEY[to].name} ({why})')
        self.close_prestige(year)                            # before the next season's entrants are drawn
        # caddies' reputations, and with them their fees, follow the season before anyone decides on the next:
        # the costs the winter's decisions weigh (backers stepping aside among them) are next season's
        ST.caddie_reputations(self, year, snap)

    def _winter_decide(self, year):
        snap = self.snapshots[year]
        if self.development:
            from . import careers
            self.note_peaks(year, 52)                        # the season's ratings, before retirements and aging
            for gid, acc in self.dev_acc[year].items():       # (evidence: the season's end, before aging; a
                if gid in self.g:                            # golfer retiring now skips the winter's aging)
                    acc[D.OV_PRE] = self.g[gid].overall
            self.career_counts[year] = careers.decide(self, year, snap)
            AS.close_season(self, year)                      # (after turning professional and retiring)
            rng = random.Random(_seed(self.seed, year, 'aging'))
            from .golfer import overall_rating
            for g in self.world.golfers:
                if g.lifestyle != 'retired':
                    acc = self.dev_record(year, g.id)
                    D.age_year(g, g.age(year + 1), rng, self.year_experience(g.id, year), acc=acc,
                               rules=self.dev_rules)
                    acc[D.OV_POST] = g.overall               # as next season starts
                    acc[D.CEIL_POST] = overall_rating(g.ceilings) if g.ceilings else 0.0
            self.juniors_added[year + 1] = careers.add_juniors(self, year + 1)
            self.new_pros_added[year + 1] = careers.add_new_professionals(self, year + 1)
            for g in self.world.golfers:
                self.fatigue[g.id] = g.fatigue = 0.0         # the off-season rests everyone
        if year not in self.am_support_seasons:
            AS.close_season(self, year)
        self.am_support = {}                                 # (unused support lapses: nothing is drawn in winter)
        self.week = 0
        ST.end_of_season(self, year, snap)                   # coaches' and caddies' year
        self._active = None                                  # retirements and arrivals: rebuilt when next needed

    def _winter_settle(self, year):
        snap = self.snapshots[year]
        if self.development:
            RES.review_moves(self, year, snap)               # career moves (and staying put, or going home)
            RES.staff_moves(self, year)
        RES.settle(self, year, 53)                           # arrivals' places; college bases (school-paid)
        HC.assign(self, year, 53)                            # home clubs: arrivals, and anyone who moved
        self._active = None
        if self.development:                                 # after aging (it can raise the mental game) and arrivals
            self.note_peaks(year + 1, 0, [g for g in self.world.golfers if g.lifestyle != 'retired'])

    def close_prestige(self, year):
        """The season's end (rules 2026-11-05): each course's prestige for the next season, read from completed
        seasons only (prestige.course_prestige), and national prestige with the multipliers and cohort shares
        of the next season's entrants (participation.py). No random draw."""
        for cid, hosted in self.course_hosted.items():
            v = PR.course_prestige(hosted, year + 1, self.course_prestige.get(cid))
            if v is not None:
                self.course_prestige[cid] = v
            for y in [y for y in hosted if y <= year - PR.COURSE_YEARS]:
                del hosted[y]
        self.review_venues(year)                             # (reads the course prestige just set)
        for y in [y for y in self.venue_log if y < year - 1]:
            del self.venue_log[y]                            # (archived with their season)
        self.participation.close_season(year)

    def prestige_view(self):
        """Plain data of every prestige now: events (as they stand: after this season's editions so far),
        courses (this season's), nations (as last settled) with the cohort shares."""
        return {'events': {sid: round(v, 2) for sid, v in self.event_prestige.items()},
                'courses': {cid: round(v, 2) for cid, v in self.course_prestige.items()},
                'venue_moves': all_moves(self.venue_moves),
                'nations': self.participation.view()}

    def record_college(self, year, snap):
        """The college eligibility ledger (rules 'college-eligibility'): each season a golfer spent enrolled,
        recorded once however often this runs. Who left college more than a season ago leaves the ledger
        (their seasons stay in the archive)."""
        for gid, row in snap.items():
            if row['tour'].startswith('CO_'):
                used = self.college.setdefault(gid, [])
                if year not in used:
                    used.append(year)
        for gid in [gid for gid, used in self.college.items() if used[-1] < year - 1]:
            del self.college[gid]

    def start_finances(self, year):
        """Sponsor contracts for the season, from each professional's prestige at its start
        (paid weekly), and the cash each golfer starts the year with (for reconciliation)."""
        self.contracts = {g.id: self.sponsor_income(g) for g in self.world.golfers
                          if g.status == 'pro' and g.lifestyle != 'retired'}
        self.rank_start[year] = dict(self.wr_pos)
        self.am_start[year] = dict(self.am_pos)
        AS.open_season(self, year)                           # amateur support: the season's budgets open
        for g in self.world.golfers:                         # backers put up this season's money
            self.start_backing(g, year)
        self.cash_start[year] = {g.id: g.cash for g in self.world.golfers}
        self.support_start[year] = {g.id: (g.backing, g.backer_funds) for g in self.world.golfers
                                    if g.backing or g.backer_funds}
        self.premier_rights(year)
        self.overall_start[year] = {g.id: g.overall for g in self.world.golfers if g.lifestyle != 'retired'}
        ST.start_of_season(self, year)                       # coaches scout, golfers hire coaches and caddies
        self.assignments[year] = {'coach_of': dict(self.staff.coach_of), 'deal': dict(self.staff.deal),
                                  'caddie_of': dict(self.staff.caddie_of)}

    def start_backing(self, g, year=None):
        """1 January: a backed golfer's backers put up the season's money (kept apart from family money:
        it goes back to them if the deal ends; what they put up is recorded in backer_flows)."""
        if g.backer and g.lifestyle != 'retired' and g.backer > g.backer_funds:
            self.backer_flows[self.year if year is None else year][(g.id, 'put_up')] += g.backer - g.backer_funds
            g.backer_funds = g.backer

    def premier_rights(self, year):
        """Each Premier member's playing rights for the season (RIGHTS), with the reason, fixed on
        1 January from facts already recorded: exempt = a Premier event won this season or last, or a
        major in the last five; full = top FULL_STATUS on last season's Premier money list; graduate =
        earned the card from a Challenger tour or a Q-School; conditional = everyone else who kept a
        card. The world's first season has no money list: members are seeded by world ranking."""
        from .cards import winner_exemptions
        rights = self.rights[year] = {}
        members = [g for g in self.world.golfers if g.tour in PREMIER_TOURS and g.lifestyle == 'full_time']
        exempt = winner_exemptions(self, year)
        self.earned[year] = dict(exempt)                     # held by members and non-members alike
        reasons = self.card_reasons.get(year, {})
        m = self.money.get(('PREMIER', year - 1))
        if m is not None:
            ranked = sorted((g.id for g in self.world.golfers if g.id in m), key=lambda gid: self.standing_key(m, gid))
            pos = {gid: i + 1 for i, gid in enumerate(ranked)}
        else:
            ranked = sorted((g.id for g in members), key=lambda gid: self.wr_pos.get(gid, 10 ** 6))
            pos = {gid: i + 1 for i, gid in enumerate(ranked)}
        for g in members:
            p = pos.get(g.id)
            why = reasons.get(g.id, '')
            if g.id in exempt:
                rights[g.id] = ('exempt', exempt[g.id])
            elif p is not None and p <= FULL_STATUS:
                rights[g.id] = ('full', f'{p} on the {year - 1} Premier money list' if m is not None
                                else f'{p} among Premier members by world ranking (first season)')
            elif m is not None and ('Challenger' in why or 'Tour Americas' in why or 'Q-School' in why
                                    or why.startswith('top ') and 'Premier' not in why):
                rights[g.id] = ('graduate', why)
            else:
                rights[g.id] = ('conditional', f'{p} on the {year - 1} Premier money list' if m is not None and p
                                else why or 'no money-list place')

    def winners_now(self):
        """{gid: why} winner's exemptions into Premier fields held this season, whatever the golfer's
        membership (cards.winner_exemptions), including wins so far this season."""
        e = self.earned.get(self.year)
        if e is None:                                        # (a save from before exemptions were kept)
            from .cards import winner_exemptions
            e = self.earned[self.year] = winner_exemptions(self, self.year, through=self.year)
        return e

    def rights_of(self, gid, year):
        r = self.rights.get(year, {}).get(gid)
        return r[0] if r else ''

    def standing_key(self, money, gid):
        """Order on a money list: more money first; ties broken by world ranking, then by id, so the
        order never depends on how the population happens to be listed."""
        return (-money.get(gid, 0.0), self.wr_pos.get(gid, 10 ** 6), gid)

    def season_snapshot(self, year):
        """Evidence from the completed season, taken BEFORE tour cards change anyone's membership.

        Per golfer: the tour they played the season on, events, wins, top-3 / top-10 finishes, made
        cuts, prize money, money on their own tour and their rank on it (ties share the average
        rank), world / amateur ranking at the start and end of the season, injury weeks, and the
        year's money (net). Promotion is added after the cards, as a separate fact."""
        snap = {}
        for g in self.active_golfers():
            if g.lifestyle == 'retired':
                continue
            led = self.ledgers[year].get(g.id)
            snap[g.id] = {'tour': g.tour, 'tier': TOUR_BY_KEY[g.tour].tier if g.tour in TOUR_BY_KEY else 9,
                          'status': g.status, 'lifestyle': g.lifestyle, 'events': len(self.played[year][g.id]),
                          'wins': 0, 'top3': 0, 'top10': 0, 'cuts': 0, 'wins_by_tier': {}, 'majors': 0,
                          'secured': [],
                          'prize': led.prize if led else 0.0, 'net': led.net if led else 0.0,
                          'prize_by_tier': {t: tuple(v) for t, v in self.level_earnings[year].get(g.id, {}).items()},
                          'wr_start': self.rank_start.get(year, {}).get(g.id), 'wr_end': self.wr_pos.get(g.id),
                          'am_start': self.am_start.get(year, {}).get(g.id), 'am_end': self.am_pos.get(g.id),
                          'injury_weeks': 0, 'prestige': round(self.player_prestige(g.id), 1)}
        for r in self.results.values():
            if r.year != year or self.cal.by_id[r.series_id].kind == 'qualifying':
                continue
            for site in r.finish:
                for gid, pos, _ in site:
                    row = snap.get(gid)
                    if row is None or pos is None:
                        continue
                    row['cuts'] += 1
                    row['wins'] += pos == 1
                    if pos == 1:
                        ser = self.cal.by_id[r.series_id]
                        row['wins_by_tier'][ser.tier] = row['wins_by_tier'].get(ser.tier, 0) + 1
                        row['majors'] += ser.kind == 'major'
                    row['top3'] += pos <= 3
                    row['top10'] += pos <= 10
        for week, gid, kind, weeks, _ in self.injuries[year]:
            if gid in snap:
                snap[gid]['injury_weeks'] += weeks
        # places already earned in next season's majors, by the majors' own rules (qualification.RULES)
        # applied to what is known now: unconditional ones count for decisions; an amateur title's place
        # is kept with its condition (it lapses on turning professional)
        view = self.ctx.as_of(year + 1, 1)
        wins = Q.wins_index(view)
        for gid, places in Q.secured_places(self.ctx, year).items():
            for major, routes, cond in places:                # (in the rights ledger, with their evidence)
                codes = [code for code, _, _ in routes]
                srcs, at = self._route_evidence(major, codes, gid, year + 1, view, wins)
                self.note_right(year + 1, major, gid, codes, 'conditional' if cond else 'earned', at or (year, 52), srcs)
            row = snap.get(gid)
            if row is None:
                continue
            for major, routes, cond in places:
                sure = [label for _, label, c in routes if not c]
                maybe = [label for _, label, c in routes if c]
                text = f'{self.cal.by_id[major].name} {year + 1}: ' + '; '.join(sure or maybe)
                if cond:
                    row.setdefault('secured_if', []).append(f'{text} ({cond})')
                else:                                        # guaranteed; amateur routes kept as support
                    row['secured'].append(text + (f' (also: {"; ".join(maybe)})' if maybe else ''))
        for gid, row in snap.items():
            row['zero_start_reason'] = self.zero_start_reason(gid, year, row) if row['events'] == 0 else ''
        by_tour = defaultdict(list)
        for gid, row in snap.items():
            if row['status'] == 'pro' and row['tier'] <= 4:
                by_tour[row['tour']].append(gid)
        for tour, ids in by_tour.items():
            m = self.money[(tour, year)]
            ids.sort(key=lambda gid: self.standing_key(m, gid))
            i = 0
            while i < len(ids):                              # ties share the average of their ranks
                j = i
                while j < len(ids) and m.get(ids[j], 0.0) == m.get(ids[i], 0.0):
                    j += 1
                avg = (i + 1 + j) / 2
                for gid in ids[i:j]:
                    snap[gid]['money_on_tour'] = m.get(gid, 0.0)
                    snap[gid]['money_rank'] = avg
                    snap[gid]['money_rank_pct'] = avg / len(ids)
                i = j
        return snap

    def zero_start_reason(self, gid, year, row):
        """Why a golfer played no event all season: every contributing cause from the season's weekly evidence
        (golfsim.access), with its weeks -- a season with unaffordable or full-field weeks is never called
        voluntary. Sets row['zero_start_kind'] too."""
        kind, text = ACC.zero_start_summary(self.week_access[year].get(gid, {}), row['injury_weeks'],
                                            self.g[gid].lifestyle)
        row['zero_start_kind'] = kind
        return text

    # ---- development and the monthly plan ------------------------------------------------------
    def plan_block(self, year, week0):
        """Each golfer plans the next four weeks: which weeks to play, train, rest or (if they need the
        money) work.

        For every combination of weeks to play they weigh what the events are worth to their career
        against what playing or training does for their game (raw golfers learn a lot from
        tournaments), the cost of playing tired, the risk of injury, and money: a trip is only
        possible if they can pay for it from available funds after setting aside living costs, and
        its net cost (against the prize they expect from their own record) counts for more the
        tighter their funds. A week not played is a training week, a full rest week when tired, or
        a paid work week when money is short."""
        WP.decide(self, year, week0)                        # cash-blocked adult amateurs: a job from this month
        weeks = [w for w in range(week0, week0 + 4) if w <= 52]
        eds = [e for e in self.cal.editions(year) if e.week in weeks and not self.is_special(e.series)]
        venues = self.venues(year)
        city = {e.event_id: venues[e.event_id][0].city for e in eds}
        by_week = {w: [e for e in eds if e.week == w] for w in weeks}
        rng = random.Random(_seed(self.seed, year, week0, 'plan'))
        cache = {}
        now = self.abs_week(year, 0)
        # (region, tier) pairs with a regular event in each week: 'no suitable event' vs 'not eligible'
        level_weeks = {w: {(COUNTRIES[CITY_BY_NAME[city[e.event_id]].country].region, e.series.tier)
                           for e in by_week[w]} for w in weeks}
        car = self.career
        for g in self.active_golfers():
            if g.lifestyle == 'retired':
                continue
            options, money0, base, costs, avail, eligible_any, stuck = self._block_options(
                g, year, weeks, by_week, city, level_weeks, cache)
            self.week_avail[g.id] = avail
            self.stuck_blocks[g.id] = self.stuck_blocks[g.id] + 1 if stuck else 0
            self.block_flags[year][g.id]['stuck' if stuck else 'no event' if not eligible_any else 'ok'] += 1
            if car is not None and car.controls(g.id):
                # the player's plan; of the AI's planning only its random draw is taken (streams stay aligned):
                # no staff decision, no work decision, no plan search on the controlled golfer
                insight = self.staff.insight(g, year)
                D.choose_category(g, rng, insight, D.perceived_gaps(g, insight))
                CA.install(self, year, week0)
                continue
            self.staff_midseason(g, year, week0, money0)
            insight = self.staff.insight(g, year)
            gaps = D.perceived_gaps(g, insight)
            cat = D.choose_category(g, rng, insight, gaps)
            best_acts, ev = self._plan_acts(g, year, week0, weeks, base, costs, money0, stuck, cat, insight, gaps)
            self.plans[g.id] = {w: (a, cat) for w, a in zip(weeks, best_acts)}
            if self.record_decisions:                        # evidence only: the figures above, as computed
                DE.record_plan(self, g, year, week0, weeks=weeks, avail=avail, acts=best_acts, stuck=stuck, **ev)

    def _block_options(self, g, year, weeks, by_week, city, level_weeks, cache):
        """One golfer's options for the weeks of a block (pure: nothing in the world changes). Returns (every
        eligible event per week, best first; spendable funds; the most valuable affordable pick per week; its cost;
        availability per week; any eligible event; stuck)."""
        key = (g.tour, g.country, self.home_country(g), g.status, g.lifestyle, self.wr_pos.get(g.id, 9999) <= 500,
               self.am_pos.get(g.id, 9999) <= 25, self.am_pos.get(g.id, 9999) <= 300,
               g.id if g.status == 'club_pro' else 0,      # club pros: their own diary and drives
               g.id in self.winners_now())
        if key not in cache:                             # every eligible event, best first
            cache[key] = [sorted(((self.base_value(g, e, CITY_BY_NAME[city[e.event_id]].country), e.event_id, e)
                                  for e in by_week[w] if self.eligible(g, e.series, w)), reverse=True)
                          for w in weeks]
        options = cache[key]
        money0 = self.spendable(g, year)
        # each week: the most valuable event they can actually pay for (a cheaper local event is
        # still an option when the one they would prefer is out of reach)
        base, costs = [], []
        for opts in options:
            pick = self.best_affordable(g, opts, city, money0)
            base.append(pick[0] if pick else None)
            costs.append(pick[1] if pick else 0.0)
        avail = {}
        for i, w in enumerate(weeks):
            if base[i] is not None:
                avail[w] = 'ok'
            elif options[i]:
                avail[w] = 'unaff'
            else:
                avail[w] = 'inelig' if (region_of(g), self.level_tier(g)) in level_weeks[w] else 'none'
        eligible_any = any(options)
        stuck = (money0 < 0 and self.committed_weekly(g) > 0) or (eligible_any and not any(base))
        return options, money0, base, costs, avail, eligible_any, stuck

    def _can_work(self, g, base, costs, money0, stuck):
        """The paid-work rule of the monthly plan (pure): (expected prize kept per week, whether paid work weeks
        are open to this golfer this block). Shared by the AI planner and the player's planner."""
        prizes = [self.expected_kept(g, b[1].series) if b else 0.0 for b in base]
        # Paid work only makes sense when money is genuinely short: funds would not last three
        # months and their own results are not paying for their golf.
        burn = FIN.weekly_living(g)[1] + (sum(costs) / max(1, sum(1 for b in base if b)))
        # ... and they must earn if they cannot cover the next weeks' committed costs, or cannot
        # afford any trip this month (otherwise a golfer just short of a trip would wait for ever).
        can_work = (g.status == 'pro' and g.lifestyle == 'full_time'
                    and (stuck or money0 < 13 * burn and sum(prizes) <= sum(costs)))
        return prizes, can_work

    def block_work_case(self, g, year, weeks):
        """Whether the monthly plan's paid-work rule (_can_work) opens paid work to this golfer for these weeks of a
        block, judged now exactly as the AI planner judges it (pure: the same option search, no draw, no change).
        Returns (open, 'stuck' | 'short' | None)."""
        if g.status != 'pro' or g.lifestyle != 'full_time':
            return False, None
        eds = [e for e in self.cal.editions(year) if e.week in weeks and not self.is_special(e.series)]
        venues = self.venues(year)
        city = {e.event_id: venues[e.event_id][0].city for e in eds}
        by_week = {w: [e for e in eds if e.week == w] for w in weeks}
        level_weeks = {w: {(COUNTRIES[CITY_BY_NAME[city[e.event_id]].country].region, e.series.tier)
                           for e in by_week[w]} for w in weeks}
        _, money0, base, costs, _, _, stuck = self._block_options(g, year, weeks, by_week, city, level_weeks, {})
        _, can = self._can_work(g, base, costs, money0, stuck)
        return can, ('stuck' if stuck else 'short') if can else None

    def _plan_acts(self, g, year, week0, weeks, base, costs, money0, stuck, cat, insight, gaps):
        """The plan search for one golfer's weeks (pure). Returns (an act per week, the evidence figures)."""
        age = g.age(year)
        now = self.abs_week(year, 0)
        work_scale = 0.3 if g.lifestyle == 'part_time' else 1.0
        gamma = 60.0
        dp = gamma * D.development_value(g, 'play', age, insight=insight, gaps=gaps)
        dt = gamma * D.development_value(g, 'train', age, cat, insight, self.staff.coaching(g, cat, age, year),
                                         self.experience(g.id, year, week0), gaps) * work_scale
        bar = self.bar(g)
        target = self.target_events(g)
        played0 = len(self.played[year][g.id])
        inj_until = self.injured.get(g.id, (0,))[0]
        stam = g.attrs['stamina'] / 100
        load4 = 4 * FATIGUE_PER_ROUND * (1.4 - 0.8 * stam) * (1 + 0.02 * max(0, age - 30))
        rest_rec = 0.40 + 0.30 * (1 - g.attrs['recovery_rate'] / 100)
        top100 = self.wr_pos.get(g.id, 9999) <= 100
        unit = FIN.money_unit(self.funds(g, year))
        prizes, can_work = self._can_work(g, base, costs, money0, stuck)
        work_v = min(20.0, FIN.WORK_WAGE / unit) if can_work else -1.0
        if can_work and stuck:
            work_v = 40.0
        playable = [i for i, w in enumerate(weeks) if base[i] is not None and now + w >= inj_until]
        slot = {i: j for j, i in enumerate(playable)}
        # loop invariants, worked out once with the same arithmetic as before (injury_chance for 4
        # rounds, each week's pace target, major-week caution and net trip cost)
        inj0 = INJURY_BASE * 4 / 4
        inj_b = 1.8 - 1.6 * g.attrs['injury_resistance'] / 100
        inj_c = 1 + 0.05 * max(0, age - 30)
        inj_d = 1 + 0.5 * (1 - g.attrs['stamina'] / 100)
        pace0 = [target * w / 52 for w in weeks]
        major = [6 if w + 1 in self.cal.major_weeks and top100 else 0 for w in weeks]
        net = [(costs[i] - prizes[i]) / unit for i in range(len(weeks))]
        f0 = self.fatigue[g.id]
        best_val, best_acts = plan_search(weeks, now, inj_until, slot, playable, costs, base, pace0, major, bar, dp,
                                          inj0, inj_b, inj_c, inj_d, net, load4, rest_rec, work_v, dt, can_work,
                                          f0, played0, money0)
        fallback = best_acts is None
        if best_acts is None:                            # nothing affordable: work if they can
            best_acts = ['work' if g.status == 'pro' and g.lifestyle == 'full_time' else 'train'
                         for _ in weeks]
        return best_acts, dict(target=target, inj_until=inj_until, now=now, f0=f0, played0=played0, money0=money0,
                               bar=bar, dp=dp, dt=dt, work_v=work_v, load4=load4, rest_rec=rest_rec,
                               risk=inj0 * inj_b * inj_c * inj_d, can_work=can_work, major=any(major),
                               fallback=fallback)

    def replan_after_handback(self, gid, year, week, prepared):
        """A golfer handed back to the AI in the middle of a block: the AI's plan for the block's remaining weeks,
        worked out as plan_block works it out for this golfer alone, with no side effects (no staff or job
        decision, no block statistics, no decision evidence; the training category is drawn from the golfer's own
        stream, so the shared planning stream is not touched). A week already prepared keeps the plan it was
        prepared with. At a block's first week, not yet prepared, there is nothing to do: plan_block plans it."""
        g = self.g.get(gid)
        if not self.development or g is None or g.lifestyle == 'retired':
            return None
        w0 = CA.block_start(week)
        first = week + 1 if prepared else week
        if not prepared and week == w0:
            return None
        weeks = [w for w in CA.block_weeks(w0) if w >= first]
        if not weeks:
            return None
        eds = [e for e in self.cal.editions(year) if e.week in weeks and not self.is_special(e.series)]
        venues = self.venues(year)
        city = {e.event_id: venues[e.event_id][0].city for e in eds}
        by_week = {w: [e for e in eds if e.week == w] for w in weeks}
        level_weeks = {w: {(COUNTRIES[CITY_BY_NAME[city[e.event_id]].country].region, e.series.tier)
                           for e in by_week[w]} for w in weeks}
        options, money0, base, costs, avail, eligible_any, stuck = self._block_options(
            g, year, weeks, by_week, city, level_weeks, {})
        rng = random.Random(_seed(self.seed, year, w0, gid, 'handback'))
        insight = self.staff.insight(g, year)
        gaps = D.perceived_gaps(g, insight)
        cat = D.choose_category(g, rng, insight, gaps)
        acts, _ = self._plan_acts(g, year, first, weeks, base, costs, money0, stuck, cat, insight, gaps)
        plan = dict(self.plans.get(gid, {}))
        plan.update({w: (a, cat) for w, a in zip(weeks, acts)})
        self.plans[gid] = plan
        return {w: (a, cat) for w, a in zip(weeks, acts)}

    def needs_paid_work(self, g, year):
        """A full-time professional whose funds would not cover three months of living costs: they take
        paid work weeks (an injured one does light work while recovering; the injury heals as fast)."""
        return (g.status == 'pro' and g.lifestyle == 'full_time'
                and self.spendable(g, year) < 13 * FIN.weekly_living(g)[1])

    def level_tier(self, g):
        """The tier of ordinary events a golfer's status is built around (club pros: none)."""
        if g.status == 'club_pro':
            return 8
        if g.status == 'amateur':
            return 5 if g.tour.startswith('CO_') else 6
        t = TOUR_BY_KEY.get(g.tour)
        return t.tier if t else 4

    def record_access(self, year, week):
        """Classify every active golfer's week (see ACCESS): what they played, or why they did not."""
        acc = self.week_access[year]
        car = self.career
        hid = car.golfer_id if car is not None and car.status == 'active' else None
        for g in self.active_golfers():
            if g.lifestyle == 'retired':
                continue
            gid = g.id
            entered = self._week_entered.get(gid)
            if entered and self.week_rounds.get(gid, 0) > 0:
                eid, how = entered
                if how == 'selected':
                    why = 'played: selected field'
                elif self._week_first.get(gid) in (None, eid):
                    why = 'played: first choice'
                else:
                    why = 'played: alternative'
            elif gid in self.injured:
                why = 'injured'
            elif gid in self._week_shut:
                first = self._week_first.get(gid, '')
                why = ('not selected for the college lineup' if g.tour.startswith('CO_') and
                       self.cal.by_id[first.split(':', 1)[1]].tier == 5 else 'shut out: every acceptable field full')
            else:
                av = self.week_avail.get(gid, {}).get(week, 'ok')
                act = self.week_activity.get(gid, 'rest')
                if av == 'none':
                    why = 'no suitable event scheduled'
                elif av == 'inelig':
                    why = 'not eligible for the events scheduled'
                elif av == 'unaff':
                    why = 'could not afford any event'
                elif self.plans.get(gid, {}).get(week, ('rest',))[0] == 'play':
                    why = 'declined the events on offer'
                else:
                    why = {'train': 'chose to train', 'work': 'chose to work'}.get(act, 'chose to rest')
            acc[gid][why] += 1
            if gid == hid:
                self._career_evidence(year, week, access=why, first=self._week_first.get(gid),
                                      entered=list(entered) if entered and why.startswith('played') else None)
            WP.count(self, g, year, week, why)               # the work pathway's evidence (genuine blocks only)
            if why in ('played: alternative', 'shut out: every acceptable field full', 'not selected for the college lineup'):
                self.access_log[year][gid].append((week, why, self._week_first.get(gid),
                                                   entered[0] if entered and why.startswith('played') else None))
            if why.startswith(('shut out', 'not selected')):
                if len(self.played[year][gid]) < self.target_events(g) * week / 52:
                    self.denied_behind[year][gid] += 1      # a real shortage, not an extra start wanted
                self.denied_run[gid] += 1
                self.max_denied_run[year][gid] = max(self.max_denied_run[year][gid], self.denied_run[gid])
            elif why.startswith('played'):
                self.denied_run[gid] = 0
        self._week_entered.clear()
        self._week_first.clear()
        self._week_shut.clear()

    def best_affordable(self, g, opts, city, money):
        """The most valuable of a week's eligible events (`opts`, best first) whose trip the golfer can
        pay for: ((value, edition), trip cost), or None."""
        for v, _, e in opts:
            c = self.trip_cost(g, e.series, city[e.event_id])
            if c <= money or c == 0:                          # a school-paid event is never out of reach
                return (v, e), c
        return None

    def staff_midseason(self, g, year, week, money0):
        """Monthly: a golfer who can no longer cover their committed costs stops paying their coach
        (the fee stops from this week); a caddie whose player has been unable to afford a single trip
        for two months in a row looks for another bag."""
        st = self.staff
        c = st.coach(g.id)
        if c is not None and st.deal.get(g.id) == 'fee' and money0 < 0:
            st.end_coach(self, g.id, (year, week), 'could no longer pay the fee', 'golfer')
        k = st.caddie(g.id)
        if k is not None and self.stuck_blocks[g.id] >= 2:
            st.end_caddie(self, g.id, (year, week), 'no events the golfer could afford', 'staff')

    # ---- money --------------------------------------------------------------------------------
    def earn(self, g, year, field, amount):
        """Income: recorded in the ledger and added to cash in the same step (exact accounting)."""
        led = self.ledger(year, g.id)
        setattr(led, field, getattr(led, field) + amount)
        g.cash += amount

    def spend(self, g, year, field, amount, what=None):
        """A cost: recorded in the ledger and taken from cash in the same step. An amateur's support pays a golf
        cost first (amateur_support.cover): the cost stays in its line and the support is a matching income line
        (am_support), so cash moves only by the part the golfer paid."""
        led = self.ledger(year, g.id)
        setattr(led, field, getattr(led, field) + amount)
        g.cash -= amount
        if self.am_support:
            paid = AS.cover(self, g, year, field, amount, what)
            if paid:
                led.am_support += paid
                g.cash += paid

    def pay_staff(self, g, year, field, person, amount):
        """A payment from a golfer to their coach or caddie: out of the golfer's ledger and into the
        person's receipts in the same step, so the two always reconcile."""
        self.spend(g, year, field, amount)
        person.earnings += amount
        key = ('coach' if field.startswith('coach') else 'caddie', person.id)
        self.staff_receipts[year][key] += amount

    def funds(self, g, year):
        """What a golfer could draw on right now: savings, backers, and a limited line of credit."""
        last = self.ledgers.get(year - 1, {}).get(g.id)
        earned = (last.income - last.support - last.backer_support - last.am_support) if last else 0.0   # earnings, not handouts
        return g.cash + g.backing + g.backer_funds + FIN.credit_limit(earned)

    # The money definitions every decision shares (hiring, the monthly plan, entries, settlement and
    # career runway):
    #   committed     what goes out every week whatever they do: living costs net of salary, and a
    #                 contracted coach's fee
    #   spendable     funds after setting aside RESERVE_WEEKS of committed costs: the money for travel
    #   trip cost     travel and fees, plus a caddie's weekly fee (paid only in weeks they play)
    #   prize kept    expected prize money net of the caddie's, a scouting coach's and backers' shares;
    #                 it informs decisions but is never spent before it is won
    def committed_weekly(self, g):
        salary, living = FIN.weekly_living(g)
        c = self.staff.coach(g.id)
        coach = self.staff.agreed_fee(g.id) / 52 if c is not None else 0.0
        return max(0.0, living - salary) + coach

    def spendable(self, g, year):
        """Funds left for golf after setting aside the next few weeks of committed costs and the cost of
        the entries already accepted this week, plus what an amateur's support can still pay (restricted to golf
        costs, and every use of this is a golf decision: entries, the monthly plan, hiring)."""
        return (self.funds(g, year) - FIN.RESERVE_WEEKS * self.committed_weekly(g) - self._reserved.get(g.id, 0.0)
                + (AS.left(self, g) if self.am_support else 0.0))    # an amateur's support pays golf costs only

    def reserve(self, g, series, city):
        """An accepted entry books its cost against the week's budget at once (paid when played); a major trip
        the organizer pays books only the caddie's week."""
        cost = self.trip_cost(g, series, city)
        if (series.series_id, g.id) in self._week_grants:
            cost -= FIN.event_cost(g, series, city, self.home_country(g))
        if cost > 0:
            self._reserved[g.id] += cost
        if self.staff.caddie(g.id) is not None:
            self._caddie_week.add(g.id)

    def pay_at_sites(self, ed, year, sites, venues):
        """A selected field, each golfer checked against the cost of the site they were given (a
        qualifier's sites can be in different countries): one who cannot pay for it declines (recorded)."""
        if len(sites) < 2:
            return sites
        s, where = ed.series, venues[ed.event_id]
        out = []
        for k, ids in enumerate(sites):
            city = where[min(k, len(where) - 1)].city
            keep = []
            for gid in ids:
                if self.can_afford(self.g[gid], s, city, self.spendable(self.g[gid], year)):
                    keep.append(gid)
                else:
                    self.declined[year][gid].append(s.series_id)
            out.append(keep)
        return out

    def can_afford(self, g, series, city, money):
        """The one affordability rule for every entry, qualifier and invitation: the trip is free (the
        school pays) or within the golfer's spendable funds `money`."""
        cost = self.trip_cost(g, series, city)
        return cost <= 0 or cost <= money

    def home_country(self, g):
        """Where a golfer lives (residence.Places): every travel cost and proximity starts here. Their
        nationality only for legacy golfers whose residence was never recorded."""
        return self.places.country(g.id, g.country)

    def home_region(self, g):
        return COUNTRIES[self.home_country(g)].region

    def course_baseline(self, gid, course_id):
        """(rounds, basis) of a person's regional familiarity baseline for a library course (familiarity.baseline):
        from their birthplace and their residence now (Places), each matched once, and the same regional floor
        for their home club (home_clubs; it matters only for a club found by country). None for people whose
        places were never recorded (legacy), for courses outside the library, and in a comparison arm played
        with the baseline switched off (`familiar_base_on`)."""
        P = self.places
        site = self.lib.sites.get(course_id)
        if not getattr(self, 'familiar_base_on', True) or site is None or gid in P.legacy or not P.known(gid):
            return 0.0, None
        base = FAM.baseline(course_place(site), (P.birth.get(gid), P.home.get(gid)))
        return FAM.home_floor(base, HC.current(self, gid) == course_id)   # the same floor, once

    def money_unit(self, g, year):
        return FIN.money_unit(max(0.0, self.funds(g, year)))

    def trip_cost(self, g, series, city):
        """What playing an event costs a golfer: travel and fees, plus their caddie's weekly fee (unless
        already booked for another event this week)."""
        k = self.staff.caddie(g.id)
        return FIN.event_cost(g, series, city, self.home_country(g)) + (
            k.weekly_fee if k is not None and g.id not in self._caddie_week else 0.0)

    def prize_kept(self, g):
        """Share of prize money a golfer keeps after their caddie's and a scouting coach's shares."""
        return (1.0 - (FIN.CADDIE_SHARE if self.staff.caddie(g.id) is not None else 0.0)
                - (ST.SCOUT_SHARE if self.staff.deal.get(g.id) == 'share' else 0.0)
                - (FIN.BACKER_SHARE if g.backer else 0.0))

    def earned_income(self, g, year):
        """Income earned in a year (prize money kept, sponsors, salary, work): not family support."""
        led = self.ledgers.get(year, {}).get(g.id)
        if led is None:
            return 0.0
        return (led.prize - led.caddie_share - led.coach_share - led.backer_share + led.sponsors + led.salary
                + led.work)

    def means(self, g, year):
        """What a golfer can commit to staff from: spendable funds plus most of what last year's earnings
        left after living costs (a salary that pays the rent is not spare money)."""
        led = self.ledgers.get(year - 1, {}).get(g.id)
        disposable = self.earned_income(g, year - 1) - (led.living if led else 0.0)
        return max(0.0, self.spendable(g, year)) + 0.8 * max(0.0, disposable)

    # ---- what a golfer can expect to earn and spend (one set of definitions for every decision) ----
    def learn_prize(self, gid, tier, share, year=None):
        """Record a professional's share of an event's purse, with the level of competition it was won
        against (a share won on a mini tour says little about a Challenger Tour field) and when: evidence
        from seasons away from that level has faded first (evidence_events), so a comeback is judged
        mostly on what they do now."""
        year = self.year if year is None else year
        memo = self.__dict__.get('_pf_memo')
        if memo is not None:
            memo[1].pop(gid, None)                           # their forecasts change with this evidence
        rec = self.prize_record.setdefault(gid, {}).setdefault(tier, [FIN.PRIOR_PRIZE_SHARE, 0, year])
        if len(rec) == 2:
            rec.append(year)
        rec[1] = _faded(rec, year) + 1
        rec[2] = year
        rec[0] += (share - rec[0]) / min(rec[1], 5)          # running mean, then mostly the recent events

    def prize_forecast(self, g, tier, cautious=False):
        """The share of a purse a golfer can expect at a level of competition (tier), from what they have
        won at each level (evidence from another level translated by LEVEL_STEP per level, and counting
        for less), plus a weak prior. `cautious`: what can be counted on -- only what they have won at
        this level, shrunk by how few events that is (a new card is not yet an income).
        Amateurs take no prize money.

        Remembered per golfer until their prize record changes (learn_prize) or the year does (evidence
        fades by season): the same arithmetic, worked out once instead of for every event weighed."""
        if g.status == 'amateur':
            return 0.0
        memo = self.__dict__.get('_pf_memo')
        if memo is None or memo[0] != self.year:
            memo = self._pf_memo = (self.year, {})
        mine = memo[1].get(g.id)
        if mine is None:
            mine = memo[1][g.id] = {}
        key = (tier, cautious)
        v = mine.get(key)
        if v is None:
            v = mine[key] = self._prize_forecast(g, tier, cautious)
        return v

    def _prize_forecast(self, g, tier, cautious):
        rec = self.prize_record.get(g.id, {})
        if cautious:                                         # only what they have shown at this level
            r = rec.get(tier)
            if r is None:
                return 0.0
            n = _faded(r, self.year)
            return r[0] * n / (n + FIN.PROVEN_EVENTS)
        num, den = FIN.PRIOR_PRIZE_SHARE * FIN.PRIOR_EVENTS, float(FIN.PRIOR_EVENTS)
        for t, r in rec.items():
            share, n = r[0], _faded(r, self.year)
            gap = t - tier                                   # > 0: earned against weaker fields
            w = n * 0.5 ** abs(gap)
            num += min(FIN.MAX_PRIZE_SHARE, share * FIN.LEVEL_STEP ** gap) * w
            den += w
        return num / den

    def events_at_level(self, gid, tier):
        """Events with a prize record at a level of competition (how proven their earnings there are),
        faded for seasons away from it (evidence_events)."""
        r = self.prize_record.get(gid, {}).get(tier)
        return _faded(r, self.year) if r else 0.0

    def expected_prize(self, g, series):
        """The prize a golfer expects from an event: their forecast share at the event's level."""
        if g.status == 'amateur' or not series.purse:
            return 0.0
        return self.prize_forecast(g, series.tier) * series.purse

    def sponsor_income(self, g):
        """This season's sponsor contract: professionals only, from their prestige (the same number the
        contracts pay and the forecasts expect)."""
        return PR.endorsements(self.player_prestige(g.id)) if g.status == 'pro' and g.lifestyle != 'retired' else 0.0

    def tour_trip_cost(self, g, tour, home=None, caddie=True):
        """What one of a tour's events typically costs this golfer (finance.event_cost averaged over the
        tour's events: their travel from where they live -- or from `home`, a country they might live in
        -- and entry fees; nothing when their school or club pays), with their caddie's weekly fee. The
        cache is keyed by everything the cost depends on (the country they travel from included), so
        golfers of one nationality living in different places never share an entry."""
        cache = self.__dict__.setdefault('_trip_cost', {})
        home = home or self.home_country(g)
        key = (tour, home, g.status, g.tour.startswith('CO_'))
        if key not in cache:
            ss = [x for x in self.cal.series if x.tour == tour and x.category == 'regular'] or \
                 [x for x in self.cal.series if x.tour == tour]
            cache[key] = (sum(FIN.event_cost(g, x, x.cities[0], home) for x in ss) / len(ss)) if ss else 0.0
        k = self.staff.caddie(g.id) if caddie else None
        return cache[key] + (k.weekly_fee if k is not None else 0.0)

    def season_forecast(self, g, tour, events, last=None, without_backers=False, cautious=False):
        """(income, costs) of a season on `tour`: expected prize money at the tour's level, blended
        equally with what they actually won *at that level* last season (`last`: the season's row, with
        its earnings by level of competition `prize_by_tier` {tier: (prize, events)} and the level of
        their card `tier`). If that was their own level, the season's total there counts (a season they
        could not afford to play counts against them); at a level above or below their card, what they
        won per event there, if they played it. Money won at other levels never counts as this level's.
        `cautious` shrinks it by how few events it is. Net of the caddie's, a scouting coach's and
        (unless `without_backers`) the backers' shares, plus their sponsor contract; against the tour's
        trips and committed weekly costs."""
        t = TOUR_BY_KEY.get(tour)
        tier = t.tier if t else 4
        ss = [x for x in self.cal.series if x.tour == tour and x.purse]
        purse = sum(x.purse for x in ss) / len(ss) if ss else 0.0
        prize = self.prize_forecast(g, tier, cautious) * purse * events
        if last is not None and g.status != 'amateur':
            won, n = (last.get('prize_by_tier') or {}).get(tier, (0.0, 0))
            seen = won if last.get('tier') == tier else won / n * events if n else None
            if seen is not None:
                if cautious:                                 # counted on only as far as it is proven
                    seen *= n / (n + FIN.PROVEN_EVENTS)
                prize = 0.5 * prize + 0.5 * seen
        kept = self.prize_kept(g) + (FIN.BACKER_SHARE if without_backers and g.backer else 0.0)
        income = prize * kept + self.sponsor_income(g)
        costs = events * self.tour_trip_cost(g, tour) + 52 * self.committed_weekly(g)
        return income, costs

    def expected_kept(self, g, series):
        return self.expected_prize(g, series) * self.prize_kept(g)

    def weekly_finances(self, year, week):
        """Salaries, living costs, sponsor contracts and paid work for the week; backers cover shortfalls."""
        for g in self.active_golfers():
            if g.lifestyle == 'retired':
                continue
            salary, living = FIN.weekly_living(g)
            if salary:
                self.earn(g, year, 'salary', salary)
            if living:
                self.spend(g, year, 'living', living)
            contract = self.contracts.get(g.id)
            if contract:
                self.earn(g, year, 'sponsors', contract / 52)
            if self.week_activity.get(g.id) == 'work':
                self.earn(g, year, 'work', FIN.WORK_WAGE)
            if self.staff.deal.get(g.id) == 'fee':
                c = self.staff.coach(g.id)
                self.pay_staff(g, year, 'coaching', c, self.staff.agreed_fee(g.id) / 52)
            self.cover_shortfall(g, year)

    def cover_shortfall(self, g, year):
        """Support covers a golfer's negative cash, in the one funding order: backers' money first, then
        family money, each drawn into the year's ledger (backer_support, support), never beyond what is
        left in the pot -- what neither covers stays as debt. Weekly, and at once for a winter expense."""
        for pot, field in (('backer_funds', 'backer_support'), ('backing', 'support')):
            have = getattr(g, pot)
            if g.cash < 0 and have > 0:
                draw = min(have, -g.cash)
                setattr(g, pot, have - draw)
                self.earn(g, year, field, draw)

    def experience(self, gid, year, week):
        """Competitive experience over the last 52 weeks (0-1): rounds played this season, plus last
        season's fading out week by week. For a golfer's first season in the world, last season is the
        experience assumed when they entered (prior_rounds), unless they really played more."""
        last = self.season_rounds.get(year - 1, {}).get(gid, 0)
        prior = self.prior_rounds.get(gid)
        if prior is not None and prior[0] == year:
            last = max(last, prior[1])
        rounds = self.season_rounds[year][gid] + last * max(0, 52 - week) / 52
        return D.experience_factor(rounds)

    def note_creation(self, g, year, path):
        """Development evidence: a golfer as they start in the world's records -- 'initial' (the world's own, as
        the records begin: their career began earlier), 'junior' (a new 18-year-old) or 'late_entrant' (a new
        professional from outside the tracked amateur game) -- with the hidden facts (potential, ceilings, peak
        age, aging rate) for diagnostics only. Observation: nothing reads it back."""
        from .ratings import ATTRIBUTE_KEYS
        self.creations[year][g.id] = {
            'year': year, 'week': 0, 'path': path, 'age': g.age(year), 'overall': round(g.overall, 2),
            'attrs': [round(g.attrs[k], 2) for k in ATTRIBUTE_KEYS], 'potential': round(g.potential, 2),
            'ceilings': [round(g.ceilings.get(k, 0.0), 2) for k in ATTRIBUTE_KEYS] if g.ceilings else None,
            'peak_age': round(g.peak_age, 2), 'aging_rate': round(g.aging_rate, 3)}

    def dev_record(self, year, gid):
        r = self.dev_acc[year].get(gid)
        if r is None:
            r = self.dev_acc[year][gid] = [0.0] * D.ACC_LEN
        return r

    def injury_episodes(self, year):
        """{gid: [episode]} of a season's injuries, as recorded when each happened: onset week, kind, the weeks
        announced, when the golfer can next enter an event (an injury at the end of week W announced as n weeks
        keeps them out of the entries of weeks W+1 .. W+n: see `injure`), the event it happened at and any lasting
        losses."""
        out = defaultdict(list)
        lasting = self.injury_lasting.get(year, {})
        for week, gid, kind, weeks, ev in self.injuries.get(year, []):
            k = week + weeks                                  # entries open again in week W + n + 1
            out[gid].append({'week': week, 'kind': kind, 'announced': weeks, 'out': weeks,
                             'available': [year + k // 52, k % 52 + 1], 'event': ev,
                             'lasting': lasting.get(f'{week}:{gid}', {})})
        return out

    def year_experience(self, gid, year):
        """Competitive experience from a season's rounds actually played (0-1): what the year-end
        maturing of the mental game follows."""
        return D.experience_factor(self.season_rounds[year][gid])

    def develop_week(self, year, week):
        """What each golfer did this week, and how it changed their game. Coaching and experience matter only
        to a training week, so they are worked out only for one (both read state without changing it; the
        season's round counts are touched first, as reading experience did)."""
        self.season_rounds[year]
        for g in self.active_golfers():
            if g.lifestyle == 'retired':
                continue
            rounds = self.week_rounds.get(g.id, 0.0)
            action, cat = self.plans.get(g.id, {}).get(week, ('rest', None))
            if rounds:
                act = 'play'
            elif g.id in self.injured:                       # light paid work while recovering, if needed
                act = 'work' if action == 'work' or self.needs_paid_work(g, year) else 'rest'
            elif action == 'work':
                act = 'work'
            else:
                act = 'train' if action in ('play', 'train') and self.development else 'rest'
                if action == 'play' and self.career is not None and self.career.controls(g.id):
                    fb = self.career.fallback(year, week)
                    if fb is not None and fb['kind'] == 'rest':
                        act = 'rest'                         # the player's fallback: rest (training: its category)
            self.week_activity[g.id] = act
            self.activity_counts[year][g.id][act] += 1
            if self.development and g.ceilings:
                scale = 0.3 if g.lifestyle == 'part_time' and act == 'train' else 1.0
                age = g.age(year)
                acc = self.dev_record(year, g.id)
                if act == 'train' and cat:
                    q = self.staff.coaching(g, cat, age, year)
                    D.develop_week(g, act, age, cat, rounds, coach=q, scale=scale,
                                   experience=self.experience(g.id, year, week), gain=False, acc=acc)
                    acc[D.TRAIN_WEEKS + D.CATS.index(cat)] += 1
                    acc[D.COACHED] += g.id in self.staff.coach_of
                    acc[D.COACH_Q] += q
                else:
                    mentor = self.staff.coach(g.id) if act == 'play' else None
                    support = (self.staff.coaching(g, 'mental', age, year)
                               if mentor and mentor.speciality == 'mental' else 0.0)
                    D.develop_week(g, 'rest' if act == 'work' else act, age, cat, rounds, scale=scale, gain=False,
                                   acc=acc, mental_coaching=support)
            if act in ('train', 'play') and g.id in self.staff.coach_of:
                self.staff.rel.add_work('coach', g.id, 1.0, year)        # a week actually worked together
