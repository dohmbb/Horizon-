import tempfile, os, unittest
from unittest.mock import patch
from horizon.feeds import Book,Contract
from horizon.engine import Engine,FORECAST_VERSION
from horizon.swing import observe,swing_entry,swing_exit
from test_multihorizon_v0611 import T,books

def signal_rows(t,sign=1):
    levels=[.60]*16+[.40,.40,.41,.42,.42,.42]
    return [[t-(len(levels)-1-i)*5,t-(len(levels)-1-i)*5,
             p if sign==1 else 1-p,.01,50000+sign*max(0,i-17)*2] for i,p in enumerate(levels)]

def snapshot(t,mid,sign=1):
    mid=mid if sign==1 else 1-mid
    return Book([(mid-.005,10000)],[(mid+.005,10000)],t,.1,t,"stream")

def features(t,mid,sign=1):
    p=mid if sign==1 else 1-mid
    return dict(p_up=p,market=p,raw=p,margin=.018,contract_seconds=3600,tau=1500,regime="quiet",spot=50000)

class SwingTests(unittest.TestCase):
    def test_dip_rebound_both_directions_not_settlement_edge(self):
        for sign in (1,-1):
            f=features(T,.42,sign); b=snapshot(T,.42,sign)
            e,d=swing_entry(f,b,signal_rows(T,sign),1000,1000,T)
            self.assertIsNotNone(e,d)
            self.assertEqual(e[1],"UP" if sign==1 else "DOWN")
            self.assertLessEqual(d[e[1]]["budget"],10)
            self.assertGreaterEqual(d[e[1]]["net_edge"],.04)
            # No recovery corroboration = no signal.
            rows=signal_rows(T,sign)
            for r in rows:r[4]=50000
            self.assertIsNone(swing_entry(f,b,rows,1000,1000,T)[0])
            self.assertIsNone(swing_entry({**f,"tau":500},b,signal_rows(T,sign),1000,1000,T)[0])
            self.assertIsNone(swing_entry(f,b,signal_rows(T,sign),1000,1000,T+30)[0])

    def test_moderate_observed_retracement_is_viable_but_not_a_forced_trade(self):
        for sign in (1,-1):
            rows=signal_rows(T,sign)
            for i,r in enumerate(rows):
                original=r[2] if sign==1 else 1-r[2]
                level=.53 if i<16 else .40 if original==.40 else .41
                r[2]=level if sign==1 else 1-level
            b=snapshot(T,.41,sign)
            e,d=swing_entry(features(T,.41,sign),b,rows,1000,1000,T)
            self.assertIsNotNone(e,d)
            detail=d[e[1]]
            self.assertEqual(e[1],"UP" if sign==1 else "DOWN")
            self.assertGreaterEqual(detail["net_edge"],detail["stop_distance"])
            self.assertLessEqual(detail["stop_distance"],.065)
            self.assertLessEqual(detail["budget"],10)
            # Small moves that cannot repay the spread and fees still fail.
            for r in rows[:16]:r[2]=.46 if sign==1 else .54
            self.assertIsNone(swing_entry(features(T,.41,sign),b,rows,1000,1000,T)[0])

    def test_deduplicates_events_and_resets_across_windows_and_gaps(self):
        s={};b=snapshot(T,.42)
        observe(s,"a",T,b,50000);observe(s,"a",T+1,b,50000)
        self.assertEqual(len(s["swing_history"]),1)
        observe(s,"a",T+25,snapshot(T+25,.42),50000)
        self.assertEqual(len(s["swing_history"]),1)
        observe(s,"b",T+26,snapshot(T+26,.42),50000)
        self.assertEqual(len(s["swing_history"]),1)
        self.assertEqual(s["swing_slug"],"b")

    def test_target_and_adverse_exit(self):
        for sign in (1,-1):
            pos=dict(side="UP" if sign==1 else "DOWN",qty=10,cost=4.5,opened=T,swing_target_net=.52)
            f=features(T,.42,sign)
            self.assertIsNone(swing_exit(f,snapshot(T+20,.50,sign),pos,T+20)[0])
            self.assertEqual(swing_exit(f,snapshot(T+30,.56,sign),pos,T+30)[0],10)
            self.assertEqual(swing_exit(f,snapshot(T+40,.39,sign),pos,T+40)[0],10)
            self.assertEqual(swing_exit(f,snapshot(T+181,.48,sign),pos,T+181)[0],10)

    def test_default_production_mode_rejects_swing_and_cancels_prior_intent(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"db"),market_duration=3600)
            c=Contract("test",T-1000,T+2600,50000,True)
            s=e.state()
            s.update(swing_slug=c.slug,swing_history=signal_rows(T),pending=dict(
                version="0.6.14",action="BUY",slug=c.slug,side="UP",
                strategy="swing",qty=5,ts=T-3,book_ts=T-3,exchange_ts=T-3,limit=.50))
            e.save(s);e.db.commit()
            b=books(T,50000)
            b["Polymarket US"]=snapshot(T,.42)
            with patch("horizon.engine.feature_vector",return_value=features(T,.42)), patch("horizon.engine.swing_entry",side_effect=AssertionError("Swing must not be evaluated")):
                e.step(T,c,b)
            s=e.state()
            self.assertIsNone(s["pending"])
            self.assertIsNone(s["position"])
            self.assertEqual(s["cash"],1000)
            self.assertEqual(e.dashboard()["order_outcomes"],{"CANCEL":1})
            self.assertIn("Disabled",s["features"]["swing_entry_diagnostics"]["UP"]["reason"])
            e.db.close()

    def test_engine_persists_swing_intent_fills_later_and_reconciles(self):
        for sign in (1,-1):
            with tempfile.TemporaryDirectory() as d:
                e=Engine(os.path.join(d,"db"),market_duration=3600,enable_swing=True)
                c=Contract("test",T-1000,T+2600,50000,True)
                s=e.state();s.update(swing_slug=c.slug,swing_history=signal_rows(T,sign)[:-1]);e.save(s);e.db.commit()
                def tick(offset,mid,spot):
                    t=T+offset; b=books(t,spot)
                    b["Polymarket US"]=snapshot(t,mid,sign)
                    with patch("horizon.engine.feature_vector",return_value=features(t,mid,sign)):
                        e.step(t,c,b)
                for offset in (0,3,6,9,12,15):
                    tick(offset,.42,50000+sign*(offset+10))
                    if e.state()["pending"]:break
                s=e.state();self.assertIsNone(s["position"])
                self.assertIsNotNone(s["pending"],s["health"])
                self.assertEqual(s["pending"]["strategy"],"swing")
                offset+=3;tick(offset,.42,50000+sign*(offset+10))
                s=e.state();self.assertIsNotNone(s["position"],s["health"])
                self.assertEqual(s["position"]["strategy"],"swing")
                self.assertLessEqual(s["position"]["cost"],10)
                self.assertEqual(e.dashboard()["strategy_performance"]["swing"]["entries"],1)
                tick(offset+15,.60,50030)
                self.assertEqual(e.state()["pending"]["action"],"SELL")
                tick(offset+18,.60,50030)
                self.assertIsNone(e.state()["position"])
                stats=e.dashboard()["strategy_performance"]["swing"]
                self.assertEqual(stats["exits"],1);self.assertGreater(stats["net_pnl"],0)
                self.assertAlmostEqual(e.state()["cash"],1000+stats["net_pnl"])
                e.db.close()

