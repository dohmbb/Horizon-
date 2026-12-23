import tempfile, os, unittest
from unittest.mock import patch
from horizon.model import entry_analysis, HOURLY_RESEARCH_EXPOSURE_CAP
from horizon.engine import Engine
from horizon.feeds import Contract
from test_multihorizon_v0611 import T, books

class HourlyResearchEntry(unittest.TestCase):
    def feature(self, side='UP', **kw):
        f=dict(p_up=.55,raw=.575,market=.49,margin=.04,contract_seconds=3600,tau=2400,
               regime='normal',disagreement=.0001,model_weight=.60,
               stress_probability_up=.565,stress_probability_down=.415,spot=50000)
        if side=='DOWN':
            f.update(p_up=.45,raw=.425,market=.51,stress_probability_up=.415,stress_probability_down=.565)
        f.update(kw)
        return f
    def book(self, t=T, side='UP'):
        b=books(t,50000,.48,.50)['Polymarket US']
        return b if side=='UP' else b.opposite()

    def test_near_miss_qualifies_symmetrically_with_small_risk(self):
        for side in ('UP','DOWN'):
            f=self.feature(side)
            e,d=entry_analysis(f,self.book(side=side),1000,1000)
            self.assertEqual(e[1],side)
            self.assertEqual(d[side]['entry_tier'],'hourly_research')
            self.assertLess(d[side]['conservative_net_edge'],.01)
            self.assertGreaterEqual(e[0],.005)
            self.assertLessEqual(d[side]['budget'],1000*HOURLY_RESEARCH_EXPOSURE_CAP)
            self.assertLess(d[side]['kelly_fraction'],.20)

    def test_no_edge_or_unsafe_context_never_uses_research(self):
        for override in (dict(p_up=.51),dict(tau=600),dict(regime='high volatility'),
                         dict(model_weight=.12),dict(disagreement=.002),
                         dict(stress_probability_up=.50),dict(stress_probability_up=None),
                         dict(raw=.52),dict(contract_seconds=900)):
            f=self.feature(**override)
            e,d=entry_analysis(f,self.book(),1000,1000)
            self.assertIsNone(e,override)
            self.assertEqual(d['UP']['entry_tier'],'conservative')

    def test_conservative_strong_signal_keeps_original_risk(self):
        e,d=entry_analysis(self.feature(p_up=.80,raw=.82,stress_probability_up=.80),self.book(),1000,1000)
        self.assertEqual(d['UP']['entry_tier'],'conservative')
        self.assertEqual(d['UP']['exposure_cap'],.04)
        self.assertEqual(d['UP']['required_edge'],.01)
        self.assertIsNone(entry_analysis(self.feature(window_risk_remaining=0),self.book(),1000,1000)[0])

    def test_confirmed_paper_entry_and_later_execution(self):
        for side in ('UP','DOWN'):
            with tempfile.TemporaryDirectory() as d:
                e=Engine(os.path.join(d,'paper.db'),market_duration=3600)
                c=Contract('hour',T-1200,T+2400,50000,True)
                self.assertFalse(e.enable_swing)
                with patch('horizon.engine.feature_vector',side_effect=lambda *a:self.feature(side)):
                    for offset in range(0,19,3):
                        b=books(T+offset,50000,.48,.50); b['Polymarket US']=self.book(T+offset,side)
                        e.step(T+offset,c,b)
                        if offset<15:self.assertIsNone(e.state()['pending'])
                    p=e.state()['position']
                    self.assertIsNotNone(p)
                    self.assertEqual(p['strategy'],'settlement')
                    self.assertEqual(p['side'],side)
                    self.assertLessEqual(p['cost'],15)
                e.db.close()

if __name__=='__main__':unittest.main()

