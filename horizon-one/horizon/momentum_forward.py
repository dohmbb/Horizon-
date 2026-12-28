"""Isolated 72h paper-only five-minute rollover trial. No order API imports or calls."""
import datetime, json, math, os, queue, statistics, threading, time
from collections import deque
from dataclasses import dataclass

VERSION="momentum-forward-v6"
STAKE=10.0
INITIAL_STOP=-1.5
LOOKBACK=20
MIN_BPS=1.0
MIN_EFF=.10
MIN_PRICE=.40
MAX_PRICE=.65
ENTRY_DEADLINE=3.0
MAX_EVENT_AGE=1.0
CONFIRM_LOOKBACK=1.0
DURATION=72*3600
THETA=.0695
# For a test straddling a fee schedule change, stop before assuming an unverified rate.
FEE_EXPIRY=1798779600
UTC=datetime.timezone.utc
PM="https://gateway.polymarket.us/v1"
LOCK=1435521205

def fee(q,p):
    return round(THETA*q*p*(1-p),2)

def entry_plan(asks):
    # Same whole-contract, max-$10 limit sizing for paper and live.
    # Reject an out-of-band best ask, rather than skipping cheaper levels:
    # a marketable buy limit could otherwise execute against those levels.
    if not asks:return None
    quotes=sorted((p,n) for p,n in asks if math.isfinite(p) and math.isfinite(n) and 0<p<1 and n>0)
    if not quotes or not MIN_PRICE-1e-9<=quotes[0][0]<=MAX_PRICE+1e-9:return None
    valid=[(p,n) for p,n in quotes if MIN_PRICE-1e-9<=p<=MAX_PRICE+1e-9 and n>=1]
    for limit in sorted({math.ceil(p*100-1e-9)/100 for p,_ in valid}):
        if not MIN_PRICE<=limit<=MAX_PRICE:continue
        qty=math.floor((STAKE+1e-9)/limit)
        remaining=qty;cost=fees=0.
        for p,n in valid:
            if p>limit+1e-9:break
            q=min(remaining,math.floor(n+1e-9))
            cost+=q*p;fees+=fee(q,p);remaining-=q
            if remaining==0:break
        # Require approximately $10 notional in the displayed book, not merely
        # $10 at the order limit. Whole shares can leave less than one share unspent.
        if qty>0 and remaining==0 and STAKE-MAX_PRICE-1e-9<=cost<=STAKE+1e-9:return qty,limit,cost,fees
    return None

def entry_fill(asks):
    plan=entry_plan(asks)
    return None if plan is None else (plan[0],plan[2],plan[3])

def entry_rejection(asks):
    if not asks:return "opening_book_empty"
    best=min((p for p,n in asks if math.isfinite(p) and math.isfinite(n) and 0<p<1 and n>0),default=None)
    if best is None:return "opening_book_empty"
    if best<MIN_PRICE-1e-9:return "opening_below_40c"
    if best>MAX_PRICE+1e-9:return "opening_above_65c"
    return "insufficient_depth_for_10_dollar_entry"

def sell_fill(bids,qty):
    remaining=qty;net=0.;gross=0.;fees=0.
    for p,n in bids:
        q=min(n,remaining)
        if q<=0:continue
        gross+=q*p;fees+=fee(q,p);remaining-=q
        if remaining<=1e-7:break
    return (gross-fees,gross,fees,max(0.,remaining))

def stop_floor(peak):
    return INITIAL_STOP if peak<1 else math.floor((peak+1e-9)*2)/2-.5

def slug(start):
    return "cpc-btc-updown-5m-"+datetime.datetime.fromtimestamp(start,UTC).strftime("%Y-%m-%d-%H%Mz")

def signal(samples,start):
    # Receipt times only: strictly no data received after the rollover.
    relevant=[(t,p) for t,p in samples if start-LOOKBACK-2<=t<=start]
    before=[(t,p) for t,p in relevant if t<=start-LOOKBACK]
    after=[(t,p) for t,p in relevant if start-LOOKBACK<t<=start]
    if not before or not after or start-after[-1][0]>1.5:return None,"spot_gap"
    a=before[-1];series=[a]+after
    if any(b[0]-a[0]>3 for a,b in zip(series,series[1:])):return None,"spot_gap"
    move=(series[-1][1]/series[0][1]-1)*10000
    path=sum(abs(b[1]-a[1]) for a,b in zip(series,series[1:]))
    efficiency=abs(series[-1][1]-series[0][1])/path if path else 0.
    details={"bps":move,"efficiency":efficiency,"spot_last_age_ms":round((start-after[-1][0])*1000,2),"spot_samples":len(series)}
    if abs(move)<MIN_BPS:
        details["rejected_gate"]="minimum_move_bps";return details,"no_momentum"
    if efficiency<MIN_EFF:
        details["rejected_gate"]="minimum_path_efficiency";return details,"no_momentum"
    details["side"]="Up" if move>0 else "Down"
    return details,None

def confirm_entry(samples,start,now,side):
    """Causal entry gate: direction must still agree at the actual decision time."""
    if side.upper() not in ("UP","DOWN") or now<start:return None,"invalid_confirmation"
    # No future ticks. Require an actual post-rollover observation, recent spot,
    # and a one-second reference that is part of the already-streaming history.
    recent=[(t,p) for t,p in samples if start-3<=t<=now]
    before=[(t,p) for t,p in recent if t<=start]
    base=[(t,p) for t,p in recent if t<=now-CONFIRM_LOOKBACK]
    if not recent or not before or not base:return None,"spot_confirmation_unavailable"
    last=recent[-1];anchor=before[-1];short=base[-1]
    if last[0]<start or now-last[0]>MAX_EVENT_AGE or start-anchor[0]>1.5 or now-CONFIRM_LOOKBACK-short[0]>1.5:
        return None,"spot_confirmation_unavailable"
    short_bps=(last[1]/short[1]-1)*10000
    rollover_bps=(last[1]/anchor[1]-1)*10000
    d={"short_bps":short_bps,"rollover_bps":rollover_bps,"spot_age_ms":round((now-last[0])*1000,2)}
    direction=1 if side.upper()=="UP" else -1
    if direction*short_bps<0 or direction*rollover_bps<0:return d,"momentum_reversed"
    if direction*short_bps==0:return d,"momentum_unconfirmed"
    return d,None

def reassess_entry(samples,start,now,preferred):
    """Use the same causal confirmation for either direction during the opening only."""
    if now>start+ENTRY_DEADLINE:return preferred,None,"opening_deadline_expired"
    details,gate=confirm_entry(samples,start,now,preferred)
    if gate!="momentum_reversed":return preferred,details,gate
    opposite="Down" if preferred.upper()=="UP" else "Up"
    other,other_gate=confirm_entry(samples,start,now,opposite)
    if other_gate is None:return opposite,other,None
    return preferred,details,gate

def verify_metadata(m,start):
    from .feeds import epoch
    a=m["assetPriceTerms"];rule=str(m.get("description","")).lower()
    if m["slug"]!=slug(start) or epoch(a["windowStart"])!=start or epoch(a["windowEnd"])!=start+300 or a["asset"]["symbol"].lower()!="btc" or a["indexSymbol"].upper()!="BRTI" or a["marketType"]!="ASSET_PRICE_MARKET_TYPE_UP_DOWN" or not all(x in rule for x in ("settle to up if","greater than or equal to","settle to down","60 brti prices","simple average")):raise ValueError("unverified market")
    sides=m["marketSides"];longs=[x for x in sides if x.get("long") is True];shorts=[x for x in sides if x.get("long") is False]
    if len(longs)!=1 or len(shorts)!=1:raise ValueError("unverified side")
    labels=[str(x["description"]).lower() for x in (longs[0],shorts[0])]
    if set(labels)=={"up","down"}:return labels[0]=="up"
    if set(labels)=={"yes","no"}:return labels[0]=="yes"
    raise ValueError("unverified side labels")

def connect_db(url):
    import psycopg
    return psycopg.connect(url,autocommit=True,connect_timeout=5)

def setup(db):
    db.execute("CREATE SCHEMA IF NOT EXISTS momentum_forward")
    db.execute("CREATE TABLE IF NOT EXISTS momentum_forward.trial (id integer PRIMARY KEY, started double precision NOT NULL, heartbeat double precision NOT NULL, state jsonb NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS momentum_forward.windows (start double precision PRIMARY KEY, data jsonb NOT NULL)")

def snapshot(url):
    if not url:return {"status":"database_required","paper_only":True}
    try:
        with connect_db(url) as db:
            row=db.execute("SELECT started,heartbeat,state FROM momentum_forward.trial WHERE id=1").fetchone()
            if not row:return {"status":"starting","paper_only":True}
            windows=[x[0] for x in db.execute("SELECT data FROM momentum_forward.windows ORDER BY start").fetchall()]
    except Exception:return {"status":"initializing_or_unavailable","paper_only":True}
    started,heartbeat,state=row
    closed=[x for x in windows if x.get("status")=="closed"]
    profits=[x["pnl"] for x in closed]
    n=len(profits);pnl=sum(profits);balance=1000+pnl
    peak=1000;equity=1000;dd=0
    for p in profits:equity+=p;peak=max(peak,equity);dd=max(dd,peak-equity)
    lat=[x["first_open_ms"] for x in windows if x.get("first_open_ms") is not None]
    entries=[x["entry_ms"] for x in windows if x.get("entry_ms") is not None]
    return {"version":VERSION,"paper_only":True,"starting_balance":1000,"balance_realized":round(balance,2),"net_pnl":round(pnl,2),"closed_trades":n,"wins":sum(p>0 for p in profits),"losses":sum(p<0 for p in profits),"max_drawdown":round(dd,2),"windows":len(windows),"skips":{k:sum(x.get("reason")==k for x in windows) for k in sorted({x.get("reason") for x in windows if x.get("reason")})},"start":started,"end":started+DURATION,"heartbeat":heartbeat,"status":state.get("status") if state.get("status")=="complete" or time.time()-heartbeat<15 else "stale","feed":state,"first_open_median_ms":round(statistics.median(lat),1) if lat else None,"entry_median_ms":round(statistics.median(entries),1) if entries else None,"open_positions":[x for x in windows if x.get("status") in ("open","settlement_pending")],"recent_windows":windows[-30:],"parameters":{"lookback_s":LOOKBACK,"min_move_bps":MIN_BPS,"min_path_efficiency":MIN_EFF,"confirmation_lookback_s":CONFIRM_LOOKBACK,"entry_price":[MIN_PRICE,MAX_PRICE],"entry_deadline_s":ENTRY_DEADLINE,"stake":STAKE,"initial_stop":INITIAL_STOP,"ladder_profit_start":1,"ladder_step":.5,"fee_coefficient":THETA,"rebates":False,"latency_model":"pre-open authenticated websocket ping RTT / 2, next received executable book; not verified order RTT","signal_feed":"Coinbase BTC-USD ticker (BRTI proxy)"}}

class Trial:
    def __init__(self,db,started,url):
        self.db=db;self.started=started;self.url=url;self.samples=deque(maxlen=20000);self.lock=threading.RLock()
        self.pending=queue.Queue();self.stop=threading.Event();self.feed={"status":"warming_up","spot":"connecting","market":"waiting"};self.active=set();self.live=None
    def emit(self,row):
        self.pending.put(dict(row))
    def confirm(self,start,now,side):
        with self.lock:return confirm_entry(list(self.samples),start,now,side)
    def assess(self,start,now,side):
        with self.lock:return reassess_entry(list(self.samples),start,now,side)
    def setfeed(self,**values):
        with self.lock:self.feed.update(values)
    def spot_worker(self):
        from websockets.sync.client import connect
        from .feeds import epoch
        while not self.stop.is_set():
            try:
                with connect("wss://ws-feed.exchange.coinbase.com",open_timeout=5,ping_interval=10,ping_timeout=10) as ws:
                    ws.send(json.dumps({"type":"subscribe","product_ids":["BTC-USD"],"channels":["ticker","heartbeat"]}))
                    self.setfeed(spot="connected")
                    while not self.stop.is_set():
                        try:raw=ws.recv(timeout=2)
                        except TimeoutError:continue
                        t=time.time();d=json.loads(raw)
                        if d.get("type")!="ticker" or d.get("product_id")!="BTC-USD":continue
                        p=float(d["price"]);exchange=epoch(d["time"])
                        if not 0<p or not -.25<=t-exchange<=1.5:continue
                        with self.lock:self.samples.append((t,p));self.feed["spot_last"]=t
            except Exception as ex:
                self.setfeed(spot="reconnecting:"+type(ex).__name__)
                self.stop.wait(.5)
    def resolve(self,row):
        from .feeds import get,money
        m=get(PM+"/market/slug/"+row["slug"])[0]["market"]
        long_up=verify_metadata(m,row["start"])
        if m.get("status")!="MARKET_STATUS_RESOLVED" or not m.get("closed"):raise ValueError("pending settlement")
        d=get(PM+"/markets/"+row["slug"]+"/settlement")[0]
        p=money(d["settlement"])
        a=m["assetPriceTerms"]
        outcome=int(money(a["settlementPrice"])>=money(a["priceToBeat"]))
        if d.get("slug")!=row["slug"] or p not in (0,1) or int(p if long_up else 1-p)!=outcome:raise ValueError("unverified settlement")
        pay=row["remaining"] if (outcome==1)==(row["side"]=="Up") else 0.
        row.update(status="closed",exit_reason="official_settlement",exit_time=time.time(),pnl=row.get("proceeds",0)+pay-row["cost"]-row["entry_fee"],remaining=0.,settlement=outcome)
        self.emit(row)
    def window(self,start):
        from .feeds import get,epoch,levels
        from .stream import URI,auth_headers,subscribe_message,safe_socket_error
        from websockets.sync.client import connect
        row={"start":start,"slug":slug(start),"status":"preparing","reason":None,"strategy_version":VERSION}
        self.emit(row)
        position=False;decision=None;due=0.;exit_due=None;peak=-1e9
        long_up=None;wire="documented";last_x=None;last_fill_x=None;rtt=None;first_open=None;end=start+300
        try:
            while time.time()<start-3 and not self.stop.is_set():
                try:
                    long_up=verify_metadata(get(PM+"/market/slug/"+row["slug"])[0]["market"],start);break
                except Exception:self.stop.wait(.5)
            if long_up is None:row.update(status="skipped",reason="unverified_upcoming_market");return
            row.update(metadata_verified_at=time.time(),long_up=long_up);self.emit(row)
            while time.time()<end and not self.stop.is_set():
                if not position and time.time()>start+ENTRY_DEADLINE:
                    if not row.get("reason"):row["reason"]="no_executable_opening_book" if first_open is None else "entry_not_filled"
                    row["status"]="skipped";break
                try:
                    with connect(URI,additional_headers=auth_headers(),open_timeout=4,close_timeout=1,ping_interval=10,ping_timeout=10,max_size=16*1024*1024) as ws:
                        ws.send(json.dumps(subscribe_message(row["slug"],wire)))
                        row["subscribed_at"]=time.time();self.setfeed(market="presubscribed",next_slug=row["slug"])
                        # Measure live transport before the target opens; never pause for a ping in the opening seconds.
                        if time.time()<start-2:
                            a=time.monotonic();pong=ws.ping()
                            if pong.wait(timeout=1):rtt=time.monotonic()-a;row["ping_rtt_ms"]=round(rtt*1000,2)
                        if rtt is None and getattr(ws,"latency",0)>0:rtt=ws.latency
                        row["latency_proxy_ms"]=None if rtt is None else round(rtt*500,2)
                        self.emit(row)
                        while time.time()<end and not self.stop.is_set():
                            if not position and time.time()>start+ENTRY_DEADLINE:break
                            try:raw=ws.recv(timeout=.15)
                            except TimeoutError:continue
                            received=time.time();d=json.loads(raw)
                            if d.get("error"):raise ValueError("subscription rejected")
                            m=d.get("marketData") or d.get("market_data") or {}
                            if m.get("marketSlug",m.get("market_slug"))!=row["slug"]:continue
                            if m.get("state")!="MARKET_STATE_OPEN" or received<start:continue
                            if first_open is None:
                                first_open=received;row["first_open_ms"]=round((received-start)*1000,2)
                                self.setfeed(market="streaming",last_market_message=received)
                            try:x=epoch(m.get("transactTime",m.get("transact_time")))
                            except Exception:continue
                            if x<start or (last_x is not None and x<last_x) or not -.25<=received-x<=MAX_EVENT_AGE:continue
                            last_x=x
                            if row.get("first_fresh_ms") is None:row["first_fresh_ms"]=round((received-start)*1000,2)
                            bids=levels(m.get("bids",[]),True,True);asks=levels(m.get("offers",[]),False,True)
                            if not long_up:bids,asks=[(round(1-p,8),q) for p,q in asks],[(round(1-p,8),q) for p,q in bids]
                            if position:side=row["side"]
                            else:
                                if decision is None:
                                    tic=time.perf_counter()
                                    with self.lock:details,reason=signal(list(self.samples),start)
                                    row["signal_compute_ms"]=round((time.perf_counter()-tic)*1000,3)
                                    row["signal"]=details
                                    if reason:row.update(status="skipped",reason=reason);return
                                    side=details["side"];row["side"]=side
                                    if rtt is None:row.update(status="skipped",reason="latency_unmeasured");return
                                    decision=received;due=0
                                else:side=row["side"]
                                selected,confirmation,gate=self.assess(start,received,side)
                                row["entry_confirmation"]=confirmation
                                if gate:
                                    row["reason"]=gate;due=0.;continue
                                if selected.upper()!=side.upper():
                                    row["reassessments"]=row.get("reassessments",0)+1
                                    side=selected;row["side"]=side;due=0.
                            if side=="Down":bids,asks=[(round(1-p,8),q) for p,q in asks],[(round(1-p,8),q) for p,q in bids]
                            if not bids or not asks or bids[0][0]>=asks[0][0]:continue
                            if not position:
                                candidate=entry_fill(asks)
                                if not due:
                                    if not candidate:
                                        row["reason"]=entry_rejection(asks);row["last_ask"]=asks[0][0];continue
                                    due=received+rtt/2;row.update(decision_ms=round((received-start)*1000,2),decision_ask=asks[0][0],decision_bid=bids[0][0],decision_exchange_age_ms=round((received-x)*1000,2),reason=None);continue
                                if received<due:continue
                                if not candidate:
                                    row["reason"]=entry_rejection(asks);row["last_ask"]=asks[0][0];due=0.;continue
                                q,c,f=candidate
                                position=True;row.update(status="open",entry_ms=round((received-start)*1000,2),entry_time=received,entry_exchange_age_ms=round((received-x)*1000,2),entry_price=c/q,qty=q,remaining=q,cost=c,entry_fee=f,proceeds=0.,peak=None,stop=INITIAL_STOP,reason=None);self.emit(row)
                            val,_,_,rem=sell_fill(bids,row["remaining"])
                            if rem>1e-7 and exit_due is None:continue
                            mark=row["proceeds"]+val-row["cost"]-row["entry_fee"]
                            if exit_due is None:
                                peak=max(peak,mark);floor=stop_floor(peak)
                                if floor>row["stop"]:row["stop"]=floor;row["peak"]=peak;self.emit(row)
                                if mark<=floor:
                                    exit_due=received+rtt/2;row.update(exit_trigger=mark,exit_trigger_at=received,exit_reason="trail" if peak>=1 else "initial_stop")
                                continue
                            if received<exit_due or (last_fill_x is not None and x<=last_fill_x):continue
                            if val>0:
                                row["proceeds"]+=val;row["remaining"]=rem;last_fill_x=x;self.emit(row)
                            if rem<=1e-7:
                                row.update(status="closed",exit_time=received,exit_delay_ms=round((received-row["exit_trigger_at"])*1000,2),pnl=row["proceeds"]-row["cost"]-row["entry_fee"],peak=peak)
                                position=False;return
                        if not position and time.time()>=start+ENTRY_DEADLINE:break
                except Exception as ex:
                    row["socket_error"]=safe_socket_error(ex);self.setfeed(market="reconnecting:"+safe_socket_error(ex));wire="sdk" if wire=="documented" else "documented"
                    if not position:self.stop.wait(.1)
                    else:self.stop.wait(.25)
            if position:row.update(status="settlement_pending",peak=None if peak==-1e9 else peak);self.emit(row)
            elif row["status"]!="closed":row.update(status="skipped",reason=row.get("reason") or "opening_deadline")
        except Exception as ex:
            row.update(status="settlement_pending" if position else "skipped",reason="worker:"+type(ex).__name__)
        finally:
            self.emit(row)
            with self.lock:self.active.discard(start)
    def run(self):
        from psycopg.types.json import Jsonb
        threading.Thread(target=self.spot_worker,daemon=True,name="momentum-btc-feed").start()
        from .momentum_live import Engine as LiveEngine
        self.live=LiveEngine(self.url,self);self.live.start()
        # Resume interrupted positions by official settlement; never fabricate an exit during downtime.
        for (r,) in self.db.execute("SELECT data FROM momentum_forward.windows WHERE data->>'status' IN ('open','preparing')").fetchall():
            r.update(status="settlement_pending" if r["status"]=="open" else "skipped",reason="interrupted")
            self.emit(r)
        next_start=(int(time.time())//300+1)*300
        heartbeat=0.;resolve_at=0.;next_checkpoint=0.
        while not self.stop.is_set():
            n=time.time()
            if n>=next_start-45:
                with self.lock:active=len(self.active)
                if next_start<self.started+DURATION and next_start<FEE_EXPIRY and n<next_start-5 and active<2:
                    # No new duplicate window after worker restarts.
                    exists=self.db.execute("SELECT 1 FROM momentum_forward.windows WHERE start=%s",(next_start,)).fetchone()
                    funds=self.db.execute("SELECT COALESCE(SUM(CASE WHEN data->>'status'='closed' THEN (data->>'pnl')::double precision WHEN data->>'status' IN ('open','settlement_pending') THEN -(data->>'cost')::double precision-(data->>'entry_fee')::double precision ELSE 0 END),0) FROM momentum_forward.windows").fetchone()[0]
                    if not exists and 1000+funds>=STAKE+1:
                        with self.lock:self.active.add(next_start)
                        threading.Thread(target=self.window,args=(next_start,),daemon=True,name="momentum-window").start()
                next_start+=300
            try:r=self.pending.get(timeout=.1)
            except queue.Empty:r=None
            if r is not None:self.db.execute("INSERT INTO momentum_forward.windows(start,data) VALUES (%s,%s) ON CONFLICT(start) DO UPDATE SET data=EXCLUDED.data",(r["start"],Jsonb(r)))
            if n-heartbeat>=2:
                heartbeat=n
                with self.lock:
                    state=dict(self.feed)
                    state["status"]="settling" if n>=self.started+DURATION and not self.active else ("running" if n-state.get("spot_last",0)<3 else "waiting_for_spot")
                    state["active_windows"]=len(self.active);state["next_window"]=next_start
                if n>=self.started+DURATION and not self.active and self.pending.empty() and not self.db.execute("SELECT 1 FROM momentum_forward.windows WHERE data->>'status' IN ('open','preparing','settlement_pending') LIMIT 1").fetchone():
                    state["status"]="complete"
                self.db.execute("UPDATE momentum_forward.trial SET heartbeat=%s,state=%s WHERE id=1",(n,Jsonb(state)))
                if state["status"]=="complete":self.stop.set();return
            if n>=resolve_at:
                resolve_at=n+15
                pending=[x[0] for x in self.db.execute("SELECT data FROM momentum_forward.windows WHERE data->>'status'='settlement_pending' AND start+300<%s LIMIT 4",(n,)).fetchall()]
                for row in pending:
                    if row["start"] in self.active:continue
                    # Settlement HTTP must not stall book threads or next-window preparation.
                    def resolve_one(r):
                        try:self.resolve(r)
                        except Exception:pass
                    threading.Thread(target=resolve_one,args=(row,),daemon=True).start()

def worker(url):
    if not url:return
    while True:
        trial=None
        try:
            from psycopg.types.json import Jsonb
            with connect_db(url) as db:
                if not db.execute("SELECT pg_try_advisory_lock(%s)",(LOCK,)).fetchone()[0]:time.sleep(3);continue
                setup(db)
                now=time.time()
                db.execute("INSERT INTO momentum_forward.trial(id,started,heartbeat,state) VALUES(1,%s,%s,%s) ON CONFLICT DO NOTHING",(now,now,Jsonb({"status":"starting"})))
                started=db.execute("SELECT started FROM momentum_forward.trial WHERE id=1").fetchone()[0]
                trial=Trial(db,started,url);trial.run();return
        except Exception as ex:
            print("Momentum paper trial:",type(ex).__name__,flush=True)
        finally:
            if trial:trial.stop.set()
        time.sleep(2)
