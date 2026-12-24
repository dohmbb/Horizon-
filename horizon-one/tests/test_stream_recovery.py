import unittest,time,threading,base64
from types import SimpleNamespace
from datetime import datetime,timezone
from horizon.feeds import Contract,Book
from horizon.stream import MarketStream,subscribe_message,safe_socket_error,parse_message,reconnect_needed,auth_headers,MarketCredentialsUnavailable

class RecoveryTests(unittest.TestCase):
    def test_shared_us_credentials_and_safe_diagnostics(self):
        from horizon.live_account import headers as account_headers, BALANCES
        key=base64.b64encode(bytes(range(32))).decode()
        env={"POLYMARKET_US_KEY_ID":"shared-key","POLYMARKET_US_SECRET_KEY":key}
        old={"POLYMARKET_MARKET_KEY_ID":"retired-key","POLYMARKET_MARKET_SECRET_KEY":"invalid"}
        for config in (env,{**env,**old},{**env,"POLYMARKET_MARKET_KEY_ID":"partial"}):
            headers=auth_headers(config)
            self.assertEqual(headers["X-PM-Access-Key"],"shared-key")
            self.assertEqual(headers["X-PM-Access-Key"],account_headers(config["POLYMARKET_US_KEY_ID"],config["POLYMARKET_US_SECRET_KEY"],"GET",BALANCES)["X-PM-Access-Key"])
            self.assertIn("X-PM-Signature",headers)
        for invalid in ({},old,{**env,"POLYMARKET_US_SECRET_KEY":"sensitive-bad-value"}):
            with self.assertRaises(MarketCredentialsUnavailable) as ctx:auth_headers(invalid)
            self.assertNotIn("sensitive-bad-value",str(ctx.exception))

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
    def test_socket_recovers_before_execution_book_expires(self):
        # Heartbeats can keep the connection alive, never the execution quote.
        self.assertFalse(reconnect_needed(105,104,100,100,True))
        self.assertTrue(reconnect_needed(106,105,100,100,True))
        self.assertTrue(reconnect_needed(125,124,100,100,True))
        self.assertTrue(reconnect_needed(113,112,100,100,True))
        self.assertTrue(reconnect_needed(131,130,100,100,True))
        self.assertTrue(reconnect_needed(113,100,100,100,True))
        self.assertTrue(reconnect_needed(116,115,100,100,False))
        self.assertFalse(reconnect_needed(105,104,100,100,False))
        self.assertTrue(reconnect_needed(106,105,100,100,False))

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


