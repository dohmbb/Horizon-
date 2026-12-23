import unittest, tempfile, os, json
from urllib.error import HTTPError
from horizon.v6_execution_fit import fit,screen,quotes
from horizon.v6_model import NAMES
from horizon.v6_engine import EngineV6
from horizon.feeds import Book,Contract
from horizon.recovery import FeedRecovery
from horizon.v6_bootstrap import enrich_quotes
from horizon.engine import Engine
from dataclasses import asdict

class ExecutionResearch(unittest.TestCase):
    def rows(self,n=40):
        rows=[]
        for i in range(n):
            t=3600*i; y=i%2
            f=dict(market=.5,experts={k:.9 if y else .1 for k in NAMES},tau=1800,entry_quotes={"UP":[.51,100],"DOWN":[.51,100]})
            rows.append((str(i),t,f,y,t+100))
        return rows
    def test_training_then_holdout_and_one_quote_per_hour(self):
        rows=self.rows(); x=fit(rows)
        self.assertIsNotNone(x["selected_blend"])
        self.assertEqual(x["contracts"],40)
        self.assertEqual(x["holdout"]["entries"],12)
        self.assertEqual(x,fit(rows+rows))
    def test_negative_holdout_does_not_promote(self):
        rows=self.rows()
        bad=[(s,t,f,1-y if i>=28 else y,a) for i,(s,t,f,y,a) in enumerate(rows)]
        self.assertIsNone(fit(bad)["selected_blend"])
    def test_fees_and_depth_and_late_coverage(self):
        t=3600;f=dict(market=.5,experts={k:.52 for k in NAMES},tau=1800,entry_quotes={"UP":[.51,100]})
        self.assertEqual(screen([(t,f,1,t+200)],1),(0.,False))
        f["experts"]={k:.95 for k in NAMES};f["entry_quotes"]={"UP":[.51,3]}
        self.assertEqual(screen([(t,f,1,t+200)],1),(0.,False))
        f["entry_quotes"]={"UP":[.51,100]};f["tau"]=20
        self.assertEqual(screen([(t,f,1,t+200)],1),(0.,False))
    def test_exact_timestamp_enrichment_preserves_original(self):
        with tempfile.TemporaryDirectory() as d:
            p=os.path.join(d,"old");old=Engine(p);new=EngineV6(os.path.join(d,"new"))
            t=1200;c=Contract("h",0,3600,50000,True)
            b=Book([(.48,100)],[(.51,100)],t,0,t,"stream")
            old.db.execute("INSERT INTO contracts VALUES(?,?,?)",(c.slug,json.dumps(asdict(c)),1))
            old.db.execute("INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",(t,c.slug,json.dumps({"books":{"Polymarket US":asdict(b)}})))
            old.db.commit();old.db.close()
            f={"market":.495,"immutable":"test"}
            new.db.execute("INSERT INTO v5_predictions VALUES(?,?,?,?,?,?,?,?,?,?)",(c.slug,20,t,3600,.5,.495,.5,json.dumps(f),1,3700))
            new.db.commit()
            self.assertEqual(enrich_quotes(p,new),1)
            got=json.loads(new.db.execute("SELECT data FROM v5_predictions").fetchone()[0])
            self.assertEqual(got["immutable"],"test");self.assertEqual(got["entry_quotes"]["DOWN"],[.52,100])
            self.assertEqual(enrich_quotes(p,new),0);self.assertEqual(new.state()["cash"],1000)
            new.db.close()
    def test_stale_rest_does_not_replace_newer_snapshot_and_retry_after(self):
        r=FeedRecovery(None,None,start=False)
        c=Contract("x",0,3600,1,True);r.set_contract(c)
        a=Book([(.4,100)],[(.6,100)],101,0,101,"rest",0)
        b=Book([(.4,100)],[(.6,100)],102,0,100,"rest",0)
        r.record("Polymarket US",c,a);r.record("Polymarket US",c,b)
        self.assertIs(r.books["Polymarket US"],a)
        self.assertEqual(r.retry_delay(HTTPError("https://example.com",429,"",{"Retry-After":"12"},None),100,1),12)

