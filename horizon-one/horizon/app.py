import os,time,json,threading,argparse,sqlite3,traceback,uuid,math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
from urllib.parse import urlsplit,parse_qs
from .engine import Engine,WORKER_VERSION
from .v3 import WORKER as V3_WORKER
from .v4 import WORKER as V4_WORKER
# Explicit rollback toggle retains V3 without altering the paper ledger.
from .v5_policy import WORKER as V5_WORKER
# Deployment is exclusively Horizon Six. Old policy modules remain available
# for offline historical research, not as a fallback worker. Ignore a stale
# Replit secret from V5 so a fresh publish cannot silently activate 15m.
PAPER_POLICY="v6"
V6_ENABLED=PAPER_POLICY=="v6"
V5_ENABLED=PAPER_POLICY=="v5"
V4_ENABLED=PAPER_POLICY=="v4"
from .market_policy import EngineMarket as EngineV6, WORKER as V6_WORKER
HOURLY_WORKER=V6_WORKER if V6_ENABLED else V5_WORKER if V5_ENABLED else V4_WORKER if V4_ENABLED else V3_WORKER
from .feeds import discover,settlement,MARKET_SECONDS,SettlementUnavailable
class WorkerWatchdog:
    """Restart a stalled ledger writer; never manufacture a successful tick."""
    def __init__(self,timeout=20,clock=time.monotonic,terminate=os._exit,start=True):
        self.timeout=timeout;self.clock=clock;self.terminate=terminate
        self.last_progress=clock()
        if start:threading.Thread(target=self.run,daemon=True,name="ledger-watchdog").start()
    def progress(self):
        self.last_progress=self.clock()
    def check(self):
        if self.clock()-self.last_progress>=self.timeout:
            print("Ledger worker stalled; restarting process to recover feeds and database session",flush=True)
            self.terminate(1)
            return False
        return True
    def run(self):
        while self.check():time.sleep(1)

class SettlementRetries:
    """Fair per-contract retry scheduling: funded positions first, then least recently tried."""
    def __init__(self):
        self.attempts={};self.due={};self.errors={};self.last_attempt={}
    def candidates(self,contracts,held,inflight,now):
        active={c.slug for c in contracts}|set(inflight)
        for slug in set(self.due)-active:self.success(slug)
        return sorted((c for c in contracts if c.slug not in inflight and now>=self.due.get(c.slug,0)),
                      key=lambda c:(c.slug not in held,self.last_attempt.get(c.slug,0),c.end))
    def started(self,slug,now):
        self.last_attempt[slug]=now
    def failed(self,slug,ex,now,held):
        count=self.attempts.get(slug,0)+1;self.attempts[slug]=count
        # Resolutions may legitimately be published minutes after expiry. A
        # persistent 404 on an old contract must not starve later windows.
        self.due[slug]=now+min(30 if held else 300,5*2**min(count-1,6))
        self.errors[slug]=str(ex) if isinstance(ex,SettlementUnavailable) else type(ex).__name__
    def success(self,slug):
        for d in (self.attempts,self.due,self.errors,self.last_attempt):d.pop(slug,None)

def worker(path,postgres_url=None):
    if V6_ENABLED:return worker_v5(path,postgres_url,engine_class=EngineV6,durations=(3600,))
    if V5_ENABLED:return worker_v5(path,postgres_url)
    e=Engine(path,postgres_url,market_duration=MARKET_SECONDS,v3_policy=True,v4_policy=V4_ENABLED);c=None;next_lookup=0;next_settle=0
    from .stream import MarketStream
    from .spot_stream import SpotStreams
    from .recovery import FeedRecovery
    from .candles import fetch_candles, CANDLE_REFRESH_SECONDS
    wake=threading.Event()
    stream=MarketStream(wake)
    spots=SpotStreams(wake)
    recovery=FeedRecovery(stream,spots,wake)
    resolutions=ThreadPoolExecutor(max_workers=2);inflight={};retries=SettlementRetries()
    if postgres_url:
        e.db.execute("SET statement_timeout TO 8000")
        e.db.execute("SET lock_timeout TO 4000")
        while not e.db.leader():
            print("Worker "+e.worker_version+" waiting for prior ledger writer to release lock",flush=True);time.sleep(5)
    if e.state().get("v5_positions") or e.state().get("v5_pending"):
        raise RuntimeError("Drain V5 open positions and pending intents before legacy rollback")
    print("Worker "+e.worker_version+" acquired ledger ownership",flush=True)
    watchdog=WorkerWatchdog()
    lookup=ThreadPoolExecutor(max_workers=1);discovery=None;failures=0;contract_error=None
    candle_pool=ThreadPoolExecutor(max_workers=1); candle_future=None; next_candle=0.; candle_snapshot=None; candle_error=None
    worker_id=uuid.uuid4().hex
    while True:
        started=time.monotonic(); now=time.time(); errors={};wake.clear()
        try:
            # On a version switch, manage an already-open old 15-minute
            # position on its real book until exit or expiry, never reopen it.
            state=e.state();held=state.get("position")
            prior=(c if c and held and c.slug==held["slug"] else e.contract_by_slug(held["slug"]) if held else None)
            if prior and prior.start<=now<prior.end and prior.end-prior.start!=MARKET_SECONDS:
                c=prior
            elif c and (not c.start<=now<c.end or c.end-c.start!=MARKET_SECONDS):
                c=None;next_lookup=0
            if discovery and discovery.done():
                try:
                    found=discovery.result()
                    if found.start<=time.time()<found.end and not (prior and prior.start<=now<prior.end and prior.end-prior.start!=MARKET_SECONDS):c=found;contract_error=None
                except Exception as ex:contract_error=type(ex).__name__
                discovery=None
            if c is None and discovery is None and now>=next_lookup:
                next_lookup=now+5;discovery=lookup.submit(discover,now)
            # Network resolution checks run separately from the decision loop.
            # Only the single ledger writer records completed official payouts.
            held_slugs=set(state.get("awaiting_settlement",{}))
            if held:held_slugs.add(held["slug"])
            for slug,(old,future) in list(inflight.items()):
                if not future.done():continue
                del inflight[slug]
                try:
                    e.record_settlement(old,future.result(),time.time());retries.success(slug)
                except Exception as ex:retries.failed(slug,ex,time.time(),slug in held_slugs)
            if now>=next_settle:
                next_settle=now+2
                for expired in retries.candidates(e.unsettled(now),held_slugs,inflight,now):
                    if len(inflight)>=2:break
                    retries.started(expired.slug,now)
                    inflight[expired.slug]=(expired,resolutions.submit(settlement,expired,now))
            for slug,err in retries.errors.items():errors["settlement:"+slug]=err
            if contract_error:errors["contract"]=contract_error
            stream.set_contract(c)
            recovery.set_contract(c)
            books,err=recovery.snapshot(c);errors.update(err)
            if candle_future is not None and candle_future.done():
                try:candle_snapshot=candle_future.result();candle_error=None
                except Exception as ex:candle_error=type(ex).__name__
                candle_future=None
            if candle_future is None and now>=next_candle:
                next_candle=now+CANDLE_REFRESH_SECONDS;candle_future=candle_pool.submit(fetch_candles)
            # Optional context failures are diagnostics; no network wait or stale-book
            # bypass in the execution loop.
            if candle_error:errors["optional:Coinbase candles"]=candle_error
            e.step(time.time(),c,books,errors,worker_id=worker_id,candle_snapshot=candle_snapshot)
            watchdog.progress()  # Only after a committed engine step.
            failures=0
        except Exception as ex:
            failures+=1
            # Log exception type and source frame, never raw text/credentials.
            frame=traceback.extract_tb(ex.__traceback__)[-1]
            print("Worker error:",type(ex).__name__,getattr(ex,"sqlstate",None),Path(frame.filename).name,frame.lineno,"consecutive",failures,flush=True)
            if failures>=5:os._exit(1)
            if postgres_url and (e.db.conn.closed or e.db.conn.broken):os._exit(1)
        # Keep the model's previously tested ~3s feature sampling cadence,
        # but accelerate pending-order revalidation to 0.5–0.75s.
        # Never simulate a fill on the same observation as its intent.
        minimum=.5 if e.pending else 2.5
        maximum=.75 if e.pending else 3.
        time.sleep(max(0,minimum-(time.monotonic()-started)))
        wake.wait(max(0,maximum-(time.monotonic()-started)))
def worker_v5(path,postgres_url=None,engine_class=None,durations=(900,3600)):
    from .v5_engine import EngineV5
    from .stream import MarketStream
    from .spot_stream import SpotStreams
    from .recovery import FeedRecovery
    from .candles import fetch_candles,CANDLE_REFRESH_SECONDS
    e=(engine_class or EngineV5)(path,postgres_url)
    if postgres_url:
        e.db.execute("SET statement_timeout TO 8000");e.db.execute("SET lock_timeout TO 4000")
        while not e.db.leader():time.sleep(5)
    if engine_class is EngineV6 and not e.state().get("v6_seed_complete"):
        source=postgres_url or os.getenv("HORIZON_V6_SOURCE_SQLITE")
        if source:
            from .v6_bootstrap import seed
            print("V6 historical research import:",seed(source,e),flush=True)
        state=e.state();state["v6_seed_complete"]=True;e.save(state);e.db.commit()
    if engine_class is EngineV6 and not e.state().get("v6_quote_seed_complete"):
        source=postgres_url or os.getenv("HORIZON_V6_SOURCE_SQLITE")
        if source:
            from .v6_bootstrap import enrich_quotes
            try:
                print("V6 archived quote enrichment:",enrich_quotes(source,e),flush=True)
                if postgres_url:print("V6 own archived quotes:",enrich_quotes(postgres_url,e,"horizon_six"),flush=True)
                state=e.state();state["v6_quote_seed_complete"]=True;e.save(state);e.db.commit()
            except Exception as ex:
                print("V6 quote enrichment deferred:",type(ex).__name__,flush=True)
    watchdog=WorkerWatchdog();wake=threading.Event();spots=SpotStreams(wake)
    streams={h:MarketStream(wake) for h in durations}
    recoveries={h:FeedRecovery(streams[h],spots,wake,market_only=h!=3600) for h in durations}
    contracts={h:None for h in durations};requests={};due={h:0. for h in durations}
    lookup=ThreadPoolExecutor(max_workers=2);resolutions=ThreadPoolExecutor(max_workers=2)
    inflight={};retries=SettlementRetries();next_settle=0.;failures=0
    candles=ThreadPoolExecutor(max_workers=1);candle_future=None;next_candle=0.;snapshot=None
    worker_id=uuid.uuid4().hex
    print("Worker "+e.worker_version+" acquired ledger ownership",flush=True)
    while True:
        started=time.monotonic();now=time.time();wake.clear();errors={}
        try:
            for h in durations:
                c=contracts[h]
                if c and not c.start<=now<c.end:contracts[h]=None;due[h]=0.
                if h in requests and requests[h].done():
                    try:
                        c=requests[h].result()
                        if c.start<=time.time()<c.end and c.end-c.start==h:contracts[h]=c
                    except Exception as ex:errors["contract:"+str(h)]=type(ex).__name__
                    del requests[h]
                if contracts[h] is None and h not in requests and now>=due[h]:
                    due[h]=now+5;requests[h]=lookup.submit(discover,now,h)
                streams[h].set_contract(contracts[h]);recoveries[h].set_contract(contracts[h])
            state=e.state();held=set(state.get("v5_positions",{}))|set(state.get("awaiting_settlement",{}))
            if state.get("position"):held.add(state["position"]["slug"])
            for slug,(c,future) in list(inflight.items()):
                if not future.done():continue
                del inflight[slug]
                try:e.record_settlement(c,future.result(),time.time());retries.success(slug)
                except Exception as ex:retries.failed(slug,ex,time.time(),slug in held)
            if now>=next_settle:
                next_settle=now+2
                for c in retries.candidates(e.unsettled(now),held,inflight,now):
                    if len(inflight)>=2:break
                    retries.started(c.slug,now);inflight[c.slug]=(c,resolutions.submit(settlement,c,now))
            for slug,err in retries.errors.items():errors["settlement:"+slug]=err
            if candle_future and candle_future.done():
                try:snapshot=candle_future.result()
                except Exception as ex:errors["candles"]=type(ex).__name__
                candle_future=None
            if candle_future is None and now>=next_candle:
                next_candle=now+CANDLE_REFRESH_SECONDS;candle_future=candles.submit(fetch_candles)
            # Shared spot stream and one set of REST fallbacks.
            hourly,err=recoveries[3600].snapshot(contracts[3600]);errors.update({str(3600)+":"+k:v for k,v in err.items()})
            inputs={3600:(contracts[3600],hourly)}
            if 900 in durations:
                short,err=recoveries[900].snapshot(contracts[900]);errors.update({str(900)+":"+k:v for k,v in err.items()})
                shared={k:v for k,v in hourly.items() if k!="Polymarket US"}
                inputs[900]=(contracts[900],{**shared,**({"Polymarket US":short["Polymarket US"]} if "Polymarket US" in short else {})})
            e.step_multi(time.time(),inputs,errors,worker_id=worker_id,candle_snapshot=snapshot)
            watchdog.progress();failures=0
        except Exception as ex:
            failures+=1
            frame=traceback.extract_tb(ex.__traceback__)[-1]
            print("V5 worker error",type(ex).__name__,getattr(ex,"sqlstate",None),Path(frame.filename).name,frame.lineno,flush=True)
            if failures>=5 or (postgres_url and (e.db.conn.closed or e.db.conn.broken)):os._exit(1)
        minimum=(.35 if e.pending else .75) if engine_class is EngineV6 else (.5 if e.pending else 2.5)
        maximum=(.6 if e.pending else 1.25) if engine_class is EngineV6 else (.75 if e.pending else 3.)
        time.sleep(max(0,minimum-(time.monotonic()-started)));wake.wait(max(0,maximum-(time.monotonic()-started)))

def wait_for_tick(engine,after,timeout=8,clock=time.monotonic,sleep=time.sleep):
    # Read committed state, never hold a transaction open between observations.
    # One active request lets the open dashboard receive each new worker tick
    # without an idle gap on request-driven hosting.
    deadline=clock()+timeout
    while True:
        tick=engine.state().get("last_tick",0)
        if tick>after or clock()>=deadline:return
        sleep(min(.5,max(0,deadline-clock())))

def worker_health(state,now,expected_version=WORKER_VERSION):
    tick=state.get("last_tick") or 0
    age=now-tick if tick else None
    valid=age is not None and 0<=age<=12
    return dict(status="ok" if valid and state.get("worker_version")==expected_version else "degraded",
                server_worker_version=expected_version,worker_version=state.get("worker_version"),
                last_tick=tick,age=age,reason=state.get("health"),errors=state.get("errors",{}))

def serve(path,port,postgres_url=None):
    from .live_account import AccountProbe
    from .live_control import Control,ControlError
    controls=Control(path,postgres_url)
    account_probe=AccountProbe();probe_stop=threading.Event()
    threading.Thread(target=account_probe.run,args=(probe_stop,),daemon=True,name="live-account-readonly").start()
    watch_alerts=None
    push_origin=os.getenv("HORIZON_OWNER_ORIGIN","").rstrip("/") or "https://"+os.getenv("RAILWAY_PUBLIC_DOMAIN","horizon-luxury-production-11020f3c.up.railway.app")
    if os.getenv("HORIZON_DUO_ONLY","0")=="1":
        from .duo_alerts import Alerts,AlertStore
        from .duo import opening_snapshot
        watch_alerts=Alerts(AlertStore(path,postgres_url),opening_snapshot)
        threading.Thread(target=watch_alerts.run,args=(push_origin,),daemon=True,name="duo-watch-alerts").start()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url=urlsplit(self.path)
            if os.getenv("HORIZON_DUO_ONLY","0")=="1" and url.path in (
                "/underdog","/api/horizon/underdog","/momentum","/api/horizon/momentum",
                "/api/horizon/momentum-live","/legacy","/legacy.html"):
                self.send_error(410,"Retired paper bot");return
            if url.path=="/":
                data=Path(__file__).with_name("duo.html" if os.getenv("HORIZON_DUO_ONLY","0")=="1" else "luxury.html").read_bytes();ctype="text/html"
            elif watch_alerts is not None and url.path in ("/duo-alerts","/duo-manifest.webmanifest","/duo-push-sw.js"):
                name,ctype={"/duo-alerts":("duo_alerts.html","text/html; charset=utf-8"),"/duo-manifest.webmanifest":("duo_manifest.webmanifest","application/manifest+json"),"/duo-push-sw.js":("duo_push_sw.js","application/javascript")}[url.path]
                data=Path(__file__).with_name(name).read_bytes()
            elif watch_alerts is not None and url.path=="/api/horizon/watch-alerts":
                try:data=json.dumps(watch_alerts.status(),allow_nan=False).encode();ctype="application/json"
                except Exception:self.send_error(503,"Watch alerts unavailable");return
            elif url.path=="/underdog":
                data=Path(__file__).with_name("underdog.html").read_bytes();ctype="text/html; charset=utf-8"
            elif url.path=="/api/horizon/underdog":
                from . import underdog
                data=json.dumps(underdog.snapshot(),allow_nan=False,separators=(",",":")).encode();ctype="application/json"
            elif url.path=="/api/horizon/duo" and os.getenv("HORIZON_DUO_ONLY","0")=="1":
                from . import duo
                from .luxury import dashboard_snapshot
                now=time.time();request_start=time.monotonic()
                try:after=int(parse_qs(url.query).get("after",["-1"])[0])
                except ValueError:after=-1
                view=duo.latest(now,after=after if after>=0 else None)
                if view is None:view=dashboard_snapshot(postgres_url).get("duo",{})
                now=time.time();ov=view.get("overlay",{});fresh=0<=now-ov.get("at",0)<=1 and 0<=now-ov.get("market_event",0)<=8 and 0<=now-ov.get("spot_event",0)<=2 and ov.get("start",0)<=now<ov.get("end",0)
                if not fresh:view={**view,"overlay":{**ov,"up":None,"down":None,"risk":None,"status":"Waiting for fresh verified market data"}}
                data=json.dumps({**view,"server_time":now,"server_processing_ms":(time.monotonic()-request_start)*1000},allow_nan=False,separators=(",",":")).encode();ctype="application/json"
            elif url.path=="/api/horizon/streak-events" and os.getenv("HORIZON_DUO_ONLY","0")=="1":
                from .luxury import streak_events_page
                params=parse_qs(url.query)
                try:
                    after=float(params.get("after",["0"])[0]);after_id=params.get("after_id",[""])[0]
                    limit=int(params.get("limit",["200"])[0])
                    if not math.isfinite(after) or after<0 or len(after_id)>160 or not 1<=limit<=200:raise ValueError()
                except (ValueError,IndexError):
                    self.send_error(400,"Invalid archive cursor");return
                try:data=json.dumps(streak_events_page(path,postgres_url,after,after_id,limit),allow_nan=False,separators=(",",":")).encode()
                except Exception:self.send_error(503,"Streak archive unavailable");return
                ctype="application/json"
            elif url.path in ("/legacy","/legacy.html"):
                data=Path(__file__).with_name("dashboard.html").read_bytes();ctype="text/html"
            elif url.path=="/momentum":
                data=Path(__file__).with_name("momentum.html").read_bytes();ctype="text/html; charset=utf-8"
            elif url.path=="/api/horizon/momentum-live":
                from .momentum_live import read
                data=json.dumps(read(postgres_url),allow_nan=False,separators=(",",":")).encode();ctype="application/json"
            elif url.path=="/api/horizon/momentum":
                from .momentum_forward import snapshot
                data=json.dumps(snapshot(postgres_url),allow_nan=False,separators=(",",":")).encode();ctype="application/json"
            elif url.path=="/api/horizon/luxury":
                from .luxury import dashboard_snapshot
                state=dashboard_snapshot(postgres_url,compact=parse_qs(url.query).get("view")==["dashboard"])
                state["live_runner"]=account_probe.snapshot()
                data=json.dumps(state,allow_nan=False,separators=(",",":")).encode();ctype="application/json"
            elif url.path=="/api/horizon/live-control":
                try:data=json.dumps(controls.read(),allow_nan=False).encode();ctype="application/json"
                except Exception:self.send_error(503,"Live controls unavailable");return
            elif url.path=="/api/horizon/research15":
                from .research15 import snapshot
                data=json.dumps(snapshot(),allow_nan=False).encode();ctype="application/json"
            elif url.path=="/api/horizon/market-health":
                from .luxury import dashboard_snapshot
                state=dashboard_snapshot(postgres_url,compact=True);now=time.time()
                heartbeat=state.get("last_tick") or 0
                feeds={}
                for h in ("900","3600"):
                    m=state.get("markets",{}).get(h) or {};event=m.get("event")
                    age=now-event if isinstance(event,(int,float)) else None
                    feeds[h]={"source":m.get("source"),"quote_age_ms":round(age*1000,1) if age is not None else None,
                              "fresh":age is not None and -2<=age<=8 and m.get("start",0)<=now<m.get("end",0)}
                fresh=0<=now-heartbeat<=12 and all(m["fresh"] for m in feeds.values())
                streaming=fresh and all(m["source"]=="stream" for m in feeds.values())
                from .luxury_quote_policy import theta_at
                health={"fee_policy":{"theta":theta_at(now),"rebates":False,"future_regime_assumption":.117,"effective_at":1798779600,"future_rate_verified":False},"status":"ok" if streaming else "degraded","worker_role":state.get("worker_role"),"heartbeat_age":now-heartbeat,
                        "markets":feeds,"errors":state.get("feeds",{}),"storage":state.get("storage",{}),"runner_latency":state.get("runner_latency",{})}
                data=json.dumps(health,allow_nan=False,separators=(",",":")).encode()
                self.send_response(200 if streaming else 503);self.send_header("Content-Type","application/json");self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data);return
            elif url.path=="/api/healthz":
                data=b'{"status":"ok","service":"horizon-six","mode":"paper","market_seconds":3600}';ctype="application/json"
            elif url.path=="/api/horizon/data-diagnostics":
                try:
                    from .inspect_data import inspect_data
                    data=json.dumps(inspect_data(postgres_url or path,"horizon_six" if V6_ENABLED else "horizon_one"),allow_nan=False).encode()
                except Exception as ex:
                    print("Read-only data inventory error:",type(ex).__name__,flush=True)
                    self.send_error(503,"Read-only data inventory unavailable");return
                ctype="application/json"
            elif url.path=="/api/horizon/worker-health":
                try:
                    e=(EngineV6 if V6_ENABLED else Engine)(path,postgres_url,initialize=False)
                    try:health=worker_health(e.state(),time.time(),HOURLY_WORKER if V6_ENABLED or MARKET_SECONDS==3600 else WORKER_VERSION)
                    finally:e.db.close()
                    data=json.dumps(health,allow_nan=False).encode()
                    self.send_response(200 if health["status"]=="ok" else 503)
                    self.send_header("Content-Type","application/json");self.send_header("Cache-Control","no-store")
                    self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data);return
                except Exception:
                    self.send_error(503,"Ledger unavailable");return
            elif url.path in ("/api/status","/api/horizon/status"):
                try:
                    params=parse_qs(url.query)
                    after=float(params["after"][0]) if "after" in params else None
                    if after is not None and (not math.isfinite(after) or after<0):raise ValueError()
                except (ValueError,IndexError):
                    self.send_error(400,"Invalid cursor");return
                try:
                    e=(EngineV6 if V6_ENABLED else Engine)(path,postgres_url,initialize=False)
                    try:
                        if postgres_url:e.db.execute("SET statement_timeout TO 6000")
                        if after is not None:wait_for_tick(e,after)
                        e.db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY" if postgres_url else "BEGIN")
                        status=e.dashboard();status["server_time"]=time.time();status["server_worker_version"]=HOURLY_WORKER if V6_ENABLED or MARKET_SECONDS==3600 else WORKER_VERSION
                        data=json.dumps(status,allow_nan=False).encode()
                        e.db.execute("ROLLBACK")
                    finally:e.db.close()
                except Exception as ex:
                    frame=traceback.extract_tb(ex.__traceback__)[-1]
                    print("Status endpoint error:",type(ex).__name__,getattr(ex,"sqlstate",None),Path(frame.filename).name,frame.lineno,flush=True)
                    self.send_error(503,"Ledger unavailable");return
                ctype="application/json"
            else:self.send_error(404);return
            self.send_response(200);self.send_header("Content-Type",ctype);self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
        def do_POST(self):
            # Authenticated owner control; order submission is isolated in the leader worker.
            route=urlsplit(self.path).path
            if watch_alerts is not None and route=="/api/horizon/watch-alerts":
                if self.headers.get("Origin","")!=push_origin:
                    self.send_error(403,"Origin denied");return
                if self.headers.get("Content-Type","").split(";")[0]!="application/json":
                    self.send_error(415);return
                try:
                    length=int(self.headers.get("Content-Length","0"))
                    if not 0<length<=4096:raise ValueError()
                    body=json.loads(self.rfile.read(length))
                    if not isinstance(body,dict):raise ValueError()
                    status,result=watch_alerts.update(body,push_origin)
                except (ValueError,TypeError,KeyError):status,result=400,{"error":"Invalid Apple push subscription or request"}
                except Exception:status,result=503,{"error":"Watch alerts unavailable"}
                data=json.dumps(result,allow_nan=False).encode()
                self.send_response(status);self.send_header("Content-Type","application/json")
                self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)))
                self.end_headers();self.wfile.write(data);return
            if os.getenv("HORIZON_DUO_ONLY","0")=="1":
                self.send_error(403,"Duo is paper-only during validation");return
            if route not in ("/api/horizon/live-control","/api/horizon/momentum-live"):
                self.send_error(404);return
            origin=self.headers.get("Origin","")
            host=self.headers.get("Host","")
            allowed=os.environ.get("HORIZON_OWNER_ORIGIN","").rstrip("/")
            if not origin or not ((allowed and origin==allowed) or (not allowed and origin=="https://"+host)):
                self.send_error(403,"Origin denied");return
            if self.headers.get("Content-Type","").split(";")[0]!="application/json":
                self.send_error(415);return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if not 0<length<=4096:raise ValueError()
                body=json.loads(self.rfile.read(length))
                if route=="/api/horizon/momentum-live":
                    if set(body)!={"passcode","enabled"}:raise ValueError()
                elif set(body) not in ({"selected","passcode"},{"selected","passcode","enabled"}):raise ValueError()
            except Exception:self.send_error(400,"Invalid request");return
            try:
                if route=="/api/horizon/momentum-live":
                    from .momentum_live import toggle
                    result=toggle(postgres_url,body["passcode"],body["enabled"]);status=200
                else:result=controls.select(body["selected"],body["passcode"],body.get("enabled"));status=200
            except ControlError as ex:result={"error":str(ex)};status=ex.status
            except Exception as ex:
                print("Live control activation failed:",route,type(ex).__name__,getattr(ex,"sqlstate",None),flush=True)
                result={"error":"Live controls unavailable; server logged the failure"};status=503
            data=json.dumps(result,allow_nan=False).encode()
            self.send_response(status);self.send_header("Content-Type","application/json")
            self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(data)))
            self.end_headers();self.wfile.write(data)
        def log_message(self,*args):pass
    ThreadingHTTPServer(("0.0.0.0",port),Handler).serve_forever()
def supervise_legacy(path,postgres_url=None,context=None,sleep=time.sleep,attempt_limit=3):
    """Keep the old terminal's worker in an isolated process.
    Its preexisting fail-closed watchdog/ledger errors must not terminate the
    active Luxury service or its independent ledger. No ledger migration/reset
    is attempted here. Repeatedly crashing legacy workers pause after retries.
    """
    if context is None:
        import multiprocessing
        context=multiprocessing.get_context("spawn")
    for attempt in range(attempt_limit):
        child=context.Process(target=worker,args=(path,postgres_url),name="legacy-paper",daemon=True)
        try:
            child.start();child.join()
            print("Legacy paper worker stopped; exit code",child.exitcode,
                  "- active Luxury service remains independent",flush=True)
        except Exception as ex:
            print("Legacy paper worker could not start:",type(ex).__name__,flush=True)
        if attempt+1<attempt_limit:sleep(15*(2**attempt))
    print("Legacy paper worker paused after repeated failures; ledger retained",flush=True)

def main():
    p=argparse.ArgumentParser();p.add_argument("--db",default=os.getenv("HORIZON_DB","data/spotlag.sqlite"));p.add_argument("--port",type=int,default=int(os.getenv("PORT","8000")));p.add_argument("--collect-only",action="store_true")
    a=p.parse_args();Path(a.db).parent.mkdir(parents=True,exist_ok=True)
    pg=os.getenv("DATABASE_URL")
    if pg:
        # Preload the Postgres driver on the main thread to avoid concurrent-import races.
        import psycopg
        from psycopg.types.json import Jsonb
    if os.getenv("NODE_ENV")=="production" and not pg:
        raise RuntimeError("Production requires durable DATABASE_URL; refusing to start ephemeral ledger")
    # PostgreSQL owns cross-instance exclusion. Local SQLite still needs
    # this process guard for the independent legacy worker.
    mode=os.getenv("HORIZON_WORKER_MODE","auto").lower()
    if mode not in ("auto","reader","worker"):raise ValueError("Invalid HORIZON_WORKER_MODE")
    if not pg:
        import fcntl
        lock=open(a.db+".lock","a")
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if a.collect_only:worker(a.db,pg)
    elif mode=="worker":
        from .luxury import worker as luxury_worker
        luxury_worker(a.db,pg)
    else:
        # The old /legacy terminal must never gate startup of the active
        # Luxury dashboard. Its fail-closed watchdog is scoped to its own process.
        if mode=="auto":
            if os.getenv("HORIZON_DUO_ONLY","0")!="1" and os.getenv("HORIZON_ENABLE_LEGACY","0")=="1":
                threading.Thread(target=supervise_legacy,args=(a.db,pg),daemon=True,name="legacy-supervisor").start()
            if os.getenv("HORIZON_DUO_ONLY","0")!="1" and os.getenv("HORIZON_ENABLE_RESEARCH15","0")=="1":
                from .research15 import worker as research_worker
                threading.Thread(target=research_worker,args=(a.db,pg),daemon=True,name="research15-paper").start()
            from .luxury import worker as luxury_worker
            threading.Thread(target=luxury_worker,args=(a.db,pg),daemon=True,name="luxury-paper").start()
            if os.getenv("HORIZON_DUO_ONLY","0")!="1":
                from .underdog import worker as underdog_worker
                threading.Thread(target=underdog_worker,args=(a.db,pg),daemon=True,name="underdog-paper").start()
            if pg and os.getenv("HORIZON_DUO_ONLY","0")!="1":
                from .momentum_forward import worker as momentum_worker
                threading.Thread(target=momentum_worker,args=(pg,),daemon=True,name="momentum-forward-paper").start()
        serve(a.db,a.port,pg)
if __name__=="__main__":main()










