"""Regression checks for live scoring, club control and v4 career access."""
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from golfsim import tournament as T, development as D
from golfsim.course import ashford_ridge
from golfsim.golfer import uniform_golfer
from golfsim.schedule import NEW_WORLD

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from observer_worlds import unsupported


class LiveGolf(unittest.TestCase):
    def test_current_calendar_can_be_reopened(self):
        save = dict(format_ok=True, same_engine=True, calendar=NEW_WORLD)
        self.assertEqual(unsupported(save), [])
        self.assertTrue(unsupported(dict(save, calendar='v1')))
        self.assertTrue(unsupported(dict(save, same_engine=False)))

    def test_pairs_and_triples_cover_each_player_once(self):
        for n in range(1, 158):
            field = list(range(n))
            totals = {id(g): g for g in field}
            for rd in range(1, 5):
                groups = list(T.tee_groups(field, totals, rd, 2, random.Random(14)))
                self.assertEqual(sorted(g for group in groups for g in group), field)
                self.assertLessEqual(max(map(len, groups)), 3 if rd <= 2 else 2)
                if rd > 2:
                    self.assertEqual(groups[-1][-1], 0)

    def test_interleaved_groups_and_real_time_cut(self):
        field = [uniform_golfer(70, str(i)) for i in range(6)]
        calls = []
        def scripted(pl, hole, i, rng, st, pressure, state, pin):
            calls.append((pl.golfer.name, i, pressure))
            # One player's disaster on 15 moves them well outside the cut.
            strokes = hole.par + (6 if len(calls) == 85 else 0)
            st.score += strokes
            return strokes
        with patch.object(T, 'play_hole', scripted):
            list(T._live_round(field, ashford_ridge(), random.Random(4), T.Conditions(), {}, 1,
                               {id(g): None for g in field}, [None]*18, {id(g): 0 for g in field},
                               1, 3, False, 1.0))
        self.assertEqual([i for _, i, _ in calls[:6]], [0]*6)
        for g in field:
            self.assertEqual([i for name, i, _ in calls if name == g.name], list(range(18)))
        self.assertGreater(calls[84][2], 0)
        self.assertEqual(calls[90][2], 0)
        self.assertGreater(calls[91][2], 0)

    def test_live_contention_and_cut_are_distinct(self):
        f = T.live_pressure
        self.assertGreater(f(-3,-4,None,17,True,1), f(-3,-4,None,6,True,1))
        self.assertEqual(f(5,-4,None,17,True,1), 0)
        self.assertGreater(f(5,-4,5,17,False,1), 0)
        self.assertEqual(f(5,-4,None,17,False,1), 0)
        self.assertEqual(f(0,0,None,0,True,1,True), 0)

    def test_competition_and_specialist_do_not_bypass_potential(self):
        values = []
        for support in (0, 1):
            g = uniform_golfer(60)
            g.ceilings = {key: 73 for key in g.attrs}
            D.develop_week(g, 'train', 25, 'mental')
            self.assertEqual(g.attrs['focus'], 60)
            D.develop_week(g, 'play', 25, rounds=4, mental_coaching=support)
            values.append(g.attrs['focus'] - 60)
            for _ in range(500):
                D.develop_week(g, 'train', 25, 'putting')
            self.assertLessEqual(g.attrs['short_putting'], 73)
        self.assertGreater(values[0], 0)
        self.assertAlmostEqual(values[1], values[0]*1.1)

    def test_rolling_host_does_not_claim_a_single_city(self):
        from golfsim.calendar import WorldCalendar
        calendar = WorldCalendar(2027, version=NEW_WORLD)
        event = calendar.by_id['RG_AUSTRALASIA_01']
        self.assertGreater(len(event.cities), 1)
        for town in event.cities:
            self.assertFalse(event.name.startswith(town.split(',')[0] + ' '))

    def test_putting_transitions_are_continuous(self):
        course = ashford_ridge()
        hole = course.holes[0]
        pl = T.Player(uniform_golfer(75), course, T.Conditions(), None, random.Random(2))
        state = T.HoleState()
        state.press = .8
        for at in (6, 12, 16):
            self.assertAlmostEqual(pl.make_prob(at, hole, state), pl.make_prob(at+1e-7, hole, state), places=5)
            left = pl.leave(at, hole, state, random.Random(42))
            right = pl.leave(at+1e-7, hole, state, random.Random(42))
            self.assertAlmostEqual(left, right, places=5)
