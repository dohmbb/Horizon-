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
    def reversal_overlay(self,t,direction=-1,spot=None):
        # A completed prior move and first opposite tick in 0.1s;
        # no ten/twenty-second momentum data or even two-second data.
        if spot is None:spot=100.
        extreme=spot-direction*.8
        r=[(t-.5,extreme+direction*2), (t-.2,extreme+direction*1), (t-.1,extreme)]
        x=context([],spot,t,130.,r)
        return dict(at=t,slug="test",spot_event=t,manual_context=x,up=None,volatility=.35)
    def test_first_down_turn_midwindow_and_realistic_arrival(self):
        self.step(400,bk(400,.50,.51),self.reversal_overlay(400))
        intent=self.v["pending"]
        self.assertEqual((intent["side"],intent["mode"],intent["limit"]),("DOWN","reversal",.50))
        self.step(400.1,bk(400.1,.50,.51),self.reversal_overlay(400.1))
        self.assertFalse(self.v["positions"])
        # No second confirmation needed at arrival.
        self.step(400.3,bk(400.3,.50,.51),ov(400.3))
        self.assertEqual(self.v["positions"][0]["side"],"DOWN")
        self.assertLessEqual(self.v["positions"][0]["cost"],5)
    def test_first_up_turn_symmetric(self):
        self.step(400,bk(400,.49,.50),self.reversal_overlay(400,1))
        self.assertEqual(self.v["pending"]["side"],"UP")
    def test_no_prior_move_is_not_a_reversal(self):
        o=self.reversal_overlay(400);o["manual_context"]["rise_before_high"]=0.
        self.step(400,bk(400,.50,.51),o)
        self.assertIsNone(self.v["pending"])
    def test_fast_reversal_cancels_before_arrival_and_new_signal_can_retry(self):
        self.step(400,bk(400,.50,.51),self.reversal_overlay(400))
        self.step(400.1,bk(400.1,.50,.51),self.reversal_overlay(400.1,1,spot=101.))
        self.assertFalse(self.v["positions"]);self.assertIsNone(self.v["pending"])
        self.step(401,bk(401,.50,.51),self.reversal_overlay(401))
        self.assertEqual(self.v["pending"]["side"],"DOWN")
    def test_down_can_enter_above_old_55_cent_cap(self):
        self.step(400,bk(400,.37,.38),self.reversal_overlay(400))
        self.assertEqual(self.v["pending"]["side"],"DOWN")
        self.assertEqual(self.v["pending"]["limit"],.63)
    def test_fast_fill_sell_and_second_turn_in_same_window(self):
        self.step(400,bk(400,.50,.51),self.reversal_overlay(400))
        self.step(400.3,bk(400.3,.50,.51),ov(400.3))
        self.step(401,bk(401,.26,.27),ov(401));self.assertIn("exit_order",self.v["positions"][0])
        self.step(401.3,bk(401.3,.26,.27),ov(401.3))
        self.assertFalse(self.v["positions"]);self.assertGreater(self.v["realized"],0)
        self.step(402,bk(402,.50,.51),self.reversal_overlay(402))
        self.assertEqual(self.v["pending"]["side"],"DOWN")
    def test_fast_context_never_reads_future(self):
        x=context([],100.,10,130.,[(9.5,98),(9.8,101),(9.9,101),(10.1,200)])
        self.assertEqual(x["high"],101)
        self.assertEqual(x["fast_move"],-1)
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
