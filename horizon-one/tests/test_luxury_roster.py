import copy, tempfile, unittest
from horizon import luxury as core
from horizon.feeds import Book,Contract

def quote(t,mid,depth=1000):
    return Book([(round(mid-.005,6),depth)],[(round(mid+.005,6),depth)],t,0,t)
def feature(t,c,prior):
    return dict(minute=int((t-c.start)//60),minute_event=t,prior_mid=prior,predictions={})
def step(s,c,t,mid,prior,depth=1000,events=None):
    b=quote(t,mid,depth)
    core.tick(s,[(c,b,feature(t,c,prior))],{c.slug:b},t,[] if events is None else events)
class RosterTest(unittest.TestCase):
    def test_old_ledger_migrates_additively_and_idempotently(self):
        s=core.init();s["engines"].pop(core.SCALED_NAME)
        e=s["engines"]["Echo Original"];h=s["engines"]["Consensus High"]
        e["cash"]=986.;e["realized"]=-14.;h["cash"]=1020.;h["realized"]=20.
        s["strategy_revision"]=core.REVISION
        old=copy.deepcopy(s["engines"])
        core.migrate_echo(s)
        for name,v in old.items():self.assertEqual(s["engines"][name],v)
        self.assertEqual(s["engines"][core.SCALED_NAME]["cash"],1000)
        s["engines"][core.SCALED_NAME]["cash"]=1010
        core.migrate_echo(s);self.assertEqual(s["engines"][core.SCALED_NAME]["cash"],1010)
        with tempfile.TemporaryDirectory() as d:
            store=core.Store(d+"/db",None);store.load();store.save(s);self.assertEqual(store.load(),s);store.close()
    def test_retires_entries_and_keeps_settlement(self):
        s=core.init();s["strategy_revision"]=core.REVISION
        c=Contract("q",2700,3600,100,True)
        for name in core.RETIRED_MODELS:
            v=s["engines"][name];v["pending"]={"at":3180,"legs":[]}
            p=core.position(c,"UP",10,8,.10,3180,None,"legacy")
            v["positions"].append(p);v["cash"]-=p["cost"]
        step(s,c,3240,.83,.79)
        for name in core.RETIRED_MODELS:
            v=s["engines"][name];self.assertEqual(v["mode"],"retired");self.assertIsNone(v["pending"]);self.assertEqual(len(v["positions"]),1)
        core.resolve(s,c,1,3601,[])
        for name in core.RETIRED_MODELS:
            v=s["engines"][name];self.assertFalse(v["positions"]);self.assertAlmostEqual(v["realized"],1.9)
    def test_scaled_matches_low_and_sizes_both_sides(self):
        for mid,prior,side in ((.83,.79,"UP"),(.17,.21,"DOWN"),(.85,.81,"UP"),(.88,.84,"UP")):
            s=core.init();c=Contract("q",2700,3600,100,True)
            events=[]
            archived={"engines":{"Consensus":core.new_account()},"strategy_revision":core.REVISION}
            for t in (3180,3240):
                step(s,c,t,mid,prior,events=events)
                b=quote(t,mid);core._strategy_tick(archived,[(c,b,feature(t,c,prior))],{c.slug:b},t,[],retired_models=frozenset())
            scaled=s["engines"][core.SCALED_NAME];low=archived["engines"]["Consensus"]
            a,b=scaled["positions"][0],low["positions"][0]
            self.assertEqual(a["side"],side);self.assertEqual(a["at"],b["at"]);self.assertEqual(a["price"],b["price"])
            self.assertGreater(a["qty"],b["qty"]);self.assertLessEqual(a["cost"],70)
            self.assertEqual(a["execution_policy"],core.SCALED_POLICY)
            self.assertEqual(scaled["execution_match"]["attempts"],1)
            self.assertAlmostEqual(scaled["cash"]+a["cost"],1000)
            self.assertFalse(s["engines"]["Consensus High"]["positions"])
    def test_sizing_caps_and_original_limit(self):
        v=core.new_account()
        for price,expected in ((.84,70),(.85,50),(.87,50),(.88,30)):
            self.assertAlmostEqual(core.entry_budget(core.SCALED_NAME,v,price),expected)
        v["cash"]=920;v["equity"]=920;self.assertAlmostEqual(core.entry_budget(core.SCALED_NAME,v,.83),18.4)
        s=core.init();c=Contract("q",2700,3600,100,True)
        step(s,c,3180,.83,.79,40);step(s,c,3240,.83,.79,40)
        self.assertEqual(s["engines"][core.SCALED_NAME]["positions"][0]["qty"],10)
        s=core.init();step(s,c,3180,.83,.79);step(s,c,3240,.84,.79)
        self.assertFalse(s["engines"][core.SCALED_NAME]["positions"])

