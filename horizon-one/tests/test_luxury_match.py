import unittest
from horizon.luxury import init,tick,position
from horizon.feeds import Book,Contract
from horizon import luxury_match as lm

def book(ts,ask=.41,depth=400):
    return Book([(ask-.02,depth)],[(ask,depth)],ts,0,ts)

class MatchTest(unittest.TestCase):
    def test_same_quote_match_and_later_miss(self):
        a=Contract("a",0,3600,100,True);s=init()
        v=s["engines"]["Echo Original"]
        v["pending"]={"legs":[{"slug":"a","limit":.41}]}
        before=lm.before(s)
        p=position(a,"UP",10,4.10,.17,900,.7,"Echo")
        v["positions"].append(p);v["pending"]=None
        lm.observe(s,before,{"a":book(900)},900,[])
        m=v["execution_match"]
        self.assertEqual(m["attempts"],1)
        self.assertIsNone(m["match_pct"])
        self.assertIsNone(m["pending"][0]["actual_fill"])
        funds=v["cash"];positions=list(v["positions"])
        lm.observe(s,lm.before(s),{"a":book(901,.43)},901,[])
        self.assertEqual(m["compared"],1)
        self.assertEqual(m["matches"],0)
        self.assertEqual(m["match_pct"],0)
        self.assertEqual(m["recent"][0]["later"]["qty"],0)
        self.assertIsNone(m["live_match_pct"])
        self.assertEqual(v["cash"],funds);self.assertEqual(v["positions"],positions)
    def test_later_identical_quote_and_expiry(self):
        a=Contract("a",0,3600,100,True);s=init()
        v=s["engines"]["Echo Original"];m=lm.state(v)
        p=position(a,"UP",10,4.10,.17,900,.7,"Echo")
        b=book(900)
        quote=lm.result(b,"UP","BUY",10,.41,900)
        lm.record(m,p,"BUY",10,quote["gross"],quote["fee"],.41,{"a":b},900)
        lm.observe(s,lm.before(s),{"a":b},901,[])
        self.assertEqual(m["compared"],0)
        lm.observe(s,lm.before(s),{"a":book(902)},902,[])
        self.assertEqual(m["match_pct"],100)
        lm.record(m,p,"BUY",10,quote["gross"],quote["fee"],.41,{"a":book(903)},903)
        lm.observe(s,lm.before(s),{},934,[])
        self.assertEqual(m["unavailable"],1);self.assertEqual(m["compared"],1)
    def test_directional_integration(self):
        a=Contract("a",0,3600,100,True);s=init()
        for t in (900,960):
            b=book(t,.755)
            f=dict(ts=t,minute=t//60,minute_event=t,prior_mid=.80,predictions={})
            tick(s,[(a,b,f)],{"a":b},t,[])
        v=s["engines"]["Dislocation"]
        self.assertEqual(len(v["positions"]),1)
        self.assertEqual(v["execution_match"]["attempts"],1)
        self.assertEqual(s["engines"]["Clock"]["execution_match"]["attempts"],0)
        b=book(961,.755)
        tick(s,[(a,b,dict(ts=961,minute=16,minute_event=960,prior_mid=.8,predictions={}))],{"a":b},961,[])
        self.assertEqual(v["execution_match"]["compared"],1)
        self.assertEqual(v["execution_match"]["match_pct"],100)

