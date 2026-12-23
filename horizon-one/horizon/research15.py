"""Frozen, isolated BTC 15-minute paper experiment. Public GET only; no order API.
One settled contract per hour per model, final quarter. Independent bankrolls.
"""
import math,time,json,sqlite3,threading
from dataclasses import asdict
from .feeds import discover,pm_book,settlement,Contract
from .storage import Postgres

VERSION="15m-momentum-v1"
MODELS={"depth25":25,"depth50":50,"uncapped500":500}
STATE={"version":VERSION,"status":"Awaiting research worker","last_tick":0,"models":{}}
_MUTEX=threading.Lock()
def snapshot():
    with _MUTEX:return json.loads(json.dumps(STATE))
def publish(s):
    global STATE
    # Omit full history from polling; complete ledger remains durable.
    a={**s,"models":{k:{**v,"trades":v["trades"][-30:]} for k,v in s["models"].items()}}
    with _MUTEX:STATE=json.loads(json.dumps(a,allow_nan=False))
def initial():
    return {"version":VERSION,"status":"Waiting for final-quarter market","last_tick":0,
            "samples":0,"sample_rejections":0,"execution_rejections":0,
            "models":{k:{"cash":1000.,"peak":1000.,"realized":0.,"wins":0,"losses":0,
                         "max_dd":0.,"position":None,"trades":[],"last_slug":None,"misses":0,
                         "signals":0,"cap":n} for k,n in MODELS.items()}}
def fee(p,n):return math.ceil(.0695*p*(1-p)*n*100-1e-8)/100
def observed(book):
    return (book.asks[0][0],1-book.bids[0][0])
def candidate(rows,minute):
    """At confirmation minute 8..12, use two-minute trend at preceding observation."""
    if not 8<=minute<=12:return None
    if not all(t in rows for t in (minute-3,minute-1,minute)):return None
    older,first,second=(rows[t] for t in (minute-3,minute-1,minute))
    if max(sum(first)-1,sum(second)-1)>.04+1e-8:return None
    for side in (0,1):
        def mid(q):return (q[side]+1-q[1-side])/2
        if (.8<=mid(first)<=.89 and .8<=mid(second)<=.89 and
            mid(first)-mid(older)>=.03 and second[side]<=first[side]+1e-8):
            return side,first[side]
    return None
def simulated_fill(book,side,limit,cash,max_shares):
    """Marketable limit, no chase; use at most half displayed size at each price.
    Fees charged per level, conservatively rounded upward. No invented depth."""
    book=book if side==0 else book.opposite()
    cap=cash*.10
    n=min(int(cap/limit),max_shares)
    while n and n*limit+fee(limit,n)>cap:n-=1
    target=n;spent=0.;fees=0.;filled=0
    if n*limit+fee(limit,n)<5:return None
    for p,q in book.asks:
        if p>limit+1e-8 or n<=0:break
        f=min(n,math.floor(q*.5))
        while f and spent+fees+p*f+fee(p,f)>cap+1e-8:f-=1
        if not f:continue
        spent+=p*f;fees+=fee(p,f);filled+=f;n-=f
    if filled==0:return None
    return dict(qty=filled,price=spent/filled,cost=round(spent+fees,8),fee=fees,target=target)
def enter(s,c,side,limit,book,now):
    for k,v in s["models"].items():
        if v["last_slug"]==c.slug or v["position"] or v["cash"]<.85*v["peak"]:continue
        v["signals"]+=1
        f=simulated_fill(book,side,limit,v["cash"],MODELS[k])
        if f is None:
            v["misses"]+=1;continue
        v["cash"]-=f["cost"];v["last_slug"]=c.slug
        v["position"]={**f,"side":side,"contract":asdict(c),"at":now,"limit":limit}
def resolve(s,c,outcome,now):
    for v in s["models"].values():
        p=v["position"]
        if not p or p["contract"]["slug"]!=c.slug:continue
        won=(p["side"]==0)==bool(outcome)
        payout=p["qty"] if won else 0
        net=payout-p["cost"];v["cash"]+=payout;v["realized"]+=net
        v["wins"]+=int(won);v["losses"]+=int(not won)
        v["peak"]=max(v["peak"],v["cash"]);v["max_dd"]=max(v["max_dd"],1-v["cash"]/v["peak"])
        v["trades"].append({**p,"settled":now,"payout":payout,"net":net,"won":won})
        v["position"]=None
class Store:
    def __init__(self,path,pg):
        self.pg=bool(pg)
        self.db=Postgres(pg,schema="horizon_six") if pg else sqlite3.connect(path+".research15",timeout=8,isolation_level=None)
        # Dedicated lock and table, never writes hourly ledger data.
        if pg and not self.db.execute("SELECT pg_try_advisory_lock(1435521119,151)").fetchone()[0]:
            self.db.close();raise RuntimeError("Research worker already running")
        self.db.execute("CREATE TABLE IF NOT EXISTS research15_v1 (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
    def load(self):
        r=self.db.execute("SELECT payload FROM research15_v1 WHERE id=1").fetchone()
        s=json.loads(r[0]) if r else initial()
        if s.get("version")!=VERSION or set(s["models"])!=set(MODELS):raise ValueError("Unexpected research schema")
        return s
    def save(self,s):
        self.db.execute("INSERT INTO research15_v1 (id,payload) VALUES (1,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",(json.dumps(s,allow_nan=False),))
    def close(self):self.db.close()
def worker(path,pg=None):
    """One writer. DB failures suspend the sidecar, never silently reset cash."""
    while True:
        store=None
        try:
            store=Store(path,pg);run(store)
        except Exception as e:
            s=snapshot();s["status"]="Research paused: "+type(e).__name__;s["last_tick"]=0;publish(s)
            time.sleep(15)
        finally:
            if store:store.close()
def run(store):
    s=store.load();publish(s);c=None;rows={};sampled=None;last_resolve=0
    while True:
        now=time.time();bucket=int(now//60);minute_of_hour=bucket%60;status="Waiting for :45 BTC window"
        if now-last_resolve>=15:
            last_resolve=now
            pending={p["contract"]["slug"]:Contract(**p["contract"]) for v in s["models"].values() if (p:=v["position"]) and now>=p["contract"]["end"]+300}
            for pending_c in pending.values():
                try:
                    result=settlement(pending_c,time.time())
                except Exception as e:status="Waiting for verified settlement: "+type(e).__name__
                else:resolve(s,pending_c,result,time.time());store.save(s)
        # Sample once per minute just after boundary; stale/missing samples are never filled in.
        if minute_of_hour>=45 and now%60<=8 and sampled!=bucket:
            sampled=bucket;found=None
            try:
                if c is None or not c.start<=now<c.end:
                    c=discover(now,900);rows={}
                if int(c.start//60)%60!=45:raise ValueError("Wrong quarter")
                b=pm_book(c);received=time.time()
                if int(received//60)!=bucket or received%60>12 or not b.fresh(received):raise ValueError("Stale or late snapshot")
                minute=bucket-int(c.start//60);rows[minute]=observed(b);s["samples"]+=1
                status=f"Observed minute {minute} · {c.slug}"
                found=candidate(rows,minute)
                if found and any(v["position"] is None and v["last_slug"]!=c.slug and v["cash"]>=.85*v["peak"] for v in s["models"].values()):
                    # A distinct post-signal confirmation approximates actual transport latency.
                    time.sleep(1)
                    execution=pm_book(c);tick=time.time()
                    if int(tick//60)!=bucket or tick>=c.end or not execution.fresh(tick):raise ValueError("No fresh executable limit snapshot")
                    enter(s,c,*found,execution,tick)
                    status="Signal checked against fresh book depth"
            except Exception as e:
                status="No sample/fill: "+type(e).__name__
                if found:
                    s["execution_rejections"]+=1
                    for v in s["models"].values():
                        if not v["position"] and v["last_slug"]!=c.slug and v["cash"]>=.85*v["peak"]:
                            v["signals"]+=1;v["misses"]+=1
                else:s["sample_rejections"]+=1
            store.save(s)
        elif minute_of_hour>=45 and c and c.start<=now<c.end:
            status=s.get("status","Collecting")
        s["status"]=status;s["last_tick"]=time.time()
        s["contract"]=asdict(c) if c and c.start<=now<c.end else None
        # Durable state saved each minute and immediately on fills/settlements.
        if int(now)%60<2:store.save(s)
        publish(s)
        time.sleep(1)

