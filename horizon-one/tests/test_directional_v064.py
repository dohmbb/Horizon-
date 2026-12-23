import unittest
from horizon.model import (market_anchored_probability, entry_analysis, exit_analysis,
                           PAPER_EXPOSURE_CAP, PAPER_WINDOW_LOSS_CAP)
from horizon.feeds import Book

class DirectionalRisk(unittest.TestCase):
    t=1797736420.
    def book(self,bid,ask):
        return Book([(bid,10000)],[(ask,10000)],self.t,.1)
    def test_observed_recovery_overvaluation_and_mirror(self):
        # Recorded production raw/model-market snapshot; illustrative one-cent
        # spread around the reported .095 midpoint (not a production replay).
        raw, market=.3271188794030198,.095
        p,weight=market_anchored_probability(raw,market,.6)
        q,other_weight=market_anchored_probability(1-raw,1-market,-.6)
        self.assertAlmostEqual(p+q,1)
        self.assertEqual(weight,other_weight)
        self.assertLess(p,.15)
        self.assertIsNone(entry_analysis(dict(p_up=p,margin=.020128),self.book(.09,.10),1000,1000)[0])
        self.assertIsNone(entry_analysis(dict(p_up=q,margin=.020128),self.book(.90,.91),1000,1000)[0])
    def test_real_edges_qualify_on_both_sides(self):
        p,w=market_anchored_probability(.85,.35,1.2)
        q,w2=market_anchored_probability(.15,.65,-1.2)
        a=entry_analysis(dict(p_up=p,margin=.018),self.book(.34,.36),1000,1000)[0]
        b=entry_analysis(dict(p_up=q,margin=.018),self.book(.64,.66),1000,1000)[0]
        self.assertEqual((a[1],b[1]),("UP","DOWN"))
        self.assertEqual(a[2],b[2]); self.assertAlmostEqual(a[0],b[0])
    def test_reversal_not_completely_disabled(self):
        weak,w=market_anchored_probability(.8,.15,-1.)
        strong,v=market_anchored_probability(.8,.15,1.5)
        self.assertGreater(strong,weak)
        self.assertGreater(v,w)
        self.assertIsNotNone(entry_analysis(dict(p_up=strong,margin=.018),self.book(.14,.16),1000,1000)[0])
    def test_window_risk_caps_reentries(self):
        f=dict(p_up=.8,margin=.018,window_risk_remaining=3)
        a,d=entry_analysis(f,self.book(.49,.50),1000,1000)
        self.assertEqual(d["UP"]["budget"],3)
        self.assertLess(a[2],7)
        self.assertIsNone(entry_analysis({**f,"window_risk_remaining":0},self.book(.49,.50),1000,1000)[0])
        self.assertEqual(PAPER_EXPOSURE_CAP,.04); self.assertEqual(PAPER_WINDOW_LOSS_CAP,.05)
    def test_cheap_contract_risk_exit_and_mirror(self):
        # Approximate recorded position: 104 shares, cost $17.72. The
        # revised forecast and market both deteriorate, so no stale thesis veto.
        p=dict(side="UP",qty=104,cost=17.72,opened=self.t-540,
               entry_probability=.28377,entry_market_probability=.155)
        f=dict(p_up=.13,market=.095,tau=2779)
        n,why,limit,d=exit_analysis(f,self.book(.09,.10),p,self.t)
        self.assertEqual(n,104);self.assertTrue(d["thesis_invalidated"])
        n2,why2,limit2,d2=exit_analysis(dict(p_up=.87,market=.905,tau=2779),self.book(.90,.91),{**p,"side":"DOWN"},self.t)
        self.assertEqual(n2,n);self.assertAlmostEqual(limit,limit2)
        self.assertIsNone(exit_analysis(dict(p_up=.27,market=.095,tau=2779),self.book(.09,.10),p,self.t)[0])
    def test_meaningful_peak_protection_not_penny_scalping(self):
        p=dict(side="UP",qty=100,cost=45,opened=self.t-200,peak_net=.63)
        f=dict(p_up=.8,market=.56,tau=900)
        n,reason,_,d=exit_analysis(f,self.book(.55,.57),p,self.t)
        self.assertEqual(n,100);self.assertTrue(d["profit_trailing"])
        self.assertIn("peak profit",reason)
        self.assertIsNone(exit_analysis(f,self.book(.55,.57),{**p,"peak_net":.56},self.t)[0])

