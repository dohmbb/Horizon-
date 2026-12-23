import copy,json,os,tempfile,unittest
from datetime import datetime,timezone
from pathlib import Path
from unittest.mock import patch
from horizon.feeds import Book,Contract,discover,parse_market,validate_settlement,epoch
from horizon.engine import Engine,FORECAST_VERSION

FIX=Path(__file__).with_name("fixtures")
def load(n):return json.loads((FIX/(n+".json")).read_text())
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).strftime("%Y-%m-%d-%H%Mz")
def iso(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def market15(start,expired=False):
    # API shape derived from the captured hourly response; 15m rules/slug
    # convention verified on the official public contract page. Not a live fixture.
    m=copy.deepcopy(load("expired_market" if expired else "active_market")["market"])
    m["slug"]="cpc-btc-updown-15m-"+stamp(start)
    a=m["assetPriceTerms"];a.update(windowStart=iso(start),windowEnd=iso(start+900),horizon="15m")
    return m
class QuarterHourDiscovery(unittest.TestCase):
    start=epoch("2026-12-18T10:45:00Z")
    def test_discover_exact_quarter_and_rollover(self):
        for start in (self.start,self.start+900):
            m=market15(start)
            with patch("horizon.feeds.get",return_value=({"market":m},0,0)) as get:
                c=discover(start+1,900)
                self.assertEqual(c.end-c.start,900)
                self.assertEqual(c.slug,"cpc-btc-updown-15m-"+stamp(start))
                self.assertIn(c.slug,get.call_args.args[0])
    def test_wrong_horizon_slug_or_pending_strike_rejected(self):
        m=market15(self.start)
        for mod in ("slug","duration","index","pending","rules"):
            v=copy.deepcopy(m)
            if mod=="slug":v["slug"]=v["slug"].replace("15m","1h")
            if mod=="duration":v["assetPriceTerms"]["windowEnd"]=iso(self.start+3600)
            if mod=="index":v["assetPriceTerms"]["indexSymbol"]="COINBASE"
            if mod=="pending":v["assetPriceTerms"]["pendingPriceToBeat"]=True
            if mod=="rules":v["description"]="Unknown settlement"
            with self.assertRaises(ValueError,msg=mod):parse_market(v,self.start+1,expected_duration=900)
    def test_15m_settlement_validates_and_hourly_remains_supported(self):
        m=market15(self.start,True);t=self.start+1000;c=parse_market(m,t,False)
        book=load("expired_book");d=load("expired_settlement")
        book["marketData"]["marketSlug"]=c.slug;d["slug"]=c.slug
        self.assertEqual(validate_settlement(c,t,d,book,{"market":m}),1)
        old=load("expired_market")["market"];end=epoch(old["assetPriceTerms"]["windowEnd"])
        self.assertEqual(parse_market(old,end+1,False).end-parse_market(old,end+1,False).start,3600)

class RolloverLedger(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=os.path.join(self.tmp.name,"db");self.e=Engine(self.path,market_duration=900)
        self.start=1800000000.
        self.a=Contract("a",self.start,self.start+900,50000,True)
        self.b=Contract("b",self.start+900,self.start+1800,50000,True)
    def tearDown(self):self.e.db.close();self.tmp.cleanup()
    def books(self,t,bid=.39,ask=.40):
        return {"Coinbase":Book([(50020,5)],[(50022,5)],t,.1),"Kraken":Book([(50021,5)],[(50023,5)],t,.1),"Polymarket US":Book([(bid,1000)],[(ask,1000)],t,.1,t,"stream")}
    def feats(self,p=.8):
        return dict(p_up=p,margin=.018,spot=50021.,disagreement=.00002,raw=p,market=.395,regime="normal",tau=500,contract_seconds=900)
    def step(self,t,c):
        with patch("horizon.engine.feature_vector",return_value=self.feats()):self.e.step(t,c,self.books(t))
    def test_expired_position_rollover_and_settle_without_overwriting_active_mark(self):
        t=self.start+300;self.step(t,self.a);self.step(t+3,self.a)
        old=self.e.state()["position"].copy();self.assertEqual(old["slug"],"a")
        self.step(self.start+902,self.b)
        s=self.e.state();self.assertIsNone(s["position"]);self.assertIn("a",s["awaiting_settlement"])
        self.assertEqual(s["pending"]["slug"],"b");self.assertEqual(s["pending_settlement_cost"],old["cost"])
        self.step(self.start+905,self.b)
        s=self.e.state();self.assertEqual(s["position"]["slug"],"b")
        active_mark=s["position_liquidation"];cash=s["cash"]
        self.assertAlmostEqual(s["equity"],cash+active_mark)
        self.e.db.close();self.e=Engine(self.path,market_duration=900)
        self.e.record_settlement(self.a,1,self.start+906)
        s=self.e.state();self.assertEqual(s["position"]["slug"],"b")
        self.assertEqual(s["position_liquidation"],active_mark)
        self.assertAlmostEqual(s["cash"],cash+old["qty"])
        self.assertAlmostEqual(s["equity"],cash+old["qty"]+active_mark)
        self.assertEqual(s["pending_settlement_count"],0)
        self.e.record_settlement(self.a,1,self.start+907)
        self.assertEqual(self.e.state()["cash"],s["cash"])
        self.assertEqual(self.e.db.execute("SELECT count(*) FROM trades WHERE action='SETTLE'").fetchone()[0],1)
    def test_hourly_entries_blocked_in_15m_worker(self):
        old=Contract("old",self.start,self.start+3600,50000,True)
        self.step(self.start+300,old)
        self.assertIsNone(self.e.state()["pending"])
        self.assertIn("no hourly entries",self.e.state()["health"])
    def test_final_averaging_minute_no_entry_and_new_bucket(self):
        self.step(self.start+841,self.a);self.assertIsNone(self.e.state()["pending"])
        self.step(self.start+902,self.b)
        rows=self.e.db.execute("SELECT bucket FROM model_forecasts WHERE slug='b' AND model_version=?",(FORECAST_VERSION,)).fetchall()
        self.assertEqual(rows[0][0],7)

