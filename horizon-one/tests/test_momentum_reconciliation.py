import unittest
from unittest.mock import Mock
from horizon.momentum_live import Engine,Order,blank
from horizon.live_execution import Venue
class ReconcileLookupTests(unittest.TestCase):
    def setup_engine(self):
        engine=Engine.__new__(Engine);engine.venue=Mock()
        state=blank()
        order=Order("market","UP",True,20,.50,"BUY")
        from dataclasses import asdict
        u=dict(token="test",order=asdict(order),venue_id="oid",start=100)
        state["unresolved"]=u
        engine.tx=lambda fn:fn(None,state)
        return engine,state,u
    def test_v2_terminal_after_v1_lookup_failure(self):
        engine,state,u=self.setup_engine()
        engine.venue.order.side_effect=[ValueError("malformed"),{"id":"oid","marketSlug":"market","state":"ORDER_STATE_FILLED","cumQuantity":"20","avgPx":{"value":.49},"commissionNotionalTotalCollected":{"value":.35}}]
        engine.recover(u)
        self.assertIsNone(state["unresolved"])
        self.assertEqual(state["entries"],1)
        self.assertEqual(state["position"]["qty"],20)
        engine.venue.submit.assert_not_called()
    def test_failed_lookups_never_clear_unresolved(self):
        engine,state,u=self.setup_engine()
        engine.venue.order.side_effect=ValueError("Invalid fill prices")
        engine.recover(u)
        self.assertIsNotNone(state["unresolved"])
        self.assertIn("Invalid fill prices",state["reason"])
        engine.venue.submit.assert_not_called()
    def test_cancel_without_fill_unlocks(self):
        engine,state,u=self.setup_engine()
        engine.venue.order.side_effect=[{"id":"oid","marketSlug":"market","state":"ORDER_STATE_NEW"},{"id":"oid","marketSlug":"market","state":"ORDER_STATE_CANCELED","cumQuantity":"0"}]
        engine.recover(u)
        self.assertIsNone(state["unresolved"]);self.assertEqual(state["entries"],0)
        self.assertFalse(state["enabled"])
        engine.venue.submit.assert_not_called()
    def test_fractional_partial_is_preserved_for_reconciliation(self):
        engine,state,u=self.setup_engine()
        engine.venue.order.return_value={"id":"oid","marketSlug":"market","state":"ORDER_STATE_CANCELED","cumQuantity":"0.12","avgPx":{"value":.50},"commissionNotionalTotalCollected":{"value":.01}}
        engine.recover(u)
        self.assertEqual(state["position"]["qty"],.12)
        self.assertAlmostEqual(state["position"]["cost"],.07)
        self.assertIsNone(state["unresolved"]);self.assertFalse(state["enabled"])
        engine.venue.submit.assert_not_called()
    def test_overfill_keeps_lock(self):
        engine,state,u=self.setup_engine()
        engine.venue.order.return_value={"id":"oid","marketSlug":"market","state":"ORDER_STATE_FILLED","cumQuantity":"21","avgPx":{"value":.50},"commissionNotionalTotalCollected":{"value":.01}}
        engine.recover(u)
        self.assertIsNotNone(state["unresolved"])
        self.assertIn("exceeds order",state["reason"])
    def test_buy_is_fill_or_kill_sell_remains_ioc(self):
        v=Venue();v.request=Mock(return_value={"id":"mock"})
        v.submit(Order("market","UP",True,20,.50,"BUY"))
        self.assertEqual(v.request.call_args.args[2]["tif"],"TIME_IN_FORCE_FILL_OR_KILL")
        self.assertEqual(v.request.call_args.args[2]["quantity"],20)
        v.submit(Order("market","UP",True,20,.50,"SELL"))
        self.assertEqual(v.request.call_args.args[2]["tif"],"TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")
    def test_versions_read_only(self):
        v=Venue();v.request=Mock(return_value={"order":{}})
        v.order("oid",2);v.request.assert_called_once_with("GET","/v2/order/oid")
