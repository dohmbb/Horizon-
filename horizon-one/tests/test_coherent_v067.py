import os,tempfile,unittest
from unittest.mock import patch
from horizon.engine import Engine,VERSION
from horizon.feeds import Book,Contract
from horizon.model import entry_analysis,exit_analysis,reentry_analysis

class Coherence(unittest.TestCase):
    def book(self,bid,ask,t=100):
        return Book([(bid,10000)],[(ask,10000)],t,.1,t,"stream")
    def entry(self,p,market,raw,b,exit_history,t=100,confirm=None):
        f=dict(p_up=p,market=market,raw=raw,margin=.018)
        e,d=entry_analysis(f,b,1000,1000)
        self.assertIsNotNone(e)
        return reentry_analysis(f,b,e,d,exit_history,t,confirm)
    def test_observed_same_side_chase_and_mirror(self):
        for side in ("UP","DOWN"):
            b=self.book(.52,.53)
            p,market,raw=.583,.525,.620
            if side=="DOWN":b=b.opposite();p,market,raw=1-p,1-market,1-raw
            h={side:dict(side=side,ts=60,probability=.611,raw=.658,market=.535,net_sale=.506,adverse=False)}
            ok,why,_,d=self.entry(p,market,raw,b,h)
            self.assertFalse(ok);self.assertIn("not materially improved",why)
            self.assertLess(d["improvement"],0)
    def test_improved_price_and_improved_forecast_allow_reentry(self):
        h={"UP":dict(side="UP",ts=60,probability=.61,raw=.66,market=.535,net_sale=.506,adverse=False)}
        self.assertTrue(self.entry(.61,.48,.65,self.book(.46,.47),h)[0])
        self.assertTrue(self.entry(.72,.55,.78,self.book(.53,.54),h)[0])
        self.assertTrue(self.entry(.583,.525,.62,self.book(.52,.53),{})[0])
    def test_reversal_must_be_corroborated_and_persistent(self):
        h={"DOWN":dict(side="DOWN",ts=60,probability=.587,raw=.547,market=.645,net_sale=.624,adverse=False)}
        # This is the observed real directional move, not an automatic flip.
        ok,why,conf,_=self.entry(.536,.435,.602,self.book(.43,.44,100),h)
        self.assertFalse(ok);self.assertIn("awaiting",why)
        self.assertFalse(self.entry(.536,.435,.602,self.book(.43,.44,100),h,106,conf)[0])
        self.assertTrue(self.entry(.536,.435,.602,self.book(.43,.44,106),h,106,conf)[0])
        self.assertFalse(self.entry(.536,.36,.602,self.book(.35,.36,106),h,106,conf)[0])
        self.assertFalse(self.entry(.536,.435,.602,self.book(.43,.44,120),h,120,conf)[0])
    def test_trailing_sale_that_disagrees_with_entry_is_held_but_real_exit_available(self):
        # Approximate actual observed 39-share UP case.
        for side in ("UP","DOWN"):
            b=self.book(.523,.54)
            f=dict(p_up=.611,market=.535,raw=.658,margin=.018,tau=450,contract_seconds=900)
            if side=="DOWN":
                b=b.opposite();f.update(p_up=1-.611,market=1-.535,raw=1-.658)
            p=dict(side=side,qty=39,cost=39*.46,opened=0,peak_net=.63,entry_probability=.536,entry_market_probability=.435)
            n,why,_,d=exit_analysis(f,b,p,100)
            self.assertTrue(d["trailing_triggered"]);self.assertTrue(d["entry_exit_conflict"])
            self.assertIsNone(n);self.assertIn("contradicts",why)
            f["p_up"]=.35 if side=="UP" else .65
            self.assertIsNotNone(exit_analysis(f,b,p,100)[0])
    def test_memory_survives_restart_and_window_rollover(self):
        t=1800000000.
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"paper.db");e=Engine(path)
            c=Contract("15m-test",t-100,t+800,50000,True)
            f=dict(p_up=.611,raw=.658,market=.535)
            # Mimic a pre-upgrade recorded exit, then start new worker.
            e.trade(t,c,"UP","SELL",39,20.397,.663,None,"Sell: protect meaningful peak profit")
            e.decision(t,c,"SELL","Paper sell filled",f);e.db.commit()
            e.db.close();e=Engine(path);s=e.state();e.window_exit_memory(s,c)
            self.assertAlmostEqual(s["exit_memory"]["UP"]["net_sale"],.506,places=3)
            e.save(s);e.db.commit();e.db.close()
            e=Engine(path);s=e.state();e.window_exit_memory(s,c)
            self.assertIn("UP",s["exit_memory"])
            c2=Contract("next",c.end,c.end+900,50000,True);e.window_exit_memory(s,c2)
            self.assertEqual(s["exit_memory"],{});self.assertIsNone(s["reversal_confirmation"]);e.db.close()
    def test_pending_buy_revalidates_exit_memory(self):
        t=1800000000.
        with tempfile.TemporaryDirectory() as root:
            e=Engine(os.path.join(root,"paper.db"))
            c=Contract("15m-test",t-100,t+800,50000,True)
            s=e.state();e.remember_exit(s,c,t-60,"UP",39,20.397,.663,"Sell: protect meaningful peak profit",dict(p_up=.611,raw=.658,market=.535))
            # Simulate a strong intent already stored by the worker.
            s["pending"]=dict(version=VERSION,action="BUY",slug=c.slug,side="UP",qty=9,ts=t-1,book_ts=t-1,exchange_ts=t-1,limit=.70)
            e.save(s);e.db.commit()
            b={"Coinbase":Book([(50020,5)],[(50022,5)],t,.1),"Kraken":Book([(50021,5)],[(50023,5)],t,.1),"Polymarket US":self.book(.52,.53,t)}
            f=dict(p_up=.583,raw=.62,market=.525,margin=.018,spot=50021,disagreement=.00002,regime="normal",tau=800)
            with patch("horizon.engine.feature_vector",return_value=f):e.step(t,c,b)
            s=e.state()
            self.assertIsNone(s["position"]);self.assertIsNone(s["pending"])
            self.assertIn("not materially improved",s["health"]);self.assertEqual(s["cash"],1000)
            self.assertEqual(e.dashboard()["order_outcomes"],{"CANCEL":1})
            e.db.close()

if __name__=="__main__":unittest.main()

