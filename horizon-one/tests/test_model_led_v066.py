import unittest
from horizon.model import (market_anchored_probability,entry_analysis,
                           sigmoid,logit,BASE_MODEL_WEIGHT,COUNTERTREND_MODEL_WEIGHT)
from horizon.feeds import Book
from horizon.engine import VERSION,WORKER_VERSION,FORECAST_VERSION

class ModelLedForecastTest(unittest.TestCase):
    def test_model_has_majority_weight_in_both_directions(self):
        p,w=market_anchored_probability(.65,.55,1)
        q,w2=market_anchored_probability(.35,.45,-1)
        self.assertEqual(w,.60);self.assertEqual(w2,.60)
        self.assertAlmostEqual(p+q,1)
        self.assertGreater(p,sigmoid(.65*logit(.55)+.35*logit(.65)))
        self.assertLess(p,.65)
    def test_moderate_corroborated_edges_now_qualify_symmetrically(self):
        for raw,mid,trend,side in [(.65,.55,1,"UP"),(.35,.45,-1,"DOWN")]:
            b=Book([(mid-.01,10000)],[(mid+.01,10000)],100,.1)
            old=sigmoid(logit(mid)+.35*(logit(raw)-logit(mid)))
            new,_=market_anchored_probability(raw,mid,trend)
            self.assertIsNone(entry_analysis(dict(p_up=old,margin=.018),b,1000,1000)[0])
            result,_=entry_analysis(dict(p_up=new,margin=.018),b,1000,1000)
            self.assertIsNotNone(result)
            self.assertEqual(result[1],side)
            self.assertGreaterEqual(result[0],.01)
    def test_unconfirmed_countertrend_and_no_edge_checks_remain(self):
        p,w=market_anchored_probability(.8,.15,-1)
        self.assertEqual(w,COUNTERTREND_MODEL_WEIGHT)
        self.assertAlmostEqual(p,sigmoid(logit(.15)+.12*(logit(.8)-logit(.15))))
        p,w=market_anchored_probability(.5,.5,0)
        b=Book([(.49,1000)],[(.51,1000)],100,.1)
        self.assertIsNone(entry_analysis(dict(p_up=p,margin=.018),b,1000,1000)[0])
    def test_independent_forecast_version(self):
        self.assertEqual(VERSION,"0.6.14")
        self.assertEqual(FORECAST_VERSION,"0.6.13")
        self.assertEqual(WORKER_VERSION,"0.6.14-hourly.8")

