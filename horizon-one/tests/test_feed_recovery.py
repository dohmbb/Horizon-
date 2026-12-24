import unittest
from unittest.mock import patch
from email.utils import formatdate
from horizon.feeds import Book,Contract,http_age,pm_book
from horizon.recovery import FeedRecovery,select_book

T=1800000000.
def book(ts=T,received=T,source="stream",cache=None):
    return Book([(.4,100)],[(.6,100)],received,.1,ts,source,cache)
class Stub:
    def __init__(self,book=None):self.book=book
    def snapshot(self,c):return self.book,"Socket timeout" if not self.book else None
class Spots:
    def snapshot(self):return {},{"Coinbase":"Timeout","Kraken":"Timeout","Bitstamp":"Timeout"}

class FeedRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.c=Contract("active",T-60,T+840,100,True)
        self.stream=Stub();self.r=FeedRecovery(self.stream,Spots(),start=False,clock=lambda:T)
        self.r.set_contract(self.c)

    def test_fallback_recovers_and_preserves_original_exchange_time(self):
        b=book(T-1,T,"rest",0)
        self.r.record("Polymarket US",self.c,b)
        books,errors=self.r.snapshot(self.c)
        self.assertIs(books["Polymarket US"],b)
        self.assertIn("REST recovery active",errors["Polymarket US"])
        self.assertIn("Socket timeout",errors["Polymarket US"])
        self.assertEqual(books["Polymarket US"].exchange_ts,T-1)

    def test_stream_recovery_no_regression(self):
        self.r.record("Polymarket US",self.c,book(T-1,T,"rest",0))
        self.r.snapshot(self.c)
        self.stream.book=book(T-2)
        self.assertEqual(self.r.snapshot(self.c)[0]["Polymarket US"].source,"rest")
        self.stream.book=book(T)
        self.assertEqual(self.r.snapshot(self.c)[0]["Polymarket US"].source,"stream")
        self.stream.book=None
        self.assertNotIn("Polymarket US",self.r.snapshot(self.c)[0])

    def test_regressed_stream_does_not_suppress_rest_recovery(self):
        self.r.record("Polymarket US",self.c,book(T,T,"rest",0))
        self.r.snapshot(self.c)
        self.assertTrue(self.r.primary_needs_recovery(book(T-1,T),T,True))
        self.assertFalse(self.r.primary_needs_recovery(book(T,T),T,True))

    def test_stale_cached_missing_timestamp_and_unverified_age_rejected(self):
        for b in (book(T-10,T,"rest",0),book(T,T,"rest",10),
                  book(None,T,"rest",0),book(T,T,"rest",None),book(T,T-10,"rest",0)):
            self.assertIsNone(select_book(None,b,T,True))

    def test_rollover_inflight_old_market_dropped(self):
        new=Contract("next",T-1,T+899,101,True)
        self.r.set_contract(new)
        self.r.record("Polymarket US",self.c,book(T,T,"rest",0))
        self.assertNotIn("Polymarket US",self.r.snapshot(new)[0])

    def test_expired_market_rejected(self):
        self.r.record("Polymarket US",self.c,book(T,T,"rest",0))
        self.r.clock=lambda:self.c.end
        self.assertNotIn("Polymarket US",self.r.snapshot(self.c)[0])

    def test_spot_fallback_is_independent(self):
        b=Book([(100,10)],[(101,10)],T,.1,None,"rest",0)
        self.r.record("Coinbase",None,b)
        self.r.record("Kraken",None,b)
        books,_=self.r.snapshot(self.c)
        self.assertEqual(set(books),{"Coinbase","Kraken"})

    def test_http_date_and_age_must_be_valid(self):
        self.assertEqual(http_age({"Date":formatdate(T-1,usegmt=True),"Age":"0"},T),1)
        self.assertEqual(http_age({"Date":formatdate(T,usegmt=True),"Age":"12"},T),12)
        for h in ({},{"Date":formatdate(T+30,usegmt=True)},{"Date":formatdate(T,usegmt=True),"Age":"nan"}):
            with self.assertRaises(ValueError):http_age(h,T)

    def test_pm_rest_wrong_contract_or_missing_exchange_timestamp_fails(self):
        import datetime
        d={"marketData":{"marketSlug":"wrong","state":"MARKET_STATE_OPEN",
           "bids":[{"px":{"value":".4"},"qty":"10"}],"offers":[{"px":{"value":".6"},"qty":"10"}]}}
        with patch("horizon.feeds.get",return_value=(d,T,.1,{"Date":formatdate(T,usegmt=True)})):
            with self.assertRaises(ValueError):pm_book(self.c)
            d["marketData"]["marketSlug"]=self.c.slug
            with self.assertRaises(ValueError):pm_book(self.c)
            d["marketData"]["transactTime"]=datetime.datetime.fromtimestamp(T,datetime.timezone.utc).isoformat()
            self.assertTrue(pm_book(self.c).fresh(T))

    def test_rest_book_uses_bounded_fresh_request_bucket(self):
        import datetime
        from unittest.mock import patch
        stamp=datetime.datetime.fromtimestamp(T,datetime.timezone.utc).isoformat()
        d={"marketData":{"marketSlug":self.c.slug,"state":"MARKET_STATE_OPEN","transactTime":stamp,
           "bids":[{"px":{"value":".4"},"qty":"10"}],"offers":[{"px":{"value":".6"},"qty":"10"}]}}
        with patch("horizon.feeds.time.time",return_value=T+1.5),patch("horizon.feeds.get",return_value=(d,T,.1,{"Date":formatdate(T,usegmt=True)})) as get:
            self.assertTrue(pm_book(self.c).fresh(T));self.assertTrue(pm_book(self.c).fresh(T))
            self.assertEqual(get.call_args_list[0],get.call_args_list[1])
            self.assertTrue(get.call_args.args[0].endswith("/book?_ts=1800000000"))
        with patch("horizon.feeds.get",return_value=(d,T,.1,{"Date":formatdate(T,usegmt=True),"Age":"15"})):
            self.assertFalse(pm_book(self.c).fresh(T))

