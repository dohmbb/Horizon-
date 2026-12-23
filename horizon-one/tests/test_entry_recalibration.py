import os,tempfile,unittest
from unittest.mock import patch
from horizon.engine import Engine,FORECAST_VERSION
from horizon.feeds import Book,Contract
from horizon.model import entry_analysis

class EntryRecalibration(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.engine=Engine(os.path.join(self.tmp.name,"paper.db"))
        self.t=1800000000.
        self.contract=Contract("btc-updown-1h-test",self.t-3288,self.t+312,47157.70,True)
        self.engine.db.executemany("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",[
            (f"prior-{i}",1,self.t-60*86400+i*86400,FORECAST_VERSION,.8,.395,.8,1) for i in range(60)
        ])
        self.engine.db.commit()

    def tearDown(self):
        self.engine.db.close()
        self.tmp.cleanup()

    def features(self,p=.8,disagreement=.0001):
        return dict(p_up=p,margin=.035+disagreement*25+.025,
                    spot=47259.42,disagreement=disagreement,raw=p,market=.985,
                    regime="high volatility",tau=312)

    def books(self,t,depth=1000):
        return {"Coinbase":Book([(47258,5)],[(47260,5)],t,.1),
                "Kraken":Book([(47259,5)],[(47261,5)],t,.1),
                "Polymarket US":Book([(.98,depth)],[(.99,depth)],t,.1,t,"stream")}

    def test_uncalibrated_entry_override_cannot_bypass_margin(self):
        b=self.books(self.t)["Polymarket US"]
        f=self.features(.958)
        result,d=entry_analysis({**f,"entry_margin":.02},b,1000,1000)
        self.assertIsNone(result)
        self.assertEqual(d["DOWN"]["margin"],f["margin"])
        self.assertEqual(d["DOWN"]["required_edge"],.01)
        self.assertEqual(d["DOWN"]["reason"],"Insufficient fee-adjusted edge")

    def test_strong_edge_uses_conservative_margin_and_full_risk_cap(self):
        result,d=entry_analysis(self.features(),self.books(self.t)["Polymarket US"],1000,1000)
        self.assertEqual(result[1],"DOWN")
        self.assertEqual(d["DOWN"]["exposure_cap"],.04)
        self.assertGreaterEqual(result[0],.01)

    def test_research_order_intent_then_later_fill(self):
        with patch("horizon.engine.feature_vector",return_value=self.features()):
            self.engine.step(self.t,self.contract,self.books(self.t))
            self.assertEqual(self.engine.state()["pending"]["side"],"DOWN")
            self.assertIsNone(self.engine.state()["position"])
            self.engine.step(self.t+1,self.contract,self.books(self.t))
            self.assertIsNone(self.engine.state()["position"])
            self.engine.step(self.t+2,self.contract,self.books(self.t+2))
        s=self.engine.state()
        self.assertIsNotNone(s["position"])
        self.assertLessEqual(s["position"]["cost"],40)
        self.assertAlmostEqual(s["cash"]+s["position"]["cost"],1000)
        self.assertEqual(self.engine.dashboard()["order_outcomes"],{"INTENT":1,"FILLED":1})

    def test_later_book_no_edge_cancels(self):
        with patch("horizon.engine.feature_vector",return_value=self.features()):
            self.engine.step(self.t,self.contract,self.books(self.t))
        with patch("horizon.engine.feature_vector",return_value=self.features(.985)):
            self.engine.step(self.t+2,self.contract,self.books(self.t+2))
        self.assertIsNone(self.engine.state()["position"])
        self.assertEqual(self.engine.dashboard()["order_outcomes"],{"INTENT":1,"CANCEL":1})

    def test_no_edge_and_insufficient_depth(self):
        b=self.books(self.t)["Polymarket US"]
        result,d=entry_analysis(self.features(.985),b,1000,1000)
        self.assertIsNone(result)
        self.assertEqual(d["DOWN"]["reason"],"Insufficient fee-adjusted edge")
        result,d=entry_analysis(self.features(),self.books(self.t,3)["Polymarket US"],1000,1000)
        self.assertIsNone(result)
        self.assertEqual(d["DOWN"]["reason"],"No affordable depth within fee-adjusted limit")

    def test_final_minute_still_blocks(self):
        t=self.contract.end-30
        with patch("horizon.engine.feature_vector",return_value=self.features()):
            self.engine.step(t,self.contract,self.books(t))
        self.assertIsNone(self.engine.state()["pending"])
        self.assertIn("Final averaging minute",self.engine.state()["health"])



