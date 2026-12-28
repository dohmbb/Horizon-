"""Owner-armed real IOC execution for Momentum Carryover, isolated from paper.
Uses the existing venue adapter and global live-control lock. Never retries an
uncertain POST. The live engine and legacy Live Runner cannot both be armed.
"""
import hmac,json,math,os,threading,time,uuid
from dataclasses import dataclass,asdict
from .momentum_forward import (STAKE,INITIAL_STOP,MIN_PRICE,MAX_PRICE,ENTRY_DEADLINE,MAX_EVENT_AGE,
    FEE_EXPIRY,DURATION,THETA,PM,slug,entry_plan,entry_rejection,sell_fill,stop_floor,signal,verify_metadata)
from .live_control import Control,ControlError,TABLE,runtime
from .live_execution import Venue,terminal,synchronous_terminal,safe_failure

LIVE="momentum_forward.live_control"
def blank():return dict(enabled=False,epoch=0,heartbeat=0,armed_at=0,expires_at=0,position=None,unresolved=None,last_entry_start=None,reason="Live orders OFF; owner must enable",entries=0,closed=0,realized=0.,last_ack_ms=None)

def setup(db):
    db.execute("CREATE SCHEMA IF NOT EXISTS momentum_forward")
    db.execute(f"CREATE TABLE IF NOT EXISTS {LIVE} (id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
    db.execute(f"INSERT INTO {LIVE}(id,payload) VALUES (1,?) ON CONFLICT DO NOTHING",(json.dumps(blank()),))

def load(db):
    return json.loads(db.execute(f"SELECT payload FROM {LIVE} WHERE id=1").fetchone()[0])

def save(db,s):
    db.execute(f"UPDATE {LIVE} SET payload=? WHERE id=1",(json.dumps(s,allow_nan=False,separators=(",",":")),))

def legacy_idle(db):
    a=runtime(db)
    return not a["enabled"] and not a["unresolved"] and not any(v.get("positions") for v in a["accounts"].values())

def public(s,configured):
    now=time.time();healthy=0<=now-s["heartbeat"]<=12
    return {"enabled":bool(s["enabled"] and healthy and now<s["expires_at"]),"configured":configured,"healthy":healthy,
            "execution_available":bool(configured and healthy and not s["unresolved"] and not s["position"] and s.get("spot_ready")),
            "position_open":bool(s["position"]),"unresolved":bool(s["unresolved"]),"reason":s["reason"] if healthy else "Live worker unavailable; no new orders",
            "entries":s["entries"],"closed":s["closed"],"last_ack_ms":s["last_ack_ms"],"last_fill_ms":s.get("last_fill_ms"),
            "expires_at":s["expires_at"],"strategy":"Momentum Carryover","stake":STAKE,"min_entry_price":MIN_PRICE,"max_entry_price":MAX_PRICE,"last_window":s.get("last_window"),"last_attempt":s.get("last_attempt"),"realized_pnl":round(s["realized"],2)}

def read(url):
    c=Control("",url)
    try:
        db=c.connect()
        try:return public(load(db),c.configured())
        finally:db.close()
    except Exception:return public(blank(),c.configured())

def toggle(url,passcode,enabled):
    if type(enabled) is not bool or not isinstance(passcode,str) or len(passcode)>256:raise ControlError(400,"Invalid request")
    c=Control("",url);secret=c.env.get("LIVE_RUNNER_PASSCODE","")
    if len(secret)<12:raise ControlError(423,"Owner passcode not configured")
    db=c.connect()
    try:
        c.lock(db);setup(db)
        auth_row=db.execute(f"SELECT failures,blocked_until FROM {TABLE} WHERE id=1").fetchone()
        # Postgres Row is a Mapping: iteration yields column names, not values.
        failures,blocked=auth_row[0],auth_row[1]
        now=time.time()
        if blocked>now:db.execute("COMMIT");raise ControlError(429,"Try again later")
        if not hmac.compare_digest(secret.encode(),passcode.encode()):
            failures=(0 if blocked and blocked<=now else failures)+1
            db.execute(f"UPDATE {TABLE} SET failures=?,blocked_until=? WHERE id=1",(failures,now+300 if failures>=5 else 0))
            db.execute("COMMIT");raise ControlError(403,"Owner authentication failed")
        s=load(db)
        if enabled:
            if not c.configured() or not public(s,c.configured())["execution_available"]:raise ControlError(423,"Momentum live worker or account interlock not ready")
            if not legacy_idle(db):raise ControlError(423,"Turn the other Live Runner OFF and reconcile its holdings first")
            # Authenticated account preflight only on arm, outside the opening-critical path.
            venue=Venue(c.env)
            try:cash,positions,orders=venue.snapshot()
            except Exception as ex:raise ControlError(503,"Account verification failed: "+safe_failure(ex)) from None
            finally:venue.close()
            if positions or orders:raise ControlError(423,"Untracked venue position or open order; reconcile before enabling")
            if cash<STAKE+THETA*STAKE:raise ControlError(423,"Buying power insufficient for $10 position plus fees")
            trial=db.execute("SELECT started FROM momentum_forward.trial WHERE id=1").fetchone()
            expires=min(now+DURATION,trial[0]+DURATION if trial else now,FEE_EXPIRY)
            if expires-now<300:raise ControlError(423,"Forward-test session is ending")
            s.update(enabled=True,armed_at=now,expires_at=expires,reason="Armed; next complete rollover only",epoch=s["epoch"]+1)
        else:
            s.update(enabled=False,reason="Owner turned orders OFF; manually manage any remaining venue holding",epoch=s["epoch"]+1)
        save(db,s)
        db.execute(f"UPDATE {TABLE} SET failures=0,blocked_until=0 WHERE id=1")
        db.execute("COMMIT");return public(s,c.configured())
    except Exception:
        try:db.execute("ROLLBACK")
        except Exception:pass
        raise
    finally:db.close()

@dataclass(frozen=True)
class Order:
    market_slug:str
    side:str
    long_up:bool
    qty:int
    limit:float
    action:str
    @property
    def yes_side(self):return (self.side=="UP")==self.long_up
    @property
    def accept_fractional_fills(self):return True
    @property
    def full_fill_only(self):return self.action=="BUY"

def buy_order(asks,market,side,long_up):
    plan=entry_plan(asks)
    if plan is None:return None
    qty,limit,_,_=plan
    return Order(market,side.upper(),long_up,qty,limit,"BUY")

def sell_order(bids,pos):
    qty=int(pos["qty"]);remain=qty;limit=None
    for p,n in bids:
        take=min(remain,math.floor(n+1e-9))
        if take>0:remain-=take;limit=p
        if remain==0:break
    if limit is None:return None
    return Order(pos["slug"],pos["side"],pos["long_up"],qty-remain,limit,"SELL")

class Engine:
    def __init__(self,url,trial):
        self.control=Control("",url);self.venue=Venue(self.control.env);self.trial=trial
        self.guard=threading.RLock();self.tx_lock=threading.Lock();self.state=blank();self.inflight=False;self.active=set();self.last_sell_x=None;self.initialized=False
    def tx(self,fn):
        with self.tx_lock:return self._tx(fn)
    def _tx(self,fn):
        db=self.control.connect()
        try:
            self.control.lock(db)
            if not self.initialized:setup(db);self.initialized=True
            s=load(db)
            ret=fn(db,s);save(db,s);db.execute("COMMIT")
            with self.guard:self.state=s
            return ret
        except Exception:
            try:db.execute("ROLLBACK")
            except Exception:pass
            raise
        finally:db.close()
    def get(self):
        with self.guard:return dict(self.state)
    def start(self):
        self.tx(lambda db,s:s.update(enabled=False,epoch=s["epoch"]+1,reason="OFF after startup; owner must enable",heartbeat=time.time()))
        threading.Thread(target=self.run,daemon=True,name="momentum-live-control").start()
    def run(self):
        next_start=(int(time.time())//300+1)*300;retry_at=0.;settle_at=0.
        while not self.trial.stop.is_set():
            try:
                now=time.time()
                with self.trial.lock:spot_ready=now-self.trial.feed.get("spot_last",0)<3
                def pulse(db,s):
                    s.update(heartbeat=now,spot_ready=spot_ready)
                    if s["enabled"] and (now>=s["expires_at"] or not self.control.configured() or not legacy_idle(db)):
                        s.update(enabled=False,epoch=s["epoch"]+1,reason="Live session ended or interlock changed; new orders OFF")
                self.tx(pulse);s=self.get()
                # Recover acknowledged IOC only with GET. No uncertain POST retries.
                if s["unresolved"] and s["unresolved"].get("venue_id") and now>=retry_at:
                    retry_at=now+2;self.launch(self.recover,s["unresolved"])
                if s["position"] and now>=s["position"]["start"]+300 and not s["unresolved"] and now>=settle_at:
                    settle_at=now+12;self.launch(self.settle,s["position"])
                if now>=next_start-45:
                    if s["enabled"] and now<next_start-5 and s["armed_at"]<next_start and next_start<s["expires_at"] and not s["position"] and not s["unresolved"]:
                        with self.guard:self.active.add(next_start)
                        threading.Thread(target=self.window,args=(next_start,s["epoch"]),daemon=True,name="momentum-live-window").start()
                    next_start+=300
            except Exception as ex:
                print("Momentum live heartbeat:",type(ex).__name__,flush=True)
            self.trial.stop.wait(.65)
        try:self.tx(lambda db,s:s.update(enabled=False,reason="Forward session ended; live orders OFF",epoch=s["epoch"]+1))
        except Exception:pass
    def launch(self,fn,*args):
        with self.guard:
            if self.inflight:return False
            self.inflight=True
        def job():
            try:fn(*args)
            except Exception as ex:
                print("Momentum live execution:",type(ex).__name__,flush=True)
                try:self.tx(lambda db,s:s.update(enabled=False,reason="Live order state requires reconciliation; orders OFF"))
                except Exception:pass
            finally:
                with self.guard:self.inflight=False
        threading.Thread(target=job,daemon=True,name="momentum-live-io").start()
        return True
    def submit(self,i,start,epoch,received,x,cash,trigger=None):
        # Durable outbox before network. The reservation is protected by the same
        # global control lock as the existing runner and owner's OFF action.
        token=uuid.uuid4().hex
        def readiness(db,s):
            if self.trial.stop.is_set() or not self.control.configured() or not s["enabled"] or s["epoch"]!=epoch:
                return "orders_disarmed"
            if not legacy_idle(db):return "account_interlock"
            now=time.time()
            if not 0<=now-s["heartbeat"]<=5:return "heartbeat_stale"
            if now>=s["expires_at"] or now>=start+300:return "session_expired"
            if i.action=="BUY":
                if not math.isfinite(i.limit) or not MIN_PRICE<=i.limit<=MAX_PRICE:return "entry_price_outside_band"
                if type(i.qty) is not int or i.qty!=math.floor((STAKE+1e-9)/i.limit) or i.qty*i.limit>STAKE+1e-9:return "entry_notional_invalid"
                if now>start+ENTRY_DEADLINE:return "opening_deadline_expired"
            if now-received>MAX_EVENT_AGE or not -.25<=now-x<=MAX_EVENT_AGE:return "opening_quote_stale"
            return None
        def check(db,s,stage):
            gate=readiness(db,s)
            confirmation=None
            if gate is None and i.action=="BUY":
                confirmation,gate=self.trial.confirm(start,time.time(),i.side)
                # Time used reading the spot history must count toward freshness too.
                now=time.time()
                if gate is None and (now-received>MAX_EVENT_AGE or not -.25<=now-x<=MAX_EVENT_AGE or now>start+ENTRY_DEADLINE):
                    gate="opening_quote_stale"
            if i.action=="BUY":
                s["last_attempt"]={"start":start,"stage":stage,"reason":gate or "confirmed","decision_ms":round((received-start)*1000,2),
                    "elapsed_ms":round((time.time()-received)*1000,2),"quote_age_ms":round((time.time()-x)*1000,2),"confirmation":confirmation}
            return gate
        def reserve(db,s):
            if s["unresolved"]:return False
            gate=check(db,s,"reservation")
            if gate:
                if i.action=="BUY" and s["enabled"] and s["epoch"]==epoch:s["reason"]="Entry skipped: "+gate
                return False
            if i.action=="BUY":
                if s["position"] or s["last_entry_start"]==start or s["armed_at"]>=start or cash<STAKE+THETA*STAKE:return False
            elif not s["position"] or s["position"]["slug"]!=i.market_slug or i.qty>s["position"]["qty"]:return False
            s["unresolved"]={"token":token,"order":asdict(i),"start":start,"venue_id":None,"decided_at":received,"reserved_at":time.time(),"trigger":trigger}
            s["reason"]="Order durably reserved";return True
        if not self.tx(reserve):return
        def send(db,s):
            u=s["unresolved"]
            if not u or u["token"]!=token:return None
            gate=check(db,s,"before_submission")
            if gate:
                s.update(unresolved=None,reason="Order skipped before submission: "+gate);return None
            # Only an actual POST consumes the one-order allowance. A locally
            # canceled reservation can be reassessed; uncertain POSTs never retry.
            if i.action=="BUY":s["last_entry_start"]=start
            try:
                a=time.time();r=self.venue.submit(i);b=time.time()
                oid=r["id"]
                if not isinstance(oid,str) or not oid:raise ValueError("Missing order ID")
                u.update(venue_id=oid,ack_ms=round((b-a)*1000,2),submit_delay_ms=round((a-received)*1000,2))
                s["last_ack_ms"]=u["ack_ms"]
                if i.action=="BUY" and s.get("last_attempt"):s["last_attempt"].update(stage="venue_acknowledged",reason="acknowledged",ack_ms=u["ack_ms"])
                try:u["terminal"]=synchronous_terminal(r,i,oid)
                except Exception:pass
                s["reason"]="Venue acknowledged; confirming actual fills";return dict(u)
            except Exception:
                # A POST might have reached the exchange even if its response was lost.
                s.update(enabled=False,reason="Uncertain live submission; do not retry; reconcile in venue")
                return None
        u=self.tx(send)
        if u:self.recover(u)
    def recover(self,u):
        i=Order(**u["order"]);oid=u.get("venue_id")
        if not oid:return
        result=u.get("terminal")
        if result is None:
            # Both endpoints are authenticated read-only order snapshots. Never
            # retry the order POST or assume no fill when a lookup fails.
            errors=[]
            for version in (1,2):
                try:
                    result=terminal(self.venue.order(oid,version),i,oid)
                    if result is not None:break
                    errors.append(f"v{version}: nonterminal order")
                except Exception as ex:
                    known=("Order identity mismatch","Invalid fill quantity","Fill quantity exceeds order or is negative","Inconsistent filled state","Invalid fill prices","Invalid number","Nonfinite value")
                    note=str(ex) if type(ex) is ValueError and str(ex) in known else safe_failure(ex)
                    errors.append(f"v{version}: "+note)
            if result is None:
                def pending(db,s):
                    if s.get("unresolved") and s["unresolved"]["token"]==u["token"]:
                        s["reason"]="Reconciling acknowledged order: "+"; ".join(errors)
                self.tx(pending)
                return
        def finish(db,s):
            if not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return
            q=result["qty"];gross=result["gross"];f=result["fee"]
            if i.action=="BUY" and q:
                s["position"]={"slug":i.market_slug,"side":i.side,"long_up":i.long_up,"qty":q,"start":u["start"],"cost":gross+f,"proceeds":0.}
                s["entries"]+=1;s["last_fill_ms"]=round((time.time()-u["start"])*1000,2)
            elif i.action=="SELL" and q:
                p=s["position"]
                if not p or p["slug"]!=i.market_slug or q>p["qty"]:
                    s.update(enabled=False,reason="Inconsistent actual sell; reconcile at venue");return
                p["qty"]=max(0.,round(p["qty"]-q,10));p["proceeds"]+=gross-f
                if p["qty"]==0:
                    s["realized"]+=p["proceeds"]-p["cost"];s["closed"]+=1;s["position"]=None
            s["unresolved"]=None
            s["reason"]="Confirmed "+("no fill" if not q else "full fill" if q==i.qty else "partial fill")
        self.tx(finish)
    def settle(self,p):
        from .feeds import get,money
        try:
            cash,positions,orders=self.venue.snapshot()
            if orders or p["slug"] in positions:return
            m=get(PM+"/market/slug/"+p["slug"])[0]["market"]
            long_up=verify_metadata(m,p["start"])
            if m.get("status")!="MARKET_STATUS_RESOLVED" or not m.get("closed"):return
            d=get(PM+"/markets/"+p["slug"]+"/settlement")[0]
            a=m["assetPriceTerms"];v=money(d["settlement"])
            outcome=int(money(a["settlementPrice"])>=money(a["priceToBeat"]))
            if d.get("slug")!=p["slug"] or v not in (0,1) or int(v if long_up else 1-v)!=outcome:return
            payout=p["qty"] if (outcome==1)==(p["side"]=="UP") else 0.
            def finish(db,s):
                if s["position"]!=p or s["unresolved"]:return
                s["realized"]+=p["proceeds"]+payout-p["cost"];s["position"]=None;s["closed"]+=1;s["reason"]="Official settlement and venue inventory reconciled"
            self.tx(finish)
        except Exception:return
    def window(self,start,epoch):
        from .feeds import get,epoch as timestamp,levels
        from .stream import URI,auth_headers,subscribe_message
        from websockets.sync.client import connect
        end=start+300;last_x=None;side=None;peak=-1e9;exit_latched=False;entry_attempted=False;last_sell_x=None
        diag={"start":start,"reason":"no_executable_opening_book","first_open_ms":None,"last_ask":None}
        try:
            # Preverify upcoming market and account before the boundary, not at entry.
            long_up=None
            while time.time()<start-3 and not self.trial.stop.is_set():
                try:
                    long_up=verify_metadata(get(PM+"/market/slug/"+slug(start))[0]["market"],start);break
                except Exception:self.trial.stop.wait(.5)
            if long_up is None:
                diag["reason"]="unverified_upcoming_market";return
            cash,positions,orders=self.venue.snapshot()
            if positions or orders or cash<STAKE+THETA*STAKE:
                diag["reason"]="inventory_or_funds";self.tx(lambda db,s:s.update(enabled=False,reason="Untracked inventory or insufficient funds; orders OFF"));return
            wire="documented"
            while time.time()<end and not self.trial.stop.is_set():
                state=self.get()
                if not state["enabled"] or state["epoch"]!=epoch:return
                if not state["position"] and not state["unresolved"] and not self.inflight and time.time()>start+ENTRY_DEADLINE:return
                try:
                    with connect(URI,additional_headers=auth_headers(),open_timeout=3,close_timeout=1,ping_interval=10,ping_timeout=10,max_size=16*1024*1024) as ws:
                        ws.send(json.dumps(subscribe_message(slug(start),wire)))
                        while time.time()<end and not self.trial.stop.is_set():
                            s=self.get()
                            if not s["enabled"] or s["epoch"]!=epoch:return
                            p=s["position"]
                            if not p and not s["unresolved"] and not self.inflight and time.time()>start+ENTRY_DEADLINE:return
                            try:raw=ws.recv(timeout=.10)
                            except TimeoutError:continue
                            t=time.time();d=json.loads(raw)
                            if d.get("error"):raise ValueError("subscription rejected")
                            m=d.get("marketData") or d.get("market_data") or {}
                            if m.get("marketSlug",m.get("market_slug"))!=slug(start) or m.get("state")!="MARKET_STATE_OPEN" or t<start:continue
                            if diag["first_open_ms"] is None:diag["first_open_ms"]=round((t-start)*1000,2)
                            try:x=timestamp(m.get("transactTime",m.get("transact_time")))
                            except Exception:continue
                            if x<start or (last_x is not None and x<last_x) or not -.25<=t-x<=MAX_EVENT_AGE:continue
                            last_x=x
                            bids=levels(m.get("bids",[]),True,True);asks=levels(m.get("offers",[]),False,True)
                            if not long_up:bids,asks=[(round(1-v,8),q) for v,q in asks],[(round(1-v,8),q) for v,q in bids]
                            # A pre-submit cancellation or fill may have landed
                            # while recv() was blocked. Read current state now.
                            s=self.get()
                            if not s["enabled"] or s["epoch"]!=epoch:return
                            p=s["position"]
                            if p:side=p["side"]
                            else:
                                if s["unresolved"] or self.inflight:continue
                                if s["last_entry_start"]==start:return
                                if entry_attempted:
                                    # The worker returned without a POST. Only a
                                    # causal preflight rejection can be reassessed.
                                    attempt=s.get("last_attempt") or {}
                                    if attempt.get("start")!=start or attempt.get("reason") not in ("momentum_reversed","momentum_unconfirmed","spot_confirmation_unavailable","opening_quote_stale"):return
                                    entry_attempted=False
                                    diag["prepost_rejections"]=diag.get("prepost_rejections",0)+1
                                if side is None:
                                    with self.trial.lock:details,reason=signal(list(self.trial.samples),start)
                                    diag["signal"]=details
                                    if reason:diag["reason"]=reason;return
                                    side=details["side"].upper();diag["side"]=side
                                selected,confirmation,gate=self.trial.assess(start,t,side)
                                diag["confirmation"]=confirmation
                                if gate:diag["reason"]=gate;continue
                                if selected.upper()!=side.upper():
                                    diag["reassessments"]=diag.get("reassessments",0)+1
                                    side=selected.upper();diag["side"]=side
                            if side=="DOWN":bids,asks=[(round(1-v,8),q) for v,q in asks],[(round(1-v,8),q) for v,q in bids]
                            if not bids or not asks or bids[0][0]>=asks[0][0]:
                                if not p:diag["reason"]="opening_book_empty_or_crossed"
                                continue
                            if s["unresolved"]:continue
                            # Do not wait for the simulated paper trade.
                            if p is None:
                                diag["last_ask"]=asks[0][0]
                                i=buy_order(asks,slug(start),side,long_up)
                                if i and t<=start+ENTRY_DEADLINE:
                                    diag.update(reason="entry_dispatched",decision_ms=round((t-start)*1000,2),limit=i.limit,qty=i.qty)
                                    entry_attempted=self.launch(self.submit,i,start,epoch,t,x,cash)
                                    if not entry_attempted:diag["reason"]="order_worker_busy"
                                elif not i:diag["reason"]=entry_rejection(asks)
                                continue
                            if p["slug"]!=slug(start):return
                            val,_,_,remaining=sell_fill(bids,p["qty"])
                            if remaining<=1e-7:
                                mark=p["proceeds"]+val-p["cost"];peak=max(peak,mark)
                                if mark<=stop_floor(peak):exit_latched=True
                            elif bids:
                                # Estimate remaining value at the lowest observed bid only to
                                # trigger protection; submit only real displayed depth.
                                mark=p["proceeds"]+val+remaining*bids[-1][0]*(1-THETA)-p["cost"]
                                if mark<=stop_floor(peak):exit_latched=True
                            if exit_latched and (last_sell_x is None or x>last_sell_x):
                                i=sell_order(bids,p)
                                if i and self.launch(self.submit,i,start,epoch,t,x,cash,{"peak":peak,"stop":stop_floor(peak)}):last_sell_x=x
                except Exception as ex:
                    if diag["first_open_ms"] is None:diag["reason"]="market_stream:"+type(ex).__name__
                    wire="sdk" if wire=="documented" else "documented";time.sleep(.15)
        except Exception as ex:
            diag["reason"]="worker:"+type(ex).__name__
            print("Momentum live rollover:",type(ex).__name__,flush=True)
        finally:
            # Diagnostic write happens after entry path, never on the opening critical path.
            def record(db,s):
                if s["epoch"]!=epoch:return
                # Distinguish a dispatch from a confirmed exchange order.
                a=s.get("last_attempt")
                if a and a.get("start")==start:diag["attempt"]=a
                diag["execution_reason"]=s["reason"] if entry_attempted else diag["reason"]
                s["last_window"]=diag
                if s["enabled"] and not entry_attempted and not s["position"] and not s["unresolved"]:
                    s["reason"]="Rollover skipped: "+diag["reason"]
            try:self.tx(record)
            except Exception as ex:print("Momentum diagnostic:",type(ex).__name__,flush=True)
            with self.guard:self.active.discard(start)
