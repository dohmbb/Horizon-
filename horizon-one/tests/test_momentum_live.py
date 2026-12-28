import unittest
import time
from unittest.mock import Mock,patch
from horizon.momentum_live import Engine,blank
from horizon.momentum_live import buy_order,sell_order,Order
class LivePlannerTests(unittest.TestCase):
    def test_buy_quantity_and_price_cap(self):
        for p,qty in [(.40,25),(.49,20),(.50,20),(.51,19),(.52,19),(.55,18),(.56,17),(.65,15)]:
            i=buy_order([(p,100)],"test","Up",True)
            self.assertEqual(i.qty,qty)
            self.assertLessEqual(i.qty*i.limit,10.000001)
            self.assertTrue(i.yes_side)
        self.assertIsNone(buy_order([(.66,100)],"test","Up",True))
        for side in ("Up","Down"):
            self.assertIsNone(buy_order([(.07,1000)],"test",side,True))
            self.assertIsNone(buy_order([(.07,1),(.50,100)],"test",side,True))
        self.assertIsNotNone(buy_order([(.65,15)],"test","Up",True))
        self.assertEqual(buy_order([(.6499,100)],"test","Up",True).limit,.65)
        self.assertIsNone(buy_order([(.55,1)],"test","Up",True))
    def test_paper_live_entry_parity(self):
        from horizon.momentum_forward import entry_fill
        for asks in [[(.35,100)],[(.49,1),(.61,25)],[(.65,15)],[(.66,100)],[(.52,1)]]:
            paper=entry_fill(asks);live=buy_order(asks,"test","Down",True)
            self.assertEqual(paper is None,live is None)
            if live:self.assertEqual(paper[0],live.qty);self.assertLessEqual(live.limit,.65)
    def test_live_rechecks_direction_before_post(self):
        engine=Engine.__new__(Engine)
        engine.control=Mock();engine.control.configured.return_value=True
        engine.venue=Mock();engine.trial=Mock();engine.trial.stop.is_set.return_value=False
        # Original setup agrees on reservation; new information reverses before POST.
        engine.trial.confirm.side_effect=[({"short_bps":1},None),({"short_bps":-1},"momentum_reversed")]
        now=time.time();s=blank();s.update(enabled=True,epoch=7,heartbeat=now,expires_at=now+60,armed_at=now-60)
        engine.tx=lambda fn:fn(None,s)
        with patch("horizon.momentum_live.legacy_idle",return_value=True):
            engine.submit(Order("market","UP",True,16,.62,"BUY"),now-.1,7,now,now,50)
        engine.venue.submit.assert_not_called()
        self.assertIsNone(s["unresolved"])
        self.assertIn("momentum_reversed",s["reason"])
        self.assertEqual(s["last_attempt"]["stage"],"before_submission")
        self.assertTrue(s["enabled"])
        self.assertIsNone(s["last_entry_start"])
        # Reassess the opposite direction: first locally canceled intent never
        # consumed the one-POST slot. Once an actual POST occurs, no second one.
        engine.trial.confirm.side_effect=None
        engine.trial.confirm.return_value=({"short_bps":-1},None)
        engine.venue.submit.return_value={"id":"mock-order"};engine.recover=Mock()
        start=now-.1
        opposite=Order("market","DOWN",True,20,.50,"BUY")
        with patch("horizon.momentum_live.legacy_idle",return_value=True):
            engine.submit(opposite,start,7,now,now,50)
            s["unresolved"]=None # simulated terminal no-fill; still must not POST again
            engine.submit(opposite,start,7,now,now,50)
        engine.venue.submit.assert_called_once_with(opposite)
        self.assertEqual(s["last_entry_start"],start)
    def test_live_sends_once_when_direction_still_matches(self):
        engine=Engine.__new__(Engine)
        engine.control=Mock();engine.control.configured.return_value=True
        engine.venue=Mock();engine.venue.submit.return_value={"id":"mock-order"}
        engine.trial=Mock();engine.trial.stop.is_set.return_value=False
        engine.trial.confirm.return_value=({"short_bps":1,"rollover_bps":1},None)
        engine.recover=Mock()
        now=time.time();s=blank();s.update(enabled=True,epoch=7,heartbeat=now,expires_at=now+60,armed_at=now-60)
        engine.tx=lambda fn:fn(None,s)
        order=Order("market","UP",True,16,.62,"BUY")
        with patch("horizon.momentum_live.legacy_idle",return_value=True):
            engine.submit(order,now-.1,7,now,now,50)
        engine.venue.submit.assert_called_once_with(order)
        engine.recover.assert_called_once()
        self.assertEqual(s["last_attempt"]["stage"],"venue_acknowledged")
        self.assertEqual(engine.trial.confirm.call_count,2)
    def test_invalid_price_or_notional_never_submitted(self):
        for order,reason in [(Order("market","UP",True,142,.07,"BUY"),"entry_price_outside_band"),
                             (Order("market","UP",True,10,.50,"BUY"),"entry_notional_invalid"),
                             (Order("market","UP",True,21,.50,"BUY"),"entry_notional_invalid")]:
            engine=Engine.__new__(Engine)
            engine.control=Mock();engine.control.configured.return_value=True
            engine.venue=Mock();engine.trial=Mock();engine.trial.stop.is_set.return_value=False
            now=time.time();s=blank();s.update(enabled=True,epoch=7,heartbeat=now,expires_at=now+60,armed_at=now-60)
            engine.tx=lambda fn:fn(None,s)
            with patch("horizon.momentum_live.legacy_idle",return_value=True):
                engine.submit(order,now-.1,7,now,now,50)
            engine.venue.submit.assert_not_called()
            self.assertIn(reason,s["reason"])
            self.assertIsNone(s["unresolved"])
    def test_sell_only_actual_inventory(self):
        p=dict(slug="test",side="DOWN",long_up=True,qty=18)
        i=sell_order([(.45,3),(.44,6)],p)
        self.assertEqual(i.qty,9);self.assertEqual(i.action,"SELL")
        self.assertFalse(i.yes_side)
        self.assertEqual(i.limit,.44)
    def test_side_orientation(self):
        self.assertTrue(Order("s","DOWN",False,18,.55,"BUY").yes_side)
        self.assertFalse(Order("s","UP",False,18,.55,"BUY").yes_side)
if __name__=="__main__":unittest.main()
