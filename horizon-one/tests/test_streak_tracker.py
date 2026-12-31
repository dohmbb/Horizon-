"""Deterministic unit fixtures only; not historical trading results."""
import unittest
from horizon.feeds import Book, Contract
from horizon import streak_tracker as t

def record(start,side="UP",outcome="DOWN",official=True):
    r=dict(start=start,slug=f"window-{start}",side=side,at=start+1,
           status=("won" if side==outcome else "lost") if official else "locked")
    if official:r["outcome"]=outcome
    else:r["price_check"]=dict(outcome=outcome,correct=side==outcome)
    return r

def book(when,ask=.48,bid=.46,depth=500):
    return Book([(bid,depth)],[(ask,depth)],when+.01,0.,when,source="stream")

def fixture(start=3600):
    previous=[record(start-2700),record(start-1800),record(start-900,official=False)]
    r=dict(start=start,slug=f"window-{start}",status="locked",side="UP",at=start+1)
    return dict(opening=dict(recent=previous[:2],pending={previous[2]["slug"]:previous[2]},latest=r)),Contract(r["slug"],start,start+900,100,True)

class TrackerTests(unittest.TestCase):
    def test_three_wrong_four_right_and_missed(self):
        d,c=fixture()
        self.assertEqual(t.signal(d["opening"],c.start)[0],"follow")
        d["opening"]["pending"].clear()
        self.assertIsNone(t.signal(d["opening"],c.start)[0])
        o=dict(recent=[record(c.start-i*900,outcome="UP") for i in range(1,5)])
        self.assertEqual(t.signal(o,c.start)[0],"oppose")
        o["recent"].append(record(c.start-4500,outcome="UP"))
        self.assertIsNone(t.signal(o,c.start)[0])
    def test_different_prices_and_fee_budget(self):
        low,_=t.buy([(.37,100)],65,5,0,0,.11)
        high,_=t.buy([(.62,100)],65,5,0,0,.11)
        self.assertGreater(low["qty"],high["qty"])
        self.assertGreater(low["fee"],0)
        self.assertLessEqual(low["cost"],5)
        self.assertLessEqual(high["cost"],5)
    def test_recovery_net_target_and_shrinks(self):
        for n,debt in [(1,5),(2,11),(3,23)]:
            fill,_=t.buy([(.39,10),(.44,500)],200,5,debt,n,.11)
            self.assertGreaterEqual(fill["qty"]-fill["cost"]+1e-9,debt*(1+.3/2**(n-1)))
            self.assertEqual(fill["target"],debt*(1+.3/2**(n-1)))
    def test_bankroll_not_depth_failure(self):
        self.assertEqual(t.buy([(.62,1000)],7,5,20,2,.11)[1],"Bankroll cannot fund recovery")
        self.assertEqual(t.buy([(.44,1)],65,5,20,2,.11)[1],"Insufficient observed depth for recovery")
    def test_reaction_depth_and_three_accounts(self):
        d,c=fixture();events=[];vis=(c.start,c.start+2)
        t.step(d,c,[],vis[1],events,vis)
        q3=book(vis[1]+3.1);q4=book(vis[1]+4.1,ask=.51)
        t.step(d,c,[q3,q4],vis[1]+4.3,events,vis)
        a=t.state(d)["accounts"]
        self.assertEqual([a[str(b)]["positions"][c.slug]["opening_side"] for b in t.BASES],["UP"]*3)
        self.assertEqual([a[str(b)]["positions"][c.slug]["price"] for b in t.BASES],[.51]*3)
        self.assertEqual(len([x for k,x in events if x["kind"]=="trade_entry"]),3)
        t.step(d,c,[q3,q4],vis[1]+4.4,events,vis)
        self.assertEqual(len([x for k,x in events if x["kind"]=="trade_entry"]),3)
    def test_missing_quote_not_fabricated(self):
        d,c=fixture();events=[];vis=(c.start,c.start+2)
        t.step(d,c,[],vis[1],events,vis)
        t.step(d,c,[],vis[1]+6.1,events,vis)
        self.assertEqual(t.state(d)["missing"],3)
        for a in t.state(d)["accounts"].values():
            self.assertEqual(a["cash"],65);self.assertFalse(a["positions"])
    def test_provisional_loss_does_not_double_count(self):
        d,c=fixture();events=[];vis=(c.start,c.start+2)
        t.step(d,c,[],vis[1],events,vis)
        t.step(d,c,[book(vis[1]+4.1)],vis[1]+4.3,events,vis)
        a=t.state(d)["accounts"]["5"];cost=a["positions"][c.slug]["cost"]
        d["opening"]["pending"][c.slug]=record(c.start,official=False)
        t.step(d,None,[],c.end+1,events,vis)
        self.assertEqual(a["debt"],cost);self.assertEqual(a["losses"],0)
        d["opening"]["recent"].append(record(c.start));d["opening"]["pending"].pop(c.slug)
        t.step(d,None,[],c.end+5,events,vis)
        self.assertEqual(a["debt"],cost);self.assertEqual(a["losses"],1)
        self.assertEqual(a["cash"],round(65-cost,2))
    def test_early_sale_requires_depth_and_fee(self):
        d,c=fixture();events=[];vis=(c.start,c.start+2)
        t.step(d,c,[],vis[1],events,vis)
        t.step(d,c,[book(vis[1]+4.1)],vis[1]+4.3,events,vis)
        a=t.state(d)["accounts"]["5"]
        t.step(d,c,[book(vis[1]+10,ask=.99,bid=.98,depth=1)],vis[1]+10.2,events,vis)
        self.assertTrue(a["positions"])
        t.step(d,c,[book(vis[1]+11,ask=.99,bid=.98)],vis[1]+11.2,events,vis)
        self.assertFalse(a["positions"]);self.assertEqual(a["wins"],1);self.assertIsNone(a["mode"])
        self.assertGreater(a["recent"][-1]["exit_fee"],0)

if __name__=="__main__":unittest.main()
