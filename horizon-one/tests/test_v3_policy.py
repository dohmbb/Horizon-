import unittest,tempfile,os,json
from unittest.mock import patch
from horizon import v3
from horizon.engine import Engine
from horizon.feeds import Contract
from test_multihorizon_v0611 import T,books

class V3Policy(unittest.TestCase):
    def features(self,side="UP",tau=2400):
        return dict(p_up=.8 if side=="UP" else .2,raw=.95 if side=="UP" else .05,market=.49 if side=="UP" else .51,
            model_weight=.6,margin=.04,tau=tau,contract_seconds=3600,spot=50000.,strike=50000.,
            stress_probability_up=.8 if side=="UP" else .1,stress_probability_down=.1 if side=="UP" else .8,
            variance=.00000001,regime="normal",baseline_probability=.65,baseline_raw=.8,previous_hourly_probability=.65)
    def book(self,t=T,side="UP"):
        b=books(t,50000,.48,.50)["Polymarket US"]
        return b if side=="UP" else b.opposite()
    def test_both_sides_and_every_phase(self):
        for side in ("UP","DOWN"):
            for tau in (3500,2600,1900,1000,400,61):
                f=v3.anchor(self.features(side,tau));e,d=v3.entry(f,self.book(side=side),1000,1000)
                self.assertEqual(e[1],side)
                self.assertLessEqual(d[side]["budget"],12)
                self.assertGreaterEqual(e[0],v3.FLOOR)
            e,_=v3.entry(v3.anchor(self.features(side,59)),self.book(side=side),1000,1000)
            self.assertIsNone(e)
    def test_no_edge_and_no_averaging_down(self):
        f=self.features();f.update(p_up=.5,raw=.5)
        self.assertIsNone(v3.entry(f,self.book(),1000,1000)[0])
        f=v3.anchor(self.features())
        p=dict(side="UP",cost=3,entry_probability=f["p_up"],entry_edge=.03)
        self.assertIsNone(v3.entry(f,self.book(),997,1000,p)[0])
        p.update(entry_probability=.50,entry_edge=.01)
        self.assertIsNotNone(v3.entry(f,self.book(),997,1000,p)[0])
        p["cost"]=12
        self.assertIsNone(v3.entry(f,self.book(),988,1000,p)[0])
    def test_exit_late_hold_and_sell(self):
        p=dict(side="UP",qty=10,cost=4,opened=T-100)
        f=self.features(tau=90);f.update(p_up=.95,market=.92)
        self.assertIsNone(v3.exit(f,self.book(),p,T)[0])
        f.update(p_up=.25,market=.49,stress_probability_up=.2)
        n,_,_,d=v3.exit(f,self.book(),p,T)
        self.assertIsNone(n);p["value_exit_state"]=d["value_exit_state"]
        n,_,_,d=v3.exit(f,self.book(T+4),p,T+4)
        self.assertEqual(n,10)
        self.assertGreater(d["net_exit_value"],d["hold_expected_value"])
    def test_actual_later_fill_shadow_and_settlement_preserve_baseline(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"db"),market_duration=3600,v3_policy=True)
            c=Contract("v3-hour",T-1200,T+2400,50000,True)
            with patch("horizon.engine.feature_vector",side_effect=lambda *a:self.features()):
                for off in range(0,24,3):
                    e.step(T+off,c,books(T+off,50000,.48,.50))
                s=e.state()
                self.assertIsNotNone(s["position"])
                self.assertEqual(s["position"]["entry_model_version"],v3.VERSION)
                self.assertEqual(e.db.execute("SELECT count(*) FROM v3_baseline").fetchone()[0],1)
                events=e.db.execute("SELECT event,ts FROM order_events ORDER BY ts").fetchall()
                self.assertEqual(events[0][0],"INTENT")
                self.assertGreater(events[1][1],events[0][1])
                self.assertEqual(e.db.execute("SELECT count(*) FROM v3_shadow").fetchone()[0],2)
                e.record_settlement(c,1,c.end+1)
                rows=e.db.execute("SELECT side,data,outcome FROM v3_shadow").fetchall()
                self.assertEqual(len(rows),2)
                for r in rows:
                    x=json.loads(r[1]);self.assertEqual(r[2],1)
                    self.assertGreater(x["fill_ts"],x["ts"]);self.assertIsNotNone(x["settlement_pnl"])
                self.assertIsNone(e.state()["position"])
                self.assertEqual(e.db.execute("SELECT count(*) FROM trades").fetchone()[0],2)
            e.db.close()

if __name__=="__main__":unittest.main()

