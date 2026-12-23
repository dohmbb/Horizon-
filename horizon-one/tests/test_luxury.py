import unittest,tempfile
from pathlib import Path
from horizon.luxury import *
from horizon.luxury import _strategy_tick
from horizon.feeds import Book
def c(slug="a",strike=100,end=3600):return Contract(slug,0,end,strike,True)
def b(ts,mid=.75,qty=400):return Book([(round(mid-.005,5),qty)],[(round(mid+.005,5),qty)],ts,0,ts)
def f(ts,mid=.75,prior=.80):
    return dict(ts=ts,minute=int(ts//60),minute_event=ts,prior_mid=prior,predictions={n:.7 for n in NAMES if n!="Paradox"})
class LuxuryTest(unittest.TestCase):
    def test_confirmed_both_directions_and_cap(self):
        for side,mid,prior in [('UP',.75,.80),('DOWN',.25,.20)]:
            s=init();a=c();book=b(900,mid)
            tick(s,[(a,book,f(900,mid,prior))],{"a":book},900,[])
            v=s["engines"]["Dislocation"];self.assertTrue(v["pending"])
            self.assertFalse(v["positions"])
            book=b(901,mid);tick(s,[(a,book,f(901,mid,prior))],{"a":book},901,[])
            self.assertFalse(v["positions"])
            book=b(960,mid);tick(s,[(a,book,f(960,mid,prior))],{"a":book},960,[])
            self.assertEqual(v["positions"][0]["side"],side)
            self.assertLessEqual(v["positions"][0]["cost"],20)
            self.assertIsNone(v["positions"][0]["prob"])
            self.assertFalse(s["engines"]["Curvature"]["positions"])
            self.assertEqual(s["engines"]["Curvature"]["mode"],"shadow research")
            tick(s,[(a,b(1020,mid),f(1020,mid,prior))],{"a":b(1020,mid)},1020,[])
            self.assertEqual(len(v["positions"]),1)
            events=[];resolve(s,a,int(side=="UP"),3601,events)
            self.assertAlmostEqual(v["cash"],1000+v["realized"])
            self.assertGreater(v["realized"],0)
    def test_missed_price_confirmation(self):
        s=init();a=c();book=b(900)
        tick(s,[(a,book,f(900))],{"a":book},900,[])
        book=b(960,.80)
        tick(s,[(a,book,f(960))],{"a":book},960,[])
        self.assertEqual(s["engines"]["Dislocation"]["cash"],1000)
        self.assertEqual(s["engines"]["Dislocation"]["misses"],1)
    def test_pair_requires_same_expiry(self):
        a=c("low",90);higher=c("high",110)
        market=[(a,b(200,.2),f(200)),(higher,b(200,.8),f(200))]
        self.assertIsNotNone(pair_candidate(market,200))
        self.assertIsNone(pair_candidate([market[0],(c("high",110,1800),market[1][1],f(200))],200))
        s=init();tick(s,market,{},200,[])
        market=[(x,b(202,y.mid),f(202)) for x,y,_ in market]
        tick(s,market,{},202,[])
        v=s["engines"]["Paradox"];self.assertEqual(v["positions"],[])
        self.assertEqual(v["mode"],"retired");self.assertIsNone(v["pending"])
        self.assertEqual(v["cash"],1000)
        # Even an inherited pending intent must be canceled, not executed.
        v["pending"]={"at":200,"legs":[],"budget":20}
        tick(s,market,{},203,[])
        self.assertIsNone(v["pending"]);self.assertFalse(v["positions"])
        # A historical position still settles, preserving prior accounting.
        p=position(a,"UP",10,2,.1,200,None,"paired legacy")
        v["positions"].append(p);v["cash"]-=p["cost"]
        resolve(s,a,1,3601,[])
        self.assertAlmostEqual(v["cash"],1000+7.9);self.assertEqual(v["positions"],[])
    def test_storage_and_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            path=str(Path(d)/"db");st=Store(path,None);s=st.load();s["engines"]["Echo Revised"]["cash"]=990
            st.save(s,[("a",1,{"x":1})],[("e",{"net":1})]);st.save(s,[("a",1,{"x":2})],[("e",{"net":2})])
            self.assertEqual(st.db.execute("SELECT count(*) FROM luxury_observation_v1").fetchone()[0],1)
            self.assertEqual(st.db.execute("SELECT count(*) FROM luxury_closed_v1").fetchone()[0],1);st.close()
            st=Store(path,None);self.assertEqual(st.load()["engines"]["Echo Revised"]["cash"],990);st.close()
    def test_volatility_causal(self):
        a=c();x=Features()
        for i in range(7):
            t=200+i;book=b(t,.4+i*.01)
            spot=Book([(99+i*.1,10)],[(100+i*.1,10)],t,0,t)
            row=x.observe(a,book,{"Coinbase":spot,"Kraken":spot},t)
        self.assertGreaterEqual(row["vol_returns"],4)
        self.assertNotAlmostEqual(row["sigma"],.00015)
        self.assertIn("Consensus",row["predictions"])
        self.assertIsNone(x.observe(a,book,{},t))
    def test_mark_missing_and_partial_fees(self):
        v=init()["engines"]["Echo Revised"];p=position(c(),"UP",20,10,.50,100,None,"test")
        v["cash"]-=p["cost"];v["positions"].append(p)
        mark(v,{"a":b(101,.20)},101);eq=v["equity"]
        mark(v,{},102);self.assertFalse(v["equity_verified"]);self.assertAlmostEqual(v["equity"],eq)
        events=[];close(v,p,10,3.,.1,103,"test",events,"Echo")
        self.assertAlmostEqual(p["fee"],.25);self.assertAlmostEqual(v["trades"][-1]["fee"],.25)
    def test_legacy_state_preserved(self):
        s=init();v=s["engines"]["Echo Revised"];v["realized"]=-25;v["cash"]=975;v["pending"]={"at":1}
        tick(s,[],{},100,[]);self.assertEqual(v["cash"],975);self.assertEqual(v["realized"],-25)
        self.assertIsNone(v["pending"]);self.assertEqual(v["revision_start_realized"],-25)
    def test_15_minute_lane(self):
        self.assertTrue(allowed_contract("Consensus",2700,3600))
        self.assertFalse(allowed_contract("Consensus",1800,2700))
        self.assertFalse(allowed_contract("Echo",2700,3600))
    def test_consensus_variant_lanes_and_migration(self):
        for name,lanes in (("Consensus",(3,)),("Consensus Medium",(0,3)),("Consensus High",(0,1,3)),("Consensus Ultra",(0,1,2,3))):
            for lane in range(4):
                self.assertEqual(allowed_contract(name,lane*900,(lane+1)*900),lane in lanes)
        s=init();s["engines"].pop("Consensus Medium");s["engines"].pop("Consensus High");s["engines"].pop("Consensus Ultra")
        existing=s["engines"]["Consensus"];existing["cash"]=1145.21;existing["realized"]=145.21
        migrate_echo(s)
        self.assertIs(s["engines"]["Consensus"],existing)
        self.assertEqual(s["engines"]["Consensus"]["cash"],1145.21)
        self.assertEqual(s["engines"]["Consensus Medium"]["cash"],1000)
        self.assertEqual(s["engines"]["Consensus High"]["cash"],1000)
        self.assertEqual(set(s["engines"]),set(NAMES))
    def test_ultra_upgrade_and_earlier_entry(self):
        s=init();old=s["engines"]["Consensus High"];old["cash"]=1020;old["realized"]=20
        s["engines"].pop("Consensus Ultra");migrate_echo(s)
        self.assertIs(s["engines"]["Consensus High"],old)
        self.assertEqual(s["engines"]["Consensus Ultra"]["cash"],1000)
        a=c("ultra",100,900)
        for t,mid in ((240,.83),(300,.83)):
            book=b(t,mid)
            tick(s,[(a,book,f(t,mid,.79))],{"ultra":book},t,[])
        self.assertEqual(len(s["engines"]["Consensus Ultra"]["positions"]),1)
        self.assertFalse(s["engines"]["Consensus High"]["positions"])
    def test_ultra_balance_sizing(self):
        v=new_account()
        self.assertEqual(entry_budget("Consensus Ultra",v,.83),60.)
        self.assertEqual(entry_budget("Consensus Ultra",v,.88),20.)
        self.assertEqual(entry_budget("Consensus High",v),20.)
        v["cash"]=2000.
        self.assertAlmostEqual(entry_budget("Consensus Ultra",v,.83),120.)
        v["cash"]=10000.
        self.assertEqual(entry_budget("Consensus Ultra",v,.83),600.)
        v["cash"]=0.
        self.assertEqual(entry_budget("Consensus Ultra",v),0.)
        s=init();a=c("ultra",100,900)
        for t in (240,300):
            book=b(t,.83,1000)
            tick(s,[(a,book,f(t,.83,.79))],{"ultra":book},t,[])
        v=s["engines"]["Consensus Ultra"];pos=v["positions"][0]
        self.assertGreater(pos["cost"],20.)
        self.assertLessEqual(pos["cost"],70.)
        self.assertAlmostEqual(v["cash"]+pos["cost"],1000)
        n,g,fees=quote_buy(b(900,.83,10000),1000,.835,900,quantity_cap=None)
        self.assertGreater(n,500);self.assertLessEqual(g+fees,1000)
        n,g,fees=quote_buy(b(900,.83,40),1000,.835,900,quantity_cap=None)
        self.assertLessEqual(n,10)
    def test_ultra_drawdown_recovery_isolated_and_capped(self):
        s=init();v=s["engines"]["Consensus Ultra"];v["cash"]=840.
        other=s["engines"]["Consensus Medium"];other["cash"]=840.
        a=c("recovery",100,900)
        for t in (240,300):
            book=b(t,.83,1000)
            tick(s,[(a,book,f(t,.83,.79))],{a.slug:book},t,[])
        self.assertEqual(len(v["positions"]),1)
        self.assertLessEqual(v["positions"][0]["cost"],8.4)
        self.assertEqual(other["reason"],"Risk pause")
        self.assertEqual(v["peak"],1000.)
        self.assertEqual(other["positions"],[])
        s=init();v=s["engines"]["Consensus Ultra"];v["cash"]=784.
        for t in (240,300):
            book=b(t,.83,1000)
            tick(s,[(a,book,f(t,.83,.79))],{a.slug:book},t,[])
        self.assertIsNone(v["pending"]);self.assertEqual(v["positions"],[])
        self.assertEqual(entry_budget("Consensus Ultra",v,.83),4.)
        v["cash"]=780.;mark(v,{},301)
        self.assertFalse(risk_allowed("Consensus Ultra",v))
        self.assertEqual(entry_budget("Consensus Ultra",v,.83),0.)
    def test_ultra_expensive_ticket_smaller_both_directions(self):
        for mid,prior,side in ((.90,.87,"UP"),(.10,.13,"DOWN")):
            s=init();a=c("price",100,900)
            for t in (240,300):
                book=b(t,mid,1000)
                tick(s,[(a,book,f(t,mid,prior))],{a.slug:book},t,[])
            v=s["engines"]["Consensus Ultra"]
            self.assertEqual(v["positions"][0]["side"],side)
            self.assertLessEqual(v["positions"][0]["cost"],20.)
    def test_higher_fee_pause(self):
        from horizon.luxury_quote_policy import active_rule
        self.assertIsNotNone(active_rule("Dislocation",1798779599))
        self.assertIsNone(active_rule("Dislocation",1798779600))
        self.assertIsNone(active_rule("Clock",1798779599))
        self.assertIsNone(active_rule("Clock",1798779600))
        self.assertIsNotNone(active_rule("Echo",1798779600))
    def test_echo_migration_preserves_existing_account(self):
        s=init();e=s["engines"].pop("Echo Original");s["engines"].pop("Echo Revised")
        s["engines"]["Echo"]=e;e["cash"]=958.99;e["realized"]=-25;e["wins"]=3;e["losses"]=6
        e["positions"].append(position(c(),"UP",200,16.,.01,333,.1,"Echo"))
        e["positions"][0]["cashout"]=104.88;e["pending"]={"at":100,"legs":[]}
        s=migrate_echo(s);orig=s["engines"]["Echo Original"];new=s["engines"]["Echo Revised"]
        self.assertEqual(orig["cash"],958.99);self.assertEqual(orig["realized"],-25)
        self.assertEqual(orig["positions"][0]["last_mark"],104.88)
        self.assertIsNotNone(orig["pending"]);self.assertEqual(orig["wins"],3)
        self.assertEqual(new["cash"],1000);self.assertEqual(new["positions"],[])
        self.assertIs(migrate_echo(s),s)
    def test_echo_original_keeps_legacy_probability_and_exit(self):
        s=init();a=c();book=b(900,.40);legacy=dict(ts=900,predictions={"Echo":.70})
        m=f(900,.40,.40);m["echo_original"]=legacy
        _strategy_tick(s,[(a,book,m)],{"a":book},900,[],retired_models=())
        self.assertTrue(s["engines"]["Echo Original"]["pending"])
        self.assertFalse(s["engines"]["Echo Revised"]["pending"])
        book=b(902,.40);m=f(902,.40,.40);m["echo_original"]=dict(ts=902,predictions={"Echo":.70})
        _strategy_tick(s,[(a,book,m)],{"a":book},902,[],retired_models=())
        v=s["engines"]["Echo Original"];self.assertTrue(v["positions"])
        self.assertGreater(v["positions"][0]["cost"],20.)
        self.assertFalse(s["engines"]["Echo Revised"]["positions"])
        book=b(915,.50);m=f(915,.50,.40);m["echo_original"]=dict(ts=915,predictions={"Echo":.15})
        _strategy_tick(s,[(a,book,m)],{"a":book},915,[],retired_models=())
        self.assertFalse(v["positions"]);self.assertGreater(v["realized"],0)
        self.assertEqual(s["engines"]["Echo Revised"]["realized"],0)
    def test_echo_revised_isolated_hourly_continuation(self):
        s=init();a=c();t=2400;book=b(t,.94);m=f(t,.94,.90)
        m["echo_original"]=dict(ts=t,predictions={})
        tick(s,[(a,book,m)],{"a":book},t,[])
        self.assertTrue(s["engines"]["Echo Revised"]["pending"])
        book=b(t+60,.94);m=f(t+60,.94,.90);m["echo_original"]=dict(ts=t+60,predictions={})
        tick(s,[(a,book,m)],{"a":book},t+60,[])
        self.assertTrue(s["engines"]["Echo Revised"]["positions"])
        self.assertLessEqual(s["engines"]["Echo Revised"]["positions"][0]["cost"],20)
        self.assertFalse(s["engines"]["Echo Original"]["positions"])
    def test_refuse_mixed_legacy_echo_migration(self):
        s=init();e=s["engines"].pop("Echo Original");s["engines"].pop("Echo Revised")
        s["engines"]["Echo"]=e;e["revision_wins"]=1
        with self.assertRaises(ValueError):migrate_echo(s)

class EntryAuditTests(unittest.TestCase):
    def test_unique_minute_rejections_and_reused_events(self):
        s=init();a=c("minutes",100,900);v=s["engines"]["Consensus Ultra"]
        for t,mid,prior in ((240,.75,.70),(241,.83,.79),(300,.85,.81)):
            book=b(t,mid)
            row=f(t,mid,prior)
            if t==241:row["minute_event"]=240;row["reused_event"]=True
            tick(s,[(a,book,row)],{a.slug:book},t,[])
            tick(s,[(a,book,row)],{a.slug:book},t,[])
        self.assertEqual(v["entry_diagnostics"]["counts"],{"price_band":1,"qualified":1})
        self.assertEqual(v["signals"],1)
        book=b(360,.85);row=f(360,.85,.81);row["reused_event"]=True
        tick(s,[(a,book,row)],{a.slug:book},360,[])
        self.assertTrue(v["pending"]);self.assertFalse(v["positions"])
        row.pop("reused_event")
        tick(s,[(a,book,row)],{a.slug:book},360,[])
        self.assertEqual(v["confirmation_diagnostics"]["filled"],1)

    def test_inclusive_cent_tick_boundary(self):
        from horizon.luxury_quote_policy import qualifies,confirmation,RULES
        r=RULES["Consensus Ultra"]
        self.assertTrue(qualifies(r,4/15,.80-1e-12,.77,.01))
        self.assertTrue(confirmation(r,5/15,.94+1e-12,.01))
        self.assertFalse(qualifies(r,4/15,.799,.77,.01))

class UltraExecutionOptimizationTests(unittest.TestCase):
    def test_failed_confirmation_rearms_only_on_independent_fresh_signal(self):
        for side in ("UP","DOWN"):
            for policy in (ULTRA_EXECUTION_POLICY,ULTRA_LEGACY_POLICY):
                s=init();a=c("rearm",100,900);v=s["engines"]["Consensus Ultra"]
                for t,mid,prior in ((240,.83,.79),(300,.86,.82),(360,.86,.82)):
                    if side=="DOWN":mid,prior=1-mid,1-prior
                    book=b(t,mid,1000);row=f(t,mid,prior)
                    tick(s,[(a,book,row)],{a.slug:book},t,[],ultra_execution=policy)
                    if t==300:
                        self.assertFalse(v["positions"])
                        self.assertEqual(v["misses"],1)
                        self.assertEqual(bool(v["pending"]),policy==ULTRA_EXECUTION_POLICY)
                        if v["pending"]:self.assertAlmostEqual(v["pending"]["legs"][0]["limit"],.865)
                if policy==ULTRA_EXECUTION_POLICY:
                    self.assertEqual(len(v["positions"]),1)
                    self.assertEqual(v["positions"][0]["side"],side)
                    self.assertEqual(v["rearmed_signals"],1)
                    self.assertLessEqual(v["positions"][0]["cost"],70.)
                    self.assertLessEqual(v["positions"][0]["price"],.865)
                else:self.assertFalse(v["positions"])
    def test_new_sizing_fee_regime_and_risk_cap(self):
        v=new_account();v["equity"]=1000.
        self.assertAlmostEqual(ultra_execution_budget(v,.83,240,ULTRA_EXECUTION_POLICY),70.)
        self.assertEqual(ultra_execution_budget(v,.90,240,ULTRA_EXECUTION_POLICY),20.)
        self.assertEqual(ultra_execution_budget(v,.83,1798779601,ULTRA_EXECUTION_POLICY),60.)
        self.assertEqual(ultra_execution_budget(v,.83,240,ULTRA_LEGACY_POLICY),60.)
        v["cash"]=840.;v["equity"]=840.
        self.assertAlmostEqual(ultra_execution_budget(v,.83,240,ULTRA_EXECUTION_POLICY),8.4)


    def test_optimized_depth_uses_half_not_all_and_no_old_policy_change(self):
        for policy,qty in ((ULTRA_EXECUTION_POLICY,20),(ULTRA_LEGACY_POLICY,10)):
            s=init();a=c("depth",100,900);v=s["engines"]["Consensus Ultra"]
            for t in (240,300):
                book=b(t,.83,40)
                tick(s,[(a,book,f(t,.83,.79))],{a.slug:book},t,[],ultra_execution=policy)
            p=v["positions"][0];self.assertEqual(p["qty"],qty)
            self.assertEqual(p["displayed_depth_fraction"],.50 if policy==ULTRA_EXECUTION_POLICY else .25)
            self.assertLessEqual(p["cost"],v["cash"]*.1)


    def test_strategy_confirmation_is_not_order_transport_delay(self):
        s=init();a=c("timing",100,900);v=s["engines"]["Consensus Ultra"]
        for t in (240,300):
            book=b(t,.83,1000)
            tick(s,[(a,book,f(t,.83,.79))],{a.slug:book},t,[])
        p=v["positions"][0]
        self.assertEqual(p["signal_at"],240)
        self.assertEqual(p["order_ready_at"],300)
        self.assertEqual(p["paper_fill_at"],300)
        self.assertEqual(p["artificial_delay_ms"],0)
        self.assertIsNone(p["actual_order_latency_ms"])

