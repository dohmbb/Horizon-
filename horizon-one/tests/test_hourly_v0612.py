import json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from horizon.feeds import MARKET_SECONDS,Contract,discover,epoch,parse_market
from horizon.engine import Engine,VERSION
from horizon.model import feature_vector,entry_analysis,exit_analysis,logit,sigmoid
from test_multihorizon_v0611 import T,books,history,candles

class HourlyPolicy(unittest.TestCase):
    def test_production_hourly_discovery_and_rules(self):
        m=json.loads((Path(__file__).parent/'fixtures/active_market.json').read_text())['market']
        t=epoch(m['assetPriceTerms']['windowStart'])+10
        self.assertEqual(MARKET_SECONDS,3600)
        with patch('horizon.feeds.get',return_value=({'market':m},t,0)):
            self.assertEqual(discover(t).end-discover(t).start,3600)
        m['description']='unverified'
        with self.assertRaises(ValueError):parse_market(m,t,expected_duration=3600)
    def test_hourly_candles_shadow_and_final_average(self):
        c=Contract('hour',T-100,T+3500,50000,True)
        b=books(T,bid=.49,ask=.51)
        f=feature_vector(history(),b,c,T,candle_snapshot=candles())
        self.assertEqual(f['trend_horizons'],[60,300,900])
        self.assertEqual(f["model_weight"],.60)
        self.assertIn('14400',f['market_context']['timeframes'])
        self.assertIsNotNone(f['market_context']['minute_variance'])
        old=feature_vector(history(),b,c,T,candle_snapshot=candles(),hourly_policy=False)
        self.assertAlmostEqual(f['baseline_probability'],old['p_up'])
        end=T+10
        f=feature_vector([(T-i,49980.) for i in range(180,0,-2)],books(T,50020,.49,.51),Contract('late',end-3600,end,50000,True),T)
        self.assertLess(f['forecast_spot'],50000)
        self.assertGreaterEqual(f['final_average_coverage'],.85)
    def test_hourly_policy_preserves_actual_independent_weight_both_directions(self):
        c=Contract('hour',T-100,T+3500,50000,True)
        for raw,mid in ((.70,.55),(.30,.45)):
            b=books(T,bid=mid-.01,ask=mid+.01)
            with patch('horizon.model.stress_probability',return_value=(raw,raw,raw)):
                f=feature_vector(history(),b,c,T)
            expected=sigmoid(logit(mid)+.60*(logit(raw)-logit(mid)))
            previous=sigmoid(logit(mid)+.35*(logit(raw)-logit(mid)))
            self.assertEqual(f['model_weight'],.60)
            self.assertAlmostEqual(f['p_up'],expected)
            self.assertAlmostEqual(f['previous_hourly_probability'],previous)
            self.assertGreater(abs(f['p_up']-mid),abs(previous-mid))
        # The weight remains deliberately low when an independent forecast
        # contradicts an extreme market without supporting momentum.
        with patch('horizon.model.stress_probability',return_value=(.80,.80,.80)):
            f=feature_vector(history(),books(T,bid=.14,ask=.16),c,T)
        self.assertEqual(f['model_weight'],.12)
        self.assertLess(f['p_up'],.35)

    def test_entry_confirmation_requires_distinct_events_and_later_fill(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,'db'),market_duration=3600)
            c=Contract('hour',T-100,T+3500,50000,True)
            f=dict(p_up=.80,raw=.82,market=.40,margin=.018,spot=50000,contract_seconds=3600,tau=3400,regime='normal')
            with patch('horizon.engine.feature_vector',side_effect=lambda *a: dict(f)):
                for offset in (0,3,6):
                    b=books(T+offset,50000,.39,.41);b['Polymarket US'].exchange_ts=T
                    e.step(T+offset,c,b)
                    self.assertIsNone(e.state()['pending'])
                # A gap invalidates first observation and previous repeated events.
                for offset in (12,15,18,21):
                    e.step(T+offset,c,books(T+offset,50000,.39,.41))
                self.assertEqual(e.state()['pending']['action'],'BUY')
                self.assertIsNone(e.state()['position'])
                e.step(T+24,c,books(T+24,50000,.39,.41))
                self.assertIsNotNone(e.state()['position'])
                self.assertLessEqual(e.state()['position']['cost'],40)
            e.db.close()
    def test_15m_cannot_open_in_hourly_worker(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,'db'),market_duration=3600)
            c=Contract('quarter',T-100,T+800,50000,True)
            e.step(T,c,books(T))
            self.assertIsNone(e.state()['pending'])
            self.assertIn('no 15-minute entries',e.state()['health'])
            e.db.close()
    def test_unvalidated_high_confidence_never_scales(self):
        b=books(T,bid=.84,ask=.85)['Polymarket US']
        f=dict(p_up=.99,market=.85,margin=.018,tau=85,contract_seconds=3600,regime='quiet',stress_probability_up=.985,
               market_context=dict(completed_candle_count=299,context_coverage=.9,timeframes={'3600':{},'14400':{}},crash_scenario_probability=.01))
        _,d=entry_analysis(f,b,1000,1000)
        self.assertEqual(d['UP']['exposure_cap'],.04)
        _,d=entry_analysis({**f,'historical_skill_lcb':.10},b,1000,1000)
        self.assertGreater(d['UP']['exposure_cap'],.04)
        self.assertLessEqual(d['UP']['exposure_cap'],.05)
    def test_hourly_dynamic_exposure_both_directions(self):
        for side in ("UP","DOWN"):
            b=books(T,bid=.84,ask=.85)["Polymarket US"]
            f=dict(p_up=.99,market=.85,margin=.018,tau=85,contract_seconds=3600,regime="quiet",
                   market_context=dict(completed_candle_count=299,context_coverage=.9,
                                       timeframes={"3600":{},"14400":{}},
                                       crash_scenario_probability=.01,surge_scenario_probability=.01),
                   stress_probability_up=.985,stress_probability_down=.008,
                   historical_skill_lcb=.10)
            if side=="DOWN":
                b=b.opposite();f.update(p_up=.01,market=.15,stress_probability_up=.008,stress_probability_down=.985)
            e,d=entry_analysis(f,b,1000,1000)
            self.assertEqual(e[1],side)
            self.assertGreater(d[side]["exposure_cap"],.04)
            self.assertLessEqual(d[side]["budget"],50)
            _,weak=entry_analysis({**f,"regime":"high volatility"},b,1000,1000)
            self.assertEqual(weak[side]["exposure_cap"],.04)
            _,limited=entry_analysis({**f,"window_risk_remaining":10},b,1000,1000)
            self.assertLessEqual(limited[side]["budget"],10)
            _,early=entry_analysis({**f,"tau":1200},b,1000,1000)
            self.assertEqual(early[side]["exposure_cap"],.04)
            self.assertEqual(early[side]["kelly_fraction"],.20)

    def test_late_hold_and_emergency_both_sides(self):
        for side in ('UP','DOWN'):
            pos=dict(side=side,qty=20,cost=10.,opened=T-500,peak_net=.9,entry_probability=.95,entry_market_probability=.91)
            for p,mp,stress,bid,expected in ((.97,.84,.95,.57,None),(.12,.20,.10,.18,20)):
                b=books(T,bid=bid,ask=bid+.02)['Polymarket US']
                f=dict(p_up=p,market=mp,raw=p,contract_seconds=3600,tau=300,spot=50000,strike=50000,sigma=.002,margin=.018)
                f['stress_probability_'+side.lower()]=stress
                if side=='DOWN':
                    b=b.opposite();f.update(p_up=1-p,market=1-mp,raw=1-p)
                n,_,_,d=exit_analysis(f,b,pos,T)
                self.assertEqual(n,expected)
                self.assertTrue(d['late_settlement_guard'] if expected is None else d['emergency_risk_exit'])
    def test_early_drop_not_repeated_exit_after_single_quote(self):
        pos=dict(side='UP',qty=20,cost=11.,opened=T-100,peak_net=.85,entry_probability=.70,entry_market_probability=.60)
        f=dict(p_up=.43,market=.42,raw=.45,contract_seconds=3600,tau=2400,spot=49995,strike=50000,sigma=.004,margin=.018,stress_probability_up=.42)
        n,_,_,d=exit_analysis(f,books(T,bid=.32,ask=.34)['Polymarket US'],pos,T)
        self.assertIsNone(n)
        self.assertTrue(d['recovery_value_guard'])
        self.assertFalse(d['profit_trailing'])

