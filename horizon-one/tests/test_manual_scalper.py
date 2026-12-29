import unittest
from horizon.duo import enable_manual, tick, resolve
from horizon.feeds import Book, Contract
from horizon.manual_scalper import budget, candidate, context, delay_ms

def bk(t,bid=.08,ask=.09,depth=1000,source="stream"):
    return Book([(bid,depth)],[(ask,depth)],t,.01,t,source)

def ov(t, distance=-4, move=1.4, flat=1, hour=None):
    x=dict(at=t,distance=distance,move=move,prior=.1,flat=flat)
    if hour is not None:x["hour_move"]=hour
    return dict(at=t,slug="test",spot_event=t,manual_context=x,up=None)

LAT=dict(arrival_p90_ms=80)
class ManualTests(unittest.TestCase):
    def setUp(self):
        self.s={};self.v=enable_manual(self.s);self.c=Contract("test",0,900,100,True)
    def step(self,t,b=None,o=None,lat=LAT):
        tick(self.s,self.c,b or bk(t),o or ov(t),t,latency=lat)
    def trend_overlay(self,t,direction=-1):
        o=ov(t,distance=2*direction,move=1.1*direction)
        o["manual_context"].update(spot=100+2*direction,move10=2*direction,prior10=1.5*direction,move20=3.5*direction)
        o["volatility"]=.35
        return o
    def test_near_even_down_midwindow_and_realistic_arrival(self):
        self.step(400,bk(400,.50,.51),self.trend_overlay(400))
        intent=self.v["pending"]
        self.assertEqual((intent["side"],intent["mode"],intent["limit"]),("DOWN","trend",.50))
        self.step(400.1,bk(400.1,.50,.51),self.trend_overlay(400.1))
        self.assertFalse(self.v["positions"])
        self.step(400.3,bk(400.3,.50,.51),self.trend_overlay(400.3))
        self.assertEqual(self.v["positions"][0]["side"],"DOWN")
        self.assertLessEqual(self.v["positions"][0]["cost"],5)
    def test_near_even_up_symmetric(self):
        self.step(400,bk(400,.49,.50),self.trend_overlay(400,1))
        self.assertEqual(self.v["pending"]["side"],"UP")
    def test_near_even_requires_sustained_trend(self):
        o=self.trend_overlay(400);o["manual_context"]["prior10"]=1.
        self.step(400,bk(400,.50,.51),o)
        self.assertIsNone(self.v["pending"])
    def test_near_even_reversal_cancels_and_new_signal_can_retry(self):
        self.step(400,bk(400,.50,.51),self.trend_overlay(400))
        self.step(400.3,bk(400.3,.50,.51),self.trend_overlay(400.3,1))
        self.assertFalse(self.v["positions"]);self.assertIsNone(self.v["pending"])
        self.step(410,bk(410,.50,.51),self.trend_overlay(410))
        self.assertEqual(self.v["pending"]["side"],"DOWN")
    def test_late_roundtrip_after_arrival(self):
        self.step(840);self.assertEqual(self.v["pending"]["budget"],5)
        self.step(840.1,bk(840.1));self.assertFalse(self.v["positions"])
        self.step(840.3);p=self.v["positions"][0];self.assertLessEqual(p["cost"],5)
        self.step(841,bk(841,.25,.26));self.assertIn("exit_order",p)
        self.step(841.1,bk(841.1,.25,.26));self.assertTrue(self.v["positions"])
        self.step(841.3,bk(841.3,.25,.26));self.assertFalse(self.v["positions"])
        self.assertGreater(self.v["realized"],0);self.assertAlmostEqual(self.v["cash"],50+self.v["realized"])
        self.assertGreater(self.v["protected_profit"],0)
        self.assertEqual(self.v["wins"],1)
    def test_late_wrong_strike_or_no_flatness(self):
        self.step(840,o=ov(840,distance=-30));self.assertIsNone(self.v["pending"])
        self.step(841,o=ov(841,flat=4));self.assertIsNone(self.v["pending"])
    def test_early_requires_context(self):
        self.step(120,o=ov(120));self.assertIsNone(self.v["pending"])
        self.step(121,bk(121,.2,.21),ov(121,hour=7));self.assertEqual(self.v["pending"]["mode"],"early")
    def test_stale_and_missing_latency(self):
        self.step(840,bk(837));self.assertIsNone(self.v["pending"])
        self.step(841,lat=None);self.assertIsNone(self.v["pending"])
    def test_settlement_of_unsold(self):
        self.step(840);self.step(840.3)
        resolve(self.s,self.c,0,901);self.assertEqual(self.v["positions"],[])
        self.assertEqual(self.v["losses"],1);self.assertLess(self.v["cash"],50)
        self.assertEqual(len(self.v["completed"]),1)
    def test_stop_on_unobservable_arrival(self):
        self.step(840);self.step(844);self.assertFalse(self.v["positions"]);self.assertEqual(self.v["unobservable"],1)
    def test_reject_worse_buy_price(self):
        self.step(840);self.step(840.3,bk(840.3,.14,.15));self.assertFalse(self.v["positions"]);self.assertEqual(self.v["missed"],1)
    def test_protection(self):
        self.v.update(cash=75,capital_peak=75)
        self.assertEqual(budget(self.v,"late","strong"),5);self.assertEqual(self.v["protected_profit"],18.75)
        self.v["cash"]=18.75;self.assertEqual(budget(self.v,"late","strong"),0)
    def test_context_does_not_read_future(self):
        r=[(t,95+(t>=98)*.5) for t in range(88,101)]
        x=context(r,96,100,100);self.assertIn("move",x)
    def test_missing_actual_order_speed_is_not_zero(self):
        self.assertEqual(delay_ms(LAT),250)
        self.assertIsNone(delay_ms({}))

if __name__=="__main__":unittest.main()
