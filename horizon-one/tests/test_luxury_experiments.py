import copy,unittest
from horizon import luxury as core
from horizon import luxury_experiments as exp
from horizon.feeds import Book,Contract
from horizon.live_intents import SELECTABLE

class ExperimentTest(unittest.TestCase):
    def step(self,s,c,t,mid,prior,events=None,depth=1000):
        b=Book([(round(mid-.005,6),depth)],[(round(mid+.005,6),depth)],t,0,t)
        f=dict(minute=int((t-c.start)//60),minute_event=t,prior_mid=prior,predictions={})
        core.tick(s,[(c,b,f)],{c.slug:b},t,[] if events is None else events)
    def test_migration_and_no_live_access(self):
        s=core.init()
        for n in exp.NAMES:s["engines"].pop(n)
        s["engines"]["Dislocation"]["cash"]=1017.84
        old=copy.deepcopy(s["engines"])
        core.migrate_echo(s)
        for k,v in old.items():self.assertEqual(v,s["engines"][k])
        for n in exp.NAMES:
            self.assertEqual(s["engines"][n]["cash"],1000)
            self.assertNotIn(n,SELECTABLE)
        core.migrate_echo(s)
        self.assertEqual(s["engines"]["Dislocation"]["cash"],1017.84)
    def test_dip_both_sides_and_protection(self):
        for mid,prior,side in ((.75,.80,"UP"),(.25,.20,"DOWN")):
            s=core.init();c=Contract("hour",0,3600,100,True)
            v=s["engines"]["Dip Buyer Plus"]
            self.step(s,c,900,mid,prior)
            self.assertTrue(v["pending"])
            self.step(s,c,960,mid,prior)
            self.assertEqual(v["positions"][0]["side"],side)
            self.assertLessEqual(v["positions"][0]["cost"],25.)
            self.assertGreaterEqual(v["positions"][0]["cost"],10.)
            e=[];self.step(s,c,990,.99 if side=="UP" else .01,prior,e)
            self.assertFalse(v["positions"]);self.assertGreater(v["realized"],0)
            self.assertEqual(e[0][1]["reason"],"Executable profit protection")
            self.assertEqual(len(s["engines"]["Dislocation"]["positions"]),1)
    def test_ultra_risk_and_miss(self):
        s=core.init();c=Contract("short",0,900,100,True)
        v=s["engines"]["Ultra Balanced"]
        self.step(s,c,300,.83,.79);self.step(s,c,360,.84,.79)
        self.assertFalse(v["positions"])
        self.assertEqual(v["misses"],1)
        self.assertIn(c.slug,v["missed_limit_shadow"])
        core.resolve(s,c,1,901,[])
        self.assertEqual(v["cash"],1000)
        self.assertEqual(v["missed_limit_results"]["count"],1)
        self.assertGreater(v["missed_limit_results"]["net"],0)
    def test_risk_amount_decreases_at_expensive_price(self):
        v=core.new_account();v["equity"]=1000
        self.assertLess(exp.budget(v,.94,1),exp.budget(v,.75,1))
        self.assertLessEqual(exp.budget(v,.5,1),25.)
    def test_no_proxy_no_reversal_adaptive_orders(self):
        s=core.init();c=Contract("short",0,900,100,True)
        self.step(s,c,300,.6,.7);self.step(s,c,360,.6,.7)
        for name in ("Reversal","Adaptive"):
            self.assertFalse(s["engines"][name]["positions"])
            self.assertIsNone(s["engines"][name]["pending"])

    def test_reversal_and_adaptive_causal_proxy_entries(self):
        for name,mid,prior,z in (("Reversal",.60,.66,.2),("Adaptive",.60,.54,1.2)):
            s=core.init();c=Contract("short",0,900,100,True)
            for t in (300,360):
                b=Book([(mid-.005,1000)],[(mid+.005,1000)],t,0,t)
                f=dict(minute=t//60,minute_event=t,prior_mid=prior,predictions={},spot=101,vol_returns=5,fair=.95,z=z)
                core.tick(s,[(c,b,f)],{c.slug:b},t,[])
            v=s["engines"][name]
            self.assertEqual(len(v["positions"]),1)
            self.assertIsNone(v["positions"][0]["prob"])
            self.assertGreater(v["positions"][0]["research_probability_proxy"],.60)
            core.resolve(s,c,1,901,[])
            self.assertEqual(exp.health(v)["proxy_sample"],1)
            self.assertGreater(v["realized"],0)
