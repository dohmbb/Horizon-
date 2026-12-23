import os,tempfile,unittest
from unittest.mock import patch
from horizon.model import exit_analysis
from horizon.engine import Engine,VERSION
from horizon.feeds import Book,Contract

class RecoveryExit(unittest.TestCase):
    def snapshot(self,t=100,side="UP",tau=624,p=.426,market=.415,raw=.433,bid=.41,ask=.42,spot=46637.24):
        b=Book([(bid,1000)],[(ask,1000)],t,.1,t,"stream")
        f=dict(p_up=p,market=market,raw=raw,tau=tau,contract_seconds=900,
               spot=spot,strike=46642.03,sigma=.001,margin=.018)
        if side=="DOWN":
            b=b.opposite()
            f.update(p_up=1-p,market=1-market,raw=1-raw,spot=2*f["strike"]-spot)
        pos=dict(side=side,qty=21,cost=11.28,opened=84,entry_probability=.587,entry_market_probability=.515)
        return f,b,pos
    def evaluate(self,t,side="UP",pos=None,event=None,**kwargs):
        f,b,p=self.snapshot(t,side,**kwargs)
        if event is not None:b.exchange_ts=event
        if pos is None:pos=p
        n,reason,limit,d=exit_analysis(f,b,pos,t)
        pos["risk_confirmation"]=d.get("risk_confirmation");pos["value_exit_state"]=d.get("value_exit_state")
        return n,reason,d,pos
    def test_observed_loss_held_both_directions_then_confirmed(self):
        for side in ("UP","DOWN"):
            n,reason,d,pos=self.evaluate(100,side)
            self.assertIsNone(n);self.assertTrue(d["adverse_candidate"])
            self.assertFalse(d["thesis_invalidated"]);self.assertIn("sustained",reason)
            self.assertAlmostEqual(d["net_exit_value"],8.26,places=2)
            self.assertGreater(d["hold_expected_value"],d["net_exit_value"])
            for t in (105,110,115,120):
                n,_,d,pos=self.evaluate(t,side,pos,tau=724-t)
                self.assertIsNone(n)
            n,_,d,pos=self.evaluate(125,side,pos,tau=599)
            self.assertIsNone(n);self.assertFalse(d["thesis_invalidated"])
    def test_recovery_and_stale_observations_reset_confirmation(self):
        _,_,_,pos=self.evaluate(100)
        _,_,_,pos=self.evaluate(105,pos=pos)
        n,_,d,pos=self.evaluate(106,pos=pos,p=.57,market=.50,raw=.60,bid=.49,ask=.51)
        self.assertIsNone(n);self.assertIsNone(d["risk_confirmation"])
        _,_,d,pos=self.evaluate(107,pos=pos)
        self.assertEqual(d["risk_confirmation_seconds"],0)
        _,_,d,pos=self.evaluate(112,pos=pos,event=107)
        self.assertEqual(d["risk_confirmation_seconds"],0)
        _,_,d,pos=self.evaluate(130,pos=pos)
        self.assertEqual(d["risk_confirmation_seconds"],0)
    def test_emergency_late_value_and_profit_exits_remain(self):
        n,_,d,_=self.evaluate(100,p=.15,market=.20,raw=.12,bid=.19,ask=.21)
        self.assertEqual(n,21);self.assertTrue(d["emergency_risk_exit"])
        n,_,d,_=self.evaluate(100,tau=45)
        self.assertEqual(n,21);self.assertTrue(d["thesis_invalidated"])
        n,reason,d,pos=self.evaluate(100,p=.25,market=.415,raw=.30)
        self.assertIsNone(n);self.assertTrue(d["value_confirmation_pending"])
        for t in range(105,131,5):
            n,reason,d,pos=self.evaluate(t,pos=pos,p=.25,market=.415,raw=.30,tau=724-t)
            if n:break
        self.assertEqual(n,21);self.assertIn("material net advantage",reason)
        f,b,pos=self.snapshot(150,p=.45,market=.62,raw=.45,bid=.61,ask=.63)
        pos["peak_net"]=.80
        n,_,_,d=exit_analysis(f,b,pos,150)
        self.assertEqual(n,21);self.assertTrue(d["profit_trailing"])
    def test_trailing_cannot_force_unconfirmed_loss(self):
        f,b,pos=self.snapshot(150)
        pos["peak_net"]=.85
        n,_,_,d=exit_analysis(f,b,pos,150)
        self.assertIsNone(n);self.assertTrue(d["trailing_triggered"])
        self.assertTrue(d["loss_trailing_guard"]);self.assertFalse(d["profit_trailing"])
    def test_pending_risk_sell_cancelled_on_recovery(self):
        t=1800000000.
        with tempfile.TemporaryDirectory() as root:
            e=Engine(os.path.join(root,"paper.db"))
            c=Contract("test",t-276,t+624,46642.03,True)
            s=e.state()
            f,b,pos=self.snapshot(t)
            pos.update(slug=c.slug,opened=t-45)
            pos["risk_confirmation"]=dict(policy="recovery-v1",first=t-30,last=t-1,first_event=t-30,last_event=t-1,count=12)
            s["position"]=pos;s["cash"]=1000-pos["cost"]
            s["pending"]=dict(version=VERSION,action="SELL",slug=c.slug,side="UP",qty=21,ts=t-1,book_ts=t-1,exchange_ts=t-1,limit=.36)
            e.save(s);e.db.commit()
            f,b,_=self.snapshot(t,p=.57,market=.50,raw=.60,bid=.49,ask=.51)
            books={"Coinbase":Book([(46637,5)],[(46639,5)],t,.1),"Kraken":Book([(46637,5)],[(46639,5)],t,.1),"Polymarket US":b}
            with patch("horizon.engine.feature_vector",return_value=f):e.step(t,c,books)
            s=e.state()
            self.assertIsNone(s["pending"]);self.assertEqual(s["position"]["qty"],21)
            self.assertIsNone(s["position"]["risk_confirmation"])
            self.assertEqual(e.dashboard()["order_outcomes"],{"CANCEL":1})
            e.db.close()

