import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import observer as O
import observer_career as C
import observer_calendar as cal


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.w = NS(live=NS(world_id='dunes', cursor=dict(year=2028, week=21, phase='week'),
                            schedule=[], editions={}), a=None, tours=lambda: {})
        self.entry = dict(event_id='open', event_week=[2028, 26], name='Open', status='offered')
        self.d = dict(id='d', kind='invitation', deadline=[2028, 22], text='Alternate #20',
                      options=['standby', 'decline'], payload=self.entry)
        self.v = dict(entries=[self.entry], pending=[self.d], resolved=[], version=1)

    def test_alternate_cannot_accept_directly(self):
        html = C.decisions_card(self.w, self.v)
        self.assertIn('Join alternate list', html)
        self.assertNotIn('>Accept<', html)
        self.assertIn('Decision due', cal.period_strip(self.v, 2028, 21))
        self.assertIn('Awaiting your decision', cal.period_strip(self.v, 2028, 25))
        self.v.update(pending=[], resolved=[dict(self.d, status='resolved', resolved=dict(text='standby'))])
        self.assertIn('Answer saved', cal.period_strip(self.v, 2028, 25))
        self.entry.update(status='entered', status_text='Entered')
        self.assertEqual(cal.offer_status(self.v, self.entry), 'Entered')

    def test_completed_week_overrides_plan(self):
        self.v.update(recaps=[dict(year=2028, weeks=[dict(week=21, activity='play',
                       events=[dict(id='a', name='A & B')])])],
                      blocks=[dict(block=[2028,21], weeks=[dict(week=21,text='Rest')])])
        html = cal.period_strip(self.v, 2028, 21)
        self.assertIn('Completed · Play', html)
        self.assertIn('A &amp; B', html)
        self.assertNotIn('Rest', html)

    def test_default_period_and_all_weeks(self):
        self.assertIn('aria-current="page">Now · 21–24', cal.calendar(self.w, {})[1])
        self.assertIn('aria-current="page">All weeks', cal.calendar(self.w, {'period':['0']})[1])

    def test_history_does_not_invent_overall_winner(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE editions(eid,event_id,series,name,week,tour,tier,category,winner,year);
            CREATE TABLE sites(eid,site,city);
            INSERT INTO editions VALUES (1,'a','a','Open',3,'x',0,'open',7,2027),
              (2,'b','b','Qualifiers',4,'x',3,'qualifier',8,2027);
            INSERT INTO sites VALUES (1,1,'Paris'),(2,1,'Rome'),(2,2,'Milan');
        """)
        archive = NS(index=NS(db=db, upto=lambda col: ' AND '+col+'<=2027'))
        a,b = cal.archive_rows(archive, 2027)
        self.assertEqual(a['winner'], 7)
        self.assertIsNone(b['winner'])
        self.assertEqual(b['city'], '2 sites')
        self.assertEqual(list(cal.archive_rows(archive, 2028)), [])
