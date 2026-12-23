import tempfile,unittest
from unittest.mock import patch
from horizon import luxury as core,luxury_forward as fw
from horizon.feeds import Contract,Book

def market(t,mid=.85):
    c=Contract("test-forward",0,900,100.,True)
    b=Book([(mid-.005,1000)],[(mid+.005,1000)],t,0,t)
    f=dict(minute=t//60,minute_event=t,prior_mid=.80,predictions={})
    return c,b,f

class ForwardTest(unittest.TestCase):
    def test_isolated_equal_start_and_settlement(self):
        s=core.init();s["engines"]["Consensus Ultra"]["cash"]=1234.
        before=core.snapshot();events=[]
        for t in (240,300):
            c,b,f=market(t)
            fw.tick(s,[(c,b,f)],{c.slug:b},t,events)
        self.assertEqual(s["engines"]["Consensus Ultra"]["cash"],1234.)
        self.assertEqual(set(s["engines"]),set(core.NAMES))
        control,confirmation,adaptive=fw.accounts(s)
        for v in (control,confirmation,adaptive):
            self.assertEqual(len(v["positions"]),1)
            self.assertAlmostEqual(v["cash"]+v["positions"][0]["cost"],1000.)
            self.assertLessEqual(v["positions"][0]["cost"],100.)
        self.assertGreater(confirmation["positions"][0]["cost"],control["positions"][0]["cost"])
        self.assertLess(adaptive["positions"][0]["cost"],control["positions"][0]["cost"])
        fw.resolve(s,c,1,1200,events);self.assertEqual(len(events),3)
        self.assertEqual(len({k for k,_ in events}),3)
        fw.resolve(s,c,1,1201,events);self.assertEqual(len(events),3)
        for v in fw.accounts(s):
            self.assertFalse(v["positions"]);self.assertEqual(v["wins"],1)
            self.assertAlmostEqual(v["cash"],1000+v["realized"])
        self.assertEqual(s["ultra_forward"]["started"],240)
        with tempfile.TemporaryDirectory() as root:
            store=core.Store(root+"/test",None);store.load();store.save(s,closed=events)
            self.assertEqual(store.load()["ultra_forward"],s["ultra_forward"]);store.close()
    def test_adaptive_no_future_outcomes(self):
        v=core.new_account();core.mark(v,{},240);c,b,f=market(240)
        leg={"limit":.86};budget=fw.adaptive_budget(v,b,leg,240)
        v["trades"]=[dict(reason="Official settlement",closed=241,price=.85,net=10)]*100
        self.assertEqual(fw.adaptive_budget(v,b,leg,240),budget)
        v["trades"]=[dict(reason="Official settlement",closed=239,price=.85,net=10)]*100
        self.assertGreater(fw.adaptive_budget(v,b,leg,240),budget)
    def test_fault_does_not_change_main_or_other_lanes(self):
        s=core.init();events=[];c,b,f=market(240)
        original=fw.POLICIES["confirmation"]
        with patch.dict(fw.POLICIES,{"confirmation":lambda *args: (_ for _ in ()).throw(ValueError("test"))}):
            fw.tick(s,[(c,b,f)],{c.slug:b},240,events)
            c,b,f=market(300);fw.tick(s,[(c,b,f)],{c.slug:b},300,events)
        self.assertEqual(s["ultra_forward"]["lanes"]["confirmation"]["forward_fault"],"ValueError")
        self.assertEqual(len(s["ultra_forward"]["lanes"]["control"]["positions"]),1)
        self.assertEqual(s["engines"]["Consensus Ultra"]["cash"],1000.)

