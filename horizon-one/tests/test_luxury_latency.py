import unittest
from horizon import luxury_latency as lat, luxury_match as lm
from horizon.feeds import Book,Contract
from horizon.luxury import init,position

def book(t,ask=.41,depth=40,source="stream",received=None,latency=0.):
    return Book([(ask-.02,depth)],[(ask,depth)],t if received is None else received,latency,t,source)
def order(t=100,action="BUY",side="UP",limit=.41,qty=10):
    return dict(id="fixed",slug="a",end=200,side=side,action=action,qty=qty,limit=limit,at=t,
                paper=dict(qty=qty,gross=4.10,fee=.17))
def calibration():
    return lat.Calibration().estimate(100,[(98,.1),(99,.2),(99.5,.3)])

class LatencyAuditTest(unittest.TestCase):
    def test_calibration_uses_measured_median_and_expiry(self):
        cal=lat.Calibration()
        self.assertIsNone(cal.estimate(100,[(99,.2)])["arrival_p50_ms"])
        a=cal.estimate(100,[(98,.1),(99,.2),(99.5,.3)])
        self.assertEqual(a["arrival_p50_ms"],100);self.assertEqual(a["arrival_p90_ms"],150)
        self.assertIsNone(a["actual_order_latency_ms"])
        self.assertIsNone(cal.estimate(250,[(98,.1),(99,.2),(99.5,.3)])["arrival_p50_ms"])
        for t in (97,98,99):
            b=book(t,source="rest",latency=.4)
            cal.observe_rest("a",b);cal.observe_rest("a",b)
        a=cal.estimate(100,[])
        self.assertEqual(a["samples"],3);self.assertEqual(a["arrival_p50_ms"],200)
        self.assertEqual(a["source"],"public market REST round trip")

    def test_bracket_stable_full_partial_missed_and_fixed_price(self):
        for expected,ask,depth in (("full",.41,40),("partial",.41,4),("missed",.43,40)):
            m={};lat.record(m,order(),book(99.99),calibration());r=m["runner"]
            lat.advance(m,{},{"a":[book(100.08,ask,depth),book(100.12,ask,depth)]},100.2)
            self.assertEqual(r[expected],1);self.assertEqual(r["stable_compared"],1)
            self.assertEqual(r["recent"][0]["projected_fill"],expected)
            self.assertIsNone(r["recent"][0]["actual_fill"])
            self.assertEqual(len(r["pending"]),0)

    def test_unstable_book_not_claimed_stable_match(self):
        m={};lat.record(m,order(),book(99.99),calibration())
        lat.advance(m,{},{"a":[book(100.08),book(100.12,.43)]},100.2)
        r=m["runner"];self.assertEqual(r["uncertain"],1)
        self.assertEqual(r["projected_full"],1)
        self.assertIsNone(r["match_pct"]);self.assertEqual(r["coverage_pct"],0.)

    def test_missing_future_and_no_calibration_unobservable(self):
        m={};lat.record(m,order(),book(99.99),calibration())
        lat.advance(m,{},{"a":[book(100.05)]},100.2)
        self.assertEqual(len(m["runner"]["pending"]),1)
        lat.advance(m,{}, {},109)
        self.assertEqual(m["runner"]["unobservable"],1)
        lat.record(m,order(),book(99.99),{"arrival_p50_ms":None})
        self.assertEqual(m["runner"]["unobservable"],2)
        self.assertIsNone(m["runner"]["match_pct"])

    def test_no_future_receipt_or_future_clock(self):
        m={};lat.record(m,order(),book(99.99),calibration())
        lat.advance(m,{},{"a":[book(100.12,received=101.0),book(100.14,received=100.10)]},100.2)
        self.assertEqual(len(m["runner"]["pending"]),1)

    def test_match_integration_does_not_mutate_funds(self):
        s=init();v=s["engines"]["Echo Original"];m=lm.state(v)
        c=Contract("a",0,200,100,True);p=position(c,"UP",10,4.1,.17,100,.7,"Echo")
        lm.record(m,p,"BUY",10,4.1,.17,.41,{"a":book(99.99)},100,calibration=calibration())
        lm.observe(s,lm.before(s),{"a":book(100.12)},100.2,[],calibration=calibration(),history={"a":[book(100.08),book(100.12)]})
        self.assertEqual(m["runner"]["full"],1)
        self.assertEqual(v["cash"],1000.);self.assertFalse(v["positions"])

