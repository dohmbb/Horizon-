import tempfile,os,unittest,math
from horizon import v5_policy as p
from horizon.v5_engine import EngineV5
from horizon.feeds import Book
from test_multihorizon_v0611 import T,books
from test_v5 import state, feature, fixture

def history():
    return {"windows":{"last20":{"count":19,"avg_win":2.67,"avg_loss":5.51,"win_rate":8/19,
            "profit_factor":.35,"expectancy":-39.24/19}},"sides":{}}

class PayoffV502(unittest.TestCase):
    def test_history_and_payout_adjustment_both_sides(self):
        for side in ("UP","DOWN"):
            s=state();b=fixture(T,None,side)["Polymarket US"];f=feature(side)
            neutral,_=p.candidate(f,b,side,s,"m",.0695,.85,False)
            s["profitability_summary"]=history()
            weak,_=p.candidate(f,b,side,s,"m",.0695,.85,False)
            self.assertIsNotNone(weak);self.assertLess(weak["reserve"],neutral["reserve"])
            self.assertGreater(weak["ev"],0);self.assertLessEqual(weak["reserve"],weak["desired"])
            self.assertAlmostEqual(weak["max_loss"]+weak["max_win"],weak["qty"])
            self.assertAlmostEqual(weak["break_even_probability"],weak["reserve"]/weak["qty"])
            # Historical allowance does not recreate a full position after the
            # same contract has already realized material losses.
            s["v5_contract_losses"]={"m":weak["desired"]}
            self.assertIsNone(p.candidate(f,b,side,s,"m",.0695,.85,False)[0])
            self.assertIsNotNone(p.candidate(f,b,side,s,"different",.0695,.85,False)[0])
    def test_expensive_skinny_payoff_vs_discounted_positive_ev(self):
        self.assertLess(p.target(.98,.94,.01,1000,False),p.target(.7,.45,.01,1000,False))
        self.assertLess(p.payoff_quality(.98,.94),p.payoff_quality(.7,.45))
        self.assertGreater(p.target(.60,.30,.02,1000,False),0)
        self.assertEqual(p.target(.30,.40,.01,1000,False),0)
    def test_high_win_rate_with_net_losses_does_not_reward_risk(self):
        h=history();m=h["windows"]["last20"];m.update(win_rate=.90,avg_win=.10,avg_loss=5.,expectancy=-.41)
        self.assertLess(p.loss_allowance(h,"UP",10,.8,.5),5)
        m.update(avg_win=None,win_rate=0.,expectancy=-3.)
        self.assertLess(p.loss_allowance(h,"UP",10,.8,.5),10)
    def confirmed(self,f,pos,bid,ask,side):
        result=None
        for i in range(0,16,3):
            b=books(T+i,50000,bid,ask)["Polymarket US"]
            if side=="DOWN":b=b.opposite()
            result=p.settlement_exit(f,b,pos,T+i,.0695,history())
            pos["value_exit_state"]=result[3].get("value_exit_state")
            if result[0]:break
        return result
    def test_small_win_hold_when_no_net_value_advantage_both_sides(self):
        for side in ("UP","DOWN"):
            f=feature(side,tau=90);f.update(p_up=.96 if side=="UP" else .04,market=.965 if side=="UP" else .035)
            f.update(margin=.01,stress_probability_up=f["p_up"],stress_probability_down=1-f["p_up"])
            pos=dict(side=side,qty=10,cost=9.4,opened=T-50,entry_probability=.95,entry_market_probability=.94)
            q,_,_,d=self.confirmed(f,pos,.955,.965,side)
            self.assertIsNone(q);self.assertGreater(d["cashout_pnl"],0)
    def test_penny_profit_is_allowed_if_continuation_is_worse(self):
        f=feature();f.update(p_up=.35,market=.4,stress_probability_up=.30)
        pos=dict(side="UP",qty=10,cost=5.,opened=T-60,entry_probability=.65,entry_market_probability=.6)
        q,_,_,d=self.confirmed(f,pos,.53,.55,"UP")
        self.assertEqual(q,10);self.assertGreater(d["cashout_pnl"],0)
    def test_deteriorating_position_can_sell_before_full_loss(self):
        f=feature();f.update(p_up=.28,market=.31,stress_probability_up=.20,margin=.04)
        pos=dict(side="UP",qty=10,cost=5.,opened=T-60,entry_probability=.66,entry_market_probability=.6)
        q,_,_,d=self.confirmed(f,pos,.38,.40,"UP")
        self.assertEqual(q,10);self.assertTrue(d["risk_exit"])
        self.assertGreater(d["cashout_pnl"],-5.)
    def test_stale_same_book_never_confirms(self):
        f=feature();f.update(p_up=.25,market=.3,stress_probability_up=.2)
        pos=dict(side="UP",qty=10,cost=5.,opened=T-60,entry_probability=.66,entry_market_probability=.6)
        b=books(T,50000,.4,.42)["Polymarket US"]
        for i in range(0,30,3):
            q,_,_,d=p.settlement_exit(f,b,pos,T+i,.0695,history());pos["value_exit_state"]=d["value_exit_state"]
            self.assertIsNone(q)
    def test_migrate_current_v501_and_older_v500(self):
        for old in p.COMPATIBLE_WORKERS:
            with tempfile.TemporaryDirectory() as tmp:
                e=EngineV5(os.path.join(tmp,"db"));s=e.state();e.migrate(s,T)
                s.update(worker_version=old,cash=977.)
                s["v5_positions"]={"a":dict(slug="a",side="UP",qty=10,cost=8.),"b":dict(slug="b",side="DOWN",qty=10,cost=7.)}
                s["awaiting_settlement"]={"old":dict(qty=8,cost=8.)}
                e.migrate(s,T+1)
                self.assertEqual(s["cash"],977.);self.assertEqual(len(s["v5_positions"]),2)
                self.assertEqual(s["awaiting_settlement"]["old"]["cost"],8.)
                self.assertEqual(s["worker_version"],p.WORKER);e.db.close()

