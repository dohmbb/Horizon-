import os, tempfile, unittest, random, json
from unittest.mock import patch
from horizon import v5_policy as p,v5_research as r
from horizon.engine import Engine
from horizon.v5_engine import EngineV5
from horizon.feeds import Contract,Book
from test_multihorizon_v0611 import T,books

def feature(side="UP",tau=600):
    return dict(p_up=.85 if side=="UP" else .15,raw=.98 if side=="UP" else .02,
                market=.49 if side=="UP" else .51,model_weight=.35,margin=.02,tau=tau,
                spot=50000.,regime="normal",sigma=.001,stress_probability_up=.8 if side=="UP" else .1,
                stress_probability_down=.1 if side=="UP" else .8)

def fixture(t,c,side):
    b=books(t,50000,.48,.50)
    if side=="DOWN":b["Polymarket US"]=b["Polymarket US"].opposite()
    return b

def state():
    return dict(cash=1000.,equity=1000.,peak=1000.,v5_positions={},v5_marks={},v5_pending={},awaiting_settlement={},mark_stale=False)

class V5(unittest.TestCase):
    def test_scale_confidence_and_value(self):
        self.assertGreater(p.target(.85,.5,.01,1000,True),p.target(.66,.5,.01,1000,True))
        self.assertLess(p.target(.88,.87,.02,1000,True),p.target(.8,.45,.02,1000,True))
        self.assertEqual(p.target(.2,.30,.01,1000,True),0)
        self.assertGreater(p.target(.99,.2,.01,1000,False),12)
        self.assertLessEqual(p.target(.99,.2,.01,1000,False),100)
        self.assertLessEqual(p.target(.99,.2,.01,1000,True),100)
    def test_combined_reservations_no_netting_or_pending_sales_credit(self):
        s=state();s["v5_positions"]["a"]={"cost":40};s["v5_marks"]["a"]=45
        s["awaiting_settlement"]["old"]={"cost":20}
        s["v5_pending"]["b"]={"action":"BUY","reserve":25}
        s["v5_pending"]["a"]={"action":"SELL","reserve":0}
        self.assertEqual(p.exposure(s),90);self.assertEqual(p.remaining(s),10)
        self.assertEqual(p.remaining(s,"b"),35)
        s["mark_stale"]=True;self.assertEqual(p.remaining(s),0)
    def test_randomized_cap_reservations(self):
        rng=random.Random(123)
        for _ in range(3000):
            s=state();s["equity"]=rng.uniform(100,1500);s["peak"]=s["equity"]
            s["cash"]=rng.uniform(1,1500)
            s["v5_positions"]={"a":{"cost":rng.uniform(0,120)}}
            s["v5_marks"]={"a":rng.uniform(0,120)}
            s["awaiting_settlement"]={"prior":{"cost":rng.uniform(0,40)}}
            s["v5_pending"]={"b":{"action":"BUY","reserve":rng.uniform(0,50)}}
            budget=p.remaining(s)
            self.assertGreaterEqual(budget,0)
            if budget>0:
                self.assertLessEqual(p.exposure(s)+budget,p.CAP*s["equity"]+1e-9)
                self.assertLessEqual(budget+s["v5_pending"]["b"]["reserve"],s["cash"]+1e-9)
    def test_research_requires_independent_blocks_and_holdout(self):
        many=[dict(ts=T+i,pnl=1.,filled=1) for i in range(500)]
        self.assertFalse(r.evidence(many)["promoted"])
        good=[dict(ts=T+i*3600,pnl=1.,filled=1) for i in range(120)]
        self.assertTrue(r.evidence(good)["promoted"])
        bad=[dict(ts=T+i*3600,pnl=1. if i<84 else -1.,filled=1) for i in range(120)]
        self.assertFalse(r.evidence(bad)["promoted"])
    def test_real_later_book_two_horizons_both_sides_and_settlement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"db");e=EngineV5(path)
            c1=Contract("hour",T-1200,T+2400,50000,True);c2=Contract("short",T-300,T+600,50000,True)
            def feats(h,b,c,*args,**kwargs):return feature("UP" if c.slug=="hour" else "DOWN",c.end-args[0])
            def inp(t):return {3600:(c1,fixture(t,c1,"UP")),900:(c2,fixture(t,c2,"DOWN"))}
            with patch("horizon.v5_engine.feature_vector",side_effect=feats):
                e.step_multi(T,inp(T));s=e.state();self.assertEqual(len(s["v5_pending"]),2)
                self.assertFalse(s["v5_positions"])
                e.step_multi(T+1,inp(T));self.assertFalse(e.state()["v5_positions"])
                e.step_multi(T+3,inp(T+3));s=e.state()
                self.assertEqual(len(s["v5_positions"]),2)
                self.assertEqual(s["v5_positions"]["short"]["side"],"DOWN")
                self.assertEqual(s["v5_positions"]["hour"]["side"],"UP")
                self.assertLessEqual(s["v5_exposure"],s["v5_cap"]+1e-8)
                self.assertAlmostEqual(s["cash"]+sum(x["cost"] for x in s["v5_positions"].values()),1000)
                self.assertEqual(e.db.execute("SELECT count(*) FROM trades WHERE action='BUY'").fetchone()[0],2)
            self.assertEqual(e.dashboard()["version"],p.VERSION)
            self.assertEqual(e.dashboard()["chart_bankroll_basis"],1000)
            old=s["v5_positions"]["short"]
            e.record_settlement(c2,0,c2.end+1);cash=e.state()["cash"]
            self.assertAlmostEqual(cash,s["cash"]+old["qty"])
            e.record_settlement(c2,0,c2.end+2);self.assertEqual(e.state()["cash"],cash)
            self.assertIn("hour",e.state()["v5_positions"])
            e.db.close()
    def test_migration_preserves_existing_cash_cost_and_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"db");legacy=Engine(path)
            c=Contract("old",T-100,T+3500,50000.,True)
            legacy.db.execute("INSERT INTO contracts VALUES(?,?,NULL)",(c.slug,json.dumps(c.__dict__)))
            s=legacy.state();s.update(cash=987.,position=dict(slug=c.slug,side="UP",qty=20,cost=13.,opened=T-10),pending=dict(slug=c.slug,ts=T-1,action="BUY",side="UP",qty=2))
            legacy.save(s);legacy.db.commit();legacy.db.close()
            e=EngineV5(path);e.step_multi(T,{})
            s=e.state();self.assertEqual(s["cash"],987)
            self.assertEqual(s["v5_positions"]["old"]["cost"],13)
            self.assertFalse(s["v5_pending"])
            self.assertEqual(e.db.execute("SELECT count(*) FROM v3_baseline").fetchone()[0],1)
            e.db.close()
    def test_future_shadow_labels_not_used_and_no_same_event_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"));c=Contract("m",T-300,T+600,50000,True)
            f=feature();f["as_of"]=T
            b=fixture(T,c,"UP")["Polymarket US"];previous={}
            r.journal(e.db,c,T,f,b,.0695,[],previous)
            rows=e.db.execute("SELECT data FROM v5_shadow").fetchall()
            self.assertEqual(len(rows),8)
            r.journal(e.db,c,T+1,f,b,.0695,rows,previous)
            self.assertEqual(e.db.execute("SELECT count(*) FROM v5_shadow WHERE status='filled'").fetchone()[0],0)
            r.journal(e.db,c,T+3,f,fixture(T+3,c,"UP")["Polymarket US"],.0695,rows,previous)
            self.assertEqual(e.db.execute("SELECT count(*) FROM v5_shadow WHERE status='filled'").fetchone()[0],8)
            r.settle(e.db,c,c.end+1,1)
            self.assertFalse(r.research_stats(e.db,c.end))
            self.assertTrue(r.research_stats(e.db,c.end+2))
            e.db.close()

    def test_market_underperformance_shadow_and_no_forced_buy(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"))
            for i in range(6):
                ts=T-(i+2)*3600
                e.db.execute("INSERT INTO v5_predictions VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (str(i),int(ts//60),ts,3600,.1,.8,.1,"{}",1,ts+3599))
            e.db.commit()
            c=Contract("hour",T-1200,T+2400,50000,True)
            with patch("horizon.v5_engine.feature_vector",return_value=feature()):
                e.step_multi(T,{3600:(c,fixture(T,c,"UP"))})
            s=e.state();self.assertEqual(s["features"]["forecast_selection"]["selection"],"market")
            self.assertNotEqual(s["features"]["candidate_probability"],s["features"]["p_up"])
            self.assertFalse(s["v5_pending"]);self.assertFalse(s["v5_positions"])
            e.db.close()
    def test_promoted_swing_uses_actual_ask_with_fee_and_bounds(self):
        s=state();b=fixture(T,None,"UP")["Polymarket US"]
        study=dict(promoted=True,holdout_lcb=.8,mean_filled_cost_per_share=.52)
        x=p.swing_candidate(feature(),b,"UP",s,"m",.0695,study,60)
        self.assertIsNotNone(x)
        self.assertLessEqual(x["qty"],10)
        self.assertLessEqual(x["reserve"],100.)
        self.assertGreater(x["reserve"],x["qty"]*b.asks[0][0])
        self.assertIsNone(p.swing_candidate(feature(),b,"UP",s,"m",.0695,{**study,"promoted":False},60))
        self.assertIsNone(p.swing_candidate(feature(),b,"UP",s,"m",.0695,{**study,"mean_filled_cost_per_share":.2},60))
    def test_replay_same_multi_events(self):
        from horizon.replay import replay
        with tempfile.TemporaryDirectory() as tmp:
            path=os.path.join(tmp,"source");e=EngineV5(path)
            c=Contract("hour",T-1200,T+2400,50000,True)
            with patch("horizon.v5_engine.feature_vector",side_effect=lambda *a,**k:feature()):
                for off in [0,3,6]:e.step_multi(T+off,{3600:(c,fixture(T+off,c,"UP"))})
                e.record_settlement(c,1,c.end+1)
                cash=e.state()["cash"];e.db.close()
                a=replay(path,os.path.join(tmp,"replay1"),v5_policy=True)
                b=replay(path,os.path.join(tmp,"replay2"),v5_policy=True)
            self.assertEqual(a,b);self.assertAlmostEqual(a["cash"],cash)
    def test_stale_book_blocks_new_risk_and_expiry_exactly_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"));c=Contract("hour",T-1200,T+2400,50000,True)
            with patch("horizon.v5_engine.feature_vector",side_effect=lambda *a,**k:feature()):
                e.step_multi(T,{3600:(c,fixture(T,c,"UP"))})
                e.step_multi(T+3,{3600:(c,fixture(T+3,c,"UP"))})
                self.assertTrue(e.state()["v5_positions"])
                e.step_multi(T+20,{3600:(c,fixture(T,c,"UP"))})
                self.assertTrue(e.state()["mark_stale"]);self.assertEqual(p.remaining(e.state()),0)
                e.step_multi(c.end+1,{})
            s=e.state();self.assertFalse(s["v5_positions"]);self.assertIn(c.slug,s["awaiting_settlement"])
            self.assertGreater(s["v5_exposure"],0)
            e.record_settlement(c,0,c.end+2);cash=e.state()["cash"];e.record_settlement(c,0,c.end+3)
            self.assertEqual(e.state()["cash"],cash);self.assertFalse(e.state()["awaiting_settlement"])
            e.db.close()

class V501Regression(unittest.TestCase):
    def test_same_degraded_thesis_does_not_ratchet_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"))
            c=Contract("short",T-300,T+600,50000,True)
            s=state()
            pos=dict(side="DOWN",qty=8,cost=2.80,opened=T-60,
                     entry_probability=.48,entry_market_probability=.40,strategy="settlement")
            s["v5_positions"][c.slug]=pos
            # A loss and a downward revision alone are not evidence that
            # the net bid exceeds continuing value. Repeated fresh ticks.
            f=dict(feature("DOWN"),p_up=.70,market=.77,margin=.01,
                   stress_probability_down=.28,tau=500)
            for i in range(0,125,3):
                b=books(T+i,50000,.79,.81)["Polymarket US"]
                self.assertIsNone(e.exit_choice(s,T+i,c,b,f,pos,.0695))
            self.assertEqual(pos["qty"],8)
            self.assertNotIn("trim_confirmation",pos)
            e.db.close()

    def test_real_cap_breach_remains_actionable_but_incomplete_equity_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"))
            c=Contract("short",T-300,T+600,50000,True)
            s=state()
            pos=dict(side="UP",qty=200,cost=120.,opened=T-60,
                     entry_probability=.85,entry_market_probability=.49,strategy="settlement")
            s["v5_positions"][c.slug]=pos
            b=fixture(T,c,"UP")["Polymarket US"]
            self.assertEqual(e.exit_choice(s,T,c,b,feature(),pos,.0695)["reason"],"V5: portfolio cap trim")
            s["mark_stale"]=True
            self.assertIsNone(e.exit_choice(s,T,c,b,feature(),pos,.0695))
            s["mark_stale"]=False;s["pending_settlement_count"]=1
            self.assertIsNone(e.exit_choice(s,T,c,b,feature(),pos,.0695))
            e.db.close()

    def test_upgrade_with_open_position_and_pending_liabilities(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"))
            c=Contract("short",T-300,T+600,50000,True)
            s=e.state();e.migrate(s,T)
            s["worker_version"]=p.PREVIOUS_WORKER
            s["cash"]=988.
            s["v5_positions"][c.slug]=dict(slug=c.slug,side="DOWN",qty=8,cost=3.,opened=T-60,
                trim_confirmation={"first":T-30},value_exit_state={"first":T-10})
            s["awaiting_settlement"]={"old":dict(cost=9.,qty=10)}
            e.migrate(s,T+1)
            self.assertEqual(s["cash"],988.)
            self.assertEqual(s["v5_positions"][c.slug]["qty"],8)
            self.assertEqual(s["v5_positions"][c.slug]["cost"],3.)
            self.assertEqual(s["awaiting_settlement"]["old"]["cost"],9.)
            self.assertNotIn("trim_confirmation",s["v5_positions"][c.slug])
            self.assertEqual(s["worker_version"],p.WORKER)
            e.db.close()

    def test_losing_exit_requires_improved_same_side_reentry_not_opposite(self):
        with tempfile.TemporaryDirectory() as tmp:
            e=EngineV5(os.path.join(tmp,"db"))
            c=Contract("short",T-300,T+600,50000,True)
            s=state()
            s["v5_exit_reference"]={c.slug:dict(side="UP",adverse=True,probability=.84,market=.48,ts=T-30)}
            f=feature();f["forecast_selection"]={"selection":"model"}
            b=fixture(T,c,"UP")["Polymarket US"]
            xs,why=e.alternatives(s,T,c,b,f,.0695)
            self.assertFalse(any(x["side"]=="UP" for x in xs))
            self.assertIn("Reentry needs renewed model and market conviction",why)
            f.update(p_up=.90,market=.53)
            xs,_=e.alternatives(s,T,c,b,f,.0695)
            self.assertTrue(any(x["side"]=="UP" for x in xs))
            f=feature("DOWN");f["forecast_selection"]={"selection":"model"}
            xs,_=e.alternatives(s,T,c,fixture(T,c,"DOWN")["Polymarket US"],f,.0695)
            self.assertTrue(any(x["side"]=="DOWN" for x in xs))
            e.db.close()

