import unittest
from dataclasses import dataclass
from horizon import candle_pattern as cp
from horizon.duo import account, arrival_quote, complete, fresh

def bars(values,start=0):
    return [[start+i*15,o,h,l,c,start+i*15+.1,start+i*15+14.9,.2] for i,(o,h,l,c) in enumerate(values)]

def bar(o,c):return (o,max(o,c)+.2,min(o,c)-.2,c)

class Patterns(unittest.TestCase):
    def test_all_six_both_directions(self):
        prefix=[bar(100,102)]*8
        examples={
          "Engulfing":[bar(104,102),bar(101.8,105)],
          "Pin bar":[(100,101,95,100.5),bar(100.5,103.5)],
          "Three-bar continuation":[bar(100,104),bar(104,103),bar(103,107)],
          "Three-bar reversal":[bar(104,100),bar(100,99),bar(99,104)],
          "Consolidation breakout":[bar(100,100.2),bar(100.2,100.1),bar(100.1,100.3),bar(100.3,106)],
          "Shrinking-candle reversal":[bar(108,104),bar(104,102),bar(102,101),bar(101,106)],
        }
        for label,pattern in examples.items():
            for sign in (1,-1):
                values=prefix+pattern
                if sign<0:values=[(200-o,200-l,200-h,200-c) for o,h,l,c in values]
                with self.subTest(label=label,sign=sign):
                    self.assertIn((label,sign),[(x[0],x[1]) for x in cp.patterns(bars(values))])
    def test_key_level_requires_two_distinct_pivots(self):
        rows=bars([bar(104,103),(103,104,100,103),bar(103,104),(104,105,100.4,104),bar(104,105)])
        lows,_=cp.key_levels(rows,.5)
        self.assertTrue(any(abs(v-100.2)<.01 for v in lows))
        self.assertFalse(cp.key_levels(rows[:3],.5)[0])
    def test_gap_and_forming_excluded(self):
        rows=bars([bar(100,102)]*12)
        rows[-2][7]=4
        self.assertNotIn("confirmed_at",cp.signal(rows,180))
        self.assertNotIn("confirmed_at",cp.signal(rows,179.9))
        self.assertNotIn("confirmed_at",cp.signal(rows,250))
    def test_causal_confirmed_setup(self):
        values=[bar(112,110), (110,111,100,109),bar(109,110),(110,111,100.2,109),bar(109,110),
                bar(110,108),bar(108,106),bar(106,104),bar(104,102),bar(102,103),
                bar(104,100.1),bar(99.9,105)]
        rows=bars(values)
        sig=cp.signal(rows,180)
        self.assertEqual(sig.get("side"),"UP",sig)
        self.assertEqual(sig.get("pattern"),"Engulfing",sig)
        self.assertAlmostEqual(sig["target"]-sig["entry_spot"],2*(sig["entry_spot"]-sig["stop"]))
        self.assertNotIn("confirmed_at",cp.signal(rows,179.9))

@dataclass
class Contract:
    slug:str="test"
    start:float=0
    end:float=900

class Book:
    def __init__(self,t,ask=.50,bid=.49,depth=1000,source="stream"):
        self.exchange_ts=t;self.received=t;self.asks=[(ask,depth)];self.bids=[(bid,depth)];self.source=source
    def fresh(self,now,max_age):return 0<=now-self.received<=max_age
    def valid(self):return bool(self.asks and self.bids)
    def opposite(self):
        return Book(self.exchange_ts,1-self.bids[0][0],1-self.asks[0][0],self.asks[0][1],self.source)

class Execution(unittest.TestCase):
    def setUp(self):
        self.v=account();self.c=Contract()
    def ov(self,t,spot=100):
        return dict(slug="test",at=t,spot_event=t,spot=spot,candle_signal=dict(status="Confirmed",pattern="Engulfing",side="UP",confirmed_at=180,entry_spot=100,stop=98,target=104,spot_risk=2))
    def tick(self,t,book,spot=100,history=(),delay=200):
        cp.tick(self.v,self.c,book,self.ov(t,spot),t,[],{"arrival_p50_ms":delay},history,arrival_quote,complete,fresh)
    def test_no_stale_or_reused_quote_fill(self):
        self.tick(180,Book(180))
        self.assertIsNotNone(self.v["pending"]);self.assertEqual(self.v["cash"],50)
        self.tick(180.19,Book(180.19));self.assertFalse(self.v["positions"])
        self.tick(180.3,Book(180.19));self.assertFalse(self.v["positions"])
        self.tick(180.4,Book(180.3));self.assertEqual(len(self.v["positions"]),1)
        self.assertGreater(self.v["fees"],0)
    def test_limit_miss_no_debit(self):
        self.tick(180,Book(180));self.tick(180.3,Book(180.3,ask=.52,bid=.51))
        self.assertFalse(self.v["positions"]);self.assertEqual(self.v["cash"],50);self.assertEqual(self.v["missed"],1)
    def test_partial_only_observed_depth(self):
        self.tick(180,Book(180));self.tick(180.3,Book(180.3,depth=70))
        self.assertEqual(self.v["positions"][0]["qty"],7);self.assertEqual(self.v["partial"],1)
    def test_refuse_shallow_or_unmeasured_orders(self):
        self.tick(180,Book(180,depth=100));self.assertFalse(self.v["pending"])
        self.tick(180.1,Book(180.1),delay=None);self.assertFalse(self.v["pending"])
    def test_invalidation_before_arrival(self):
        self.tick(180,Book(180));self.tick(180.1,Book(180.1),spot=97)
        self.assertIsNone(self.v["pending"]);self.assertEqual(self.v["cash"],50)
    def test_exit_requires_observed_arrival(self):
        self.tick(180,Book(180));self.tick(180.3,Book(180.3))
        self.tick(181,Book(181,ask=.65,bid=.64),spot=104)
        self.assertTrue(self.v["positions"][0].get("exit_order"))
        self.tick(181.1,Book(181.1,ask=.65,bid=.64),spot=104)
        self.assertTrue(self.v["positions"])
        self.tick(181.3,Book(181.3,ask=.65,bid=.64),spot=104)
        self.assertFalse(self.v["positions"]);self.assertGreater(self.v["realized"],0)
if __name__=="__main__":unittest.main()
