"""Single live execution worker, fed asynchronously by the paper leader.
An immutable outbox is committed before a POST. An uncertain POST is never retried.
"""
import copy,threading,time,uuid
from urllib.error import HTTPError,URLError
from dataclasses import asdict
from . import luxury as core
from .live_control import Control,TABLE,runtime,save_runtime
from .live_execution import Venue,terminal,safe_failure,synchronous_terminal
from .live_intents import Decision,Intent,copy_decision,reconcile
from .live_events import DecisionInbox

class Runner:
    def __init__(self,control,venue=None,clock=time.time,leader=lambda:True):
        self.control=control;self.venue=venue or Venue(control.env);self.clock=clock;self.leader=leader
        self.boot=uuid.uuid4().hex;self.stop=threading.Event();self.wake=threading.Event()
        self.inbox=DecisionInbox();self.mail=None;self.thread=None;self.last_poll=0;self._db=None
        self.snapshot_retry_at=0.;self.snapshot_failures=0;self.order_retry_at=0.;self.order_failures=0
    def _worker_db(self):
        # Only the background worker owns/reuses this connection; direct test
        # calls and external control requests use their own separate sessions.
        if self._db is None:self._db=self.control.connect()
        return self._db
    def _drop_db(self):
        if self._db is not None:
            try:self._db.close()
            except Exception:pass
            self._db=None
    def transaction(self,fn):
        reusable=threading.current_thread() is self.thread
        db=self._worker_db() if reusable else self.control.connect()
        try:
            self.control.lock(db)
            s=runtime(db);selected=db.execute(f"SELECT selected FROM {TABLE} WHERE id=1").fetchone()[0]
            prior=s.get("reason");prior_event=s.get("decision_event");was_enabled=s.get("enabled")
            result=fn(s,selected)
            if was_enabled and not s.get("enabled"):
                s["last_disarm"]={"at":self.clock(),"reason":s.get("reason")}
            if s.get("reason")!=prior or s.get("decision_event")!=prior_event:
                history=s.setdefault("decision_audit",[])
                history.append({"at":self.clock(),"strategy":selected,"reason":s.get("reason"),"enabled":bool(s.get("enabled")),"event":s.get("decision_event")})
                del history[:-100]
            save_runtime(db,s);db.execute("COMMIT");return result
        except Exception:
            try:db.execute("ROLLBACK")
            except Exception:pass
            if reusable:self._drop_db()
            raise
        finally:
            if not reusable:db.close()
    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True,name="real-execution")
        self.thread.start()
    def offer(self,markets,books,now,paper_entries=()):
        self.inbox.offer(markets,books,now,paper_entries);self.mail=(markets,books,now);self.wake.set()
    def shutdown(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(1)
    def initialize(self):
        def init(s,selected):
            s.update(boot=self.boot,enabled=False,ready=False,heartbeat=self.clock(),epoch=s["epoch"]+1,reason="Live runner OFF after startup",event_floor=self.clock(),snapshot_paused=False)
            for a in s["accounts"].values():a["pending"]=None
        self.transaction(init)
    def run(self):
        # A transient database failure during deployment must not silently
        # kill the live thread forever. Reinitialize OFF after every reconnect.
        delay=0.5
        while not self.stop.is_set():
            try:
                if not self.leader():
                    self.stop.wait(1);continue
                self.initialize();break
            except Exception as ex:
                print("Live worker initialization retry:",type(ex).__name__,getattr(ex,"sqlstate",None),flush=True)
                self._drop_db();self.stop.wait(delay);delay=min(5,delay*2)
        last_check=-1.;enabled=False
        try:
            while not self.stop.is_set():
                self.wake.wait(1);self.wake.clear()
                try:
                    # No DB connection/query for every spot tick while OFF.
                    # Check owner controls at most twice per second; each
                    # actual submission still checks the durable control.
                    tick=time.monotonic()
                    if tick-last_check>=0.5:
                        control=self.control.read(db=self._worker_db())
                        enabled=control["enabled"];last_check=tick
                    # A spot tick is not an account poll. Three fresh authenticated GETs
                    # per snapshot need a bounded cadence when armed.
                    # Poll idle inventory at a low rate; wake quickly for a fresh
                    # selected paper order instead of reading the API at every tick.
                    pending=enabled and self.inbox.has_copy(self.clock(),control["changed"],control["selected"])
                    interval=.5 if pending else 1. if control["unresolved"] else 4.
                    if self.clock()-self.last_poll<interval:continue
                    self.last_poll=self.clock()
                    self.step(*(self.mail or ([],{},self.clock())))
                except Exception as ex:
                    print("Live worker check failed:",safe_failure(ex),type(ex).__name__,getattr(ex,"sqlstate",None),flush=True)
                    reason=safe_failure(ex);self._drop_db();enabled=False
                    try:self.transaction(lambda s,_:s.update(enabled=False,ready=False,reason=reason,heartbeat=self.clock()) if s["boot"]==self.boot else None)
                    except Exception:self._drop_db()
                    self.stop.wait(0.5)
        finally:
            try:self.transaction(lambda s,_:s.update(enabled=False,ready=False,reason="Worker stopped") if s["boot"]==self.boot else None)
            except Exception:pass
            self._drop_db()
            if isinstance(self.venue,Venue):self.venue.close()
    def step(self,markets,books,_feed_time):
        if self.stop.is_set() or not self.leader():return
        def inspect(s,selected):
            if s["boot"]!=self.boot:return None
            now=self.clock()
            if s["enabled"] and not 0<=now-s["heartbeat"]<=15:
                s.update(enabled=False,ready=False,reason="Live worker heartbeat expired; re-enable required")
                for a in s["accounts"].values():a["pending"]=None
            s["heartbeat"]=now
            if not self.control.configured():
                s.update(enabled=False,ready=False,reason="Set owner passcode and POLYMARKET_LIVE_TRADING=1 to make available")
                return None
            return {**copy.deepcopy(s),"control_selected":selected}
        old=self.transaction(inspect)
        if old is None:return
        if old["unresolved"]:
            if self.clock()>=self.order_retry_at:self.recover(old["unresolved"],books)
            return
        if self.clock()<self.snapshot_retry_at:return
        snapshot_started=time.perf_counter()
        try:cash,positions,orders=self.venue.snapshot()
        except (HTTPError,URLError,TimeoutError) as ex:
            # No POST has been attempted. Recheck transient GET failures without
            # discarding the owner's authorization; never transact while paused.
            transient=(ex.code in (408,429) or 500<=ex.code<600) if isinstance(ex,HTTPError) else True
            reason=safe_failure(ex)
            print("Live account snapshot failed:",reason,flush=True)
            self.snapshot_failures+=1
            self.snapshot_retry_at=self.clock()+min(8,2**min(self.snapshot_failures-1,3))
            def failure(s,_):
                if s["boot"]!=self.boot:return
                s.update(ready=False,heartbeat=self.clock(),reason=reason, last_account_fault={"at":self.clock(),"reason":reason})
                if not transient or s["unresolved"]:
                    s.update(enabled=False,snapshot_paused=False)
                else:
                    s["snapshot_paused"]=True
                    s["reason"]=reason+" · orders paused; retrying account"
            self.transaction(failure);return
        self.snapshot_failures=0;self.snapshot_retry_at=0.
        snapshot_ms=round((time.perf_counter()-snapshot_started)*1000,2)
        now=self.clock()
        # Never replace the only first-minute quote with a later update while
        # venue balance and inventory checks are in flight.
        delivery=self.inbox.take(now,old.get("event_floor",0),opportunity=old["control_selected"]=="Ultra Opportunity")
        if delivery is not None:markets,books,_feed_time=delivery
        elif self.mail is not None or _feed_time<old.get("event_floor",0):markets,books=[],{}
        copied=self.inbox.take_copy(now,old.get("event_floor",0),old["control_selected"]) if old["enabled"] else None
        entry=None
        if copied:
            (markets,books,_feed_time),entry=copied
            # Signal identity and original price ceiling stay immutable; sizing
            # uses the newest genuine observation available after the account check.
            if self.mail:
                recent=self.mail[1].get(entry.market_slug)
                original=books.get(entry.market_slug)
                if recent and recent.fresh(now) and original and recent.exchange_ts is not None and original.exchange_ts is not None and recent.exchange_ts>=original.exchange_ts:
                    books={**books,entry.market_slug:recent}
        event_stats=self.inbox.diagnostics()
        # Settlement must be both official and absent from venue inventory.
        resolved={}
        for name,a in old["accounts"].items():
            for p in a["positions"]:
                c=core.Contract(**p["contract"])
                if now>=c.end and c.slug not in positions:
                    try:resolved[c.slug]=core.settlement(c,now)
                    except Exception:pass
        def decide(s,selected):
            if s["boot"]!=self.boot or s["unresolved"]:return None
            s["heartbeat"]=self.clock()
            s["event_diagnostics"]=event_stats
            s["timing"]={"account_snapshot_ms":snapshot_ms,"observation_age_ms":round(max(0,(self.clock()-_feed_time)*1000),2) if markets else None,"checked_at":self.clock()}
            if old["epoch"]!=s["epoch"] or (_feed_time<s.get("event_floor",0) and not s.get("snapshot_paused")):
                s["reason"]="Live control changed; awaiting new observation";return None
            if s["enabled"]:
                ev=[]
                for c,b,f in markets:
                    if f.get("reused_event") or not b.fresh(self.clock()):continue
                    if selected=="Ultra Opportunity":
                        d=f.get("ultra_opportunity") or {}
                        relevant=d.get("event")==b.exchange_ts and any(q.get("supplemental_hypothesis") for q in d.get("sides",{}).values())
                    else:relevant=f.get("minute_event")==b.exchange_ts
                    if relevant:ev.append((c.slug,b.exchange_ts))
                if ev:s["decision_event"]={"observed_at":_feed_time,"markets":[list(v) for v in ev],"strategy":selected,"epoch":s["epoch"]}
            expected={}
            for name,a in s["accounts"].items():
                for p in list(a["positions"]):
                    c=core.Contract(**p["contract"])
                    if c.slug in resolved:
                        core.resolve({"engines":{name:a}},c,resolved[c.slug],now,[])
                    else:
                        expected[c.slug]=expected.get(c.slug,0)+p["qty"]*(1 if (p["side"]=="UP")==c.long_up else -1)
            if orders or positions!=expected:
                s.update(enabled=False,ready=False,reason="Untracked or unreconciled venue inventory; no live orders")
                return None
            s["ready"]=True
            if s.pop("snapshot_paused",False):
                # The fresh, selected queued event already passed the original
                # activation and quote-age gates. Do not discard it merely
                # because the previous account check was rate-limited.
                if entry is None:
                    s["reason"]="Account verified again · waiting for fresh paper decision" if s["enabled"] else "Ready · live orders OFF"
                    return None
            if s["selected"]!=selected:
                for a in s["accounts"].values():a["pending"]=None
                s["selected"]=selected
            if not s["enabled"]:
                s["reason"]="Ready · live orders OFF";return None
            if expected and (entry is None or entry.action!="SELL"):
                s["reason"]="Existing live position; waiting for paper exit or official settlement";return None
            if entry is None:
                s["reason"]="Waiting for selected paper model's next entry";return None
            if entry.strategy!=selected or entry.decision_at<s.get("event_floor",0):return None
            seen=s.setdefault("copied_paper_ids",[])
            identity=entry.strategy+":"+entry.order_id
            if identity in seen:return None
            seen.append(identity);del seen[:-250]
            a=s["accounts"].setdefault(selected,core.new_account())
            if not a.get("live_initialized"):
                a.update(cash=cash,peak=cash,live_initialized=True)
            a["cash"]=cash
            plan_started=time.perf_counter()
            d,reason=copy_decision(a,entry,cash,books,self.clock())
            s["timing"]["model_ms"]=round((time.perf_counter()-plan_started)*1000,2)
            if d is None:
                s["reason"]=reason;s["last_copy"]={"at":self.clock(),"strategy":selected,"action":entry.action,"status":"Skipped: "+reason};return None
            i=d.intent
            u={"token":uuid.uuid4().hex,"epoch":s["epoch"],"decision":asdict(d),"venue_id":None,"reserved_at":self.clock()}
            s["unresolved"]=u;s["reason"]="Live IOC reserved";s["last_copy"]={"at":self.clock(),"strategy":selected,"action":i.action,"status":"Reserved"};return u
        u=self.transaction(decide)
        if u:self.send(u,books)
    def send(self,u,books):
        i=Intent(**u["decision"]["intent"])
        def submit(s,selected):
            if s["boot"]!=self.boot or not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return False
            b=books.get(i.market_slug);now=self.clock()
            if (self.stop.is_set() or not self.leader() or not s["enabled"] or not s["ready"] or s["epoch"]!=u["epoch"] or selected!=i.strategy or not self.control.configured() or not b or not b.fresh(now) or now>=i.model_position["contract"]["end"]):
                s["unresolved"]=None;s["reason"]="Order canceled before submission";s["last_copy"]={"at":now,"strategy":i.strategy,"action":i.action,"status":s["reason"]};return False
            # The reservation already committed. A lost response must leave it
            # unresolved across all replicas/restarts, never trigger another POST.
            try:
                start=self.clock();r=self.venue.submit(i)
                oid=r["id"]
                if not isinstance(oid,str) or not oid:raise ValueError("Missing order ID")
                s["unresolved"]["venue_id"]=oid
                s["unresolved"]["latency_ms"]=max(0,1000*(self.clock()-start))
                s.setdefault("timing",{})["submit_ack_ms"]=s["unresolved"]["latency_ms"]
                s["reason"]="Venue acknowledged IOC; checking executions"
                s["last_copy"]={"at":self.clock(),"strategy":i.strategy,"action":i.action,"status":"Acknowledged; confirming fill"}
                try:
                    result=synchronous_terminal(r,i,oid)
                    if result is not None:s["unresolved"]["terminal_result"]=result
                except (ValueError,KeyError,TypeError):
                    # Preserve acknowledged ID even if response needs GET verification.
                    pass
                return True
            except Exception:
                s.update(enabled=False,ready=False,reason="Order submission uncertain; reconcile with venue before trading",last_copy={"at":self.clock(),"strategy":i.strategy,"action":i.action,"status":"Uncertain submission; do not resubmit"})
                return False
        if self.transaction(submit):
            # GET only. Persisted ack survives crash between submission and reconciliation.
            cur=self.transaction(lambda s,_:copy.deepcopy(s["unresolved"]))
            if cur:self.recover(cur,books)
    def recover(self,u,books):
        i=Intent(**u["decision"]["intent"])
        oid=u.get("venue_id")
        if not oid:
            self.transaction(lambda s,_:s.update(enabled=False,ready=False,reason="Uncertain order without venue ID; manual reconciliation required") if s["boot"]==self.boot else None)
            return
        result=u.get("terminal_result")
        if result is None:
            try:result=terminal(self.venue.order(oid),i,oid)
            except (HTTPError,URLError,TimeoutError) as ex:
                transient=(ex.code in (404,408,429) or 500<=ex.code<600) if isinstance(ex,HTTPError) else True
                reason=safe_failure(ex)
                print("Live order confirmation check failed:",reason,flush=True)
                self.order_failures+=1;self.order_retry_at=self.clock()+min(8,2**min(self.order_failures-1,3))
                def wait_for_confirmation(s,_):
                    if s["boot"]!=self.boot or not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return
                    s.update(ready=False,heartbeat=self.clock(),reason="Order acknowledged; confirmation pending ("+reason+")",
                             last_copy={"at":self.clock(),"strategy":i.strategy,"action":i.action,"status":"Acknowledged; confirmation pending"})
                    if not transient:s["enabled"]=False
                self.transaction(wait_for_confirmation);return
        if result is not None:self.order_failures=0;self.order_retry_at=0.
        def finish(s,_):
            if s["boot"]!=self.boot or not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return
            s["heartbeat"]=self.clock()
            if result is None:
                s.update(ready=False,reason="Waiting for terminal venue confirmation; live orders paused");return
            decision=Decision(**{**u["decision"],"intent":i})
            a=reconcile(decision,**result,books=books,now=self.clock())
            for p in a["positions"]:
                if p["id"]==i.order_id:
                    p.update(venue_order_id=oid,actual_order_latency_ms=u.get("latency_ms"))
            s["accounts"][i.strategy]=a
            s["last_order"]={"decision_key":i.decision_key,"venue_order_id":oid,"strategy":i.strategy,"market_slug":i.market_slug,"action":i.action,"actual":result,"latency_ms":u.get("latency_ms"),"at":self.clock()}
            s["unresolved"]=None;s["ready"]=False;s["reason"]=("Venue confirmed no fill" if result["qty"]==0 else "Venue confirmed partial fill" if result["qty"]<i.qty else "Venue confirmed full fill")
            if i.action=="SELL":s["reason"]=a["reason"]
            s["last_copy"]={"at":self.clock(),"strategy":i.strategy,"action":i.action,"status":s["reason"]}
            print("Live copy outcome:",i.strategy,i.action,s["reason"],flush=True)
            if a.get("reconciliation_required"):s.update(enabled=False,ready=False)
        self.transaction(finish)

