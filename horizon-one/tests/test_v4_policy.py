import tempfile, unittest, os
from unittest.mock import patch
from horizon import v3,v4
from horizon.engine import Engine
from horizon.feeds import Contract
import test_v3_policy
from test_multihorizon_v0611 import T,books

def row(i,t,slug,action,qty,gross,fee,pnl=None,side="UP"):
    return dict(id=i,ts=t,slug=slug,action=action,side=side,qty=qty,gross=gross,fee=fee,pnl=pnl)

def history(winning,side="UP"):
    rows=[]
    for j in range(30):
        t=T-6000+j*120
        rows.extend([row(2*j+1,t,str(j),"BUY",10,5,.18,side=side),
                     row(2*j+2,t+60,str(j),"SETTLE",10,10 if winning else 0,0,4.82 if winning else -5.18,side)])
    return rows

class V4Tests(unittest.TestCase):
    def test_ledger_groups_partial_add_reentry_and_future(self):
        rows=[row(1,T-50,"a","BUY",10,4,.1),row(2,T-40,"a","SELL",4,2,.1,.26),
              row(3,T-30,"a","BUY",2,1,.05),row(4,T-20,"a","SETTLE",8,0,0,-3.51),
              row(5,T-10,"a","BUY",3,1.5,.05),row(6,T-1,"a","SELL",1,.6,.02,.063333),
              row(7,T+1,"a","SETTLE",2,2,0,.966667)]
        s=v4.summarize(rows+[rows[1]],T)
        m=s["windows"]["last20"];self.assertEqual(m["count"],1);self.assertEqual(m["losses"],1)
        self.assertAlmostEqual(m["risk"],5.15);self.assertAlmostEqual(m["net_pnl"],-3.25)
        self.assertAlmostEqual(s["open_or_unmatched_realized"],.063333)
        self.assertEqual(v4.summarize(rows,T+2)["windows"]["all"]["count"],2)
        self.assertEqual(s["last_completed"]["id"],4)
    def test_size_reacts_to_net_not_count_only_both_directions(self):
        helper=test_v3_policy.V3Policy()
        for side in ("UP","DOWN"):
            f=v3.anchor(helper.features(side));b=helper.book(side=side)
            base,bd=v3.entry(f,b,1000,1000)
            results=[]
            for rows in (history(False,side),[],history(True,side)):
                snapshot=v4.summarize(rows,T);f["profitability"]=snapshot
                e,d=v4.entry(f,b,1000,1000);self.assertEqual(e[1],side)
                self.assertGreaterEqual(e[0],v3.FLOOR);self.assertLessEqual(e[2],base[2])
                self.assertLessEqual(d[side]["max_loss"],bd[side]["budget"])
                self.assertGreater(d[side]["net_ev"],0)
                results.append((d[side]["profitability_scale"],e[2]))
            self.assertLess(results[0][0],results[1][0]);self.assertLess(results[1][0],results[2][0])
            self.assertLess(results[0][1],results[2][1])
        # 90% wins may still have negative expectancy: one large loss erases nine wins.
        rows=history(True)
        for j in range(30):rows[2*j+1]["pnl"]=-5.18 if j%10==9 else .10
        s=v4.summarize(rows,T);self.assertEqual(s["windows"]["all"]["win_rate"],.9)
        self.assertLess(s["windows"]["all"]["expectancy"],0)
        self.assertLess(v4.sizing_factor(s,"UP")[0],.85)
    def test_live_pipeline_simulated_prior_losses_scaled_and_settled_once(self):
        helper=test_v3_policy.V3Policy();quantities=[]
        for mode in (False,True):
            with tempfile.TemporaryDirectory() as d:
                e=Engine(os.path.join(d,"db"),market_duration=3600,v3_policy=True,v4_policy=mode)
                for r in history(False):
                    c=Contract(r["slug"],r["ts"]-3600,r["ts"],50000,True)
                    e.trade(r["ts"],c,r["side"],r["action"],r["qty"],r["gross"],r["fee"],r["pnl"],"fixture")
                e.db.commit()
                c=Contract("current",T-1200,T+2400,50000,True)
                with patch("horizon.engine.feature_vector",side_effect=lambda *a:helper.features()):
                    for off in range(0,24,3):e.step(T+off,c,books(T+off,50000,.48,.50))
                s=e.state();self.assertIsNotNone(s["position"]);quantities.append(s["position"]["qty"])
                if mode:
                    self.assertEqual(s["position"]["entry_model_version"],v4.VERSION)
                    self.assertEqual(s["profitability_summary"]["windows"]["all"]["count"],30)
                    self.assertEqual(e.dashboard()["worker_version"],v4.WORKER)
                e.record_settlement(c,1,c.end+1);e.record_settlement(c,1,c.end+2)
                self.assertEqual(e.db.execute("SELECT count(*) FROM trades WHERE slug='current' AND action='SETTLE'").fetchone()[0],1)
                self.assertIsNone(e.state()["position"]);e.db.close()
        self.assertLess(quantities[1],quantities[0])

