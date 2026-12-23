import os,tempfile,unittest
from unittest.mock import patch
from horizon import v3,v4
from horizon.engine import Engine
from horizon.feeds import Contract
from test_multihorizon_v0611 import T,books
import test_v3_policy

class MarketFallback(unittest.TestCase):
    def test_selection_requires_resolved_sample_and_compares_both_metrics(self):
        for side in ("UP","DOWN"):
            for scores,expected in [
                ([(.3,.1,.4,.8)]*4,"model"),
                ([(.3,.1,.4,.8)]*5,"market"),
                ([(.1,.2,.4,.8)]*5,"market"),
                ([(.3,.1,.8,.4)]*5,"market"),
                ([(.1,.2,.8,.4)]*5,"model"),
                ([(.1,.1,.8,.8)]*5,"model")]:
                f=test_v3_policy.V3Policy().features(side)
                p=f["p_up"];v4.select_forecast(f,scores)
                self.assertEqual(f["forecast_selection"]["selection"],expected)
                self.assertEqual(f["candidate_probability"],p)
                if expected=="market":
                    self.assertEqual(f["p_up"],f["market"])
                    self.assertEqual(f["stress_probability_up"],f["market"])
                    self.assertIsNone(v4.entry(f,test_v3_policy.V3Policy().book(side=side),1000,1000)[0])
                else:self.assertEqual(f["p_up"],p)
    def test_official_arrival_and_window_weight_and_shadow_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=Engine(os.path.join(tmp,"db"),market_duration=3600,v4_policy=True)
            for j in range(5):
                c=Contract("prior"+str(j),T-10000+j*100,T-9000+j*100,50000,True)
                # One window gets extra buckets but does not dominate the cohort.
                for bucket in range(10 if j==0 else 1):
                    e.db.execute("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,NULL)",
                        (c.slug,bucket,c.start+bucket,v3.FORECAST,.2,.8,.2))
                e.db.commit();e.record_settlement(c,1,c.end+1)
            # An outcome recorded in the future must not contaminate the decision.
            c=Contract("future-label",T-6000,T-3000,50000,True)
            e.db.execute("INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,NULL)",(c.slug,0,c.start,v3.FORECAST,.99,.01,.99))
            e.db.commit();e.record_settlement(c,1,T+1)
            self.assertEqual(len(e.forecast_selection_scores(T)),5)
            self.assertEqual(len(e.forecast_selection_scores(T+2)),6)
            c=Contract("current",T-1200,T+2400,50000,True)
            h=test_v3_policy.V3Policy()
            with patch("horizon.engine.feature_vector",side_effect=lambda *a:h.features()):
                e.step(T,c,books(T,50000,.48,.50))
            f=e.state()["features"]
            self.assertEqual(f["forecast_selection"]["selection"],"market")
            self.assertEqual(f["p_up"],f["market"])
            self.assertIsNone(e.state()["pending"])
            rows=dict(e.db.execute("SELECT model_version,p FROM model_forecasts WHERE slug='current'").fetchall())
            self.assertEqual(rows[v3.FORECAST],f["candidate_probability"])
            self.assertEqual(rows[v4.EXECUTION_FORECAST],f["market"])
            self.assertNotEqual(rows[v3.FORECAST],rows[v4.EXECUTION_FORECAST])
            e.db.close()

