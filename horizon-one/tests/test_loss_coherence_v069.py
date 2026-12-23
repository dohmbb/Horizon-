import os,tempfile,unittest
from horizon.engine import Engine
from horizon.model import exit_analysis,entry_analysis,reentry_analysis
from horizon.feeds import Book,Contract

class LossCoherence(unittest.TestCase):
    def sample(self,t,side="UP",p=.446,market=.455,raw=.440,bid=.45,ask=.46,spot=46576.20,tau=795):
        b=Book([(bid,10000)],[(ask,10000)],t,.1,t,"stream")
        f=dict(p_up=p,raw=raw,market=market,spot=spot,strike=46581.19,sigma=.001,tau=tau,contract_seconds=900,margin=.018)
        if side=="DOWN":
            b=b.opposite();f.update(p_up=1-p,market=1-market,raw=1-raw,spot=2*f["strike"]-spot)
        return f,b
    def test_actual_losses_not_forced_by_thirty_seconds_or_near_strike(self):
        for side in ("UP","DOWN"):
            for qty,cost,p,market,raw,bid,ask,tau in [(27,15.58,.446,.455,.440,.45,.46,795),(25,14.43,.406,.435,.390,.43,.44,676)]:
                pos=dict(side=side,qty=qty,cost=cost,opened=0,entry_probability=.634,entry_market_probability=.555)
                for i in range(0,101,5):
                    f,b=self.sample(100+i,side,p,market,raw,bid,ask,tau=tau-i)
                    n,why,_,d=exit_analysis(f,b,pos,100+i)
                    pos["risk_confirmation"]=d["risk_confirmation"]
                    self.assertIsNone(n)
                    self.assertTrue(d["adverse_candidate"])
                    self.assertFalse(d["thesis_invalidated"])
                self.assertTrue(d["risk_persistent"])
                self.assertFalse(d["risk_override_allowed"])
    def test_distant_sustained_weakness_or_material_value_still_exits(self):
        pos=dict(side="UP",qty=27,cost=15.58,opened=0,entry_probability=.634,entry_market_probability=.555)
        for i in range(0,51,5):
            f,b=self.sample(100+i,p=.30,market=.32,raw=.25,bid=.30,ask=.34,spot=46530,tau=795-i)
            n,_,_,d=exit_analysis(f,b,pos,100+i);pos["risk_confirmation"]=d["risk_confirmation"]
            if n:break
        self.assertEqual(n,27);self.assertTrue(d["thesis_invalidated"])
        for t in range(200,241,5):
            f,b=self.sample(t,p=.25,market=.43,raw=.30,bid=.43,ask=.44)
            n,why,_,d=exit_analysis(f,b,pos,t);pos["value_exit_state"]=d["value_exit_state"]
            if n:break
        self.assertEqual(n,27);self.assertIn("material net advantage",why)
    def test_repeat_same_price_blocked_but_stronger_confirmed_retry_allowed(self):
        for side in ("UP","DOWN"):
            h={side:dict(side=side,ts=0,probability=.446,raw=.440,market=.455,net_sale=11.69/27,adverse=True,pnl=-3.89,basis=15.58/27,entry_probability=.634,loss_count=1)}
            f,b=self.sample(100,side,p=.631,market=.555,raw=.684,bid=.55,ask=.56,spot=46593.88,tau=715)
            e,d=entry_analysis(f,b,1000,1000);self.assertEqual(e[1],side)
            ok,why,_,info=reentry_analysis(f,b,e,d,h,100,actual_cost=.5772)
            self.assertFalse(ok);self.assertIn("original losing entry",why)
            conf=None
            for t in range(100,131,5):
                f,b=self.sample(t,side,p=.72,market=.56,raw=.80,bid=.55,ask=.56,spot=46600,tau=715-(t-100))
                e,d=entry_analysis(f,b,1000,1000)
                ok,why,conf,info=reentry_analysis(f,b,e,d,h,t,conf)
                if t<125:self.assertFalse(ok)
                else:self.assertTrue(ok)
            # Actual fill price must still beat the original entry.
            self.assertFalse(reentry_analysis(f,b,e,d,h,130,conf,actual_cost=.70)[0])
    def test_loss_memory_restored_from_ledger(self):
        t=1800000000.
        with tempfile.TemporaryDirectory() as root:
            e=Engine(os.path.join(root,"paper.db"));c=Contract("15m",t-100,t+800,46581,True)
            e.trade(t-30,c,"UP","BUY",27,15.12,.46,None,"Later-book fill")
            e.decision(t-30,c,"BUY","Paper buy filled",dict(p_up=.634))
            e.trade(t,c,"UP","SELL",27,12.15,.46,-3.89,"Sell: corroborated thesis deterioration")
            e.decision(t,c,"SELL","Paper sell filled",dict(p_up=.446,raw=.440,market=.455))
            e.db.commit();s=e.state()
            s.update(exit_memory_slug=c.slug,exit_memory={"UP":{"ts":t}},exit_memory_policy="old")
            e.window_exit_memory(s,c);m=s["exit_memory"]["UP"]
            self.assertAlmostEqual(m["basis"],15.58/27);self.assertEqual(m["entry_probability"],.634)
            self.assertEqual(m["loss_count"],1)
            e.db.close()

