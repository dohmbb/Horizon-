import copy,json,unittest
from unittest.mock import patch
from horizon import luxury as core
from horizon import luxury_readiness as readiness
from horizon.luxury_dashboard import compact_dashboard
from horizon.luxury_quote_policy import RULES
from horizon.feeds import Book,Contract

def book(t,mid):
    return Book([(mid-.005,400)],[(mid+.005,400)],t,0,t)

class ReadinessTest(unittest.TestCase):
    def test_progress_and_direction(self):
        c=Contract("a",0,900,100,True);t=600
        feature=dict(minute=10,prior_mid=.76,minute_event=t)
        scores=[readiness.quote_progress(RULES["Consensus"],c,book(t,mid),feature)[0] for mid in (.72,.78,.81)]
        self.assertLess(scores[0],scores[1]);self.assertLess(scores[1],scores[2])
        self.assertAlmostEqual(scores[2],1)
        down=readiness.quote_progress(RULES["Consensus"],c,book(t,.19),dict(feature,prior_mid=.24))
        self.assertAlmostEqual(down[0],1);self.assertAlmostEqual(down[2],.815)
    def test_diagnostic_does_not_modify_orders(self):
        state=core.init();control=copy.deepcopy(state)
        c=Contract("a",0,3600,100,True)
        for t in (900,960):
            b=book(t,.75);markets=[(c,b,dict(minute=t//60,minute_event=t,prior_mid=.8,predictions={}))]
            core.tick(state,markets,{"a":b},t,[])
            with patch.object(readiness,"readiness",side_effect=RuntimeError):
                core.tick(control,markets,{"a":b},t,[])
            self.assertEqual(state["engines"]["Dislocation"]["entry_readiness"]["pct"],96 if t==900 else 100)
            a,b=copy.deepcopy(state),copy.deepcopy(control)
            for ledger in (a,b):
                for v in ledger["engines"].values():v.pop("entry_readiness",None)
            self.assertEqual(a,b)
        self.assertTrue(state["engines"]["Dislocation"]["positions"])
    def test_stale_quote_and_paused(self):
        c=Contract("a",2700,3600,100,True)
        v=core.new_account();v.update(equity=1000,equity_verified=True)
        def score(t):
            return readiness.readiness("Consensus",v,[(c,book(3300,.82),dict(minute=10,prior_mid=.78,minute_event=3300))],t,
                risk_allowed=core.risk_allowed,entry_budget=core.entry_budget,ultra_budget=lambda *a:20)
        self.assertGreater(score(3300)["pct"],80)
        self.assertEqual(score(3330)["pct"],0)
        v["equity"]=800
        self.assertEqual(score(3300)["state"],"paused")
    def test_dashboard_preserves_history_and_omits_raw_audit(self):
        state=core.init();v=state["engines"]["Echo Original"]
        v["history"]=[[i,float(i)] for i in range(100)]
        v["trades"]=[dict(net=i) for i in range(30)]
        v["execution_match"]={"runner":{"attempts":9,"pending":[{"sample":1}],"recent":[{"raw":"x"*30000}],"match_pct":75}}
        v["entry_diagnostics"]={"counts":{"qualified":4},"last":{"reason":"qualified"},"seen":{"x":1}}
        v["ultra_forward"]={"raw":"x"*30000}
        original=copy.deepcopy(state);compact=compact_dashboard(state);model=compact["engines"]["Echo Original"]
        self.assertEqual(state,original);self.assertEqual(model["history"],v["history"])
        self.assertEqual(model["trades"],v["trades"][-12:])
        self.assertEqual(model["execution_match"]["runner"],{"attempts":9,"pending_count":1,"match_pct":75})
        self.assertNotIn("seen",model["entry_diagnostics"]);self.assertNotIn("ultra_forward",model)
        self.assertLess(len(json.dumps(compact)),len(json.dumps(state))/5)

