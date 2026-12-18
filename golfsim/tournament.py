"""Stroke and match play with shared pins, staggered tee times and live pressure."""
from bisect import bisect_left, insort
from .engine import Conditions, WeekForm, play_hole, pin_sheet, Player, RoundStats, HoleState


def tee_groups(field, totals, rd, cut_after, rng):
    """Draw early threesomes. After the cut (or on a no-cut Sunday), leaders go last."""
    order = list(field)
    if rd == 1 or (cut_after and rd <= cut_after):
        rng.shuffle(order)
    else:
        order.sort(key=lambda g: totals[id(g)], reverse=True)
    size = 2 if rd > 1 and (cut_after is None or rd > cut_after) else 3
    # Keep the final group full. Avoid a lone starter in a field of threesomes.
    first = len(order) % size
    if first == 1 and size == 3 and len(order) >= 4:
        yield order[:2]
        order = order[2:]
        first = 2
    if first:
        yield order[:first]
    for i in range(first, len(order), size):
        yield order[i:i + size]


def live_pressure(score, lead, line, hole, final, prestige, opening=False):
    """All scores relative to par. A scheduled cut only matters when someone can miss it."""
    gap = score - lead
    if final:
        contention = max(0., 1 - max(0, gap - 1) / (5 if hole >= 15 else 7))
        load = (0.32 + 0.68 * (hole / 17) ** 2) * contention
    elif line is not None:
        load = (0.10 + 0.45 * (hole / 17) ** 2) * max(0., 1 - abs(score - line) / 4)
    elif not opening:
        load = 0.28 * max(0., 1 - gap / 5)
    else:
        load = 0.
    if opening:
        load *= min(1., hole / 9)
    return prestige * load


def _live_round(alive, course, rng, cond, caddies, rd, forms, pins, totals,
                cut_after, cut_top, final, prestige):
    # Three clock ticks per hole, groups start two ticks apart. At a shared tick
    # publish all scores together, so player order cannot impart future knowledge.
    groups = list(tee_groups(alive, totals, rd, cut_after, rng))
    relative = {id(g): totals[id(g)] - (rd - 1) * course.par for g in alive}
    board = sorted(relative.values())
    cut = rd == cut_after and not final and 0 < cut_top < len(alive)
    active = {}
    for tick in range(2 * len(groups) + 50):
        changes = []
        lead = board[0]
        chase = board[1] if len(board) > 1 else lead
        line = board[cut_top - 1] if cut else None
        for j in range(max(0, (tick - 50) // 2), min(len(groups), tick // 2 + 1)):
            elapsed = tick - 2 * j
            if elapsed % 3 or elapsed > 51:
                continue
            i = elapsed // 3
            hole = course.holes[i]
            for g in groups[j]:
                key = id(g)
                if i == 0:
                    active[key] = (Player(g, course, cond, caddies.get(key), rng, rd, forms[key]),
                                   RoundStats(), HoleState())
                pl, st, state = active[key]
                score = relative[key]
                pressure = live_pressure(score, lead, line, i, final, prestige, rd == 1)
                if final and score == lead:
                    pressure *= max(0.1, 1 - max(0, chase - lead - 1) / 5)
                delta = play_hole(pl, hole, i, rng, st, pressure, state, pins[i]) - hole.par
                if delta:
                    changes.append((key, score, score + delta))
                if i == 17:
                    del active[key]
                    st.to_par = st.score - course.par
                    yield g, st
        for key, old, new in changes:
            board.pop(bisect_left(board, old))
            insort(board, new)
            relative[key] = new


def play_event(field, course, rng, cut_top=65, prestige=1.0, cond_by_round=None, caddies=None,
               rounds_n=4, cut_after=2, on_round=None, on_hole=None):
    """field: list of Golfer. Returns ordered leaderboard [(golfer, total, rounds)].

    rounds_n: 1-4 rounds; cut_after: round after which the cut is made (None = no cut).
    on_round(golfer, round_no, RoundStats) is called after every round (e.g. RecordBook.round_recorder).
    on_hole(golfer, hole_index, strokes, stage) is called for every playoff hole (RecordBook.hole_recorder),
    so an ace or an eagle in a playoff is kept even though it is not part of an 18-hole round.
    """
    caddies = caddies or {}
    forms = {id(g): WeekForm.draw(rng, g) for g in field}
    totals = {id(g): 0 for g in field}
    rounds = {id(g): [] for g in field}
    alive = list(field)
    for rd in range(1, rounds_n + 1):
        cond = (cond_by_round or {}).get(rd) or Conditions()
        pins = pin_sheet(course, cond, rng)          # one hole location per green, shared by the field
        for g, st in _live_round(alive, course, rng, cond, caddies, rd, forms, pins, totals,
                                 cut_after, cut_top, rd == rounds_n, prestige):
            if on_round:
                on_round(g, rd, st)
            totals[id(g)] += st.score
            rounds[id(g)].append(st.score)
        if cut_after and rd == cut_after and rd < rounds_n:
            ordered = sorted(alive, key=lambda g: totals[id(g)])
            line = totals[id(ordered[min(cut_top, len(ordered)) - 1])]
            alive = [g for g in ordered if totals[id(g)] <= line]
    board = sorted(alive, key=lambda g: totals[id(g)])
    best = totals[id(board[0])]
    tied = [g for g in board if totals[id(g)] == best]
    playoff_holes = 0
    playoff_pins = pins  # Same afternoon, same cups.
    # a playoff is played straight after the final round, in its weather (seasonal model; the classic model
    # played it in default conditions, kept for worlds that use it)
    last = (cond_by_round or {}).get(rounds_n)
    playoff_cond = last if last is not None and last.wind_from is not None else Conditions()
    extra = {id(g): (Player(g, course, playoff_cond, caddies.get(id(g)), rng, rounds_n, forms[id(g)]),
                     HoleState()) for g in tied} if len(tied) > 1 else {}
    while len(tied) > 1:
        idx = 17 if playoff_holes % 2 == 0 else 16
        hole = course.holes[idx]
        scores = {}
        for g in tied:
            pl, state = extra[id(g)]
            scores[id(g)] = play_hole(pl, hole, idx, rng, RoundStats(), prestige, state, playoff_pins[idx])
            if on_hole:
                on_hole(g, idx, scores[id(g)], f'playoff hole {playoff_holes + 1}')
        low = min(scores.values())
        tied = [g for g in tied if scores[id(g)] == low]
        playoff_holes += 1
    winner = tied[0]
    board.remove(winner)
    board.insert(0, winner)
    return [(g, totals[id(g)], rounds[id(g)]) for g in board], playoff_holes


def play_match(a, b, course, rng, holes=18, pressure=0.5, caddies=None, on_hole=None, stage='match', cond=None):
    """Hole-by-hole match play, every shot simulated. Returns (winner, loser, result text).

    Matches stop when decided, so they never count as 18-hole rounds; on_hole(golfer, hole_index,
    strokes, stage) receives every hole actually played (aces, albatrosses, hole records).
    cond: the day's conditions (default: the classic default conditions).
    """
    caddies = caddies or {}
    cond = cond or Conditions()
    pls = {id(g): Player(g, course, cond, caddies.get(id(g)), rng, 1, WeekForm.draw(rng, g)) for g in (a, b)}
    states = {id(g): HoleState() for g in (a, b)}
    up, played = 0, 0          # up > 0 means `a` leads
    pins = None
    while True:
        idx = played % 18
        if idx == 0:
            pins = pin_sheet(course, cond, rng)   # both players play the same hole locations
        hole = course.holes[idx]
        remaining = holes - played
        late = pressure * (1.4 if remaining <= 4 and abs(up) <= 1 else 1.0)
        sa = play_hole(pls[id(a)], hole, idx, rng, RoundStats(), late, states[id(a)], pins[idx])
        sb = play_hole(pls[id(b)], hole, idx, rng, RoundStats(), late, states[id(b)], pins[idx])
        if on_hole:
            on_hole(a, idx, sa, stage)
            on_hole(b, idx, sb, stage)
        played += 1
        up += (sa < sb) - (sb < sa)
        remaining = holes - played
        if played < holes and abs(up) > remaining:
            text = f'{abs(up)}&{remaining}'
            break
        if played >= holes and up != 0:
            text = f'{abs(up)} up' if played == holes else f'{played} holes'
            break
    return (a, b, text) if up > 0 else (b, a, text)


def knockout_days(n, bracket=64):
    """How many knockout rounds (days) a bracket of `n` qualifiers plays."""
    size, days = 1, 0
    while size < min(n, bracket):
        size *= 2
        days += 1
    return days


def play_stroke_and_match(field, course, rng, stroke_holes=36, bracket=64, final_holes=36, on_round=None,
                          on_hole=None, caddies=None, on_match=None, cond_by_round=None):
    """Amateur-championship format: stroke-play qualifying, then a seeded knockout.

    Returns finishers [(golfer, position)]: 1 champion, 2 runner-up, 3 semi-finalists, 5 quarter-
    finalists, 9 / 17 / 33 earlier rounds, then non-qualifiers by stroke-play position.
    If fewer players qualify than the bracket holds, the top seeds get byes into the next round.
    on_round receives the stroke-play rounds; on_hole every match-play hole; on_match(stage, winner, loser,
    result text, holes scheduled) every match played (byes are not matches).
    cond_by_round: {n: Conditions} for the stroke-play rounds (1, 2...) and then each knockout day (the first
    knockout day is stroke round count + 1); missing days play the classic default conditions.
    """
    caddies = caddies or {}
    cond_by_round = cond_by_round or {}
    totals = {id(g): 0 for g in field}
    forms = {id(g): WeekForm.draw(rng, g) for g in field}
    stroke_rounds = stroke_holes // 18
    for rd in range(1, stroke_rounds + 1):
        cond = cond_by_round.get(rd) or Conditions()
        pins = pin_sheet(course, cond, rng)       # shared by the whole stroke-play field
        for g, st in _live_round(field, course, rng, cond, caddies, rd, forms, pins, totals,
                                 stroke_rounds, bracket, False, 0.75):
            if on_round:
                on_round(g, rd, st)
            totals[id(g)] += st.score
    order = sorted(field, key=lambda g: (totals[id(g)], rng.random()))
    seeds, rest = order[:bracket], order[bracket:]
    if not seeds:
        return []
    size = 1
    while size < len(seeds):
        size *= 2
    # Standard seeding: 1 v 64, 32 v 33 ... arranged so the top seeds meet last. Empty slots are byes,
    # and they fall against the top seeds.
    def bracket_order(n):
        slots = [1]
        while len(slots) < n:
            m = len(slots) * 2 + 1
            slots = [x for s in slots for x in (s, m - s)]
        return slots
    alive = [seeds[s - 1] if s <= len(seeds) else None for s in bracket_order(size)]
    places = []
    day = 0
    while len(alive) > 1:
        day += 1
        winners, losers = [], []
        final = len(alive) == 2
        stage = {2: 'final', 4: 'semi-final', 8: 'quarter-final'}.get(len(alive), f'round of {len(alive)}')
        for i in range(0, len(alive), 2):
            a, b = alive[i], alive[i + 1]
            if a is None or b is None:            # a bye
                winners.append(a if b is None else b)
                continue
            scheduled = final_holes if final else 18
            w, l, text = play_match(a, b, course, rng, scheduled, caddies=caddies, on_hole=on_hole, stage=stage,
                                    cond=cond_by_round.get(stroke_rounds + day))
            if on_match:
                on_match(stage, w, l, text, scheduled)
            winners.append(w)
            losers.append(l)
        pos = len(alive) // 2 + 1
        places = [(g, pos) for g in losers] + places
        alive = winners
    places = [(alive[0], 1)] + places
    start = len(seeds) + 1
    return places + [(g, start + i) for i, g in enumerate(rest)]
