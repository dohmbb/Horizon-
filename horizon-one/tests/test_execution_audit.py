import unittest,tempfile,os
from unittest.mock import patch
from horizon.engine import Engine,FORECAST_VERSION
from horizon.feeds import Book,Contract
from horizon.model import entry,sweep_details
from horizon.stream import parse_message
from datetime import datetime,timezone
class ExecutionAudit(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.e=Engine(os.path.join(self.tmp.name,"test.db"))
        self.t=1800000000.;self.c=Contract("btc-updown-1h-test",self.t-100,self.t+3500,50000,True)
        self.e.db.executemany("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",[
            (f"prior-{i}",11,self.t-60*86400+i*86400,FORECAST_VERSION,.8,.395,.8,1) for i in range(60)
        ])
        self.e.db.commit()
    def tearDown(self):self.e.db.close();self.tmp.cleanup()
    def books(self,t,pm=None):
        return {"Coinbase":Book([(50020,5)],[(50022,5)],t,.1),"Kraken":Book([(50021,5)],[(50023,5)],t,.1),"Polymarket US":pm or Book([(.39,1000)],[(.4,1000)],t,.1,t,"stream")}
    def feat(self,p=.8):
        return dict(p_up=p,margin=.055,spot=50021.,disagreement=.00002,raw=p,market=.395,regime="normal",tau=3500)
    def test_cache_hit_blocks_signal_and_fill(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            b=Book([(.39,1000)],[(.4,1000)],self.t+3,.1,self.t+3,"rest",18)
            self.e.step(self.t+3,self.c,self.books(self.t+3,b))
            self.assertIsNone(self.e.state()["position"])
    def test_fill_has_matching_intent_and_exact_legs(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            for t in (self.t,self.t+3):self.e.step(t,self.c,self.books(t))
        import json
        events=list(self.e.db.execute("SELECT intent_id,event,data FROM order_events ORDER BY id"))
        self.assertEqual(len(events),2);self.assertEqual(events[0][0],events[1][0]);self.assertEqual(events[1][1],"FILLED")
        d=json.loads(events[1][2]);self.assertGreater(d["execution_ts"],d["intent"]["ts"])
        self.assertEqual(sum(x["qty"] for x in d["legs"]),d["qty"])
        self.assertAlmostEqual(sum(x["price"]*x["qty"] for x in d["legs"]),d["gross"])
        self.assertAlmostEqual(sum(x["fee"] for x in d["legs"]),d["fee"])
        self.assertAlmostEqual(self.e.state()["cash"]+d["gross"]+d["fee"],1000)
    def test_unfilled_intent_expiration_is_recorded(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            self.e.step(self.t+16,self.c,{})
        self.assertIsNone(self.e.state()["pending"])
        self.assertEqual(self.e.dashboard()["order_outcomes"],{"INTENT":1,"CANCEL":1})
    def test_consumed_depth_not_reused(self):
        s=self.e.state();pm=self.books(self.t)["Polymarket US"]
        self.e.execution_book(s,self.c,pm)
        self.e.consume(s,"UP","BUY",[{"price":.4,"qty":250}])
        later=self.e.execution_book(s,self.c,self.books(self.t+3)["Polymarket US"])
        self.assertEqual(later.asks,[])
        deeper=Book([(.39,1000)],[(.4,1200)],self.t+6,.1,self.t+6)
        self.assertEqual(self.e.execution_book(s,self.c,deeper).asks,[(.4,200)])
    def test_budget_shrinks_when_depth_cost_rises(self):
        b=Book([(.19,1000)],[(.20,20),(.60,1000)],self.t,.1,self.t)
        result=entry(self.feat(),b,1000,1000)
        self.assertIsNotNone(result)
        net,side,n,lower=result
        self.assertEqual(side,"UP")
        _,gross,fee,_=sweep_details(b.asks,n)
        self.assertLessEqual(gross+fee,40)
        self.assertGreaterEqual(net,.01)
    def test_stream_only_actual_correct_contract_book(self):
        ts=datetime.fromtimestamp(self.t,timezone.utc).isoformat()
        m={"marketData":{"marketSlug":self.c.slug,"state":"MARKET_STATE_OPEN","transactTime":ts,"bids":[{"px":{"value":"0.40"},"qty":"100"}],"offers":[{"px":{"value":"0.41"},"qty":"100"}]}}
        b=parse_message(m,self.c,self.t+.2)
        self.assertEqual(b.source,"stream");self.assertTrue(b.fresh(self.t+.3))
        self.assertIsNone(parse_message({"heartbeat":{}},self.c,self.t+1))
        self.assertIsNone(parse_message(m,Contract("other",self.t-100,self.t+3600,50000,True),self.t+.2))
        m["marketData"]["state"]="MARKET_STATE_HALTED"
        with self.assertRaises(ValueError):parse_message(m,self.c,self.t+.2)
    def test_regressed_stream_timestamp_no_fill(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            self.e.step(self.t+3,self.c,self.books(self.t+3,Book([(.39,1000)],[(.4,1000)],self.t+3,.1,self.t-1,"stream")))
        self.assertIsNone(self.e.state()["position"])
        self.assertIn("Regressed",self.e.state()["errors"]["Polymarket US"])
if __name__=="__main__":unittest.main()



class RecoveryExecutionAudit(ExecutionAudit):
    def test_rest_same_exchange_event_cannot_fill_pending(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            self.assertIsNotNone(self.e.state()["pending"])
            same=Book([(.39,1000)],[(.4,1000)],self.t+3,.1,self.t,"rest",0)
            self.e.step(self.t+3,self.c,self.books(self.t+3,same))
            self.assertIsNone(self.e.state()["position"])
            newer=Book([(.39,1000)],[(.4,1000)],self.t+4,.1,self.t+4,"rest",0)
            self.e.step(self.t+4,self.c,self.books(self.t+4,newer))
            self.assertIsNotNone(self.e.state()["position"])

