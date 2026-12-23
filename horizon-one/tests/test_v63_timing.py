import os,tempfile,unittest
from unittest.mock import patch
from horizon.v6_engine import EngineV6,desired,timing_assessment,sizing_fraction,stress_assessment
from horizon.feeds import Contract
from test_multihorizon_v0611 import T,books
from test_v6 import forced,inp

class ProgressiveTiming(unittest.TestCase):
    def test_timing_uses_only_previous_same_market_observations(self):
        # Strong edge now that is being priced away versus one still developing.
        narrowing=timing_assessment([(T-20,.65,.55)],T,1000,.67,.60)
        developing=timing_assessment([(T-20,.65,.63)],T,1000,.67,.60)
        self.assertGreater(narrowing["urgency"],0)
        self.assertGreater(developing["development"],0)
        self.assertGreater(sizing_fraction(.67,.65,.60,narrowing),sizing_fraction(.67,.65,.60,developing))
        self.assertEqual(timing_assessment([(T+20,.99,.01)],T,1000,.67,.60)["urgency"],0)
        self.assertEqual(sizing_fraction(.968,.966,.97,narrowing),0)
    def test_stress_and_early_positive_return_preserve_cap(self):
        s=dict(cash=1000.,equity=1000.,peak=1000.,v5_positions={},v5_marks={})
        p,lower,cost=.71,.695,.66
        fraction=sizing_fraction(p,lower,cost,{})
        self.assertGreater(desired(s,"UP","x",lower,cost,fraction),desired(s,"UP","x",lower,cost,.25))
        stress=stress_assessment(dict(variance=1e-8,sigma=.001,tau=180),.97,.96)
        self.assertLess(stress["probability"],.97);self.assertLess(stress["scale"],1)
        self.assertLess(sizing_fraction(.97,.968,.96,{},False,stress["scale"]),sizing_fraction(.97,.968,.96,{}))
        self.assertLessEqual(desired(s,"UP","x",.95,.3,.65),100)
        self.assertLessEqual(desired(s,"UP","x",.95,.3,.65,.6),60)
    def test_fresh_orders_add_only_on_improved_edge_and_respect_total_cap(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,"new"))
            c=Contract("hour",T-1000,T+2600,50000,True)
            def inputs(t,ask,bid):
                return {3600:(c,books(t,50000,bid,ask))}
            def forecast(p,market):
                return dict(forced("UP"),p_up=p,market=market)
            with patch.object(e,"features_for",return_value=forecast(.58,.49)) as f:
                e.step_multi(T,inputs(T,.50,.48))
                e.step_multi(T+3,inputs(T+3,.50,.48))
                first=e.state()["v5_positions"]["hour"]["qty"]
                f.return_value=forecast(.675,.57)
                e.step_multi(T+6,inputs(T+6,.59,.55))
                e.step_multi(T+9,inputs(T+9,.59,.55))
                s=e.state()
                self.assertGreater(s["v5_positions"]["hour"]["qty"],first)
                self.assertLessEqual(s["v5_exposure"],s["v5_cap"]+1e-8)
                # A crash that makes shares cheap cannot cause averaging down
                # when both market and model deteriorated materially.
                f.return_value=forecast(.48,.33)
                e.step_multi(T+12,inputs(T+12,.34,.32))
                self.assertFalse(e.state()["v5_pending"])
                self.assertIn("Add blocked",e.state()["features"]["entry_diagnostics"]["UP"]["reason"])
                self.assertEqual(e.state()["v5_positions"]["hour"]["qty"],s["v5_positions"]["hour"]["qty"])
            e.db.close()


