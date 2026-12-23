import json, math, os, tempfile, unittest
from unittest.mock import patch
from horizon.candles import validate_candles, fetch_candles
from horizon.context import market_context, final_average, stress_probability
from horizon.model import feature_vector, entry_analysis, exit_analysis, sweep
from horizon.engine import Engine, VERSION, SHADOW_VERSION
from horizon.feeds import Book, Contract
from horizon.replay import replay

T=1800000000.
def candles(now=T, direction=1, n=299):
    end=int(now//60)*60
    rows=[]
    for i in range(n):
        op=50000+direction*i*5
        cl=op+direction*5
        rows.append([end-(n-i)*60,min(op,cl)-2,max(op,cl)+2,op,cl,20 if i<n-5 else 60])
    return {"received":now,"rows":rows,"source":"Coinbase BTC-USD"}

def history(now=T, price=50000):
    return [(now-i*3,price+((i%7)-3)*.1) for i in range(600,0,-1)]

def books(t,spot=50000,bid=.86,ask=.87):
    return {k:Book([(spot-1,100)],[(spot+1,100)],t,.1,t,"stream") for k in ("Coinbase","Kraken")} | {"Polymarket US":Book([(bid,10000)],[(ask,10000)],t,.1,t,"stream")}

class MultiHorizon(unittest.TestCase):
    def test_candles_reject_future_partial_and_malformed(self):
        snap=candles(); rows=snap["rows"]+[[T,1,3,2,2,4],[T-60,3,1,2,2,1],[T-18000,1,3,2,2,-1],["bad",1,3,2,2,1]]
        self.assertEqual(validate_candles(rows,T),snap["rows"])
        with self.assertRaises(ValueError):
            validate_candles(snap["rows"]+[[T-60,1,3,2,2,4]],T)

    def test_fetch_never_admits_candle_open_at_request(self):
        rows=candles()["rows"]+[[T,50000,50002,50001,50001,10]]
        with patch("horizon.candles.time.time",return_value=T),patch("horizon.candles.get",return_value=(rows,T+61,.2)) as get:
            s=fetch_candles()
        self.assertNotIn(T,[r[0] for r in s["rows"]])
        self.assertIn("granularity=60",get.call_args.args[0])

    def test_all_timeframes_actual_volume_and_stale_fallback(self):
        snap=candles()
        c=market_context(history(),snap,T,50000,1e-9,600)
        self.assertEqual(set(c["timeframes"]),{"60","300","900","3600","14400"})
        self.assertEqual(c["timeframes"]["14400"]["source"],"Coinbase completed trade candles")
        self.assertAlmostEqual(c["relative_traded_volume"],3)
        self.assertGreater(c["timeframes"]["14400"]["return_pct"],0)
        self.assertGreater(c["timeframes"]["3600"]["traded_btc"],0)
        for invalid in ({**snap,"received":T+1},{**snap,"received":T-421}):
            fallback=market_context(history(),invalid,T,50000,1e-9,600)
            self.assertNotIn("14400",fallback["timeframes"])
            self.assertIsNone(fallback["relative_traded_volume"])
            self.assertIn("900",fallback["timeframes"])

    def test_long_trend_affects_actual_probability_and_fades_near_clock(self):
        b=books(T,bid=.49,ask=.51)
        h=history()
        far=Contract("first",T-100,T+800,50000,True)
        near=Contract("late",T-800,T+100,50000,True)
        rising=feature_vector(h,b,far,T,candle_snapshot=candles(direction=1))
        falling=feature_vector(h,b,far,T,candle_snapshot=candles(direction=-1))
        late=feature_vector(h,b,near,T,candle_snapshot=candles(direction=1))
        self.assertGreater(rising["p_up"],falling["p_up"])
        self.assertGreater(rising["context_drift"],falling["context_drift"])
        self.assertLess(abs(late["context_drift"]),abs(rising["context_drift"]))
        self.assertAlmostEqual(rising["baseline_probability"],falling["baseline_probability"])

    def test_tail_risk_is_time_aware_and_asymmetric(self):
        snap=candles(direction=-1)
        # Add real historical price shocks in one direction (not future rows).
        for i,r in enumerate(snap["rows"]):
            p=50000*(.996**(i//10))
            r[1:5]=[p-1,p+1,p,p]
        long=market_context(history(),snap,T,50000,1e-9,800)
        short=market_context(history(),snap,T,50000,1e-9,80)
        self.assertGreater(long["crash_scenario_probability"],long["surge_scenario_probability"])
        self.assertGreater(long["crash_scenario_probability"],short["crash_scenario_probability"])
        p,down,up=stress_probability(0,.003,long)
        self.assertLess(p,.5);self.assertLess(down,.5);self.assertLess(up,.5)

    def test_final_average_wrong_side_of_latest_tick(self):
        end=T+10;hist=[(T-i,49980.) for i in range(180,0,-2)]
        avg,coverage=final_average(hist,T,end,50020)
        self.assertAlmostEqual(avg,49980);self.assertAlmostEqual(coverage,1)
        c=Contract("late",end-900,end,50000,True)
        f=feature_vector(hist,books(T,50020,.49,.51),c,T)
        self.assertLess(f["forecast_spot"],50000)
        self.assertLess(f["raw"],.5)
        self.assertGreater(f["sigma"],0)
        avg,coverage=final_average([(T-30,49980)],T,end,50020)
        self.assertIsNone(avg);self.assertLess(coverage,.85)

    def sizing(self,side="UP",**changes):
        b=books(T,bid=.84,ask=.85)["Polymarket US"]
        f=dict(p_up=.99,market=.85,margin=.018,tau=85,contract_seconds=900,regime="quiet",
               market_context=dict(completed_candle_count=299,context_coverage=.9,timeframes={"3600":{},"14400":{}},crash_scenario_probability=.01,surge_scenario_probability=.01),
               stress_probability_up=.985,stress_probability_down=.008,window_risk_remaining=50,portfolio_risk_remaining=80)
        if side=="DOWN":
            b=b.opposite();f.update(p_up=.01,market=.15,stress_probability_down=.985,stress_probability_up=.008)
        f.update(changes)
        e,d=entry_analysis(f,b,1000,1000)
        return e,d[side],b

    def test_late_scaling_both_directions_and_budget(self):
        for side in ("UP","DOWN"):
            e,d,b=self.sizing(side)
            self.assertEqual(e[1],side);self.assertGreater(d["budget"],40);self.assertLessEqual(d["budget"],50)
            n,g,fee=sweep((b if side=="UP" else b.opposite()).asks,e[2])
            self.assertLessEqual(g+fee,d["budget"])
            _,base,_=self.sizing(side,tau=550)
            self.assertEqual(base["exposure_cap"],.04)
            _,limited,_=self.sizing(side,window_risk_remaining=13)
            self.assertEqual(limited["budget"],13)
            _,stale,_=self.sizing(side,market_context={})
            self.assertEqual(stale["exposure_cap"],.04)

    def test_late_sizing_requires_fee_adjusted_edge_and_stress(self):
        e,d,_=self.sizing(stress_probability_up=.86)
        self.assertIsNone(e);self.assertEqual(d["reason"],"Insufficient fee-adjusted edge")
        _,d,_=self.sizing(regime="high volatility")
        self.assertEqual(d["exposure_cap"],.04)
        b=books(T,bid=.96,ask=.97)["Polymarket US"]
        _,d=entry_analysis(dict(p_up=.95,margin=.018),b,1000,1000)
        self.assertEqual(d["UP"]["reason"],"Insufficient fee-adjusted edge")

    def test_heavy_drawdown_recovery_and_severe_exit_both_sides(self):
        for side in ("UP","DOWN"):
            pos=dict(side=side,qty=20,cost=12,opened=T-50,entry_probability=.75,entry_market_probability=.65,peak_net=.65)
            b=books(T,bid=.28,ask=.30)["Polymarket US"]
            f=dict(p_up=.44,raw=.46,market=.29,tau=650,contract_seconds=900,spot=49990,strike=50000,sigma=.001,
                   stress_probability_up=.40,stress_probability_down=.50,margin=.018)
            if side=="DOWN":
                b=b.opposite();f.update(p_up=.56,raw=.54,market=.71,spot=50010,stress_probability_down=.40,stress_probability_up=.50)
            n,reason,_,d=exit_analysis(f,b,pos,T)
            self.assertIsNone(n);self.assertTrue(d["recovery_value_guard"]);self.assertIn("recovery",reason)
            b=books(T+5,bid=.16,ask=.18)["Polymarket US"]
            f.update(p_up=.12,raw=.10,market=.17,stress_probability_up=.08)
            if side=="DOWN":
                b=b.opposite();f.update(p_up=.88,raw=.90,market=.83,stress_probability_down=.08)
            n,reason,_,d=exit_analysis(f,b,pos,T+5)
            self.assertEqual(n,20);self.assertTrue(d["emergency_risk_exit"])

    def test_late_winner_protected_even_with_market_lag_and_trailing_signal(self):
        for side in ("UP","DOWN"):
            pos=dict(side=side,qty=20,cost=10,opened=T-600,peak_net=.90,entry_probability=.70,entry_market_probability=.65)
            b=books(T,bid=.69,ask=.71)["Polymarket US"]
            f=dict(p_up=.91,raw=.95,market=.70,tau=25,contract_seconds=900,spot=50020,strike=50000,sigma=.001,
                   stress_probability_up=.93,stress_probability_down=.05,final_average_coverage=.97,margin=.018)
            if side=="DOWN":
                b=b.opposite();f.update(p_up=.09,raw=.05,market=.30,stress_probability_down=.93,stress_probability_up=.05)
            n,reason,_,d=exit_analysis(f,b,pos,T)
            self.assertIsNone(n);self.assertTrue(d["late_context_guard"]);self.assertTrue(d["trailing_triggered"])
            f["final_average_coverage"]=.1
            n,reason,_,d=exit_analysis(f,b,pos,T)
            self.assertFalse(d["late_context_guard"])
            self.assertEqual(n,20)
    def test_new_data_recorded_once_and_replay_matches_forecast(self):
        with tempfile.TemporaryDirectory() as root:
            path=os.path.join(root,"source.db");target=os.path.join(root,"replay.db")
            e=Engine(path,market_duration=900)
            c=Contract("window",T-150,T+750,50000,True)
            snap=candles(T)
            for i in range(55):
                t=T+3*i
                if i==40:
                    e.db.close();e=Engine(path,market_duration=900)
                e.step(t,c,books(t,50000+math.sin(i)*2,.49,.51),candle_snapshot=snap if i<40 else None)
            f=e.state()["features"]
            self.assertEqual(f["market_context"]["completed_candle_count"],299)
            self.assertEqual(sum("candle_snapshot" in json.loads(row[0]) for row in e.db.execute("SELECT data FROM ticks")),1)
            self.assertGreater(e.db.execute("SELECT count(*) FROM model_forecasts WHERE model_version=?",(SHADOW_VERSION,)).fetchone()[0],0)
            e.record_settlement(c,1,c.end+1)
            self.assertGreater(e.dashboard()["forecast_comparison"]["samples"],0)
            e.db.close()
            result=replay(path,target,900)
            self.assertEqual(result["processed_tick_events"],55)
            r=Engine(target)
            actual=r.state()["features"]
            self.assertAlmostEqual(f["p_up"],actual["p_up"])
            self.assertEqual(f["market_context"],actual["market_context"])
            r.db.close()

