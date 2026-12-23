import unittest
from horizon import v5_policy as p
from test_v5 import state,feature,fixture
from test_multihorizon_v0611 import T

class V503Sizing(unittest.TestCase):
    def test_no_exploration_ceiling_and_weak_edge_stays_small(self):
        for side in ("UP","DOWN"):
            s=state();s.update(equity=960.,cash=960.,peak=960.)
            f=feature(side);b=fixture(T,None,side)["Polymarket US"]
            x,_=p.candidate(f,b,side,s,"m",.0695,.5,False)
            self.assertIsNotNone(x);self.assertGreater(x["reserve"],6)
            self.assertLessEqual(x["reserve"],96)
            self.assertEqual(p.target(.85,.5,.01,960,False,.5),p.target(.85,.5,.01,960,True,.5))
            self.assertGreater(p.target(.85,.5,.01,960,False,.5),p.target(.56,.5,.01,960,False,.5))
            self.assertLess(p.target(.85,.5,.01,960,False,.25),p.target(.85,.5,.01,960,False,.5))
            self.assertEqual(p.target(.50,.55,.01,960,False,.5),0)
    def test_shared_budget_includes_pending_and_existing(self):
        s=state();s["v5_positions"]["hour"]={"cost":60};s["v5_marks"]["hour"]=65
        s["v5_pending"]["other"]={"action":"BUY","reserve":25}
        x,_=p.candidate(feature(),fixture(T,None,"UP")["Polymarket US"],"UP",s,"short",.0695,1.,False)
        self.assertIsNotNone(x);self.assertLessEqual(x["reserve"],10)
        self.assertLessEqual(p.exposure(s)+x["reserve"],100)

