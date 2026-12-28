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
    def test_versions_read_only(self):
        v=Venue();v.request=Mock(return_value={"order":{}})
        v.order("oid",2);v.request.assert_called_once_with("GET","/v2/order/oid")
