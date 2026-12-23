import os,tempfile
from unittest.mock import patch
from horizon.engine import Engine,VERSION
from horizon.feeds import Contract
import unittest
from horizon.model import exit_analysis
from horizon.feeds import Book

class ContinuationPolicy(unittest.TestCase):
    def check(self,t,pos,p,market,bid,ask,tau,raw=None,distance=.45,event=None):
        side=pos["side"]
        spot=46500*(1+(.001*distance if side=="UP" else -.001*distance))
        b=Book([(bid,10000)],[(ask,10000)],t,.1,t if event is None else event,"stream")
        f=dict(p_up=p,market=market,raw=p if raw is None else raw,tau=tau,contract_seconds=900,
               spot=spot,strike=46500,sigma=.001,margin=.018,exit_advantage=.015)
        if side=="DOWN":
            b=b.opposite();f.update(p_up=1-p,market=1-market,raw=1-f["raw"])
        n,reason,limit,d=exit_analysis(f,b,pos,t)
        pos["risk_confirmation"]=d["risk_confirmation"];pos["value_exit_state"]=d["value_exit_state"]
        return n,reason,d
    def test_observed_38_cent_win_not_cashed_out_at_279_seconds(self):
        for side in ("UP","DOWN"):
            pos=dict(side=side,qty=20,cost=12.92,opened=0,peak_net=.758,entry_probability=.691,entry_market_probability=.625)
            n,why,d=self.check(100,pos,.626,.685,.68,.69,279)
            self.assertIsNone(n);self.assertTrue(d["tiny_profit_guard"])
            self.assertAlmostEqual(d["net_exit_value"]-pos["cost"],.38,places=2)
            self.assertGreater(d["continuation_probability"],.65)
            # In the absence of deterioration it still holds after time passes.
            for t in range(105,141,5):
                n,why,d=self.check(t,pos,.626,.685,.68,.69,279-(t-100))
                self.assertIsNone(n)
    def test_observed_loss_ordinary_value_path_no_longer_bypasses_confirmation(self):
        for side in ("UP","DOWN"):
            pos=dict(side=side,qty=8,cost=4.78,opened=0,peak_net=.685,entry_probability=.629,entry_market_probability=.575)
            for t in range(100,146,5):
                n,why,d=self.check(t,pos,.765,.705,.70,.71,544-(t-100),distance=.59)
                self.assertIsNone(n)
            for t in (150,155,160):
                n,why,d=self.check(t,pos,.294,.365,.36,.37,488,raw=.251,distance=-.32)
                self.assertIsNone(n)
            self.assertGreater(d["continuation_probability"],.294)
            n,why,d=self.check(165,pos,.582,.525,.52,.53,415,distance=.11)
            self.assertIsNone(n)
            self.assertIsNone(pos["value_exit_state"].get("candidate_first"))
    def test_meaningful_early_value_exit_remains_with_persistence(self):
        pos=dict(side="UP",qty=20,cost=12.92,opened=0,peak_net=.66,entry_probability=.691,entry_market_probability=.625)
        for t in range(100,141,5):
            n,why,d=self.check(t,pos,.35,.65,.64,.66,300-(t-100),raw=.35,distance=-.2)
            if n:break
        self.assertEqual(n,20);self.assertIn("material net advantage",why)
        self.assertGreaterEqual(d["value_confirmation_seconds"],d["value_confirmation_target_seconds"])
    def test_repeated_event_cannot_complete_confirmation(self):
        pos=dict(side="UP",qty=20,cost=12.92,opened=0,peak_net=.66,entry_probability=.691,entry_market_probability=.625)
        for t in range(100,141,5):
            n,why,d=self.check(t,pos,.35,.65,.64,.66,300,raw=.35,distance=-.2,event=100)
            self.assertIsNone(n)
            self.assertEqual(d["value_confirmation_seconds"],0)
    def test_protection_does_not_force_late_uncertain_winner_to_hold(self):
        pos=dict(side="UP",qty=18,cost=10.39,opened=0,peak_net=.768,entry_probability=.622,entry_market_probability=.545)
        n,why,d=self.check(100,pos,.597,.615,.61,.62,143,distance=.30)
        self.assertEqual(n,18);self.assertTrue(d["profit_trailing"])
        # Independently corroborated late high-confidence winner is protected.
        n,why,d=self.check(105,pos,.95,.90,.84,.96,138,distance=1.)
        self.assertIsNone(n);self.assertTrue(d["late_settlement_guard"])
    def test_worker_persists_confirmation_and_cancels_if_value_recovers(self):
        t=1800000000.
        c=Contract("15m",t-600,t+300,46500,True)
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"paper.db");e=Engine(path)
            s=e.state();s["position"]=dict(slug=c.slug,side="UP",qty=20,cost=12.92,opened=t-100,peak_net=.66,entry_probability=.691,entry_market_probability=.625)
            s["cash"]=987.08;e.save(s);e.db.commit()
            def step(now,p,market,bid,ask):
                f=dict(p_up=p,raw=p,market=market,spot=46500,strike=46500,sigma=.001,
                       tau=c.end-now,contract_seconds=900,margin=.018,disagreement=.00001,regime="normal")
                books={"Coinbase":Book([(46499,5)],[(46501,5)],now,.1),"Kraken":Book([(46499,5)],[(46501,5)],now,.1),
                       "Polymarket US":Book([(bid,1000)],[(ask,1000)],now,.1,now,"stream")}
                with patch("horizon.engine.feature_vector",return_value=f):e.step(now,c,books)
            step(t,.35,.65,.64,.66)
            self.assertIsNone(e.state()["pending"])
            for dt in (5,10,15):step(t+dt,.35,.65,.64,.66)
            self.assertEqual(e.state()["pending"]["action"],"SELL")
            e.db.close();e=Engine(path)
            step(t+16,.70,.65,.64,.66)
            s=e.state()
            self.assertIsNone(s["pending"]);self.assertEqual(s["position"]["qty"],20)
            self.assertEqual(e.dashboard()["order_outcomes"],{"INTENT":1,"CANCEL":1})
            e.db.close()

