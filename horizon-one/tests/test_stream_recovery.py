import unittest,time,threading
from types import SimpleNamespace
from datetime import datetime,timezone
from horizon.feeds import Contract,Book
from horizon.stream import MarketStream,subscribe_message,safe_socket_error,parse_message,reconnect_needed

class RecoveryTests(unittest.TestCase):
    def test_documented_and_sdk_requests_are_unique(self):
        a=subscribe_message("m")
        b=subscribe_message("m")
        self.assertEqual(a["subscribe"]["subscription_type"],1)
        self.assertEqual(a["subscribe"]["market_slugs"],["m"])
        self.assertNotEqual(a["subscribe"]["request_id"],b["subscribe"]["request_id"])
        self.assertEqual(subscribe_message("m","sdk")["subscribe"]["marketSlugs"],["m"])
    def test_heartbeat_does_not_refresh_book(self):
        now=time.time()
        c=Contract("m",now-60,now+3540,100,True)
        stream=MarketStream.__new__(MarketStream)
        stream.lock=threading.Lock();stream.contract=c;stream.last_message=now
        stream.book=Book([(.4,10)],[(.6,10)],now-10,0,now-10,"stream")
        stream.error=None
        self.assertIsNone(stream.snapshot(c)[0])
        self.assertIn("stale",stream.snapshot(c)[1])
    def test_healthy_quiet_socket_is_not_reconnected_before_book_expires(self):
        # Heartbeats can keep the connection alive, never the execution quote.
        self.assertFalse(reconnect_needed(108,107,100,100,True))
        self.assertTrue(reconnect_needed(125,124,100,100,True))
        self.assertTrue(reconnect_needed(113,112,100,100,True))
        self.assertTrue(reconnect_needed(131,130,100,100,True))
        self.assertTrue(reconnect_needed(113,100,100,100,True))
        self.assertTrue(reconnect_needed(116,115,100,100,False))
        self.assertFalse(reconnect_needed(108,107,100,100,False))

    def test_close_diagnostics_never_include_raw_error(self):
        e=RuntimeError("SECRET")
        e.rcvd=SimpleNamespace(code=1008)
        self.assertEqual(safe_socket_error(e),"RuntimeError (close 1008)")
    def test_fresh_market_event_preserves_exchange_timestamp(self):
        now=time.time()
        c=Contract("m",now-60,now+3540,100,True)
        stamp=datetime.fromtimestamp(now-.25,timezone.utc).isoformat()
        b=parse_message({"market_data":{"market_slug":"m","state":"MARKET_STATE_OPEN",
            "transact_time":stamp,"bids":[{"px":{"value":".4"},"qty":"10"}],
            "offers":[{"px":{"value":".6"},"qty":"10"}]}},c,now)
        self.assertTrue(b.fresh(now));self.assertAlmostEqual(b.exchange_ts,now-.25,places=5)

