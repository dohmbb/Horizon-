import unittest,copy
from horizon import luxury as lux
from horizon.feeds import Book,Contract

def book(ts,mid,qty=2000):
    return Book([(mid-.01,qty)],[(mid+.01,qty)],ts,0,ts)
def radar(c,b,f,spots,now):
    history=lux.OpportunitySpotHistory()
    for t in range(now-45,now,5):
        # Test fixtures deliberately synthesize past distinct quotes.
        history.observe({k:book(t,v.mid) for k,v in spots.items() if v.fresh(now)},t)
    return lux.ultra_opportunity_research(c,b,f,history.observe(spots,now),now)

class UltraOpportunityTests(unittest.TestCase):
    def test_radar_never_overrides_baseline_and_no_account_mutation(self):
        c=Contract("test",0,900,100.,True); now=300
        b=book(now,.84);f=dict(minute=5,minute_event=now,prior_mid=.80,vol_returns=12,sigma=.0001,predictions={})
        spot={"a":book(now,100.9),"b":book(now,101.)}
        d=radar(c,b,f,spot,now)
        self.assertTrue(d["sides"]["UP"]["baseline_signal"])
        self.assertFalse(d["sides"]["UP"]["supplemental_hypothesis"])
        self.assertIsNotNone(d["sides"]["UP"]["proxy_edge"])
        a=lux.init();z=copy.deepcopy(a)
        lux._strategy_tick(a,[(c,b,f)],{c.slug:b},now,[])
        lux._strategy_tick(z,[(c,b,{**f,"ultra_opportunity":d})],{c.slug:b},now,[])
        self.assertEqual(a["engines"]["Consensus Ultra"],z["engines"]["Consensus Ultra"])
    def test_stale_or_unverified_spot_never_generates_hypothesis(self):
        c=Contract("test",0,900,100.,True);now=300;b=book(now,.65)
        f=dict(minute=5,minute_event=now,prior_mid=.64,vol_returns=12,sigma=.0001)
        d=radar(c,b,f,{"a":book(now-20,102),"b":book(now-20,102)},now)
        self.assertIsNone(d["sides"]["UP"]["proxy_edge"])
        self.assertFalse(d["sides"]["UP"]["supplemental_hypothesis"])
    def test_supplemental_both_sides_and_reference_cost(self):
        c=Contract("test",0,900,100.,True);now=300
        for side,mid,spot in (("UP",.65,102.),("DOWN",.35,98.)):
            b=book(now,mid);f=dict(minute=5,minute_event=now,prior_mid=mid,vol_returns=12,sigma=.0001)
            d=radar(c,b,f,{"a":book(now,spot),"b":book(now,spot)},now)
            q=d["sides"][side];self.assertFalse(q["baseline_signal"]);self.assertTrue(q["supplemental_hypothesis"])
            self.assertLessEqual(q["reference_qty"]*q["reference_all_in_cost"],25.)
        b=book(now,.65,qty=4);f=dict(minute=5,minute_event=now,prior_mid=.65,vol_returns=12,sigma=.0001)
        d=radar(c,b,f,{"a":book(now,102.),"b":book(now,102.)},now)
        self.assertEqual(d["sides"]["UP"]["reference_qty"],0)
        self.assertFalse(d["sides"]["UP"]["supplemental_hypothesis"])
    def test_forward_confirmation_and_settlement_both_sides(self):
        for side,mid,spot in (("UP",.65,102.),("DOWN",.35,98.)):
            s=lux.init();c=Contract("test",0,900,100.,True)
            for now in (240,245):
                b=book(now,mid);f=dict(minute=now//60,minute_event=now,prior_mid=mid,vol_returns=12,sigma=.0001,predictions={})
                f["ultra_opportunity"]=radar(c,b,f,{"a":book(now,spot),"b":book(now,spot)},now)
                lux.tick(s,[(c,b,f)],{c.slug:b},now,[])
            v=s["engines"]["Ultra Opportunity"]
            self.assertEqual(v["positions"][0]["side"],side)
            self.assertLessEqual(v["positions"][0]["cost"],25.)
            self.assertEqual(s["engines"]["Consensus Ultra"]["cash"],1000.)
            self.assertEqual(v["execution_match"]["attempts"],1)
            lux.resolve(s,c,int(side=="UP"),905,[])
            self.assertEqual(v["wins"],1);self.assertGreater(v["realized"],0)
    def test_one_venue_does_not_permanently_block_research(self):
        c=Contract("test",0,900,100.,True);now=180;b=book(now,.65)
        f=dict(minute=3,minute_event=now,prior_mid=.65,vol_returns=12,sigma=.0001)
        d=radar(c,b,f,{"a":book(now,102.)},now)
        self.assertEqual(d["spot_venues"],1)
        self.assertTrue(d["sides"]["UP"]["supplemental_hypothesis"])
    def test_migration_preserves_ultra(self):
        s=lux.init();a=s["engines"]["Consensus Ultra"];a["cash"]=1100;s["engines"].pop("Ultra Opportunity")
        lux.migrate_echo(s)
        self.assertIs(s["engines"]["Consensus Ultra"],a)
        self.assertEqual(s["engines"]["Ultra Opportunity"]["cash"],1000.)
    def test_rollover_history_and_late_minute_quote(self):
        x=lux.Features(); first=Contract("before",0,900,100.,True); second=Contract("after",900,1800,100.,True)
        for t in range(820,900,5):
            x.observe(first,book(t,.65),{"a":book(t,102.)},t)
        f=x.observe(second,book(905,.65),{"a":book(905,102.)},905)
        self.assertGreaterEqual(f["ultra_opportunity"]["spot_returns"],8)
        self.assertIsNotNone(f["ultra_opportunity"]["spot_z"])
        f=x.observe(second,book(907,.65),{"a":book(907,102.)},907)
        self.assertNotEqual(f["minute_event"],907)
        self.assertEqual(f["ultra_opportunity"]["event"],907)
    def test_receipt_fallback_and_repeated_quotes(self):
        h=lux.OpportunitySpotHistory()
        for t in range(100,150,5):
            b=book(t,102.);b.exchange_ts=None;b.source="rest";b.cache_age=0
            stats=h.observe({"a":b},t)
        self.assertEqual(stats["receipts"],1)
        self.assertEqual(stats["returns"],9)
        for _ in range(20):stats=h.observe({"a":b},145)
        self.assertEqual(stats["returns"],9)
        self.assertEqual(h.observe({"a":b},160)["ready_venues"],0)
    def test_immediate_ioc_and_duplicate_event(self):
        c=Contract("test",0,900,100.,True);s=lux.init();v=s["engines"]["Ultra Opportunity"]
        for t in (245,247,249,250):
            b=book(t,.65);f=dict(minute=t//60,minute_event=(t//60)*60,prior_mid=.65,predictions={})
            f["ultra_opportunity"]=radar(c,b,f,{"a":book(t,102.)},t)
            lux.tick(s,[(c,b,f)],{c.slug:b},t,[])
            self.assertTrue(v["positions"]);self.assertEqual(v["positions"][0]["at"],245)
            self.assertEqual(v["positions"][0]["artificial_delay_ms"],0)
        self.assertEqual(v["signals"],1)
    def test_old_intent_preserves_sixty_second_delay(self):
        c=Contract("test",0,900,100.,True);s=lux.init();v=s["engines"]["Ultra Opportunity"]
        s["strategy_revision"]=lux.REVISION;v["pending"]=dict(at=240,budget=25.,legs=[dict(slug=c.slug,side="UP",limit=.66,event=240,minute=4)])
        for t in (240,245,299,300):
            b=book(t,.65);f=dict(minute=t//60,minute_event=t,prior_mid=.65,predictions={})
            f["ultra_opportunity"]=radar(c,b,f,{"a":book(t,102.)},t)
            lux.tick(s,[(c,b,f)],{c.slug:b},t,[])
            self.assertEqual(bool(v["positions"]),t>=300)
        self.assertEqual(v["positions"][0]["confirmation_delay"],60)
    def test_receipt_only_runner_trades_across_rollover(self):
        s=lux.init();x=lux.Features();v=s["engines"]["Ultra Opportunity"]
        for start,side in ((0,"UP"),(900,"DOWN")):
            c=Contract("window-"+str(start),start,start+900,100.,True)
            for t in range(start+5,start+250,5):
                b=book(t,.65 if side=="UP" else .35)
                spot=book(t,102. if side=="UP" else 98.);spot.exchange_ts=None;spot.source="rest";spot.cache_age=0
                f=x.observe(c,b,{"a":spot},t)
                lux.tick(s,[(c,b,f)],{c.slug:b},t,[])
            self.assertEqual(v["positions"][0]["side"],side)
            self.assertEqual(v["positions"][0]["spot_receipt_venues"],1)
            lux.resolve(s,c,int(side=="UP"),c.end,[])
        self.assertEqual(v["wins"],2)
        self.assertEqual(s["engines"]["Consensus Ultra"]["cash"],1000.)
    def test_minute_dedup_and_hourly_unchanged(self):
        c=Contract("test",0,900,100.,True);b=book(301,.65);f=dict(minute=5,minute_event=300,prior_mid=.65)
        self.assertEqual(radar(c,b,f,{},301)["event"],301)
        self.assertIsNone(radar(Contract("hour",0,3600,100.,True),b,f,{},301))


class ShortConfirmationSafetyTests(unittest.TestCase):
    def test_short_confirmation_never_chases_price_or_reuses_quote(self):
        c=Contract("short",0,900,100.,True);s=lux.init();v=s["engines"]["Ultra Opportunity"]
        s["strategy_revision"]=lux.REVISION;v["pending"]=dict(at=240,budget=25.,confirmation_delay=5,legs=[dict(slug=c.slug,side="UP",limit=.66,event=240,minute=4)])
        for t,mid in ((240,.65),(245,.67)):
            b=book(t,mid);f=dict(minute=t//60,minute_event=t,prior_mid=mid,predictions={})
            f["ultra_opportunity"]=radar(c,b,f,{"a":book(t,102.)},t)
            if t==245:
                f["reused_event"]=True
                lux.tick(s,[(c,b,f)],{c.slug:b},t,[])
                self.assertIsNotNone(v["pending"]);self.assertFalse(v["positions"])
                f.pop("reused_event")
            lux.tick(s,[(c,b,f)],{c.slug:b},t,[])
        self.assertFalse(v["positions"]);self.assertEqual(v["misses"],1);self.assertEqual(v["cash"],1000)


class UltraSpotRiskTests(unittest.TestCase):
    def market(self,c,t,mid,spot,qty=2000):
        b=book(t,mid,qty);f=dict(minute=t//60,minute_event=t,prior_mid=mid,vol_returns=12,sigma=.0001,predictions={})
        f["ultra_opportunity"]=radar(c,b,f,{"a":book(t,spot),"b":book(t,spot)},t)
        return c,b,f

    def test_independent_risk_entry_exit_and_no_reentry(self):
        for side,mid,spot in (("UP",.65,102.),("DOWN",.35,98.)):
            c=Contract("risk",0,900,100.,True);s=lux.init()
            r=s["engines"]["Ultra Spot Risk"];o=s["engines"]["Ultra Opportunity"]
            def step(t,value,qty=2000,reused=False):
                m=self.market(c,t,mid,value,qty)
                if reused:m[2]["reused_event"]=True
                lux.tick(s,[m],{c.slug:m[1]},t,[])
            step(240,spot)
            self.assertEqual(r["positions"][0]["side"],side)
            self.assertEqual(o["positions"][0]["side"],side)
            self.assertLess(r["positions"][0]["cost"],o["positions"][0]["cost"])
            self.assertGreaterEqual(r["positions"][0]["cost"],10)
            step(250,200-spot) # minimum hold period
            self.assertTrue(r["positions"])
            step(260,200-spot,qty=4) # insufficient depth
            self.assertTrue(r["positions"])
            step(265,200-spot,reused=True)
            self.assertTrue(r["positions"])
            step(270,200-spot)
            self.assertFalse(r["positions"]);self.assertTrue(o["positions"])
            self.assertEqual(len(r["trades"]),1)
            step(280,spot)
            self.assertFalse(r["positions"])

    def test_additive_migration_and_budget(self):
        from horizon.luxury_experiments import spot_risk_budget
        from horizon.live_intents import SELECTABLE
        s=lux.init();o=s["engines"]["Ultra Opportunity"];o["cash"]=1010.
        s["engines"].pop("Ultra Spot Risk")
        lux.migrate_echo(s)
        r=s["engines"]["Ultra Spot Risk"]
        self.assertIs(s["engines"]["Ultra Opportunity"],o)
        self.assertEqual(r["cash"],1000.)
        self.assertNotIn("Ultra Spot Risk",SELECTABLE)
        self.assertLessEqual(spot_risk_budget(r,.40,240),25.)
        self.assertLess(spot_risk_budget(r,.85,240),spot_risk_budget(r,.60,240))
