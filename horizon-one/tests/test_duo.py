import unittest
from horizon.duo import Estimator, state, tick, resolve, fresh, FastOverlay, arrival_quote
from horizon.feeds import Book, Contract

def book(now,bid=100,ask=101,source="stream",depth=1000):
    return Book([(bid,depth)],[(ask,depth)],now,0.01,now,source)
LAT={"arrival_p50_ms":50}

class DuoTests(unittest.TestCase):
    def setUp(self):
        self.c=Contract("test",0,900,100.,True)
    def test_forecast_spot_orderbooks_only_and_warmup(self):
        e=Estimator()
        for t in range(100,145):
            p=100+t*.01
            spots={"A":book(t,p-.01,p+.01),"B":book(t,p-.02,p+.02)}
            a=e.forecast(self.c,spots,t)
        self.assertIsNotNone(a["up"])
        self.assertAlmostEqual(a["up"]+a["down"],1)
        spots["Polymarket US"]=book(t,.1,.2)
        b=e.forecast(self.c,spots,t)
        self.assertEqual(a["up"],b["up"])
        spots["Polymarket US"]=book(t,.8,.9)
        self.assertEqual(b["up"],e.forecast(self.c,spots,t)["up"])
        self.assertIsNone(e.forecast(self.c,spots,t+5)["up"])
    def test_last_minute_missing_proxy_samples(self):
        e=Estimator()
        for t in range(850,890):
            spots={"A":book(t,101,101.02),"B":book(t,101,101.02)}
            a=e.forecast(self.c,spots,t)
        self.assertIsNone(a["up"])
        self.assertIn("Missing samples",a["status"])
    def test_paper_budget_only_later_quote_and_settlement(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        self.assertTrue(all(not v["positions"] for v in state(s)["models"].values()))
        tick(s,self.c,book(100,.47,.48),f,100.1,latency=LAT)
        self.assertTrue(all(not v["positions"] for v in state(s)["models"].values()))
        tick(s,self.c,book(101,.47,.48),f,101,latency=LAT)
        for v in state(s)["models"].values():
            self.assertEqual(len(v["positions"]),1)
            p=v["positions"][0]
            self.assertGreaterEqual(p["cost"]-p["fee"],10)
            self.assertLessEqual(p["cost"],12.50)
            self.assertAlmostEqual(v["cash"]+p["cost"],50)
        resolve(s,self.c,1,901)
        for v in state(s)["models"].values():
            self.assertEqual(v["positions"],[])
            self.assertAlmostEqual(v["cash"],50+v["realized"])
    def test_rest_and_stale_books_no_entry(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48,"rest"),f,100,latency=LAT)
        tick(s,self.c,book(101,.47,.48,"rest"),f,101,latency=LAT)
        tick(s,self.c,book(100,.47,.48),f,104,latency=LAT)
        self.assertTrue(all(not v["positions"] and v["pending"] is None for v in state(s)["models"].values()))
    def test_model_percentages_scored_only_on_official_outcome(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(600,.47,.48),f,600,latency=LAT)
        self.assertFalse(state(s)["scores"])
        resolve(s,self.c,0,901)
        self.assertEqual(state(s)["scores"]["300"]["n"],1)
        self.assertAlmostEqual(state(s)["scores"]["300"]["brier_sum"],.64)
    def test_unknown_latency_means_no_paper_orders(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100)
        self.assertTrue(all(not v["pending"] for v in state(s)["models"].values()))
    def test_partial_fill_does_not_invent_remaining_depth(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        tick(s,self.c,book(100.1,.47,.48,depth=5),f,100.1,latency=LAT)
        for v in state(s)["models"].values():
            self.assertEqual(v["positions"][0]["qty"],5)
            self.assertEqual(v["partial"],1)
            self.assertLess(v["positions"][0]["cost"],10)
    def test_quote_cannot_precede_measured_arrival(self):
        intent=dict(arrival=100.05,event=100)
        self.assertIsNone(arrival_quote(intent,book(100.02,.4,.5),(),100.03))
        self.assertIsNone(arrival_quote(intent,book(103,.4,.5),(),103))
        self.assertEqual(arrival_quote(intent,book(100.1,.4,.5),(),100.1).exchange_ts,100.1)
    def test_quant_can_buy_unfavored_side_with_edge(self):
        s={};f=dict(up=.40,down=.60,momentum=0.,imbalance=0.,volatility=.1)
        tick(s,self.c,book(100,.20,.21),f,100,latency=LAT)
        self.assertEqual(state(s)["models"]["Quant"]["pending"]["side"],"UP")
    def test_scapper_exit_is_delayed_and_can_partial(self):
        s={};f=dict(up=.8,down=.2,momentum=1.,imbalance=.5,volatility=.1)
        tick(s,self.c,book(100,.47,.48),f,100,latency=LAT)
        tick(s,self.c,book(100.1,.47,.48),f,100.1,latency=LAT)
        v=state(s)["models"]["Profit Scalper"];p=v["positions"][0];qty=p["qty"]
        tick(s,self.c,book(103,.60,.61),f,103,latency=LAT)
        self.assertEqual(p["qty"],qty);self.assertIn("exit_order",p)
        tick(s,self.c,book(103.1,.60,.61,depth=5),f,103.1,latency=LAT)
        self.assertEqual(p["qty"],qty-5)
        self.assertEqual(v["wins"],0)
        resolve(s,self.c,1,901)
        self.assertEqual(v["positions"],[])
        self.assertAlmostEqual(v["cash"],50+v["realized"])
    def test_fast_overlay_rollover_and_aged_market(self):
        import threading
        class Spots:
            def snapshot(self):
                return {"A":book(clock[0],100,100.01),"B":book(clock[0],100,100.01)},{}
        class Market:
            lock=threading.Lock()
            contract=self.c
            def snapshot(self,c):return book(clock[0]-age[0],.48,.49),None
        clock=[100];age=[0];market=Market()
        fast=FastOverlay(Spots(),market,clock=lambda:clock[0])
        for i in range(45):clock[0]=100+i;ov=fast.step()
        self.assertIsNotNone(ov["up"])
        age[0]=4;clock[0]+=1;ov=fast.step()
        self.assertIsNotNone(ov["up"]);self.assertIn("aged",ov["status"])
        age[0]=9;clock[0]+=1;ov=fast.step()
        self.assertIsNone(ov["up"])
        clock[0]=900;ov=fast.step()
        self.assertIsNone(ov["up"]);self.assertEqual(fast.series,[])
if __name__=="__main__":unittest.main()
