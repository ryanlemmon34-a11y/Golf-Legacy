"""Career home keeps day-to-day actions separate from reference material."""
from types import SimpleNamespace as NS
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import observer
import observer_career as UI


class Today(unittest.TestCase):
    def setUp(self):
        self.v = dict(status='active', version=3, pending=[], blocks=[], date=[2028,21], plannable=[[2028,21]],
                      golfer=dict(id=1,name='A & B',tour='College',country='USA',age=19,overall=51,status='amateur',
                                  fatigue=.28,spendable=4700))
        self.w = NS(live=NS(career=self.v,world_id='dunes',cursor=dict(year=2028,week=21,phase='week')))

    def page(self):
        return UI.career_page(self.w,{})[1]

    def test_unsaved_then_ready(self):
        html = self.page()
        self.assertIn('Build my plan',html)
        self.assertIn('28% fatigue · affects play',html)
        self.assertIn('A &amp; B',html)
        for text in ['Recent decisions','Your goals','Staff search preferences','Your next period','No recorded period yet']:
            self.assertNotIn(text,html)
        self.v['blocks'] = [dict(block=[2028,21],weeks=[dict(week=i,text='Rest') for i in range(21,25)])]
        html = self.page()
        self.assertNotIn('Build my plan',html)
        self.assertIn('Advance to end of week 24',html)
        self.assertEqual(html.count('>Rest</span>'),4)

    def test_first_deadline_and_conflicts_visible_before_secondary_choices(self):
        offer = dict(id='offer',kind='invitation',options=['standby','decline'],deadline=[2028,21],text='Offer',
                     payload=dict(name='Open',role='alternate',order=5,event_week=[2028,26],event_id='op',
                                  cost_estimate=630,conflicts=[dict(text='Clash <A>')]))
        self.v['pending']=[dict(id='plan',kind='plan',deadline=[2028,22],payload=dict(block=[2028,21]),text='Plan'),offer]
        html = self.page()
        self.assertLess(html.index('Join alternate list'),html.index('Open the planner'))
        for label in ['Alternate #5','$630','Clash &lt;A&gt;','Before week 21','<details><summary>Plan weeks']:
            self.assertIn(label,html)
        self.assertNotIn('action="/career/advance"',html)
