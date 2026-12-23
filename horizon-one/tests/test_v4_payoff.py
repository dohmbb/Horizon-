"""Deterministic and randomized paper-only payoff regressions."""
import os, random, tempfile, unittest
from unittest.mock import patch
from horizon import v3,v4
from horizon.engine import Engine
from horizon.feeds import Book,Contract
from test_multihorizon_v0611 import T,books
from test_v4_policy import history
import test_v3_policy

def signal(side,prob,market,tau=90,margin=.04):
    return dict(p_up=prob if side=="UP" else 1-prob,
                market=market if side=="UP" else 1-market, tau=tau,
                margin=margin,stress_probability_up=prob if side=="UP" else 1-prob,
                stress_probability_down=prob if side=="DOWN" else 1-prob)

def book(side,t,bid,ask,depth=1000):
    b=Book([(bid,depth)],[(ask,depth)],t,.1,t,"stream")
    return b if side=="UP" else b.opposite()

class PayoffTests(unittest.TestCase):
    def test_small_profit_vs_large_high_probability_payout(self):
        for side in ("UP","DOWN"):
            p=dict(side=side,qty=40,cost=32.,opened=T-100)
            f=signal(side,.95,.91)
            for off in (0,3,6,9):
                n,_,_,d=v4.exit(f,book(side,T+off,.83,.85),p,T+off)
                p["value_exit_state"]=d["value_exit_state"]
                self.assertIsNone(n)
                self.assertGreater(d["cashout_pnl"],.5)
                self.assertLess(d["cashout_pnl"],1)
                self.assertEqual(d["maximum_settlement_profit"],8)
                self.assertGreater(d["hold_expected_value"],d["net_exit_value"])
    def test_disagreement_haircut_cannot_create_profit_exit(self):
        # With a central 80% forecast, net cash-out at 79% is not a gain
        # in forward value even if the V3 risk haircut makes it appear so.
        for side in ("UP","DOWN"):
            f=signal(side,.80,.76,margin=.14)
            p=dict(side=side,qty=20,cost=15.,opened=T-100)
            b=book(side,T,.80,.82)
            _,_,_,old=v3.exit(f,b,p,T)
            _,_,_,new=v4.exit(f,b,p,T)
            self.assertGreaterEqual(old["liquidation_advantage"],v3.FLOOR)
            self.assertLess(new["liquidation_advantage"],v3.FLOOR)
            self.assertGreater(new["cashout_pnl"],0)
            self.assertIsNone(new["value_exit_state"])
    def test_small_gain_can_be_correct_when_odds_deteriorate(self):
        for side in ("UP","DOWN"):
            f=signal(side,.58,.84)
            p=dict(side=side,qty=40,cost=32.,opened=T-100)
            n,_,_,d=v4.exit(f,book(side,T,.83,.85),p,T)
            self.assertIsNone(n);p["value_exit_state"]=d["value_exit_state"]
            # Repeated polling is not a confirmation.
            self.assertIsNone(v4.exit(f,book(side,T,.83,.85),p,T+3)[0])
            n,_,required,d=v4.exit(f,book(side,T+4,.83,.85),p,T+4)
            self.assertEqual(n,40)
            self.assertGreaterEqual(d["net_liquidation"],required)
    def test_losing_risk_exit_remains_available_and_thin_depth(self):
        for side in ("UP","DOWN"):
            p=dict(side=side,qty=40,cost=32.,opened=T-100,entry_probability=.94,entry_market_probability=.85)
            f=signal(side,.25,.38,tau=180)
            self.assertIsNone(v4.exit(f,book(side,T,.36,.40,depth=3),p,T)[0])
            _,_,_,d=v4.exit(f,book(side,T,.36,.40,depth=20),p,T)
            self.assertTrue(d["risk_exit"]);p["value_exit_state"]=d["value_exit_state"]
            n,_,_,d=v4.exit(f,book(side,T+4,.36,.40,depth=20),p,T+4)
            self.assertEqual(n,5);self.assertLess(d["cashout_pnl"],0)
    def test_reversed_signal_cancels_confirmation(self):
        p=dict(side="UP",qty=40,cost=32.,opened=T-100)
        f=signal("UP",.58,.84);b=book("UP",T,.83,.85)
        _,_,_,d=v4.exit(f,b,p,T);p["value_exit_state"]=d["value_exit_state"]
        n,_,_,d=v4.exit(signal("UP",.95,.90),book("UP",T+4,.83,.85),p,T+4)
        self.assertIsNone(n);self.assertIsNone(d["value_exit_state"])
    def test_more_than_40_loss_and_small_wins_reduce_not_increase_risk(self):
        rows=history(True)
        for j in range(30):
            rows[2*j+1]["pnl"]=-5.18 if j%3==2 else .50
        s=v4.summarize(rows,T)
        self.assertLess(s["realized"]["all"],-40)
        self.assertLess(v4.sizing_factor(s,"UP")[0],.65)
        self.assertLess(v4.sizing_factor(s,"UP")[0],v4.sizing_factor({},"UP")[0])
    def test_expensive_thin_payoff_smaller_budget_and_positive_ev(self):
        for side in ("UP","DOWN"):
            f=signal(side,.975,.91,tau=600)
            f["profitability"]=v4.summarize(history(False,side),T)
            e,d=v4.entry(f,book(side,T,.90,.92),1000,1000)
            self.assertIsNotNone(e);d=d[side]
            self.assertLess(d["payoff_quality_scale"],1)
            self.assertLess(d["budget"],d["baseline_budget"])
            self.assertGreater(d["net_ev"],0)
            self.assertLessEqual(d["max_loss"],d["baseline_budget"])
    def test_randomized_invariants_both_sides(self):
        rng=random.Random(42)
        for i in range(2000):
            side=rng.choice(("UP","DOWN"));bid=rng.uniform(.01,.96);ask=min(.99,bid+rng.uniform(.005,.03))
            prob=rng.uniform(.01,.99);p=dict(side=side,qty=rng.randint(1,50),cost=0.,opened=T-100)
            p["cost"]=p["qty"]*rng.uniform(.05,.95)
            f=signal(side,prob,(bid+ask)/2,rng.choice((30,90,600,2400)),rng.uniform(.01,.20))
            b=book(side,T,bid,ask)
            n,_,_,d=v4.exit(f,b,p,T);self.assertIsNone(n)
            p["value_exit_state"]=d["value_exit_state"]
            n,_,required,d=v4.exit(f,book(side,T+5,bid,ask),p,T+5)
            if n:
                self.assertGreaterEqual(d["net_liquidation"]+1e-12,required)
                if d["cashout_pnl"]>=0:self.assertGreater(d["net_exit_value"],d["hold_expected_value"])
            if d["net_liquidation"]<d["continuation_probability"]:self.assertIsNone(n)
            e,diags=v4.entry(f,b,1000,1000)
            if e:
                de=diags[e[1]]
                self.assertGreater(de["net_ev"],0)
                self.assertLessEqual(de["max_loss"],de["baseline_budget"]+1e-9)
                self.assertLessEqual(de["qty"],de["baseline_qty"])
    def test_engine_holds_then_exits_on_changed_thesis_and_revalidates(self):
        helper=test_v3_policy.V3Policy()
        for side in ("UP","DOWN"):
            with tempfile.TemporaryDirectory() as tmp:
                e=Engine(os.path.join(tmp,"db"),market_duration=3600,v4_policy=True)
                c=Contract("current",T-1200,T+2400,50000,True)
                def market(t,bid,ask):
                    return {**books(t), "Polymarket US":book(side,t,bid,ask)}
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:helper.features(side)):
                    for off in range(0,24,3):e.step(T+off,c,market(T+off,.48,.50))
                self.assertIsNotNone(e.state()["position"])
                def feature(prob,market_prob):
                    f=helper.features(side);f.update(signal(side,prob,market_prob,tau=180))
                    f["raw"]=f["p_up"];f["model_weight"]=.35
                    return f
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:feature(.96,.90)):
                    for off in range(30,45,3):e.step(T+off,c,market(T+off,.83,.85))
                self.assertIsNotNone(e.state()["position"])
                self.assertIsNone(e.state()["pending"])
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:feature(.10,.84)):
                    for off in range(48,54,3):e.step(T+off,c,market(T+off,.83,.85))
                self.assertEqual(e.state()["pending"]["action"],"SELL")
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:feature(.96,.90)):
                    e.step(T+54,c,market(T+54,.83,.85))
                self.assertIsNotNone(e.state()["position"])
                self.assertIsNone(e.state()["pending"])
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:feature(.10,.84)):
                    for off in range(57,72,3):e.step(T+off,c,market(T+off,.83,.85))
                self.assertIsNone(e.state()["position"])
                self.assertEqual(e.db.execute("SELECT count(*) FROM trades WHERE action='SELL'").fetchone()[0],1)
                e.db.close()

