"""Durable authenticated live control plane.

The owner alone may arm a healthy live worker.
Global transaction lock and failed-auth cooldown work across app replicas.
"""
import hmac,json,os,sqlite3,time
from .storage import Postgres
from .live_intents import SELECTABLE,EARLY_EXIT_MODELS

TABLE="luxury_live_control_v1"
DEFAULT="Consensus Scaled"
RUNTIME="luxury_live_runtime_v1"

def empty_runtime():
    return dict(boot=None,enabled=False,ready=False,heartbeat=0,reason="Waiting for live worker",accounts={},selected=None,unresolved=None,epoch=0)

def runtime(db):
    return json.loads(db.execute(f"SELECT payload FROM {RUNTIME} WHERE id=1").fetchone()[0])

def save_runtime(db,s):
    db.execute(f"UPDATE {RUNTIME} SET payload=? WHERE id=1",(json.dumps(s,allow_nan=False,separators=(",",":")),))

def public(s,now,configured):
    healthy=0<=now-s["heartbeat"]<=15
    last_copy=s.get("last_copy")
    # Older deployments already retained a confirmed terminal execution.
    # Expose only its status, not balance, order ID, account ID, price or quantity.
    if last_copy is None and s.get("last_order"):
        o=s["last_order"];last_copy={"at":o.get("at"),"strategy":o.get("strategy"),"action":o.get("action","BUY"),
            "status":"Venue confirmed execution" if o.get("actual",{}).get("qty",0)>0 else "Venue confirmed no fill"}
    return dict(selectable_models=list(SELECTABLE),sizing_policy="model-risk-live-balance",enabled=bool(s["enabled"] and healthy),execution_available=bool(configured and healthy and s["ready"] and not s["unresolved"]),reason=s["reason"] if healthy else "Waiting for live worker",last_disarm=s.get("last_disarm"),last_account_fault=s.get("last_account_fault"),last_copy=last_copy,live_position_state=("unverified" if s["unresolved"] or not healthy or not s["ready"] else "open" if any(a["positions"] for a in s["accounts"].values()) else "none"),unresolved=bool(s["unresolved"]),event_diagnostics=s.get("event_diagnostics",{}),timing=s.get("timing",{}) if healthy and configured else {})


class ControlError(Exception):
    def __init__(self,status,message):
        super().__init__(message);self.status=status

class Control:
    def __init__(self,path,pg=None,clock=time.time,env=None):
        self.path=path;self.pg=pg;self.clock=clock;self.env=os.environ if env is None else env
    def connect(self):
        if not self.pg:return sqlite3.connect(self.path,timeout=3,isolation_level=None)
        db=Postgres(self.pg,initialize=False,schema="horizon_six",connect_timeout=3)
        try:
            db.execute("SET lock_timeout TO 3000")
            db.execute("SET statement_timeout TO 4000")
            return db
        except Exception:db.close();raise
    def lock(self,db):
        db.execute("BEGIN" if self.pg else "BEGIN IMMEDIATE")
        if self.pg:db.execute("SELECT pg_advisory_xact_lock(1435521119,903)")
        # Existing tables do not require DDL on every market tick. Schema
        # creation is still serialized with the same cross-instance lock.
        def exists(table):
            if self.pg:return db.execute("SELECT to_regclass(?) IS NOT NULL",(table,)).fetchone()[0]
            return db.execute("SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",(table,)).fetchone()[0]
        if not exists(TABLE):
            db.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (id INTEGER PRIMARY KEY, selected TEXT NOT NULL, changed DOUBLE PRECISION NOT NULL, failures INTEGER NOT NULL, blocked_until DOUBLE PRECISION NOT NULL)")
        if not db.execute(f"SELECT 1 FROM {TABLE} WHERE id=1").fetchone():
            db.execute(f"INSERT INTO {TABLE} (id,selected,changed,failures,blocked_until) VALUES (1,?,0,0,0)",(DEFAULT,))
        if not exists(RUNTIME):
            db.execute(f"CREATE TABLE IF NOT EXISTS {RUNTIME} (id INTEGER PRIMARY KEY,payload TEXT NOT NULL)")
        if not db.execute(f"SELECT 1 FROM {RUNTIME} WHERE id=1").fetchone():
            db.execute(f"INSERT INTO {RUNTIME} (id,payload) VALUES (1,?)",(json.dumps(empty_runtime()),))
        # Retire a saved legacy selection without dropping positions, unresolved
        # execution reservations or historical account data. Never auto-arm.
        chosen=db.execute(f"SELECT selected FROM {TABLE} WHERE id=1").fetchone()[0]
        if chosen not in SELECTABLE:
            state=runtime(db)
            state.update(enabled=False,ready=False,epoch=state["epoch"]+1,event_floor=self.clock(),reason="Retired model; live runner OFF")
            for account in state["accounts"].values():account["pending"]=None
            save_runtime(db,state)
            db.execute(f"UPDATE {TABLE} SET selected=?,changed=? WHERE id=1",(DEFAULT,self.clock()))
    def configured(self):
        return len(self.env.get("LIVE_RUNNER_PASSCODE",""))>=12 and self.env.get("POLYMARKET_LIVE_TRADING")=="1"
    def read(self,db=None):
        own=db is None
        if own:db=self.connect()
        try:
            # One consistent read, no transaction/advisory writer lock.
            try:row=db.execute(f"SELECT c.selected,c.changed,r.payload FROM {TABLE} c LEFT JOIN {RUNTIME} r ON r.id=c.id WHERE c.id=1").fetchone()
            except Exception as ex:
                if getattr(ex,"sqlstate",None)=="42P01" or (isinstance(ex,sqlite3.OperationalError) and "no such table" in str(ex)):
                    row=None
                else:raise
            s=json.loads(row[2]) if row and row[2] else empty_runtime()
            if row and row[0] not in SELECTABLE:s.update(enabled=False,ready=False,reason="Retired model; live runner OFF")
            return {"selected":row[0] if row and row[0] in SELECTABLE else DEFAULT,"changed":row[1] if row else 0,
                    **public(s,self.clock(),self.configured()),
                    "owner_configured":len(self.env.get("LIVE_RUNNER_PASSCODE",""))>=12}
        finally:
            if own:db.close()
    def select(self,model,passcode,enabled=None):
        secret=self.env.get("LIVE_RUNNER_PASSCODE","")
        if len(secret)<12:raise ControlError(423,"Owner authentication not configured")
        if not isinstance(passcode,str) or len(passcode)>256:raise ControlError(400,"Invalid request")
        if enabled is not None and type(enabled) is not bool:raise ControlError(400,"Invalid toggle")
        if model not in SELECTABLE:raise ControlError(400,"Not an active model")
        db=self.connect()
        try:
            self.lock(db)
            row=db.execute(f"SELECT failures,blocked_until FROM {TABLE} WHERE id=1").fetchone()
            now=self.clock();failures,blocked=row[0],row[1]
            if blocked>now:
                db.execute("COMMIT");raise ControlError(429,"Try again later")
            if not hmac.compare_digest(secret.encode(),passcode.encode()):
                failures=(0 if blocked and blocked<=now else failures)+1
                cooldown=now+300 if failures>=5 else 0
                db.execute(f"UPDATE {TABLE} SET failures=?,blocked_until=? WHERE id=1",(failures,cooldown))
                db.execute("COMMIT");raise ControlError(403,"Owner authentication failed")
            s=runtime(db)
            # The fast rollover lane shares this lock and real account. Never arm both.
            if self.pg and (enabled is True or (s["enabled"] and enabled is not False)):
                if db.execute("SELECT to_regclass('momentum_forward.live_control') IS NOT NULL").fetchone()[0]:
                    row=db.execute("SELECT payload FROM momentum_forward.live_control WHERE id=1").fetchone()
                    other=json.loads(row[0]) if row else {}
                    if other.get("enabled") or other.get("position") or other.get("unresolved"):
                        db.execute("COMMIT");raise ControlError(423,"Momentum Carryover is armed or has unreconciled holdings")
            if enabled is True and not public(s,now,self.configured())["execution_available"]:
                db.execute("COMMIT");raise ControlError(423,"Live worker or execution interlock not ready")
            if s["unresolved"] and model!=s["selected"] and enabled is not False:
                db.execute("COMMIT");raise ControlError(423,"Unresolved live order")
            if enabled is not False and (enabled is True or s["enabled"]) and any(name in EARLY_EXIT_MODELS and name!=model and a["positions"] for name,a in s["accounts"].items()):
                db.execute("COMMIT");raise ControlError(423,"Keep following the model with an open live position until it exits or settles")
            if enabled is not None or model!=s["selected"]:
                s["epoch"]+=1;s["event_floor"]=now
            if enabled is not None:
                s["enabled"]=enabled
                s["reason"]="Armed · waiting for fresh paper decision" if enabled else "Live orders OFF by owner"
                if enabled:s.pop("last_disarm",None)
            if not s["enabled"]:
                for account in s["accounts"].values():account["pending"]=None
            save_runtime(db,s)
            db.execute(f"UPDATE {TABLE} SET selected=?,changed=?,failures=0,blocked_until=0 WHERE id=1",(model,now))
            db.execute("COMMIT")
            return {"selected":model,"changed":now,**public(s,now,self.configured()),"owner_configured":True}
        except ControlError:raise
        except Exception:
            try:db.execute("ROLLBACK")
            except Exception:pass
            raise
        finally:db.close()

