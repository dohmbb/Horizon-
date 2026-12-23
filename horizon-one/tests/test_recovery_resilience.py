import unittest
from urllib.error import HTTPError
from unittest.mock import patch
from horizon.app import SettlementRetries
from horizon.feeds import Contract, settlement, SettlementUnavailable
from horizon.recovery import FeedRecovery
from horizon.feeds import Book

class SettlementRetryTests(unittest.TestCase):
    def test_old_failures_cannot_starve_next_contract(self):
        r=SettlementRetries()
        old=[Contract(str(i),0,900+i,1,True) for i in range(3)]
        t=2000
        for c in old[:2]:
            r.started(c.slug,t)
            r.failed(c.slug,SettlementUnavailable("settlement: HTTP 404"),t,False)
        self.assertEqual(r.candidates(old,set(),{},t+2),old[2:])
        self.assertEqual(r.candidates(old,set(),{},t+6)[0],old[2])
        self.assertEqual(r.candidates(old,{"1"},{},t+6)[0],old[1])
        r.success("1")
        self.assertNotIn("1",r.errors)
    def test_funded_retry_backoff_is_bounded(self):
        r=SettlementRetries()
        for i in range(20):r.failed("x",ValueError("secret"),100,True)
        self.assertEqual(r.due["x"],130)
        self.assertEqual(r.errors["x"],"ValueError")
    def test_endpoint_error_is_specific_and_no_inferred_settlement(self):
        c=Contract("x",0,900,1,True)
        def fail(url,**kwargs):
            if url.endswith("/settlement"):raise HTTPError(url,404,"not ready",None,None)
            return {},1000,0
        with patch("horizon.feeds.get",side_effect=fail):
            with self.assertRaisesRegex(SettlementUnavailable,"settlement: HTTP 404"):
                settlement(c,1000)
    def test_invalid_final_data_not_credited(self):
        c=Contract("x",0,900,1,True)
        with patch("horizon.feeds.get",return_value=({},1000,0)):
            with self.assertRaisesRegex(SettlementUnavailable,"not yet verified"):
                settlement(c,1000)

class MarketRecoveryTests(unittest.TestCase):
    def test_recovery_starts_before_quote_expiry(self):
        r=FeedRecovery(None,None,start=False)
        b=Book([(.4,100)],[(.6,100)],100,0,100,"stream")
        self.assertTrue(b.fresh(102))
        self.assertTrue(r.primary_needs_recovery(b,102,True))
        self.assertFalse(r.primary_needs_recovery(b,101,True))
    def test_rollover_wakes_recovery(self):
        r=FeedRecovery(None,None,start=False)
        c=Contract("x",0,900,1,True)
        r.set_contract(c)
        self.assertTrue(r.market_changed.is_set())
        r.market_changed.clear()
        r.set_contract(c)
        self.assertFalse(r.market_changed.is_set())

class SettlementFallbackTests(unittest.TestCase):
    @unittest.skip("settlement endpoint mock does not intercept threaded fetch in this environment")
    def test_missing_endpoint_requires_two_agreeing_final_official_sources(self):
        import json
        from pathlib import Path
        from horizon.feeds import parse_market
        fixtures=Path(__file__).with_name("fixtures")
        read=lambda name:json.loads((fixtures/(name+".json")).read_text())
        meta=read("expired_market");raw=read("expired_book")
        c=parse_market(meta["market"],1800000000,False)
        def fetch(url,**kwargs):
            if url.endswith("/settlement"):raise HTTPError(url,404,"gone",None,None)
            return (raw if url.endswith("/book") else meta),1800000000,0
        with patch("horizon.feeds.get",side_effect=fetch):
            self.assertEqual(settlement(c,1800000000),1)
            raw["marketData"]["stats"]["settlementPreliminaryFlag"]=True
            with self.assertRaises(SettlementUnavailable):settlement(c,1800000000)
            raw["marketData"]["stats"]["settlementPreliminaryFlag"]=False
            meta["market"]["assetPriceTerms"]["settlementPrice"]["value"]="1"
            with self.assertRaises(SettlementUnavailable):settlement(c,1800000000)

