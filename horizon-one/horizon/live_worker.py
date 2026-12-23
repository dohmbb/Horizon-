"""Single live execution worker, fed asynchronously by the paper leader.
An immutable outbox is committed before a POST. An uncertain POST is never retried.
"""
import copy,math,threading,time,uuid
from dataclasses import asdict,replace
from . import luxury as core
from .live_control import Control,TABLE,runtime,save_runtime
from .live_execution import Venue,terminal,safe_failure
from .live_intents import Decision,Intent,plan,reconcile
from .live_events import DecisionInbox

class Runner:
    def __init__(self,control,venue=None,clock=time.time,leader=lambda:True):
        self.control=control;self.venue=venue or Venue(control.env);self.clock=clock;self.leader=leader
        self.boot=uuid.uuid4().hex;self.stop=threading.Event();self.wake=threading.Event()
        self.inbox=DecisionInbox();self.mail=None;self.thread=None;self.last_poll=0;self._db=None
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
            prior=s.get("reason");prior_event=s.get("decision_event")
            result=fn(s,selected)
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
    def offer(self,markets,books,now):
        self.inbox.offer(markets,books,now);self.mail=(markets,books,now);self.wake.set()
    def shutdown(self):
        self.stop.set();self.wake.set()
        if self.thread:self.thread.join(1)
    def initialize(self):
        def init(s,selected):
            s.update(boot=self.boot,enabled=False,ready=False,heartbeat=self.clock(),epoch=s["epoch"]+1,reason="Live runner OFF after startup",event_floor=self.clock())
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
                    if not enabled and self.clock()-self.last_poll<3:continue
                    self.last_poll=self.clock()
                    self.step(*(self.mail or ([],{},self.clock())))
                except Exception as ex:
                    print("Live worker check failed:",type(ex).__name__,getattr(ex,"sqlstate",None),flush=True)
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
                s.update(enabled=False,ready=False)
                for a in s["accounts"].values():a["pending"]=None
            s["heartbeat"]=now
            if not self.control.configured():
                s.update(enabled=False,ready=False,reason="Set owner passcode and POLYMARKET_LIVE_TRADING=1 to make available")
                return None
            return {**copy.deepcopy(s),"control_selected":selected}
        old=self.transaction(inspect)
        if old is None:return
        if old["unresolved"]:
            self.recover(old["unresolved"],books);return
        snapshot_started=time.perf_counter()
        cash,positions,orders=self.venue.snapshot()
        snapshot_ms=round((time.perf_counter()-snapshot_started)*1000,2)
        now=self.clock()
        # Never replace the only first-minute quote with a later update while
        # venue balance and inventory checks are in flight.
        delivery=self.inbox.take(now,old.get("event_floor",0),opportunity=old["control_selected"]=="Ultra Opportunity")
        if delivery is not None:markets,books,_feed_time=delivery
        elif self.mail is not None or _feed_time<old.get("event_floor",0):markets,books=[],{}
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
            if old["epoch"]!=s["epoch"] or _feed_time<s.get("event_floor",0):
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
            if s["selected"]!=selected:
                for a in s["accounts"].values():a["pending"]=None
                s["selected"]=selected
            if not s["enabled"]:
                s["reason"]="Ready · live orders OFF";return None
            if expected:
                s["reason"]="Existing model position awaiting official settlement";return None
            a=s["accounts"].setdefault(selected,core.new_account())
            if not a.get("live_initialized"):
                a.update(cash=cash,peak=cash,live_initialized=True)
            a["cash"]=cash
            plan_started=time.perf_counter()
            d=plan(selected,a,markets,books,self.clock())
            s["timing"]["model_ms"]=round((time.perf_counter()-plan_started)*1000,2)
            if d.intent is None:
                s["accounts"][selected]=d.next_account;s["reason"]=d.next_account["reason"];return None
            i=d.intent
            # Do not spend more than the model's budget or 10% of actual funds,
            # even if all shares fill at the limit. Fees use the schedule's
            # maximum per-share taker fee, plus cent rounding.
            pending=a.get("pending")
            b=core.ultra_execution_budget(a,i.limit,now,(pending or {}).get("execution_policy",core.ULTRA_LEGACY_POLICY)) if selected=="Consensus Ultra" else core.entry_budget(selected,a,i.limit)
            if pending:b=min(b,pending["budget"])
            cap=min(b,cash*.10)
            qty=min(i.qty,max(0,math.floor((cap-.01)/(i.limit+core.theta_at(now)/4))))
            if qty<=0 or qty*i.limit<core.MIN_COST:
                s["accounts"][selected]=reconcile(d,qty=0,gross=0.,fee=0.,books=books,now=now)
                s["reason"]="No order within live balance and model exposure";return None
            if qty<i.qty:d.intent=replace(i,qty=qty)
            u={"token":uuid.uuid4().hex,"epoch":s["epoch"],"decision":asdict(d),"venue_id":None,"reserved_at":self.clock()}
            s["unresolved"]=u;s["reason"]="Live IOC reserved";return u
        u=self.transaction(decide)
        if u:self.send(u,books)
    def send(self,u,books):
        i=Intent(**u["decision"]["intent"])
        def submit(s,selected):
            if s["boot"]!=self.boot or not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return False
            b=books.get(i.market_slug);now=self.clock()
            if (self.stop.is_set() or not self.leader() or not s["enabled"] or s["epoch"]!=u["epoch"] or selected!=i.strategy or not self.control.configured() or not b or not b.fresh(now) or now>=i.model_position["contract"]["end"]):
                s["unresolved"]=None;s["reason"]="Order canceled before submission";return False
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
                return True
            except Exception:
                s.update(enabled=False,ready=False,reason="Order submission uncertain; reconcile with venue before trading")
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
        result=terminal(self.venue.order(oid),i,oid)
        def finish(s,_):
            if s["boot"]!=self.boot or not s["unresolved"] or s["unresolved"]["token"]!=u["token"]:return
            s["heartbeat"]=self.clock()
            if result is None:
                s.update(enabled=False,ready=False,reason="Waiting for terminal venue confirmation; live orders paused");return
            decision=Decision(**{**u["decision"],"intent":i})
            a=reconcile(decision,**result,books=books,now=self.clock())
            for p in a["positions"]:
                if p["id"]==i.order_id:
                    p.update(venue_order_id=oid,actual_order_latency_ms=u.get("latency_ms"))
            s["accounts"][i.strategy]=a
            s["last_order"]={"decision_key":i.decision_key,"venue_order_id":oid,"strategy":i.strategy,"market_slug":i.market_slug,"actual":result,"latency_ms":u.get("latency_ms"),"at":self.clock()}
            s["unresolved"]=None;s["reason"]=("Venue confirmed no fill" if result["qty"]==0 else "Venue confirmed partial fill" if result["qty"]<i.qty else "Venue confirmed full fill")
            if a.get("reconciliation_required"):s.update(enabled=False,ready=False)
        self.transaction(finish)

