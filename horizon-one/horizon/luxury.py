"""Horizon Luxury v1: independent, forward-only paper experiments. No order API."""
import json, math, sqlite3, threading, time, traceback, uuid, hashlib
from collections import deque
from dataclasses import asdict
from statistics import median, NormalDist
from concurrent.futures import ThreadPoolExecutor
from .feeds import Contract, discover, settlement, DiscoveryUnavailable, discovery_interval
from .model import sweep_details
from .luxury_quote_policy import RULES,active_rule,allowed_contract,qualifies,confirmation,theta_at,CONSENSUS_LANES
from .storage import Postgres
from . import luxury_echo_original as original
from . import luxury_match,luxury_latency,luxury_readiness,luxury_retention,luxury_experiments

VERSION="luxury-1.0-paper"
NAMES=("Dislocation","Echo Original","Echo Revised","Exhaustion","Curvature","Spread","Paradox","Clock","Consensus","Consensus Scaled","Consensus Medium","Consensus High","Consensus Ultra","Ultra Opportunity","Path")+luxury_experiments.NAMES
RETIRED_MODELS=frozenset(("Echo Original","Consensus","Consensus Medium","Consensus High"))
SCALED_NAME="Consensus Scaled"
SCALED_POLICY="consensus-scaled-3-5-7-v1"
CAP=.02
MAX_COST=20.
REVISION="luxury-1.1-quote-paper"
MIN_COST=5
POLICIES={
 "Dislocation":(.012, .8), "Echo":(.012,.7), "Exhaustion":(.014,.65),
 "Curvature":(.014,1), "Spread":(.010,.5), "Paradox":(.006,1),
 "Clock":(.012,.8), "Consensus":(.013,1), "Consensus Scaled":(.013,1), "Consensus Medium":(.013,1), "Consensus High":(.013,1), "Consensus Ultra":(.013,1), "Path":(.012,.8)}
def clamp(x,a=.015,b=.985):return max(a,min(b,x))
def phi(x):return NormalDist().cdf(x)
def new_account():
    return dict(cash=1000.,realized=0.,fees=0.,positions=[],pending=None,trades=[],history=[],
                signals=0,misses=0,samples=0,reason="Waiting for fresh market",wins=0,losses=0,peak=1000.,last_entry={})
def init():
    return dict(version=VERSION,last_tick=0,started=time.time(),status="Starting public feeds",feeds={},markets={},
        engines={n:dict(new_account(),mode="retired") if n in RETIRED_MODELS else new_account() for n in NAMES})

def migrate_echo(s):
    engines=s["engines"]
    if set(engines)==set(NAMES):
        for name in RETIRED_MODELS:engines[name]["mode"]="retired"
        return s
    added={"Consensus Medium","Consensus High","Consensus Ultra","Ultra Opportunity",SCALED_NAME}|set(luxury_experiments.NAMES)
    base=set(NAMES)-added
    if base<=set(engines)<=set(NAMES):
        for name in added:engines.setdefault(name,new_account())
        s["engines"]={name:engines[name] for name in NAMES}
        for name in RETIRED_MODELS:engines[name]["mode"]="retired"
        return s
    old=(base-{"Echo Original","Echo Revised"})|{"Echo"}
    if not old<=set(engines)<=old|added:raise ValueError("Ledger schema mismatch")
    e=engines["Echo"]
    # Refuse to misattribute an already-traded 1.1 mixed ledger. The currently
    # published 1.0 account is migrated intact, including its pending intent.
    if any(str(p.get("tag","")).startswith(REVISION) for p in e["positions"]+e["trades"]) or e.get("revision_wins",0) or e.get("revision_losses",0):
        raise ValueError("Mixed Echo ledger requires explicit reconciliation")
    engines["Echo Original"]=engines.pop("Echo")
    engines["Echo Revised"]=new_account()
    for p in e["positions"]:
        if p.get("cashout") is not None:
            p["last_mark"]=p["cashout"];p["last_mark_at"]=s.get("last_tick",0)
    for name in added:engines.setdefault(name,new_account())
    s["engines"]={name:engines[name] for name in NAMES}
    for name in RETIRED_MODELS:engines[name]["mode"]="retired"
    return s
STATE=init();LOCK=threading.Lock()
def publish(s):
    global STATE
    with LOCK:STATE=json.loads(json.dumps(s,allow_nan=False))
def snapshot(compact=False):
    with LOCK:
        if compact:
            from .luxury_dashboard import compact_dashboard
            return json.loads(json.dumps(compact_dashboard(STATE)))
        return json.loads(json.dumps(STATE))

class WriterBusy(RuntimeError):
    """Another database session owns the single-writer ledger lock."""
    def __init__(self,ledger=None):
        super().__init__("Luxury writer already active")
        self.ledger=ledger

# Only the Luxury lock, never the legacy or research workers' locks.
HANDOFF_STALE_SECONDS=120
# Check both the durable heartbeat and the actual lock holder's DB idle time.
# A live writer or an in-flight transaction is never eligible. PostgreSQL
# releases the advisory lock on session termination; the new worker must
# still acquire it normally and reload committed state before trading.
RECLAIM_SQL="""SELECT pg_terminate_backend(a.pid)
 FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid
 WHERE l.locktype='advisory' AND l.granted AND l.mode='ExclusiveLock'
 AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
 AND l.classid=1435521119 AND l.objid=902 AND l.objsubid=2
 AND a.pid<>pg_backend_pid() AND a.usename=current_user
 AND a.state='idle' AND a.xact_start IS NULL
 AND a.state_change < clock_timestamp()- (? * interval '1 second')
 AND EXISTS (SELECT 1 FROM luxury_state_v1 WHERE id=1
   AND (payload::jsonb->>'last_tick')::double precision > 0
   AND (payload::jsonb->>'last_tick')::double precision <
       extract(epoch from clock_timestamp())-?)"""

def reclaim_stale_writer(db,ledger,now=None):
    now=time.time() if now is None else now
    tick=ledger.get("last_tick") if ledger else None
    if not isinstance(tick,(int,float)) or not math.isfinite(tick) or not 0<tick<=now-HANDOFF_STALE_SECONDS:
        return False
    try:
        row=db.execute(RECLAIM_SQL,(HANDOFF_STALE_SECONDS,HANDOFF_STALE_SECONDS)).fetchone()
        return bool(row and row[0])
    except Exception as ex:
        # Managed databases may deny backend termination or activity visibility.
        # Fail closed, retry normally, and surface a sanitized diagnostic.
        print("Luxury stale handoff recovery unavailable:",type(ex).__name__,flush=True)
        return False

LEASE_SECONDS=15.
LEASE_TABLE="luxury_writer_lease_v1"
TX_LOCK_SQL="SELECT pg_try_advisory_xact_lock(1435521119,902)"

class Store:
    """Renewable DB-clock lease; no session lock held between ticks.
    Each atomic save checks the lease and the previous committed payload.
    An expired/suspended worker must reload before it can trade again.
    """
    def __init__(self,path,pg):
        self.path=path;self.pg=pg;self.owner=uuid.uuid4().hex;self.loaded=False;self.previous=None
        self.db=Postgres(pg,schema="horizon_six") if pg else sqlite3.connect(path+".luxury",timeout=8,isolation_level=None)
        self.db_now="extract(epoch from clock_timestamp())" if pg else "((julianday('now')-2440587.5)*86400.0)"
        try:
            if pg:
                self.db.execute("SET statement_timeout TO 8000")
                self.db.execute("SET lock_timeout TO 4000")
            # Read the active lease before trying the transaction lock, so
            # polling replicas never compete with a healthy writer's tick.
            exists=self.db.execute("SELECT to_regclass('luxury_writer_lease_v1') IS NOT NULL" if pg else "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='luxury_writer_lease_v1')").fetchone()[0]
            if exists and self.db.execute("SELECT 1 FROM "+LEASE_TABLE+" WHERE id=1 AND expires>"+self.db_now).fetchone():
                raise WriterBusy(self.read_snapshot())
            if not self.begin():
                # Only pre-lease deployments can hold this key between
                # transactions. Keep the previous strictly stale recovery.
                ledger=self.read_snapshot()
                if not pg or not reclaim_stale_writer(self.db,ledger) or not self.begin():
                    raise WriterBusy(ledger)
            try:
                exists=self.db.execute("SELECT to_regclass('luxury_writer_lease_v1') IS NOT NULL" if pg else "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='luxury_writer_lease_v1')").fetchone()[0]
                if not exists:
                    self.db.execute("CREATE TABLE IF NOT EXISTS luxury_state_v1 (id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
                    self.db.execute("CREATE TABLE IF NOT EXISTS luxury_observation_v1 (slug TEXT NOT NULL, event_ts DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(slug,event_ts))")
                    self.db.execute("CREATE TABLE IF NOT EXISTS luxury_closed_v1 (event_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
                    self.db.execute("CREATE TABLE IF NOT EXISTS "+LEASE_TABLE+" (id INTEGER PRIMARY KEY, owner TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL)")
                self.db.execute("CREATE TABLE IF NOT EXISTS duo_streak_events_v1 (event_id TEXT PRIMARY KEY, recorded_at DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL)")
                self.db.execute("CREATE INDEX IF NOT EXISTS duo_streak_events_time_v1 ON duo_streak_events_v1(recorded_at,event_id)")
                # Additive retention schema migration; no trade or account rows changed.
                if pg:
                    self.db.execute("ALTER TABLE luxury_observation_v1 ADD COLUMN IF NOT EXISTS retention_kind TEXT NOT NULL DEFAULT 'legacy'")
                elif "retention_kind" not in {r[1] for r in self.db.execute("PRAGMA table_info(luxury_observation_v1)").fetchall()}:
                    self.db.execute("ALTER TABLE luxury_observation_v1 ADD COLUMN retention_kind TEXT NOT NULL DEFAULT 'legacy'")
                row=self.db.execute("INSERT INTO "+LEASE_TABLE+" VALUES (1,?,"+self.db_now+"+?) ON CONFLICT(id) DO UPDATE SET owner=excluded.owner, expires=excluded.expires WHERE "+LEASE_TABLE+".expires<="+self.db_now+" RETURNING owner",(self.owner,LEASE_SECONDS)).fetchone()
                if not row:
                    self.db.execute("ROLLBACK")
                    raise WriterBusy(self.read_snapshot())
                self.db.execute("COMMIT")
            except Exception:
                self.rollback();raise
        except Exception:
            self.db.close()
            raise
    def rollback(self):
        try:self.db.execute("ROLLBACK")
        except Exception:pass
    def begin(self,block=False):
        self.db.execute("BEGIN" if self.pg else "BEGIN IMMEDIATE")
        if self.pg:
            try:
                if block:
                    self.db.execute("SELECT pg_advisory_xact_lock(1435521119,902)")
                    locked=True
                else:locked=self.db.execute(TX_LOCK_SQL).fetchone()[0]
            except Exception:self.rollback();raise
            if not locked:self.rollback();return False
        return True
    @staticmethod
    def decode(row):
        s=json.loads(row[0]) if row else init()
        if s["version"]!=VERSION:raise ValueError("Ledger schema mismatch")
        import os
        if os.getenv("HORIZON_DUO_ONLY","0")=="1":
            from . import duo, streak_tracker
            # All legacy paper accounts have been retired from this deployment.
            # Keep the independent opening history and $5 account exactly intact.
            s["engines"]={}
            s.pop("ultra_forward",None)
            streak_tracker.state(duo.state(s))
            return s
        return migrate_echo(s)
    def read_snapshot(self):
        try:return self.decode(self.db.execute("SELECT payload FROM luxury_state_v1 WHERE id=1").fetchone())
        except Exception:return None
    def load(self):
        row=self.db.execute("SELECT payload FROM luxury_state_v1 WHERE id=1").fetchone()
        self.previous=self.fingerprint(row[0]) if row else None
        self.loaded=True
        return self.decode(row)
    def fingerprint(self,payload):
        # CAS protects against a legacy writer that briefly acquired the old
        # session lock during a rolling upgrade, or an ambiguous commit.
        return hashlib.md5(payload.encode()).hexdigest() if self.pg else payload
    def save(self,s,observations=(),closed=(),streak_events=()):
        if not self.loaded:raise ValueError("Load the committed Luxury ledger before saving")
        payload=json.dumps(s,allow_nan=False)
        if not self.begin(block=True):raise OSError("Luxury ledger transaction lock unavailable")
        try:
            renewed=self.db.execute("UPDATE "+LEASE_TABLE+" SET expires="+self.db_now+"+? WHERE id=1 AND owner=? AND expires>"+self.db_now+" RETURNING owner",(LEASE_SECONDS,self.owner)).fetchone()
            if not renewed:raise OSError("Luxury writer lease expired or replaced")
            if self.previous is None:
                changed=self.db.execute("INSERT INTO luxury_state_v1 VALUES (1,?) ON CONFLICT DO NOTHING RETURNING id",(payload,)).fetchone()
            else:
                field="md5(payload)" if self.pg else "payload"
                changed=self.db.execute("UPDATE luxury_state_v1 SET payload=? WHERE id=1 AND "+field+"=? RETURNING id",(payload,self.previous)).fetchone()
            if not changed:raise OSError("Luxury ledger changed; reload required")
            for slug,ts,p in observations:
                self.db.execute("INSERT INTO luxury_observation_v1 (slug,event_ts,payload,retention_kind) VALUES (?,?,?,?) ON CONFLICT DO NOTHING",(slug,ts,json.dumps(p,allow_nan=False),p.get("_retention_kind","minute")))
            for key,p in closed:
                self.db.execute("INSERT INTO luxury_closed_v1 VALUES (?,?) ON CONFLICT DO NOTHING",(key,json.dumps(p,allow_nan=False)))
            for key,p in streak_events:
                self.db.execute("INSERT INTO duo_streak_events_v1 VALUES (?,?,?) ON CONFLICT DO NOTHING",(key,p["recorded_at"],json.dumps(p,allow_nan=False)))
            self.db.execute("COMMIT")
            self.previous=self.fingerprint(payload)
        except Exception:
            self.rollback();raise
    def close(self):
        try:
            # Conditional release cannot release another instance's lease.
            self.db.execute("DELETE FROM "+LEASE_TABLE+" WHERE id=1 AND owner=?",(self.owner,))
        except Exception:pass
        finally:self.db.close()
    def recover(self,sleep=time.sleep):
        """Reload committed state after lost ownership or ambiguous commit."""
        try:self.close()
        except Exception:pass
        delay=1.
        while True:
            try:
                fresh=Store(self.path,self.pg)
                try:ledger=fresh.load()
                except Exception:
                    fresh.close();raise
                self.db=fresh.db;self.owner=fresh.owner;self.previous=fresh.previous;self.loaded=fresh.loaded
                return ledger
            except WriterBusy as ex:
                worker_status("Standby: following shared ledger","standby",ex.ledger)
            except Exception as ex:
                if not runtime_db_retryable(ex):raise
                worker_status("Luxury reconnecting to durable ledger","reconnecting",ex=ex)
            sleep(delay);delay=min(2.,delay*2)
    def recent_minutes(self,c,now):
        # An interrupted deploy must not discard verified prior-minute references.
        # Restrict by indexed slug/event range, use only the stored first event.
        rows=self.db.execute("SELECT event_ts,payload FROM luxury_observation_v1 WHERE slug=? AND event_ts>=? AND event_ts<=? ORDER BY event_ts",(c.slug,max(c.start,now-240),now)).fetchall()
        minutes={}
        current=int((now-c.start)//60)
        for ts,payload in rows:
            f=json.loads(payload).get("features") or {}
            minute=f.get("minute")
            if minute is None or not 0<=minute<current or f.get("minute_event")!=ts:continue
            if f.get("mid") is not None and f.get("spread") is not None:
                minutes.setdefault(minute,dict(mid=f["mid"],event=ts,spread=f["spread"]))
        return minutes

def streak_events_page(path,pg,after=0.,after_id="",limit=200):
    """Bounded read-only export independent of the in-memory display history."""
    db=Postgres(pg,initialize=False,schema="horizon_six") if pg else sqlite3.connect(path+".luxury",timeout=2,isolation_level=None)
    try:
        if pg:db.execute("SET statement_timeout TO 3000")
        rows=db.execute("SELECT event_id,recorded_at,payload FROM duo_streak_events_v1 WHERE recorded_at>? OR (recorded_at=? AND event_id>?) ORDER BY recorded_at,event_id LIMIT ?",(after,after,after_id,limit+1)).fetchall()
        more=len(rows)>limit;rows=rows[:limit]
        return dict(records=[dict(event_id=k,**json.loads(p)) for k,t,p in rows],has_more=more,
                    next_cursor=dict(after=rows[-1][1],after_id=rows[-1][0]) if rows else None)
    finally:db.close()

_SHARED_LOCK=threading.Lock()
_SHARED_CACHE=None
_SHARED_READ_AT=0.
def dashboard_snapshot(pg,clock=time.time,compact=False):
    """A replica may be paused between HTTP requests. Read the real durable
    ledger when its local cache is old, without acquiring writer ownership.
    Never represent that read as a fresh market event.
    """
    global _SHARED_CACHE,_SHARED_READ_AT
    local=snapshot(compact=compact);now=clock()
    if not pg or (local.get("worker_role")=="leader" and 0<=now-(local.get("last_tick") or 0)<=3):
        return local
    with _SHARED_LOCK:
        if _SHARED_CACHE is None or now-_SHARED_READ_AT>=2:
            _SHARED_READ_AT=now;db=None
            try:
                db=Postgres(pg,initialize=False,schema="horizon_six")
                db.execute("SET statement_timeout TO 3000")
                row=db.execute("SELECT payload FROM luxury_state_v1 WHERE id=1").fetchone()
                _SHARED_CACHE=Store.decode(row) if row else None
            except Exception:
                _SHARED_CACHE=None
            finally:
                if db is not None:
                    try:db.close()
                    except Exception:pass
        shared=_SHARED_CACHE
        if shared and (shared.get("last_tick") or 0)>(local.get("last_tick") or 0):
            if compact:
                from .luxury_dashboard import compact_dashboard
                out=json.loads(json.dumps(compact_dashboard(shared)))
            else:out=json.loads(json.dumps(shared))
            out["ledger_status"]=out.get("status")
            out["worker_role"]="standby"
            out["status"]="Following shared ledger"
            return out
    return local

class OpportunitySpotHistory:
    """Separate causal BTC/USD history, keyed by venue and clock, not contract."""
    def __init__(self):
        self.rows={}
    @staticmethod
    def clock(book,now):
        if not book.fresh(now):return None
        if book.exchange_ts is not None:
            return "exchange",book.exchange_ts
        # Spot is a predictor, not the execution book. A verified uncached
        # REST receipt is a causal observation, not an exchange timestamp.
        if book.source=="rest" and book.cache_age is not None and 0<=book.cache_age<=1 and now-book.received<=4:
            return "receipt",book.received
        return None
    def observe(self,spots,now):
        current=[]
        for venue,b in spots.items():
            if venue=="Polymarket US":continue
            clock=self.clock(b,now)
            if clock is None:continue
            kind,t=clock;key=(venue,kind);rows=self.rows.setdefault(key,deque(maxlen=2048))
            if not rows or t>rows[-1][0]:rows.append((t,b.mid))
            elif t<rows[-1][0]:continue # never backfill regressed events
            current.append((key,b.mid))
        for key,rows in list(self.rows.items()):
            while rows and rows[0][0]<now-300:rows.popleft()
            if not rows:self.rows.pop(key)
        histories=[]
        for key,mid in current:
            rows=self.rows.get(key,())
            returns=[(math.log(p/q),t-u) for (u,q),(t,p) in zip(rows,list(rows)[1:]) if .05<=t-u<=30]
            if len(returns)>=8:
                variance=sum(r*r for r,dt in returns)/sum(dt for r,dt in returns)
                histories.append((key,mid,len(returns),math.sqrt(variance)))
        return dict(venues=len(current),ready_venues=len(histories),
                    prices=[mid for _,mid,_,_ in histories],
                    receipts=sum(key[1]=="receipt" for key,_,_,_ in histories),
                    returns=sum(n for _,_,n,_ in histories),
                    sigma=max(.000035,min(.002,median([sigma for _,_,_,sigma in histories]))) if histories else None)

def ultra_opportunity_research(c,b,f,spot_stats,now):
    """Assess both sides; only the separate paper experiment consumes scores."""
    if c.end-c.start!=900 or not c.start<=now<c.end:return None
    rule=RULES["Consensus Ultra"];minute=f["minute"];prior=f.get("prior_mid")
    verified=spot_stats["prices"];sigma=spot_stats["sigma"]
    caution=len(verified)==1 or spot_stats["receipts"]>0
    score_up=None;z=None;dispersion=None
    if verified and sigma is not None and c.strike>0:
        spot=median(verified);dispersion=max(abs(math.log(p/spot)) for p in verified)
        uncertainty=math.hypot(sigma*math.sqrt(max(60.,c.end-now)),max(dispersion,.0005 if caution else .00015))
        z=math.log(spot/c.strike)/max(1e-8,uncertainty);score_up=phi(z)
    sides={}
    for side,sb,previous in (("UP",b,prior),("DOWN",b.opposite(),None if prior is None else 1-prior)):
        ask=sb.asks[0][0];spread=ask-sb.bids[0][0]
        baseline=qualifies(rule,minute/15,sb.mid,previous,spread)
        n,g,fee=quote_buy(sb,25.,ask,now,quantity_cap=None)
        unit_cost=(g+fee)/n if n else None
        proxy=None if score_up is None else (.5*sb.mid+.5*(score_up if side=="UP" else 1-score_up))
        edge=None if proxy is None or unit_cost is None else proxy-unit_cost
        sides[side]=dict(baseline_signal=baseline,mid=sb.mid,ask=ask,spread=spread,
                         displayed_ask_depth=sb.asks[0][1],reference_qty=n,
                         reference_all_in_cost=unit_cost,proxy_probability=proxy,proxy_edge=edge,
                         supplemental_hypothesis=bool(not baseline and edge is not None and edge>=(.04 if caution else .03)
                                                      and 2<=minute<=13 and spread<=.04+1e-9))
    return dict(version="ultra-opportunity-research-v2",mode="isolated_paper_hypothesis",minute=minute,event=b.exchange_ts,
                remaining=c.end-now,spot_venues=len(verified),fresh_venues=spot_stats["venues"],receipt_venues=spot_stats["receipts"],
                caution=caution,spot_z=z,venue_log_dispersion=dispersion,
                volatility=sigma,spot_returns=spot_stats["returns"],sides=sides)

class Features:
    """Causal state, event deduplication, Kalman local level and Hawkes-style excitation.
    All predictors are hypotheses, not empirically calibrated probabilities."""
    def __init__(self):
        self.rows={};self.kalman={};self.spots={};self.clock={};self.minutes={};self.original=original.Features();self.opportunity_spot=OpportunitySpotHistory()
    def observe(self,c,b,spots,now):
        rows=self.rows.setdefault(c.slug,deque(maxlen=240))
        if rows and b.exchange_ts<=rows[-1]["ts"]:return None
        fresh={k:v for k,v in spots.items() if k!="Polymarket US" and v.fresh(now)}
        spot=median([v.mid for v in fresh.values()]) if fresh else None
        mid=b.mid;prev=rows[-1] if rows else None
        dt=max(.1,min(30,b.exchange_ts-prev["ts"])) if prev else 1.
        tau=max(1,c.end-now)
        # Clock-dependent digital price, using causal realized spot volatility and a heavy-tail mixture.
        recent=list(rows)[-90:]
        rs=[math.log(x["spot"]/y["spot"])/math.sqrt(max(.1,x["ts"]-y["ts"])) for y,x in zip(recent,recent[1:]) if x["spot"] and y["spot"] and x["ts"]>y["ts"]]
        sigma=max(.000035,min(.002,math.sqrt(sum(r*r for r in rs)/len(rs)))) if len(rs)>=4 else .00015
        z=math.log(spot/c.strike)/(sigma*math.sqrt(max(30,tau))) if spot else 0
        fair=phi(z) if spot else mid  # diagnostic only; not a settlement probability
        delta=mid-prev["mid"] if prev else 0.
        level,var=self.kalman.get(c.slug,(mid,.005))
        var+=.000025*dt;gain=var/(var+.0025);level+=gain*(mid-level);var*=1-gain
        self.kalman[c.slug]=(level,var)
        excitation=(prev["exc"]*math.exp(-dt/18) if prev else 0)+abs(delta)
        displacement=mid-level
        # Cross-exchange first mover versus peer median, plus causal return.
        lead=0.;returns=[]
        for k,v in fresh.items():
            old=self.spots.get((c.slug,k))
            if old and v.exchange_ts is not None and v.exchange_ts>old[0]:
                returns.append(math.log(v.mid/old[1]))
            if v.exchange_ts is not None:self.spots[(c.slug,k)]=(v.exchange_ts,v.mid)
        if len(returns)>=2:lead=max(returns,key=abs)-median(returns)
        drift=math.log(spot/prev["spot"]) if spot and prev and prev["spot"] else 0
        f=dict(ts=b.exchange_ts,spot=spot,mid=mid,delta=delta,exc=excitation,spread=b.asks[0][0]-b.bids[0][0],
               imbalance=b.imbalance,source=b.source,tau=tau,fair=fair,sigma=sigma,lead=lead,drift=drift,z=z,
               kalman=level,innovation=displacement)
        rows.append(f)
        # First fresh book in each minute, deliberately time-bucketed. Reference
        # is the same side's midpoint exactly two minute buckets earlier.
        minute=int((now-c.start)//60)
        minute_rows=self.minutes.setdefault(c.slug,{})
        minute_rows.setdefault(minute,dict(mid=mid,event=b.exchange_ts,spread=f["spread"]))
        f["minute"]=minute
        f["minute_event"]=minute_rows[minute]["event"]
        f["prior_mid"]=minute_rows.get(minute-2,{}).get("mid")
        f["vol_returns"]=len(rs)
        # Spot is not the official BRTI 60-second average: keep it diagnostic.
        f["spot_average_proxy"]=sum(x["spot"] for x in rows if x["spot"] and now-60<=x["ts"]<=now)/max(1,sum(bool(x["spot"]) and now-60<=x["ts"]<=now for x in rows)) if any(x["spot"] and now-60<=x["ts"]<=now for x in rows) else None
        pred={}
        if len(rows)>=3:
            pred["Dislocation"]=clamp(mid-.8*displacement+.45*(fair-mid))
            pred["Exhaustion"]=clamp(mid-.7*delta*(1+min(2,excitation*8))+.06*b.imbalance)
            pred["Spread"]=clamp(mid+(b.microprice-mid)*2.5+.055*b.imbalance)
        if spot and len(fresh)>=2 and len(rows)>=3:
            pred["Echo"]=clamp(mid+.40*(fair-mid)+clamp(lead*350+drift*100,-.16,.16))
        if spot and len(rows)>=5:
            pred["Curvature"]=clamp(fair)
            # Time-dependent calibration against book, with probability only increasing
            # in weight late in a window, not forced to enter.
            w=.25+.65*(1-tau/(c.end-c.start))
            pred["Clock"]=clamp(mid+w*(fair-mid))
            # First passage proxy: probability crossing strike in remaining time.
            hit=min(1.,2*phi(-abs(z)))
            barrier=(1-.5*hit) if z>=0 else .5*hit
            pred["Path"]=clamp(mid+.25*(mid-(sum(x["mid"] for x in recent[-12:])/max(1,len(recent[-12:]))))) # quote path diagnostic
        if len(pred)>=4:pred["Consensus"]=clamp(sum(pred.values())/len(pred))
        f["predictions"]=pred
        # Separate research payload, persisted in the existing observation table.
        # Only the separate Ultra Opportunity experiment consumes it.
        radar=ultra_opportunity_research(c,b,f,self.opportunity_spot.observe(fresh,now),now)
        if radar is not None:f["ultra_opportunity"]=radar
        f["echo_original"]=self.original.observe(c,b,spots,now)
        return f

def mark(v,books,now):
    total=v["cash"]
    for p in v["positions"]:
        b=books.get(p["contract"]["slug"])
        p["cashout"]=None
        if b and b.fresh(now):
            n,g,fee,_=sweep_details((b if p["side"]=="UP" else b.opposite()).bids,p["qty"],theta_at(now))
            if n==p["qty"]:
                p["cashout"]=g-fee;p["last_mark"]=g-fee;p["last_mark_at"]=now
        # Never substitute entry cost for missing executable quotes.
        total+=p["cashout"] if p["cashout"] is not None else p.get("last_mark",0.)
    v["equity"]=total;v["equity_verified"]=all(p["cashout"] is not None for p in v["positions"])
    if v["equity_verified"]:v["peak"]=max(v["peak"],total)
def close(v,p,qty,payout,fee,now,why,events,name):
    cost=p["cost"]*qty/p["qty"];entry_fee=p["fee"]*qty/p["qty"];net=payout-cost
    v["cash"]+=payout;v["realized"]+=net;v["fees"]+=fee
    v["wins"]+=int(net>0);v["losses"]+=int(net<0)
    if str(p.get("tag","")).startswith(REVISION):
        v["revision_realized"]=v.get("revision_realized",0.)+net
        v["revision_wins"]=v.get("revision_wins",0)+int(net>0)
        v["revision_losses"]=v.get("revision_losses",0)+int(net<0)
    t={**p,"qty":qty,"cost":cost,"fee":entry_fee,"payout":payout,"net":net,"closed":now,"reason":why,"exit_fee":fee}
    v["trades"].append(t);v["trades"]=v["trades"][-100:]
    v["history"].append([now,v["realized"]]);v["history"]=v["history"][-5000:]
    events.append((f'{name}:{p["id"]}:{p["qty"]}:{now}',t))
    p["qty"]-=qty;p["cost"]-=cost;p["fee"]-=entry_fee
    p.pop("last_mark",None);p.pop("last_mark_at",None)
    if not p["qty"]:v["positions"].remove(p)
def resolve(s,c,outcome,now,events):
    if outcome not in (0,1) or now<c.end:raise ValueError("Invalid resolution")
    for name,v in s["engines"].items():
        luxury_experiments.resolve_missed(v,c,outcome)
        for p in list(v["positions"]):
            if p["contract"]["slug"]==c.slug:
                close(v,p,p["qty"],p["qty"]*int((p["side"]=="UP")==bool(outcome)),0,now,"Official settlement",events,name)
def position(c,side,n,g,fee,now,p,tag):
    return dict(id=f"{c.slug}:{side}:{now}",contract=asdict(c),side=side,qty=n,cost=g+fee,price=g/n,fee=fee,at=now,prob=p,tag=tag,cashout=None)
def choose(name,markets,now):
    floor,_=POLICIES[name];out=[]
    for c,b,f in markets:
        p=f["predictions"].get(name)
        if p is None or c.end-now<12:continue
        for side,prob,book in (("UP",p,b),("DOWN",1-p,b.opposite())):
            ask=book.asks[0][0];edge=prob-ask-theta_at(now)*ask*(1-ask)
            if edge>=floor:out.append((edge,c,side,prob,ask,b.exchange_ts))
    return max(out,key=lambda x:x[0],default=None)
def pair_candidate(markets,now):
    # Contract graph: for same official end/underlying, A lower strike UP
    # dominates B higher strike UP. UP(A)+DOWN(B) has >= $1 payout.
    for a,ba,_ in markets:
        for b,bb,_ in markets:
            if a.slug==b.slug or a.end!=b.end or a.strike>b.strike or a.end-now<12:continue
            x=ba.asks[0][0];y=bb.opposite().asks[0][0]
            cost=x+y+theta_at(now)*(x*(1-x)+y*(1-y))
            if cost<.985:return [(a,"UP",x,ba.exchange_ts),(b,"DOWN",y,bb.exchange_ts)]
    return None
def buy(book,budget,limit,prob,floor,now):
    # Limit constrains raw trade price; fees separately constrain net edge.
    q=min(500,int(budget/max(.01,limit)))
    for k in range(q,0,-1):
        n,g,fee,_=sweep_details(book.asks,k,theta_at(now),limit=limit,side="BUY")
        if n and MIN_COST<=g+fee<=budget+1e-9 and (g+fee)/n<=prob-floor:
            return n,g,fee
    return 0,0.,0.
ULTRA_EXECUTION_POLICY="ultra-rearm-7-depth50-v1"
ULTRA_DEPTH_PARTICIPATION=.50
ULTRA_LEGACY_POLICY="ultra-minute-original"
ULTRA_RECOVERY_DD=.15
ULTRA_STOP_DD=.22

def risk_allowed(name,v):
    if name=="Consensus Ultra":
        return v["equity"]>v["peak"]*(1-ULTRA_STOP_DD)
    return v["equity"]>=.85*v["peak"]

def entry_budget(name,v,limit=None):
    cash=max(0.,v["cash"])
    if name==SCALED_NAME:
        # Frozen replay sizing: maximum budget at signal; use its original
        # ask at confirmation, never future outcomes or a higher revised limit.
        fraction=.07 if limit is None or limit<=.84 else .05 if limit<=.87 else .03
        if v.get("equity",cash)<=.92*v["peak"]:fraction=min(fraction,.02)
        return min(cash*fraction,cash*.10)
    if name=="Ultra Opportunity":return cash*.025
    if name=="Consensus Ultra":
        # Price-aware sizing: keep the entry rule intact, reduce exposure to
        # expensive, low-payout tickets; a deeper drawdown uses only 1%.
        # Budget includes fees, and may not spend through the marked peak floor.
        peak=v["peak"]
        remaining=max(0.,cash-peak*(1-ULTRA_STOP_DD))
        if limit is None:return min(cash*.10,remaining)
        fraction=.06 if limit<.88 else .02
        if v.get("equity",cash)<=peak*(1-ULTRA_RECOVERY_DD):fraction=min(fraction,.01)
        return min(cash*fraction,cash*.10,remaining)
    return min(MAX_COST,CAP*cash)
def ultra_execution_budget(v,limit,now,policy):
    """Same price/risk gates and original limit; 7% only in current fee regime."""
    if policy!=ULTRA_EXECUTION_POLICY or theta_at(now)>.0695:
        return entry_budget("Consensus Ultra",v,limit)
    cash=max(0.,v["cash"]);peak=v["peak"]
    fraction=.07 if limit<.88 else .02
    if v.get("equity",cash)<=peak*(1-ULTRA_RECOVERY_DD):fraction=min(fraction,.01)
    return min(cash*fraction,cash*.10,max(0.,cash-peak*(1-ULTRA_STOP_DD)))

def quote_buy(book,budget,limit,now,quantity_cap=500,*,participation=.25,min_cost=MIN_COST,worst_case_budget=False):
    """Integer executable-depth fill with fees, at original limit or better."""
    q=int(budget/max(.01,limit))
    # Requests above executable depth all sweep to the identical smaller quantity.
    # Cap the search before iterating, preserving exact Decimal fees and fill result.
    if not 0<=participation<=1:raise ValueError("Invalid quantity or participation")
    depth_cap=0
    for price,depth in book.asks:
        if price>limit:break
        if 0<price<1 and depth>0:depth_cap+=math.floor(depth*participation)
    q=min(q,depth_cap)
    if quantity_cap is not None:q=min(quantity_cap,q)
    theta=theta_at(now)
    for k in range(q,0,-1):
        n,g,fee,_=sweep_details(book.asks,k,theta,participation=participation,limit=limit,side="BUY")
        if worst_case_budget:
            # Same fee-rounded maximum debit used by the venue-facing order.
            from decimal import Decimal,ROUND_CEILING
            px=Decimal(str(limit));q=Decimal(k)
            worst=float(q*px+(q*Decimal(str(theta))*px*(1-px)).quantize(Decimal(".01"),rounding=ROUND_CEILING))
            if worst>budget+1e-9:continue
        if n and min_cost<=g+fee<=budget+1e-9:return n,g,fee
    return 0,0.,0.

def ultra_opportunity_tick(v,markets,now,*,budget_fn=None):
    """Independent forward paper experiment; no shared cash or veto of Ultra.
    New signals execute a read-only IOC proxy on the qualifying fresh quote.
    Existing intents retain their recorded 5/60-second research protocol.
    """
    name="Ultra Opportunity";v["mode"]="experimental opportunity paper"
    if budget_fn is None:budget_fn=lambda account,limit,t:entry_budget(name,account)
    events=v.setdefault("last_events",{})
    for c,b,f in markets:
        if c.end-c.start==900 and b.exchange_ts>events.get(c.slug,0):
            v["samples"]+=1;events[c.slug]=b.exchange_ts
    v["last_events"]={slug:t for slug,t in events.items() if now-t<7200}
    v["last_entry"]={slug:t for slug,t in v["last_entry"].items() if now-t<7200}
    if v["positions"]:
        v["reason"]="Managing opportunity ticket / awaiting official settlement";return
    intent=v["pending"]
    if intent:
        l=intent["legs"][0]
        delay=intent.get("confirmation_delay",60)
        timeout=20 if delay==5 else 110
        if now-intent["at"]>timeout:
            v["pending"]=None;v["misses"]+=1;v["reason"]="Opportunity expired without fresh confirmation";return
        for c,b,f in markets:
            if c.slug!=l["slug"] or b.exchange_ts<=l["event"]:continue
            if now-intent["at"]<delay or b.exchange_ts<l["event"]+delay:return
            d=f.get("ultra_opportunity") or {}
            if f.get("reused_event") or d.get("event")!=b.exchange_ts:return
            q=d.get("sides",{}).get(l["side"],{})
            # Cancel once the first fresh post-confirmation quote is evaluated.
            v["pending"]=None
            sb=b if l["side"]=="UP" else b.opposite()
            edge=q.get("proxy_edge")
            required=.025 if d.get("caution") else .015
            budget=min(budget_fn(v,l["limit"],now),intent["budget"])
            if (c.end-now>=8 and edge is not None and edge>=required
                and sb.asks[0][0]-sb.bids[0][0]<=.04+1e-9
                and v["equity_verified"] and v["equity"]>=.85*v["peak"]):
                n,g,fee=quote_buy(sb,budget,l["limit"],now,quantity_cap=None)
                probability=q.get("proxy_probability")
                if n and probability is not None and probability-(g+fee)/n>=required:
                    p=position(c,l["side"],n,g,fee,now,None,REVISION+":opportunity")
                    p["confirmation_delay"]=delay;p["signal_at"]=intent["at"];p["order_ready_at"]=now;p["paper_fill_at"]=now;p["artificial_delay_ms"]=0;p["actual_order_latency_ms"]=None;p["research_probability_proxy"]=probability;p["research_edge_proxy"]=probability-(g+fee)/n;p["research_edge_floor"]=required
                    p["spot_venues"]=d["spot_venues"];p["spot_receipt_venues"]=d.get("receipt_venues",0)
                    v["cash"]-=p["cost"];v["fees"]+=fee;v["positions"].append(p);v["last_entry"][c.slug]=now
                    v["reason"]="Confirmed supplemental opportunity; official settlement";return
            v["misses"]+=1;v["reason"]="Opportunity confirmation failed price, edge, timing or depth";return
        return
    if v["cash"]<MIN_COST or not v["equity_verified"] or v["equity"]<.85*v["peak"]:
        v["reason"]="Opportunity account risk pause";return
    if not markets:v["reason"]="Waiting for verified market data";return
    reason=v.get("reason","Waiting for next eligible 15-minute quote")
    for c,b,f in markets:
        if c.end-c.start!=900 or c.slug in v["last_entry"]:continue
        d=f.get("ultra_opportunity") or {}
        if f.get("reused_event") or d.get("event")!=b.exchange_ts:continue
        if not d.get("fresh_venues"):
            reason="Waiting for fresh BTC spot data";continue
        if not d.get("spot_venues") or d.get("spot_z") is None:
            reason="Warming continuous BTC volatility history";continue
        if not 2<=d["minute"]<=13:
            reason="Outside opportunity entry window (minutes 2–13)";continue
        candidates=[(q["proxy_edge"],side,q) for side,q in d["sides"].items() if q["supplemental_hypothesis"]]
        if not candidates:
            reason="Scanning both directions; no fee-positive supplemental hypothesis";continue
        _,side,q=max(candidates,key=lambda x:x[0])
        if b.exchange_ts<=v.get("signal_events",{}).get(c.slug,0):continue
        v["signal_events"]={c.slug:b.exchange_ts};v["signals"]+=1
        # No simulated transport sleep: a real IOC would be sent now. This
        # is a current-book paper proxy, NOT an actual venue acknowledgment.
        sb=b if side=="UP" else b.opposite()
        limit=q["ask"];prob=q.get("proxy_probability")
        budget=budget_fn(v,limit,now);required=.04 if d.get("caution") else .03
        n,g,fee=quote_buy(sb,budget,limit,now,quantity_cap=None)
        if n and prob is not None and prob-(g+fee)/n>=required and c.end-now>=8:
            p=position(c,side,n,g,fee,now,None,REVISION+":opportunity-ioc")
            p.update(confirmation_delay=0,execution_limit=limit,signal_at=now,order_ready_at=now,
                     paper_fill_at=now,artificial_delay_ms=0,actual_order_latency_ms=None,
                     execution_model="current-book IOC proxy",research_probability_proxy=prob,
                     research_edge_proxy=prob-(g+fee)/n,research_edge_floor=required,spot_venues=d["spot_venues"],
                     spot_receipt_venues=d.get("receipt_venues",0))
            v["cash"]-=p["cost"];v["fees"]+=fee;v["positions"].append(p);v["last_entry"][c.slug]=now
            v["reason"]="Supplemental IOC paper fill; real execution unverified";return
        v["misses"]+=1;v["reason"]="Supplemental IOC rejected: depth, fee-adjusted edge or time";return
    v["reason"]=reason

def no_signal_reason(name,rule,eligible,markets,now):
    if not markets:return "Waiting for new verified market data"
    if name=="Paradox":
        pairs=[(a,b) for a,_,_ in eligible for b,_,_ in eligible
               if a.slug!=b.slug and a.end==b.end and a.strike<=b.strike]
        return ("No fee-positive same-expiry pair" if pairs else "No same-expiry contract pair; scanning")
    candidates=[(c,b,f) for c,b,f in eligible if allowed_contract(name,c.start,c.end)]
    if not candidates:
        return "Waiting for eligible market slot / untraded contract"
    timed=[(c,b,f) for c,b,f in candidates if rule.start <= f.get("minute",-1)*60/(c.end-c.start) <= rule.end]
    if not timed:return "Outside tested entry time window"
    for c,b,f in timed:
        if f.get("prior_mid") is None:return "Waiting for two-minute quote history"
        if b.exchange_ts != f.get("minute_event"):return "Waiting for next minute observation"
        if b.asks[0][0]-b.bids[0][0]>.04+1e-9:return "Spread above tested maximum"
        prior=f["prior_mid"]
        if not any(rule.low<=p<=rule.high for p in (b.mid,1-b.mid)):
            return f"Both sides outside tested {rule.low:.2f}–{rule.high:.2f} midpoint band"
        return "Price trend not within tested entry requirements"
    return "No qualifying rule signal"

def audit_entry_minutes(v,name,rule,markets,now):
    """One observation per eligible contract-minute, not one count per tick."""
    if not rule:return
    d=v.setdefault("entry_diagnostics",dict(counts={},seen={},last=None))
    d["seen"]={k:t for k,t in d["seen"].items() if now-t<7200}
    for c,b,f in markets:
        if not allowed_contract(name,c.start,c.end) or f.get("reused_event") or f.get("minute_event")!=b.exchange_ts:continue
        minute=f.get("minute")
        if minute is None:continue
        key=f"{c.slug}:{minute}"
        if key in d["seen"]:continue
        d["seen"][key]=now
        prior=f.get("prior_mid");elapsed=minute*60/(c.end-c.start)
        if not rule.start<=elapsed<=rule.end:reason="outside_window"
        elif prior is None:reason="missing_history"
        elif b.asks[0][0]-b.bids[0][0]>.04+1e-9:reason="spread"
        elif not any(rule.low-1e-9<=x<=rule.high+1e-9 for x in (b.mid,1-b.mid)):reason="price_band"
        elif not any(qualifies(rule,elapsed,mid,prev,b.asks[0][0]-b.bids[0][0])
                     for mid,prev in ((b.mid,prior),(1-b.mid,1-prior))):reason="trend"
        elif v["positions"] or c.slug in v["last_entry"]:reason="occupied"
        elif v["pending"]:reason="pending"
        elif not v["equity_verified"] or not risk_allowed(name,v) or v["cash"]<MIN_COST:reason="risk"
        else:reason="qualified"
        d["counts"][reason]=d["counts"].get(reason,0)+1
        d["last"]=dict(slug=c.slug,minute=minute,reason=reason,mid=b.mid,prior=prior,at=now)

def count_confirmation(v,reason):
    counts=v.setdefault("confirmation_diagnostics",{})
    counts[reason]=counts.get(reason,0)+1

def _strategy_tick(s,markets,books,now,events,ultra_budget=None,ultra_execution=ULTRA_EXECUTION_POLICY,*,retired_models=RETIRED_MODELS):
    markets=[(c,b,f) for c,b,f in markets if c.start<=now<c.end and b.exchange_ts is not None and b.fresh(now)]
    mapping={c.slug:(c,b,f) for c,b,f in markets}
    if s.get("strategy_revision")!=REVISION:
        # Preserve old ledger and positions; cancel outdated entry intents only.
        s["strategy_revision"]=REVISION
        for name,v in s["engines"].items():
            if name=="Echo Original":continue
            v["pending"]=None
            v["revision_start_realized"]=v["realized"]
            v["revision_start_wins"]=v["wins"];v["revision_start_losses"]=v["losses"]
            v["revision_realized"]=0.;v["revision_wins"]=0;v["revision_losses"]=0
    for name,v in s["engines"].items():
        if name in retired_models:
            # Cancel entry intent only. Existing Echo positions retain their
            # legacy exit rules; High retains its original settlement logic.
            v["mode"]="retired"
            if v["pending"] is not None:
                v["pending"]=None;v["misses"]+=1
            if name=="Echo Original" and v["positions"]:
                legacy_markets=[(c,b,f["echo_original"]) for c,b,f in markets if f.get("echo_original") is not None]
                original.tick({"engines":{"Echo":v}},legacy_markets,books,now,events,allow_entry=False)
                peak=v["peak"];mark(v,books,now);v["peak"]=peak
            else:mark(v,books,now)
            v["reason"]="Retired; managing inherited position" if v["positions"] else "Retired; historical ledger preserved"
            continue
        if name=="Echo Original":
            v["mode"]="original paper"
            # Legacy code sees the old internal name, risk caps and predictors.
            # It can never see the separate revised account.
            legacy_markets=[(c,b,f["echo_original"]) for c,b,f in markets if f.get("echo_original") is not None]
            original.tick({"engines":{"Echo":v}},legacy_markets,books,now,events)
            # Reporting uses corrected mark accounting without changing legacy
            # peak or subsequent decision logic (which re-marks on next tick).
            peak=v["peak"];mark(v,books,now);v["peak"]=peak
            continue
        mark(v,books,now)
        if name in luxury_experiments.NAMES:
            luxury_experiments.tick(name,v,markets,books,now,events);continue
        if name=="Ultra Opportunity":
            ultra_opportunity_tick(v,markets,now);continue
        if name=="Paradox":
            # Retired: keep the historical ledger and official settlement of
            # any inherited positions, never initiate a new paired order.
            v["mode"]="retired"
            v["pending"]=None
            v["reason"]="Retired; awaiting settlement of inherited positions" if v["positions"] else "Retired; no validated executable activity"
            continue
        rule=active_rule(name,now)
        audit_entry_minutes(v,name,rule,markets,now)
        v["mode"]="quote-research paper" if rule else "paired research" if name=="Paradox" else "shadow research"
        new_events=v.setdefault("last_events",{})
        for c,b,f in markets:
            if b.exchange_ts>new_events.get(c.slug,0):
                v["samples"]+=1;new_events[c.slug]=b.exchange_ts
                if not rule and name!="Paradox":
                    p=f.get("predictions",{}).get(name)
                    if p is not None:
                        edge=max(p-b.asks[0][0],1-p-b.opposite().asks[0][0])
                        if edge>=POLICIES[name][0]:
                            v["shadow_signals"]=v.get("shadow_signals",0)+1
        v["last_events"]={slug:t for slug,t in new_events.items() if now-t<7200}
        # Legacy open positions and frozen settlement rules settle officially;
        # an unvalidated short-term signal must never drive a settlement exit.
        intent=v["pending"];rearm_after_miss=False
        if intent and not rule and name!="Paradox":
            v["pending"]=None;intent=None;v["misses"]+=1
        if intent:
            timeout=10 if name=="Paradox" else 110
            if now-intent["at"]>timeout:
                v["misses"]+=1;v["pending"]=None;v["reason"]="Intent expired without fresh confirmation";count_confirmation(v,"expired")
            elif all(l["slug"] in mapping and mapping[l["slug"]][1].exchange_ts>l["event"] for l in intent["legs"]):
                legs=intent["legs"];fills=[];failure="timing_or_missing_minute"
                if rule:
                    l=legs[0];c,b,f=mapping[l["slug"]]
                    minute=f.get("minute",-1)
                    if minute<=l["minute"] or f.get("reused_event"):continue
                v["pending"]=None
                if name=="Consensus Ultra" and ultra_budget is not None:
                    sb=b if legs[0]["side"]=="UP" else b.opposite()
                    budget=min(ultra_budget(v,sb,legs[0],now),intent["budget"])
                else:
                    budget=min(ultra_execution_budget(v,legs[0]["limit"],now,intent.get("execution_policy",ULTRA_LEGACY_POLICY)) if name=="Consensus Ultra" else entry_budget(name,v,legs[0]["limit"]) if name==SCALED_NAME else entry_budget(name,v),intent["budget"])
                if v["positions"] or not v["equity_verified"] or not risk_allowed(name,v):budget=0
                if name=="Paradox":
                    books2=[mapping[l["slug"]][1] if l["side"]=="UP" else mapping[l["slug"]][1].opposite() for l in legs]
                    q=min(500,int(budget/max(.01,sum(l["limit"] for l in legs))))
                    for k in range(q,0,-1):
                        fs=[sweep_details(b.asks,k,theta_at(now),limit=l["limit"],side="BUY") for b,l in zip(books2,legs)]
                        cost=sum(g+fee for n,g,fee,_ in fs)
                        if all(n==k for n,g,fee,_ in fs) and MIN_COST<=cost<=budget and cost<k*.994:
                            fills=[position(mapping[l["slug"]][0],l["side"],n,g,fee,now,None,REVISION+":paired") for l,(n,g,fee,_) in zip(legs,fs)];break
                elif rule and minute==l["minute"]+1 and f.get("minute_event")==b.exchange_ts and c.end-now>=8:
                    sb=b if l["side"]=="UP" else b.opposite()
                    elapsed=f["minute"]*60/(c.end-c.start)
                    failure="confirmation_band_or_spread"
                    if confirmation(rule,elapsed,sb.mid,sb.asks[0][0]-sb.bids[0][0]):
                        failure=("risk_or_budget" if budget<MIN_COST else "limit_price" if sb.asks[0][0]>l["limit"] else "depth_or_fee")
                        depth_fraction=ULTRA_DEPTH_PARTICIPATION if name=="Consensus Ultra" and intent.get("execution_policy")==ULTRA_EXECUTION_POLICY else .25
                        n,g,fee=quote_buy(sb,budget,l["limit"],now,quantity_cap=None if name=="Consensus Ultra" else 500,participation=depth_fraction)
                        if not n and failure=="limit_price" and name in ("Consensus","Consensus Medium",SCALED_NAME):
                            luxury_experiments.record_missed_limit(v,c,l["side"],sb,budget,now)
                        if n:
                            fills=[position(c,l["side"],n,g,fee,now,None,REVISION)]
                            fills[0].update(signal_at=intent["at"],order_ready_at=now,paper_fill_at=now,
                                            artificial_delay_ms=0,actual_order_latency_ms=None,
                                            execution_model="confirmed-book IOC proxy")
                            if name==SCALED_NAME:
                                fills[0]["execution_policy"]=SCALED_POLICY
                                fills[0]["displayed_depth_fraction"]=depth_fraction
                            if name=="Consensus Ultra":
                                fills[0]["execution_policy"]=intent.get("execution_policy",ULTRA_LEGACY_POLICY)
                                fills[0]["displayed_depth_fraction"]=depth_fraction
                if fills and all(now<p["contract"]["end"] for p in fills):
                    for p in fills:
                        v["cash"]-=p["cost"];v["fees"]+=p["fee"];v["positions"].append(p);v["last_entry"][p["contract"]["slug"]]=now
                    v["reason"]="Later executable depth confirmed; official settlement rule";count_confirmation(v,"filled")
                else:v["misses"]+=1;v["reason"]="Confirmation failed: "+failure.replace("_"," ");count_confirmation(v,failure)
            # A failed prior intent must not consume a new, independently
            # qualifying minute. Never re-enter a filled or still-pending order.
            if not (name=="Consensus Ultra" and ultra_execution==ULTRA_EXECUTION_POLICY and v["pending"] is None and not v["positions"]):continue
            rearm_after_miss=True
        if v["positions"]:
            v["reason"]="Managing open ticket / awaiting official settlement";continue
        if not rule and name!="Paradox":
            v["reason"]="Shadow research only; no validated executable edge";continue
        if v["cash"]<MIN_COST or not v["equity_verified"] or not risk_allowed(name,v):
            v["reason"]="Risk pause";continue
        eligible=[m for m in markets if m[0].slug not in v["last_entry"]]
        legs=[]
        budget=entry_budget(name,v)
        if name=="Paradox":
            pair=pair_candidate(eligible,now)
            legs=[dict(slug=c.slug,side=side,limit=ask,event=ts) for c,side,ask,ts in pair] if pair else []
        else:
            for c,b,f in eligible:
                if not allowed_contract(name,c.start,c.end) or f.get("reused_event") or f.get("minute_event")!=b.exchange_ts:continue
                prior=f.get("prior_mid")
                if prior is None:continue
                elapsed=f["minute"]*60/(c.end-c.start)
                for side,sb,prev in (("UP",b,prior),("DOWN",b.opposite(),1-prior)):
                    if qualifies(rule,elapsed,sb.mid,prev,sb.asks[0][0]-sb.bids[0][0]):
                        legs=[dict(slug=c.slug,side=side,limit=sb.asks[0][0],event=b.exchange_ts,minute=f["minute"])];break
                if legs:break
        if name=="Consensus Ultra" and legs:
            budget=entry_budget(name,v) if ultra_budget is not None else ultra_execution_budget(v,legs[0]["limit"],now,ultra_execution)
            if budget<MIN_COST:
                v["reason"]="Ultra risk headroom below minimum executable cost";continue
        if legs and budget>=MIN_COST and any(l["event"]>v.get("signal_events",{}).get(l["slug"],0) for l in legs):
            v["signal_events"]={l["slug"]:l["event"] for l in legs}
            v["signals"]+=1;v["pending"]=dict(at=now,legs=legs,budget=budget);v["reason"]="Signal; waiting for later book confirmation"
            if name=="Consensus Ultra":
                v["pending"]["execution_policy"]=ultra_execution
                if rearm_after_miss:v["rearmed_signals"]=v.get("rearmed_signals",0)+1
        else:v["reason"]=no_signal_reason(name,rule,eligible,markets,now)
        v["last_entry"]={k:t for k,t in v["last_entry"].items() if now-t<7200}
    for name,v in s["engines"].items():
        if name!="Echo Original":mark(v,books,now)

def tick(s,markets,books,now,events,ultra_budget=None,ultra_execution=ULTRA_EXECUTION_POLICY,calibration=None,audit_history=None):
    # Mirror the fixed order actually selected, never alter strategy decisions,
    # accounts, positions, fee assumptions or original Echo logic.
    previous=luxury_match.before(s);start=len(events)
    _strategy_tick(s,markets,books,now,events,ultra_budget=ultra_budget,ultra_execution=ultra_execution)
    observed={**books,**{c.slug:b for c,b,f in markets}}
    luxury_match.observe(s,previous,observed,now,events[start:],calibration=calibration,history=audit_history)
    # Diagnostic only: after actual strategy and execution audit, never used
    # as a gate. An observation error cannot interrupt the trading loop.
    for name,v in s["engines"].items():
        try:
            if name in luxury_experiments.NAMES:
                v["entry_readiness"]=luxury_readiness.result(now,100 if v["positions"] else 96 if v["pending"] else 0,"holding" if v["positions"] else "pending" if v["pending"] else "waiting",v["reason"]);continue
            v["entry_readiness"]=luxury_readiness.readiness(name,v,markets,now,
                risk_allowed=risk_allowed,entry_budget=entry_budget,
                ultra_budget=lambda account,limit,t:ultra_execution_budget(account,limit,t,ultra_execution))
        except Exception:
            v["entry_readiness"]=luxury_readiness.result(now,0,"waiting","Readiness unavailable")


def run(store):
    from .stream import MarketStream
    from .spot_stream import SpotStreams
    from .recovery import FeedRecovery
    from . import luxury_forward
    from .live_control import Control
    from .live_worker import Runner
    from .live_intents import paper_entries,paper_exits
    def live_leader():
        db=Postgres(store.pg,initialize=False,schema="horizon_six") if store.pg else sqlite3.connect(store.path+".luxury",timeout=2,isolation_level=None)
        try:return bool(db.execute("SELECT 1 FROM "+LEASE_TABLE+" WHERE id=1 AND owner=? AND expires>"+store.db_now,(store.owner,)).fetchone())
        finally:db.close()
    import os
    from . import duo, streak_tracker
    duo_only=os.getenv("HORIZON_DUO_ONLY","0")=="1"
    runner=None if duo_only else Runner(Control(store.path,store.pg),leader=live_leader)
    s=store.load();s["worker_role"]="leader";s["last_tick"]=0;s["status"]="Starting verified market feeds";s.pop("worker_error",None);publish(s);features=Features()
    wake=threading.Event();spots=SpotStreams(wake);latency_calibration=luxury_latency.Calibration()
    streams={h:MarketStream(wake) for h in (900,3600)}
    if not duo_only:
        from . import underdog
        underdog.register_market_stream(streams[900])
    recovery={h:FeedRecovery(streams[h],spots,wake,market_only=(h==900)) for h in streams}
    contracts={h:None for h in streams};due={h:0 for h in streams};missing_since={h:None for h in streams};lookups={};resolutions={};retry={};last_saved=0.;discovery_errors={}
    if runner:runner.start()
    fast_overlay=duo.FastOverlay(spots,streams[900],spot_recovery=recovery[3600]) if duo_only else None
    visible_opening=None
    published_opening_start=(duo.opening_state(duo.state(s)).get("latest") or {}).get("start") if duo_only else None
    if fast_overlay:
        streak_tracker.state(duo.state(s));duo.publish(s,committed=True);fast_overlay.start()
    maintenance=luxury_retention.Maintenance(store.pg,snapshot) if store.pg else None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool, ThreadPoolExecutor(max_workers=2) as short_discovery, ThreadPoolExecutor(max_workers=2) as hour_discovery:
            discovery_pools={900:short_discovery,3600:hour_discovery};windows={}
            while True:
                now=time.time();wake.clear();observations=[];closed=[];streak_events=[];markets=[];books={};errors={}
                prior_decision=luxury_retention.decision_signature(s);prior_risk=luxury_retention.decision_signature(s,True);prior_trade=luxury_retention.trade_signature(s)
                for h in streams:
                    c=contracts[h];window=int(now//h)
                    if windows.get(h)!=window:
                        windows[h]=window;due[h]=0;missing_since[h]=None;discovery_errors.pop(h,None)
                        old=lookups.pop(h,None)
                        if old:old.cancel()
                    if c and now>=c.end:contracts[h]=None
                    if h in lookups and lookups[h].done():
                        try:
                            found=lookups[h].result()
                            if found.start<=now<found.end:discovery_errors.pop(h,None)
                            if found.start<=now<found.end and found!=contracts[h]:
                                contracts[h]=found;missing_since[h]=None;discovery_errors.pop(h,None)
                                try:features.minutes[found.slug]=store.recent_minutes(found,now)
                                except Exception as ex:
                                    errors["history "+str(h)]=type(ex).__name__
                        except DiscoveryUnavailable as ex:discovery_errors[h]=str(ex)
                        except Exception as ex:discovery_errors[h]="Contract discovery failed ("+type(ex).__name__+")"
                        del lookups[h]
                    # If the exchange closes/replaces a discovered contract or
                    # both transports stay empty, independently rediscover it.
                    # Never discard a still-valid subscription or invent a quote.
                    refresh=missing_since[h] is not None and now-missing_since[h]>=15
                    if (not contracts[h] or refresh) and h not in lookups and now>=due[h]:
                        due[h]=now+discovery_interval(now,h,bool(contracts[h]));lookups[h]=discovery_pools[h].submit(discover,now,h)
                    streams[h].set_contract(contracts[h]);recovery[h].set_contract(contracts[h])
                hourly,err=recovery[3600].snapshot(contracts[3600]);errors.update({"hourly "+k:v for k,v in err.items()})
                features.opportunity_spot.observe(hourly,time.time())
                for h in streams:
                    c=contracts[h]
                    src=hourly
                    if h==900:
                        short,err=recovery[h].snapshot(c);errors.update({"15m "+k:v for k,v in err.items()})
                        src={**{k:v for k,v in hourly.items() if k!="Polymarket US"},**short}
                    b=src.get("Polymarket US")
                    now=time.time()
                    if not c or not b or b.exchange_ts is None or not b.fresh(now) or not c.start<=now<c.end:
                        if missing_since[h] is None:missing_since[h]=now
                        if not c:errors["BTC "+str(h//60)+"m"]=discovery_errors.get(h,"Awaiting verified contract discovery")
                        continue
                    missing_since[h]=None
                    books[c.slug]=b
                    latency_calibration.observe_rest(c.slug,b)
                    f=features.observe(c,b,src,now)
                    if f:
                        markets.append((c,b,f))
                        observations.append((c,b,f,src))
                        s["markets"][str(h)]=dict(**asdict(c),mid=b.mid,spot=f["spot"],source=b.source,event=b.exchange_ts,spread=f["spread"])
                    elif features.rows.get(c.slug):
                        # Current second market is valid for graph comparison, but
                        # fresh-entry confirmation still requires its own later exchange event.
                        f={**features.rows[c.slug][-1],"reused_event":True}
                        markets.append((c,b,f))
                duo_changed=False
                if duo_only:
                    opening_changed=duo.ingest_openings(s,fast_overlay.opening_records())
                    before_duo=[(v["cash"],len(v["positions"]),repr(v.get("pending")),repr([p.get("exit_order") for p in v["positions"]])) for v in duo.state(s)["models"].values()]
                    current=contracts[900];dbk=books.get(current.slug) if current else None
                    opening_changed=duo.check_opening_rollover(duo.state(s),current,now) or opening_changed
                    view=duo.latest(now) or {};overlay=view.get("overlay",{})
                    timing=latency_calibration.estimate(now,streams[900].latency_snapshot())
                    now=time.time()
                    if current and dbk and current.start<=now<current.end:
                        if overlay.get("slug")!=current.slug or not 0<=now-overlay.get("at",0)<=.5 or not duo.fresh(dbk,now):
                            overlay=dict(status="Waiting for fresh matching forecast",at=now,up=None,down=None)
                        duo.tick(s,current,dbk,overlay,now,closed,latency=timing,history=streams[900].audit_snapshot(current))
                    else:
                        duo.state(s)["overlay"]=dict(status="Awaiting verified 15-minute market",at=now,up=None,down=None)
                    duo_changed=opening_changed or before_duo!=[(v["cash"],len(v["positions"]),repr(v.get("pending")),repr([p.get("exit_order") for p in v["positions"]])) for v in duo.state(s)["models"].values()]
                for h in list(s["markets"]):
                    if s["markets"][h]["slug"] not in books:s["markets"].pop(h)
                held={} if duo_only else {p["contract"]["slug"]:Contract(**p["contract"]) for v in list(s["engines"].values())+luxury_forward.accounts(s) for p in v["positions"]}
                if duo_only:
                    held.update({p["contract"]["slug"]:Contract(**p["contract"]) for v in duo.state(s)["models"].values() for p in v["positions"]})
                    held.update({slug:Contract(**r["contract"]) for slug,r in duo.state(s).get("evaluation",{}).items()})
                    held.update({slug:Contract(**r["contract"]) for slug,r in duo.opening_state(duo.state(s))["pending"].items()})
                # Bounded shadow outcomes never affect account cash or actual order decisions.
                for v in s["engines"].values():
                    for item in v.get("missed_limit_shadow",{}).values():
                        c=Contract(**item["contract"])
                        held.setdefault(c.slug,c)
                for slug,future in list(resolutions.items()):
                    if future.done():
                        del resolutions[slug]
                        try:
                            outcome=future.result()
                            if duo_only:
                                duo.resolve(s,held[slug],outcome,now,closed);duo_changed=True
                            else:
                                resolve(s,held[slug],outcome,now,closed)
                                luxury_forward.resolve(s,held[slug],outcome,now,closed)
                            retry.pop(slug,None)
                        except Exception as ex:
                            opening_pending=duo_only and slug in duo.opening_state(duo.state(s))["pending"]
                            retry[slug]=now+(duo.settlement_retry_delay(held[slug],now,opening_pending,ex) if duo_only and slug in held else 15)
                            errors["settlement "+slug]=type(ex).__name__
                pending_openings=duo.opening_state(duo.state(s))["pending"] if duo_only else {}
                candidates=sorted(held.items(),key=lambda item:duo.settlement_priority(item[1],now,item[0] in pending_openings)) if duo_only else held.items()
                for slug,c in candidates:
                    if now>=c.end and slug not in resolutions and now>=retry.get(slug,0) and len(resolutions)<2:
                        resolutions[slug]=pool.submit(settlement,c,now)
                if duo_only:
                    current=contracts[900]
                    streak_tracker.step(duo.state(s),current,streams[900].audit_snapshot(current),time.time(),streak_events,visible_opening)
                    duo_changed=duo_changed or bool(streak_events)
                # Freeze the runner estimate at each order decision, using measured
                # read-only transport timings; preserve every observed stream event.
                timing=latency_calibration.estimate(now,[sample for stream in streams.values() for sample in stream.latency_snapshot()])
                audit_history={c.slug:streams[h].audit_snapshot(c) for h,c in contracts.items() if c}
                s["runner_latency"]=timing
                if duo_only:
                    copies=[]
                else:
                    before_copy=luxury_match.before(s)
                    tick(s,markets,books,now,closed,calibration=timing,audit_history=audit_history)
                    copies=paper_entries(s,before_copy,books,now)+paper_exits(closed,books,now)
                    luxury_forward.tick(s,markets,books,now,closed)
                s["last_tick"]=now;s["feeds"]=errors;s["status"]="Receiving verified market data" if books else "Waiting for verified market data"
                active={c.slug for c in contracts.values() if c}
                for slug in set(features.rows)-active:
                    features.rows.pop(slug,None);features.kalman.pop(slug,None);features.minutes.pop(slug,None);features.original.rows.pop(slug,None);features.original.kalman.pop(slug,None)
                    for k in list(features.spots):
                        if k[0]==slug:features.spots.pop(k)
                    for k in list(features.original.spots):
                        if k[0]==slug:features.original.spots.pop(k)
                if maintenance:s["storage"]=maintenance.snapshot_status()
                # The in-memory engine processes every observed event exactly as before.
                # Only persistence is bounded: decision transitions, risk changes,
                # first-minute quotes and closures commit immediately; quote-only
                # mark/counter churn gets a one-second durable heartbeat.
                decision=duo_changed or prior_decision!=luxury_retention.decision_signature(s)
                trade=prior_trade!=luxury_retention.trade_signature(s) or bool(closed)
                risk=prior_risk!=luxury_retention.decision_signature(s,True)
                # Avoid building/deep-copying full historical payloads on discarded
                # observations; decision inputs above are untouched.
                observations=luxury_retention.retain([
                    (c.slug,b.exchange_ts,dict(contract=asdict(c),features=f,book=asdict(b),
                       **({"spot_books":{k:asdict(v) for k,v in src.items() if k!="Polymarket US"}} if decision or trade else {})))
                    for c,b,f,src in observations if decision or trade or f.get("minute_event")==b.exchange_ts
                ],decision,trade)
                if duo_only:
                    observations=[(slug,ts,{**{k:v for k,v in p.items() if k!="spot_books"},"_retention_kind":"minute"}) for slug,ts,p in observations if p.get("features",{}).get("minute_event")==ts]
                if not observations and not closed and not decision and not risk and not copies and now-last_saved<1:
                    if runner:runner.offer(markets,books,now)
                    wake.wait(.10 if duo_only else 1.);continue
                store.save(s,observations,closed,streak_events)
                if duo_only:
                    duo.publish(s,committed=True)
                    opening=duo.opening_state(duo.state(s)).get("latest")
                    if opening and opening.get("status") in ("locked","missed") and published_opening_start!=opening["start"]:
                        published_opening_start=opening["start"]
                        visible_opening=(opening["start"],time.time())
                if runner:runner.offer(markets,books,now,copies)
                last_saved=now;publish(s)
                # Event-driven wake; no unconditional 250ms execution sleep.
                wake.wait(.10 if duo_only else 1.)
    finally:
        if maintenance:maintenance.stop()
        if fast_overlay:fast_overlay.stop()
        if runner:runner.shutdown()
        for source in [*recovery.values(),*streams.values(),spots]:
            source.stop()
        # Bound shutdown across all sources; never keep a full duplicate set
        # of market subscriptions while this replica is a standby.
        deadline=time.monotonic()+8
        for source in [*recovery.values(),*streams.values(),spots]:
            for thread in getattr(source,"threads",[getattr(source,"thread",None)]):
                if thread is not None:thread.join(max(0,deadline-time.monotonic()))

def worker_status(status,role,ledger=None,ex=None):
    s=json.loads(json.dumps(ledger)) if ledger is not None else snapshot()
    if role=="standby" and ledger is not None:
        s["ledger_status"]=s.get("ledger_status",s.get("status"))
    else:s.pop("ledger_status",None)
    s["status"]=status;s["worker_role"]=role
    if ledger is None or role!="standby":s["last_tick"]=0
    if ex is not None:
        frame=traceback.extract_tb(ex.__traceback__)[-1] if ex.__traceback__ else None
        # Avoid printing connection strings, tokens or other exception values.
        s["worker_error"]=dict(type=type(ex).__name__,file=frame.filename.rsplit("/",1)[-1] if frame else None,line=frame.lineno if frame else None)
    else:s.pop("worker_error",None)
    publish(s)

def startup_db_retryable(ex):
    # Only retry pre-stream connection failures, not schema/ledger conflicts.
    sqlstate=getattr(ex,"sqlstate",None) or ""
    return isinstance(ex,(OSError,sqlite3.OperationalError)) or (
        type(ex).__module__.startswith("psycopg") and (type(ex).__name__ in ("OperationalError","ConnectionTimeout") or sqlstate.startswith("08") or sqlstate in ("55P03","57014","57P01","57P02","57P03")))

def runtime_db_retryable(ex):
    # Do not endlessly retry SQLite schema/SQL/disk errors as if they were connectivity.
    if isinstance(ex,sqlite3.OperationalError):
        return any(word in str(ex).lower() for word in ("locked","busy"))
    return startup_db_retryable(ex)

def worker(path,pg,sleep=time.sleep):
    # Retry safely BEFORE creating any streaming threads. Even after stale
    # session recovery, normal lock acquisition is the sole path to trading.
    delay=1.;last_log=-30.
    while True:
        try:
            store=Store(path,pg)
            break
        except WriterBusy as ex:
            worker_status("Standby: following shared ledger","standby",ex.ledger)
            if time.monotonic()-last_log>=30:
                print("Luxury replica following shared ledger; retrying ownership in",delay,"seconds",flush=True);last_log=time.monotonic()
        except Exception as ex:
            if not startup_db_retryable(ex):
                worker_status("Luxury startup paused: "+type(ex).__name__,"paused",ex=ex)
                print("Luxury startup paused:",snapshot().get("worker_error"),flush=True)
                return
            worker_status("Luxury reconnecting to durable ledger","reconnecting",ex=ex)
            print("Luxury database startup retry:",snapshot().get("worker_error"),flush=True)
        sleep(delay);delay=min(2.,delay*2)
    try:
        while True:
            try:
                run(store)
                return
            except Exception as ex:
                if not runtime_db_retryable(ex):
                    worker_status("Luxury worker paused: "+type(ex).__name__,"paused",ex=ex)
                    print("Luxury runtime paused:",snapshot().get("worker_error"),flush=True)
                    return
                worker_status("Luxury reconnecting to durable ledger","reconnecting",ex=ex)
                # run() has closed its socket/polling threads. Wait for a
                # lease and reload committed state before starting new feeds.
                try:store.recover()
                except Exception as recovery_error:
                    worker_status("Luxury recovery paused: "+type(recovery_error).__name__,"paused",ex=recovery_error)
                    print("Luxury recovery paused:",snapshot().get("worker_error"),flush=True)
                    return
    finally:
        store.close()





