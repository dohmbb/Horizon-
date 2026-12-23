import os,tempfile,unittest,math,sqlite3,json
from dataclasses import asdict
from unittest.mock import patch
from horizon.engine import Engine
from horizon.v6_engine import EngineV6,desired,quality,WORKER
from horizon.v6_model import fit,NAMES,feature,combine
from horizon.feeds import Contract
from test_multihorizon_v0611 import T,books

def inp(t,market,side="UP"):
    b=books(t,50000,.48,.50)
    if side=="DOWN":b["Polymarket US"]=b["Polymarket US"].opposite()
    return {3600:(market,b)}
def forced(side):
    p=.88 if side=="UP" else .12
    return dict(p_up=p,market=.49 if side=="UP" else .51,raw=p,margin=.015,tau=1800,
                candidate_probability=p,forecast_selection={"promoted":False,"selection":"ensemble"},
                spot=50000.,strike=50000.,regime="normal",sigma=.001,as_of=T,experts={k:p for k in NAMES})
class NewEngine(unittest.TestCase):
    def test_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            legacy=os.path.join(d,"old");e=Engine(legacy);e.db.close()
            with self.assertRaises(ValueError):EngineV6(legacy)
            e=EngineV6(os.path.join(d,"new"));self.assertEqual(e.state()["cash"],1000)
            e.db.close()
    def test_both_sides_and_actual_later_book(self):
        for side in ("UP","DOWN"):
            with tempfile.TemporaryDirectory() as d:
                e=EngineV6(os.path.join(d,"new"));c=Contract("hour",T-1200,T+2400,50000,True)
                with patch.object(e,"features_for",return_value=forced(side)):
                    inputs=inp(T,c,side)
                    short=Contract("short",T-300,T+600,50000,True)
                    inputs[900]=(short,books(T,50000,.48,.50))
                    e.step_multi(T,inputs);s=e.state()
                    self.assertEqual(s["worker_version"],WORKER)
                    self.assertNotIn("short",s["v5_pending"])
                    self.assertFalse(s["v5_positions"])
                    e.step_multi(T+1,inp(T,c,side));self.assertFalse(e.state()["v5_positions"])
                    e.step_multi(T+3,inp(T+3,c,side));s=e.state()
                    self.assertEqual(s["v5_positions"]["hour"]["side"],side)
                    self.assertGreater(s["v5_positions"]["hour"]["cost"],6)
                    self.assertLessEqual(s["v5_exposure"],s["v5_cap"]+1e-8)
                    e.record_settlement(c,int(side=="UP"),c.end+1)
                    cash=e.state()["cash"];self.assertGreater(cash,1000)
                    e.record_settlement(c,int(side=="UP"),c.end+2);self.assertEqual(e.state()["cash"],cash)
                    self.assertEqual(e.dashboard()["version"],"6.0.0-paper")
                e.db.close()
    def test_dynamic_size_tracks_edge_and_rolling_payoff(self):
        s=dict(cash=1000.,equity=1000.,peak=1000.,v5_positions={},v5_marks={})
        high=desired(s,"UP","h",.85,.5)
        self.assertGreater(high,desired(s,"UP","h",.60,.5))
        self.assertEqual(desired(s,"UP","h",.45,.5),0)
        self.assertLessEqual(high,100)
        s["profitability_summary"]={"windows":{"last20":{"count":20,"expectancy":-2,"avg_loss":5,"avg_win":2,"profit_factor":.4}}}
        self.assertLess(desired(s,"UP","h",.85,.5),high)
    def test_fit_uses_contracts_not_ticks_and_chronology(self):
        rows=[("x",i,.5,{k:.7 for k in NAMES},1,10000) for i in range(1000)]
        self.assertEqual(fit(rows)["contracts"],1)
        rows=[]
        for i in range(80):
            y=i%2;t=i*3600
            rows.append((str(i),t,.5,{k:(.8 if y else .2) for k in NAMES},y,t+2000))
        a=fit(rows);self.assertTrue(a["validated"]);self.assertGreater(a["blend"],.35)
        # Reversed holdout must not be called validated.
        bad=[(s,t,m,e,1-y if t>=56*3600 else y,arr) for s,t,m,e,y,arr in rows]
        self.assertFalse(fit(bad)["validated"])
    def test_raw_model_is_finite_and_uses_past_only(self):
        c=Contract("hour",T-1200,T+2400,50000,True)
        hist=[(T-i*3,50000+math.sin(i/5)*8) for i in reversed(range(1,601))]
        b=books(T,50000,.48,.50)
        f=feature(hist,b,c,T)
        self.assertEqual(f,feature(hist+[(T+1,1)],b,c,T))
        q=combine(f,{})
        self.assertTrue(0<q["p_up"]<1);self.assertEqual(set(q["experts"]),set(NAMES))

    def test_bootstrap_and_replay_leave_legacy_ledger_untouched(self):
        from horizon.v6_bootstrap import seed
        from horizon.replay import replay
        with tempfile.TemporaryDirectory() as d:
            old=os.path.join(d,"old");e=Engine(old)
            c=Contract("old-hour",T,T+3600,50000,True)
            e.db.execute("INSERT INTO contracts VALUES(?,?,?)",(c.slug,json.dumps(asdict(c)),1))
            for i in range(160):
                t=T+i*3;spot=50000+math.sin(i/5)*5
                data={"spot":spot,"books":{k:asdict(v) for k,v in books(t,spot,.48,.50).items()}}
                if i%2:data={"spot":spot,"markets":{c.slug:{"contract":asdict(c),"books":data["books"]}}}
                e.db.execute("INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",(t,c.slug,json.dumps(data)))
            e.decision(c.end+1,c,"SETTLEMENT","Official",{"outcome":1})
            e.db.commit();e.db.close()
            with open(old,"rb") as f:before=f.read()
            new=EngineV6(os.path.join(d,"new"))
            result=seed(old,new,c.end+2)
            self.assertGreater(result["hourly_observations"],0)
            self.assertEqual(new.state()["cash"],1000)
            self.assertEqual(new.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0],0)
            self.assertEqual(new.db.execute("SELECT COUNT(*) FROM v5_predictions WHERE settled_ts>?",(c.end+1,)).fetchone()[0],0)
            new.db.close()
            result=replay(old,os.path.join(d,"replay"),v6_policy=True)
            self.assertEqual(result["processed_tick_events"],160)
            self.assertEqual(result["processed_settlement_events"],1)
            with open(old,"rb") as f:self.assertEqual(before,f.read())

    def test_deployment_ignores_stale_legacy_policy(self):
        import subprocess,sys
        from horizon.market_policy import WORKER as MARKET_WORKER
        env={**os.environ,"HORIZON_PAPER_POLICY":"v5"}
        r=subprocess.run([sys.executable,"-c",
            "from horizon.app import V6_ENABLED,V5_ENABLED,HOURLY_WORKER; "
            "assert V6_ENABLED and not V5_ENABLED; "
            f"assert HOURLY_WORKER=={MARKET_WORKER!r}"],
            env=env,capture_output=True)
        self.assertEqual(r.returncode,0,r.stderr.decode())


