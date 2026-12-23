import unittest,tempfile,os,math
from unittest.mock import patch
from horizon.feeds import Book,Contract,parse_market
from horizon.model import fee,sweep,entry,exit_decision
from horizon.engine import Engine,FORECAST_VERSION
from horizon.replay import replay
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=os.path.join(self.tmp.name,"a.db");self.e=Engine(self.path)
        self.t=1800000000.;self.c=Contract("btc-updown-1h-test",self.t-100,self.t+3500,50000.,True)
        self.seed_skill(11)
    def seed_skill(self,bucket):
        self.e.db.executemany("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",[
            (f"prior-{bucket}-{i}",bucket,self.t-60*86400+i*86400,FORECAST_VERSION,.8,.395,.8,1) for i in range(60)
        ])
        self.e.db.commit()
    def tearDown(self):self.e.db.close();self.tmp.cleanup()
    def books(self,t):
        return {"Coinbase":Book([(50020,5)],[(50022,5)],t,.1),"Kraken":Book([(50021,5)],[(50023,5)],t,.1),"Polymarket US":Book([(.39,1000)],[(.40,1000)],t,.1,t)}
    def feat(self,p=.8):
        return dict(p_up=p,margin=.055,spot=50021.,disagreement=.00002,raw=p,market=.395,regime="normal",tau=3500)
    def fill(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            self.assertIsNone(self.e.state()["position"])
            self.assertIsNotNone(self.e.state()["pending"])
            self.e.step(self.t+3,self.c,self.books(self.t+3))
        self.assertTrue(self.e.state()["position"])
    def test_buy_waits_for_next_book(self):
        self.fill();s=self.e.state();self.assertLessEqual(s["position"]["cost"],40)
        self.assertAlmostEqual(s["cash"]+s["position"]["cost"],1000)
    def test_repeated_seasonal_update_and_fill(self):
        # Exercise the production upsert path, including an existing season row,
        # while preserving the later-book execution requirement.
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            for offset in (0,3,6,9):
                t=self.t+offset
                self.e.step(t,self.c,self.books(t),worker_id="test-worker")
        self.assertIsNotNone(self.e.state()["position"])
        self.assertEqual(self.e.state()["worker_id"],"test-worker")
        self.assertEqual(self.e.db.execute("SELECT n FROM seasonal").fetchone()[0],3)
        self.assertEqual(self.e.db.execute("SELECT count(*) FROM trades WHERE action='BUY'").fetchone()[0],1)
    def test_stale_no_fill(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
            self.e.step(self.t+3,self.c,self.books(self.t-50))
        self.assertIsNone(self.e.state()["position"])
    def test_no_trade_if_weak_edge(self):
        with patch("horizon.engine.feature_vector",return_value=self.feat(.42)):
            # DOWN may be attractive here? midpoint=.395, down=.61; both below cost with margin
            self.e.step(self.t,self.c,self.books(self.t))
        self.assertIsNone(self.e.state()["pending"])
    def test_experimental_entries_continue_when_prior_skill_is_negative(self):
        self.e.db.execute("DELETE FROM model_forecasts")
        self.e.db.executemany("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",[
            (f"losing-{i}",11,self.t-60*86400+i*86400,FORECAST_VERSION,.8,.395,.8,0) for i in range(60)
        ])
        self.e.db.commit()
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
        self.assertEqual(self.e.state()["pending"]["action"],"BUY")
        self.assertLess(self.e.state()["features"]["historical_skill_lcb"],0)
    def test_experimental_entries_do_not_wait_for_prior_settled_forecasts(self):
        self.e.db.execute("DELETE FROM model_forecasts")
        self.e.db.commit()
        with patch("horizon.engine.feature_vector",return_value=self.feat()):
            self.e.step(self.t,self.c,self.books(self.t))
        self.assertEqual(self.e.state()["pending"]["action"],"BUY")
        self.assertEqual(self.e.state()["features"]["historical_samples"],0)
    def test_settle_once_and_restart(self):
        self.fill();p=self.e.state()["position"];self.e.record_settlement(self.c,1,self.c.end+1)
        expected=1000-p["cost"]+p["qty"];self.assertAlmostEqual(self.e.state()["cash"],expected)
        self.e.record_settlement(self.c,1,self.c.end+2);self.e.db.close();self.e=Engine(self.path)
        self.assertAlmostEqual(self.e.state()["cash"],expected)
        with self.assertRaises(ValueError):self.e.record_settlement(self.c,0,self.c.end+3)
    def test_hold_through_red_and_sell_when_forecast_collapses(self):
        self.fill();p=self.e.state()["position"];b=self.books(self.t)["Polymarket US"]
        self.assertIsNone(exit_decision(self.feat(.8),b,p,self.t)[0])
        self.assertIsNotNone(exit_decision(self.feat(.2),b,p,self.t)[0])
    def test_depth_and_fee(self):
        self.assertEqual(sweep([(.5,3)],100)[0],0)
        n,g,f=sweep([(.5,20),(.6,20)],9);self.assertEqual(n,9);self.assertAlmostEqual(g,4.9);self.assertGreater(f,0)
        self.assertEqual(fee(100,.5),1.74)
    def test_complement(self):
        b=self.books(self.t)["Polymarket US"].opposite();self.assertEqual(b.asks[0][0],.61);self.assertEqual(b.bids[0][0],.60)
    def test_warmup_no_trade(self):
        self.e.step(self.t,self.c,self.books(self.t));self.assertIsNone(self.e.state()["pending"])
        self.assertIn("warmup",self.e.state()["health"])
    def test_settle_before_expiry_fails(self):
        with self.assertRaises(ValueError):self.e.record_settlement(self.c,1,self.t)
    def test_replay_empty(self):
        self.e.step(self.t,self.c,self.books(self.t));r=replay(self.path,os.path.join(self.tmp.name,"b.db"));self.assertEqual(r["cash"],1000)
        self.assertEqual(r["source_counts"]["ticks"],1)
        self.assertEqual(r["processed_tick_events"],1)
        self.assertEqual(r["processed_settlement_events"],0)
    def test_wrong_index_rejected(self):
        m={"slug":"btc-updown-1h-test","assetPriceTerms":{"asset":{"symbol":"btc"},"windowStart":"2026-01-01T00:00:00Z","windowEnd":"2026-01-01T01:00:00Z","indexSymbol":"spot"}}
        with self.assertRaisesRegex(ValueError,"index"):parse_market(m,self.t)
if __name__=="__main__":unittest.main()




