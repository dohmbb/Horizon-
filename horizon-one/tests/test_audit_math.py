import unittest,math,tempfile,os
from unittest.mock import patch
from horizon.model import fee,sweep,exit_decision
from horizon.research_math import sampled_average_variance,conditional_average,settlement_probability,order_flow_imbalance,score,parity_bound,round_trip_scenario
from horizon.feeds import Book,levels,epoch,Contract
from horizon.engine import Engine,FORECAST_VERSION
class AuditMath(unittest.TestCase):
    def test_known_official_examples(self):
        self.assertEqual(fee(100,.5),1.74)
        self.assertEqual(fee(100,.1),.63)
        self.assertEqual(fee(100,.65),1.58)
        self.assertEqual(fee(100,.3),1.46)
    def test_bankers_rounding(self):
        self.assertEqual(fee(1,.5,.02),0.00)
        self.assertEqual(fee(3,.5,.02),.02)
    def test_cumulative_order_fee_cap(self):
        n,g,f=sweep([(.4,20),(.41,20)],10,theta=.02)
        self.assertLessEqual(f,fee(0,.5)+.05)
        self.assertEqual(n,10)
    def test_no_levels_outside_limit(self):
        self.assertEqual(sweep([(.4,20),(.65,40)],10,limit=.5,side="BUY")[0],5)
        self.assertEqual(sweep([(.6,20),(.3,40)],10,limit=.5,side="SELL")[0],5)
    def test_invalid_levels(self):
        self.assertFalse(Book([(.4,0)],[(.5,1)],1,.1).valid())
        self.assertFalse(Book([(.3,1),(.4,1)],[(.5,1)],1,.1).valid())
        self.assertEqual(levels([[.4,2],[.4,3]],binary=True),[(.4,5)])
    def test_timezone_required(self):
        with self.assertRaises(ValueError):epoch("2026-01-01T00:00:00")
    def test_discrete_covariance(self):
        times=list(range(10,70))
        exact=sum(min(x,y) for x in times for y in times)/3600.
        self.assertAlmostEqual(sampled_average_variance(times),exact)
        self.assertAlmostEqual(sampled_average_variance([1],60,4),4/3600)
    def test_known_average_contributes(self):
        mean,var=conditional_average(101,[99]*59,[1],4)
        self.assertAlmostEqual(mean,(99*59+101)/60)
        self.assertAlmostEqual(var,4/3600)
        self.assertLess(settlement_probability(100,mean,var),.01)
        with self.assertRaises(ValueError):conditional_average(100,[],[1],4)
    def test_order_flow(self):
        self.assertEqual(order_flow_imbalance((100,5),(101,5),(100,7),(101,4)),3)
    def test_scores(self):
        self.assertAlmostEqual(score(.8,1)["brier"],.04)
        self.assertGreater(score(.2,1)["logloss"],score(.8,1)["logloss"])
    def test_bounds(self):
        self.assertEqual(parity_bound([100,110],[.8,.3],105),{"lower":.3,"upper":.8,"consistent":True})
        self.assertFalse(parity_bound([100,110],[.2,.8],105)["consistent"])
    def test_rebate_not_cash(self):
        r=round_trip_scenario([(.5,400)],[(.52,400)],100)
        self.assertAlmostEqual(r["full_fee_pnl"],-1.47)
        self.assertAlmostEqual(r["rebate_scenario_pnl"],.959)
        self.assertFalse(round_trip_scenario([(.5,400)],[(.52,3)],100)["complete"])
    def test_near_expiry_can_reduce_risk_without_raw_index(self):
        b=Book([(.7,100)],[(.71,100)],1,.1)
        self.assertEqual(exit_decision({"p_up":.1,"margin":.05,"market":.1,"tau":30},b,{"side":"UP","qty":10},1)[0],10)
    def test_same_exchange_timestamp_blocks_fill(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"e.db"));t=1800000000.;c=Contract("btc-updown-1h-test",t-100,t+3500,50000,True)
            e.db.executemany("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",[
                (f"prior-{i}",11,t-60*86400+i*86400,FORECAST_VERSION,.8,.395,.8,1) for i in range(60)
            ])
            e.db.commit()
            def books(now):return {"Coinbase":Book([(50020,5)],[(50022,5)],now,.1),"Kraken":Book([(50021,5)],[(50023,5)],now,.1),"Polymarket US":Book([(.39,1000)],[(.40,1000)],now,.1,t)}
            f={"p_up":.8,"margin":.055,"raw":.8,"market":.395,"tau":3500}
            with patch("horizon.engine.feature_vector",return_value=f):
                e.step(t,c,books(t));e.step(t+3,c,books(t+3))
            self.assertIsNone(e.state()["position"]);self.assertIn("distinct",e.state()["health"]);e.db.close()
if __name__=="__main__":unittest.main()

