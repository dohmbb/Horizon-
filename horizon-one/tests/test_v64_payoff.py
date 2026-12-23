import os,tempfile,unittest
from unittest.mock import patch
from horizon.v6_engine import EngineV6,trade_economics,profit_risk_cap,late_qualified,PREVIOUS_WORKER,WORKER
from horizon.feeds import Contract
from test_v6 import T,forced,inp
from test_multihorizon_v0611 import books

class MeaningfulPayoff(unittest.TestCase):
    def test_exact_fee_inclusive_dollar_and_ratio(self):
        for q,c,p in [(1,.52,.90),(11,10,.99),(13,10,.95),(20,10,.505)]:
            self.assertIsNotNone(trade_economics(q,c,p)[1])
        d,reason=trade_economics(22,11,.7)
        self.assertIsNone(reason)
        self.assertAlmostEqual(d["expected_win"]-d["expected_loss"],d["conservative_ev"])
        self.assertEqual(d["full_wins_to_offset_loss"],1.)
    def test_late_is_stress_conditioned_and_profitable(self):
        f={"tau":250}
        self.assertTrue(late_qualified(f,.99,.985,.92,{"available":True,"probability":.97}))
        self.assertFalse(late_qualified(f,.99,.985,.92,{"available":True,"probability":.91}))
        self.assertFalse(late_qualified({"tau":900},.99,.985,.92,{"available":True,"probability":.97}))
        self.assertIsNotNone(trade_economics(11,10,.99,late=True)[1])
        self.assertIsNone(trade_economics(75,69,.98,late=True,position={"qty":40,"cost":20})[1])
        self.assertIsNotNone(trade_economics(75,69,.98,late=True,position={"qty":10,"cost":8})[1])
    def test_profit_buffer_bounds_total_risk(self):
        s={"equity":1000,"profitability_summary":{"realized":{"all":24}}}
        self.assertEqual(profit_risk_cap(s),24)
        s["profitability_summary"]["realized"]["all"]=180
        self.assertEqual(profit_risk_cap(s),100)
    def test_weak_order_rejected_both_directions(self):
        for side in ("UP","DOWN"):
            with tempfile.TemporaryDirectory() as d:
                e=EngineV6(os.path.join(d,"db"))
                c=Contract("hour",T-1200,T+2400,50000,True)
                f=forced(side);f["p_up"]=.532 if side=="UP" else .468
                with patch.object(e,"features_for",return_value=f):
                    e.step_multi(T,inp(T,c,side))
                self.assertFalse(e.state()["v5_pending"])
                e.db.close()
    def test_partial_cannot_bypass_minimum(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,"db"));c=Contract("hour",T-1200,T+2400,50000,True)
            with patch.object(e,"features_for",return_value=forced("UP")):
                e.step_multi(T,inp(T,c))
                self.assertTrue(e.state()["v5_pending"])
                b=books(T+3,50000,.48,.50)
                b["Polymarket US"].asks=[(.50,24)]
                e.step_multi(T+3,{3600:(c,b)})
                self.assertFalse(e.state()["v5_positions"])
                self.assertFalse(e.state()["v5_pending"])
            e.db.close()
    def test_upgrade_preserves_balance_and_open_positions(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,"db"));c=Contract("hour",T-1200,T+2400,50000,True)
            with patch.object(e,"features_for",return_value=forced("UP")):
                e.step_multi(T,inp(T,c));e.step_multi(T+3,inp(T+3,c))
            s=e.state();s["worker_version"]=PREVIOUS_WORKER
            before=s["v5_positions"].copy(),s["cash"],s["paper_epoch_start"]
            e.migrate(s,T+4)
            self.assertEqual((s["v5_positions"],s["cash"],s["paper_epoch_start"]),before)
            self.assertEqual(s["worker_version"],WORKER)
            e.db.close()

    def test_underdog_both_directions_and_early_exit(self):
        for side in ("UP","DOWN"):
            with tempfile.TemporaryDirectory() as d:
                e=EngineV6(os.path.join(d,"db"))
                c=Contract("hour",T-1200,T+2400,50000,True)
                def market(t,bid,ask):
                    b=books(t,50000,bid,ask)
                    if side=="DOWN": b["Polymarket US"]=b["Polymarket US"].opposite()
                    return {3600:(c,b)}
                f=forced(side)
                f.update(p_up=.44 if side=="UP" else .56,market=.24 if side=="UP" else .76)
                with patch.object(e,"features_for",return_value=f):
                    e.step_multi(T,market(T,.23,.25))
                    e.step_multi(T+3,market(T+3,.23,.25))
                pos=e.state()["v5_positions"]["hour"]
                self.assertEqual(pos["side"],side)
                self.assertGreaterEqual(pos["cost"],10)
                self.assertLess(pos["entry_probability"],.5)
                # A substantially higher bid now beats forecast continuation.
                # An advancing quote confirms the exit, never the same snapshot.
                dummy={"mark_stale":True}
                b=market(T+6,.55,.57)[3600][1]["Polymarket US"]
                self.assertIsNone(e.exit_choice(dummy,T+6,c,b,f,pos,e.fee_theta(T+6)))
                b=market(T+12,.55,.57)[3600][1]["Polymarket US"]
                exitx=e.exit_choice(dummy,T+12,c,b,f,pos,e.fee_theta(T+12))
                self.assertIsNotNone(exitx)
                self.assertIn("exceeds continuation",exitx["reason"])
                e.db.close()

