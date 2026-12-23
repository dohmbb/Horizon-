import sqlite3,json,time,math,statistics
from dataclasses import asdict
from datetime import datetime,timezone
from .feeds import Contract,Book,MARKET_SECONDS
from .model import feature_vector,entry_analysis,reentry_analysis,exit_analysis,sweep,sweep_details,affordable_buy,clip,PAPER_WINDOW_LOSS_CAP,PORTFOLIO_PENDING_RISK_CAP
from .calibration import calibrate_probability
from .candles import CANDLE_MAX_AGE
from .db_identity import fingerprint
from .performance import completed_streak
from .chart_history import recover_equity_history
from .swing import observe, swing_entry, swing_exit, MIN_STOP_DISTANCE, STOP_BUFFER, STOP_DISTANCE, MIN_REWARD
from . import v3,v4,v5_policy
VERSION="0.6.14"
WORKER_VERSION="0.6.14-hourly.8"
MIN_SKILL_CONFIDENCE_DAYS=20
FORECAST_VERSION="0.6.13"
SHADOW_VERSION="0.6.13-shadow-prior-hourly"
def encode(o):return json.dumps(o,separators=(",",":"),allow_nan=False)
class Engine:
    def __init__(self,path,postgres_url=None,initialize=True,market_duration=None,enable_swing=False,v3_policy=False,v4_policy=False,schema="horizon_one"):
        self.market_duration=market_duration
        self.v4_policy=bool(v4_policy and market_duration==3600)
        self.v3_policy=bool((v3_policy or self.v4_policy) and market_duration==3600)
        self.policy=v4 if self.v4_policy else v3
        self._profit_cache=None
        self.enable_swing=enable_swing and not self.v3_policy
        self.version=self.policy.VERSION if self.v3_policy else VERSION
        self.worker_version=self.policy.WORKER if self.v3_policy else WORKER_VERSION
        self.forecast_version=v3.FORECAST if self.v3_policy else FORECAST_VERSION
        self.shadow_version=v3.BASELINE if self.v3_policy else SHADOW_VERSION
        self.storage_fingerprint=fingerprint(postgres_url or path)
        if postgres_url:
            from .storage import Postgres
            self.db=Postgres(postgres_url,initialize=initialize,schema=schema)
        else:
            self.db=sqlite3.connect(path,timeout=15)
            self.db.row_factory=sqlite3.Row
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
        self.pending=False
        self.candle_snapshot=None
        if not initialize:return
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), data TEXT);
        CREATE TABLE IF NOT EXISTS ticks(id INTEGER PRIMARY KEY, ts REAL, slug TEXT, data TEXT);
        CREATE INDEX IF NOT EXISTS tick_ts ON ticks(ts);
        CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY,ts REAL,slug TEXT,action TEXT,reason TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY,ts REAL,slug TEXT,side TEXT,action TEXT,qty INTEGER,gross REAL,fee REAL,pnl REAL,reason TEXT);
        CREATE TABLE IF NOT EXISTS forecasts(slug TEXT, bucket INTEGER,ts REAL,p REAL,market REAL,raw REAL,outcome INTEGER,PRIMARY KEY(slug,bucket));
        CREATE TABLE IF NOT EXISTS model_forecasts(slug TEXT,bucket INTEGER,ts REAL,model_version TEXT,p REAL,market REAL,raw REAL,outcome INTEGER,PRIMARY KEY(slug,bucket,model_version));
        CREATE TABLE IF NOT EXISTS v3_shadow(slug TEXT,bucket INTEGER,side TEXT,ts REAL,data TEXT,outcome INTEGER,settled_ts REAL,PRIMARY KEY(slug,bucket,side));
        CREATE TABLE IF NOT EXISTS v3_baseline(version TEXT PRIMARY KEY,ts REAL,data TEXT);
        CREATE TABLE IF NOT EXISTS seasonal(bucket INTEGER PRIMARY KEY,n INTEGER,mean REAL);
        CREATE TABLE IF NOT EXISTS equity(ts REAL PRIMARY KEY,value REAL);
        CREATE TABLE IF NOT EXISTS equity_display(bucket INTEGER PRIMARY KEY,ts REAL NOT NULL,value REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS contracts(slug TEXT PRIMARY KEY,data TEXT,outcome INTEGER);
        CREATE TABLE IF NOT EXISTS order_events(id INTEGER PRIMARY KEY,ts REAL,slug TEXT,intent_id TEXT,event TEXT,data TEXT);
        CREATE INDEX IF NOT EXISTS order_events_intent ON order_events(intent_id);
        CREATE INDEX IF NOT EXISTS order_events_ts_slug ON order_events(ts,slug);
        CREATE INDEX IF NOT EXISTS trades_ts_slug ON trades(ts,slug);
        CREATE INDEX IF NOT EXISTS decisions_ts ON decisions(ts);
        CREATE INDEX IF NOT EXISTS decisions_slug_action_ts ON decisions(slug,action,ts);
        CREATE INDEX IF NOT EXISTS model_forecasts_bucket ON model_forecasts(model_version,bucket,ts);
        """)
        if postgres_url:
            self.db.execute("ALTER TABLE forecasts ADD COLUMN IF NOT EXISTS model_version TEXT NOT NULL DEFAULT 'legacy'")
        else:
            forecast_columns={r[1] for r in self.db.execute("PRAGMA table_info(forecasts)")}
            if "model_version" not in forecast_columns:
                self.db.execute("ALTER TABLE forecasts ADD COLUMN model_version TEXT NOT NULL DEFAULT 'legacy'")
        self.db.execute("INSERT OR IGNORE INTO state VALUES(1,?)",(encode(dict(cash=1000.,position=None,pending=None,peak=1000.,last_exit=0,last_tick=0,health="Starting",features=None,feeds={},equity=1000.,mark_stale=False)),))
        self.db.commit()
    encode_shadow=staticmethod(encode)
    def state(self):return json.loads(self.db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])
    def save(self,s):self.db.execute("UPDATE state SET data=? WHERE id=1",(encode(s),))
    def decision(self,t,c,action,reason,f=None):
        self.db.execute("INSERT INTO decisions(ts,slug,action,reason,data) VALUES(?,?,?,?,?)",(t,c.slug if c else "",action,reason,encode(f or {})))
    def order_event(self,t,pending,event,data=None):
        self.db.execute("INSERT INTO order_events(ts,slug,intent_id,event,data) VALUES(?,?,?,?,?)",(t,pending["slug"],pending.get("id",str(pending["ts"])),event,encode({"intent":pending,**(data or {})})))
    def trade(self,t,c,side,action,n,g,f,pnl,reason):
        self.db.execute("INSERT INTO trades(ts,slug,side,action,qty,gross,fee,pnl,reason) VALUES(?,?,?,?,?,?,?,?,?)",(t,c.slug,side,action,n,g,f,pnl,reason))
    def history(self,t):
        # Transfer only scalar prices; depth snapshots can be very large.
        expr=("json_extract(data, '$.spot')" if isinstance(self.db,sqlite3.Connection)
              else "(CAST(data AS jsonb)->>'spot')::double precision")
        rows=self.db.execute(f"SELECT ts,{expr} FROM ticks WHERE ts>=? AND ts<? ORDER BY ts",(t-1800,t))
        return [(r[0],r[1]) for r in rows if isinstance(r[1],(int,float)) and math.isfinite(r[1]) and r[1]>0]
    def contract_by_slug(self,slug):
        row=self.db.execute("SELECT data FROM contracts WHERE slug=?",(slug,)).fetchone()
        return Contract(**json.loads(row[0])) if row else None
    def pending_exposure(self,s):
        return sum(p["cost"] for p in s.get("awaiting_settlement",{}).values())
    def mark_equity(self,s,liquidation=None):
        # Unsettled payouts are unknown, not zero outcomes and not spendable.
        # Report a conservative equity lower bound until the official payout.
        s["position_liquidation"]=liquidation if s.get("position") else None
        s["mark_stale"]=bool(s.get("position") and liquidation is None)
        s["pending_settlement_cost"]=self.pending_exposure(s)
        s["pending_settlement_count"]=len(s.get("awaiting_settlement",{}))
        s["equity"]=s["cash"]+(liquidation if liquidation is not None else 0)
        if not s["mark_stale"] and not s["pending_settlement_count"]:
            s["peak"]=max(s["peak"],s["equity"])
    def record_display_equity(self,s,t):
        # Presentation only: keep the last complete mark per minute. Never
        # substitute cash for an unknown liquidation or pending payout.
        # The original equity series and all risk/sizing state stay untouched.
        if s.get("mark_stale") or s.get("pending_settlement_count"):
            return
        self.db.execute("""INSERT INTO equity_display(bucket,ts,value) VALUES(?,?,?)
            ON CONFLICT(bucket) DO UPDATE SET ts=excluded.ts,value=excluded.value
            WHERE excluded.ts>=equity_display.ts""",(int(t//60),t,s["equity"]))
    def record_settlement(self,c,outcome,t):
        if outcome not in (0,1) or t<c.end: raise ValueError("Invalid settlement")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            s=self.state(); row=self.db.execute("SELECT outcome FROM contracts WHERE slug=?",(c.slug,)).fetchone()
            if row and row[0] is not None:
                if row[0]!=outcome: raise ValueError("Conflicting settlement")
                return
            self.db.execute("INSERT OR REPLACE INTO contracts VALUES(?,?,?)",(c.slug,encode(asdict(c)),outcome))
            self.db.execute("UPDATE forecasts SET outcome=? WHERE slug=?",(outcome,c.slug))
            self.db.execute("UPDATE model_forecasts SET outcome=? WHERE slug=?",(outcome,c.slug))
            if self.v3_policy:
                for row in self.db.execute("SELECT bucket,side,data FROM v3_shadow WHERE slug=? AND outcome IS NULL",(c.slug,)).fetchall():
                    d=json.loads(row[2])
                    if s.get("v3_shadow",{}).get("slug")==c.slug:
                        d=next((item for item in s["v3_shadow"]["items"] if item["ts"]==d["ts"] and item["side"]==row[1]),d).copy()
                    if d.get("fill_status")=="pending":d["fill_status"]="missed"
                    d["settlement_pnl"]=(d["qty"]*int((row[1]=="UP")==bool(outcome))-d["cost"]) if d.get("fill_status")=="filled" else None
                    self.db.execute("UPDATE v3_shadow SET data=?,outcome=?,settled_ts=? WHERE slug=? AND bucket=? AND side=?",(encode(d),outcome,t,c.slug,row[0],row[1]))
            self.decision(t,c,"SETTLEMENT","Official settlement",{"outcome":outcome})
            active=s["position"]
            is_active=bool(active and active["slug"]==c.slug)
            p=active if is_active else s.get("awaiting_settlement",{}).get(c.slug)
            if p:
                gross=p["qty"]*(outcome if p["side"]=="UP" else 1-outcome)
                s["cash"]+=gross
                self.trade(t,c,p["side"],"SETTLE",p["qty"],gross,0,gross-p["cost"],"Swing: official settlement" if p.get("strategy")=="swing" else "Official settlement")
                if is_active:
                    s["position"]=None;s["last_exit"]=t
                else:s["awaiting_settlement"].pop(c.slug)
                # Preserve a separately marked active position when a previous
                # window pays out, and never credit the same settlement twice.
                self.mark_equity(s,s.get("position_liquidation") if s.get("position") else None)
                self.db.execute("INSERT OR REPLACE INTO equity VALUES(?,?)",(t,s["equity"]))
                self.record_display_equity(s,t)
            if s["pending"] and s["pending"]["slug"]==c.slug:
                self.order_event(t,s["pending"],"CANCEL",{"reason":"Contract settled"});s["pending"]=None
            self.save(s)
    def unsettled(self,t):
        return [Contract(**json.loads(r[0])) for r in self.db.execute("SELECT data FROM contracts WHERE outcome IS NULL") if json.loads(r[0])["end"]<=t]
    def execution_book(self,s,c,pm):
        # A single simulated trader must not repeatedly consume the same visible
        # price-level capacity. Only a larger displayed quantity increases the
        # remaining allowance; retain consumption through unchanged updates.
        if s.get("liquidity_slug")!=c.slug:
            s["liquidity_slug"]=c.slug;s["consumed"]={"bids":{},"asks":{}}
        used=s.get("consumed",{"bids":{},"asks":{}})
        def side(rows,name):
            return [(p,remaining) for p,q in rows if (remaining:=max(0,q-4*used[name].get(str(p),0)))>=4]
        return Book(side(pm.bids,"bids"),side(pm.asks,"asks"),pm.received,pm.latency,pm.exchange_ts,pm.source,pm.cache_age)
    def consume(self,s,side,action,legs):
        name="asks" if (side=="UP" and action=="BUY") or (side=="DOWN" and action=="SELL") else "bids"
        used=s["consumed"][name]
        for leg in legs:
            p=leg["price"] if side=="UP" else round(1-leg["price"],8)
            key=str(p);used[key]=used.get(key,0)+leg["qty"]
    def window_exit_memory(self,s,c):
        """Recover real exit context from the ledger once per window, including on upgrade."""
        if s.get("exit_memory_slug")==c.slug and s.get("exit_memory_policy")=="loss-v2":return
        s["exit_memory_slug"]=c.slug;s["exit_memory_policy"]="loss-v2";s["exit_memory"]={};s["reversal_confirmation"]=None
        rows=self.db.execute("""SELECT t.ts,t.side,t.qty,t.gross,t.fee,t.reason,d.data,t.pnl,
            (SELECT b.data FROM decisions b WHERE b.slug=t.slug AND b.action='BUY' AND b.ts<t.ts ORDER BY b.ts DESC LIMIT 1)
            FROM trades t LEFT JOIN decisions d ON d.ts=t.ts AND d.slug=t.slug AND d.action='SELL'
            WHERE t.slug=? AND t.action='SELL' ORDER BY t.id""",(c.slug,))
        for row in rows:
            if not row[2]:continue
            f=json.loads(row[6]) if row[6] else {}
            # Older trades without a recorded forecast cannot prove improvement;
            # no fabricated probability is used.
            if "p_up" not in f:continue
            entry_f=json.loads(row[8]) if row[8] else {}
            entry_p=entry_f.get("p_up")
            if entry_p is not None and row[1]=="DOWN":entry_p=1-entry_p
            self.remember_exit(s,c,row[0],row[1],row[2],row[3],row[4],row[5],f,pnl=row[7],entry_p=entry_p)
    def remember_exit(self,s,c,t,side,n,g,fee,reason,f,*,pnl=None,entry_p=None):
        def directional(key):
            p=f.get(key)
            return None if p is None else p if side=="UP" else 1-p
        s["exit_memory_slug"]=c.slug
        previous=s.setdefault("exit_memory",{}).get(side,{})
        s["exit_memory_policy"]="loss-v2"
        s["exit_memory"][side]=dict(ts=t,side=side,net_sale=(g-fee)/n,
            pnl=pnl,basis=None if pnl is None else (g-fee-pnl)/n,entry_probability=entry_p,
            loss_count=previous.get("loss_count",0)+int(pnl is not None and pnl<0),
            probability=directional("p_up"),raw=directional("raw"),market=directional("market"),
            adverse="deterioration" in reason,reason=reason)
        s["reversal_confirmation"]=None
    def profitability(self,s,t):
        # A decision can only see trades finalized strictly before its tick.
        # Recompute rolling windows each decision; cache immutable fill metadata
        # only until a new ledger ID or paper epoch appears.
        epoch=s.get("paper_epoch_start") or 0
        row=self.db.execute("SELECT COUNT(*),MAX(id) FROM trades WHERE ts>=? AND ts<?",(epoch,t)).fetchone()
        key=(epoch,row[0],row[1])
        if self._profit_cache is None or self._profit_cache[0]!=key:
            records=[dict(r) for r in self.db.execute("SELECT * FROM trades WHERE ts>=? AND ts<? ORDER BY ts,id",(epoch,t))]
            entries={}
            for r in self.db.execute("""SELECT o.ts,o.slug,o.data FROM order_events o
               WHERE o.ts>=? AND o.ts<? AND o.event IN ('FILLED','PARTIAL')
               AND EXISTS (SELECT 1 FROM trades x WHERE x.ts=o.ts AND x.slug=o.slug AND x.action='BUY')""",(epoch,t)):
                try:
                    x=json.loads(r[2]);intent=x.get("intent",{});f=x.get("forecast",{})
                    if intent.get("action")!="BUY":continue
                    entries[(r[0],r[1],intent.get("side"))]=(x.get("version") or intent.get("version"),f)
                except (ValueError,TypeError):continue
            for r in records:
                if r["action"]!="BUY":continue
                version,f=entries.get((r["ts"],r["slug"],r["side"]),(None,{}))
                p=f.get("p_up");r["version"]=version
                r["probability"]=(p if r["side"]=="UP" else 1-p) if v4.finite(p) else None
                price=(r["gross"]+r["fee"])/r["qty"] if all(v4.finite(r[k]) for k in ("gross","fee","qty")) and r["qty"]>0 else None
                r["cohort"]=v4.cohort(f,r["side"],price) if f else {}
            self._profit_cache=(key,records)
        return v4.summarize(self._profit_cache[1],t)

    def forecast_selection_scores(self,t):
        # One equal-weight score per completed contract, even if some windows
        # have more recorded forecast buckets. Official arrival must predate
        # the decision; labels backfilled later are not visible in replay.
        return self.db.execute("""SELECT AVG((m.p-m.outcome)*(m.p-m.outcome)),
            AVG((m.market-m.outcome)*(m.market-m.outcome)),
            AVG(CASE WHEN m.p=0.5 THEN 0.5 WHEN (m.p>0.5 AND m.outcome=1) OR (m.p<0.5 AND m.outcome=0) THEN 1.0 ELSE 0.0 END),
            AVG(CASE WHEN m.market=0.5 THEN 0.5 WHEN (m.market>0.5 AND m.outcome=1) OR (m.market<0.5 AND m.outcome=0) THEN 1.0 ELSE 0.0 END)
            FROM model_forecasts m WHERE m.model_version=? AND m.outcome IS NOT NULL AND m.ts<?
            AND EXISTS (SELECT 1 FROM decisions d WHERE d.slug=m.slug AND d.action='SETTLEMENT' AND d.ts<?)
            GROUP BY m.slug ORDER BY MAX(m.ts) DESC,m.slug LIMIT 50""",(v3.FORECAST,t,t)).fetchall()

    def coherent_entry(self,s,t,c,f,book):
        e,diags=(self.policy.entry(f,book,s["cash"],s["equity"],s.get("position")) if self.v3_policy else entry_analysis(f,book,s["cash"],s["equity"]))
        f["settlement_entry_diagnostics"]=diags
        if not self.enable_swing:
            f["swing_entry_diagnostics"]={side:{"reason":"Disabled: settlement-only paper mode"} for side in ("UP","DOWN")}
        if self.enable_swing and not e and f.get("contract_seconds")==3600 and s.get("swing_slug")==c.slug:
            e,swing_diags=swing_entry(f,book,s.get("swing_history",[]),s["cash"],s["equity"],t)
            f["swing_entry_diagnostics"]=swing_diags
            if e:diags=swing_diags
        f["entry_diagnostics"]=diags
        strategy=diags[e[1]].get("strategy","settlement") if e else None
        if not e:
            s["entry_confirmation"]=None
            s["reversal_confirmation"]=None
            return None,None
        ok,reason,confirmation,info=reentry_analysis(f,book,e,diags,s.get("exit_memory",{}),t,s.get("reversal_confirmation"))
        s["reversal_confirmation"]=confirmation
        f["reentry_diagnostics"]=info
        # A re-entry or reversal confirmation may run alongside entry
        # persistence, not serially. Hard rejection still resets both.
        confirming_reentry=not ok and confirmation is not None and reason in (
            "Re-entry awaiting sustained recovery after loss",
            "Reversal awaiting distinct confirming market observations")
        if not ok and not confirming_reentry:
            s["entry_confirmation"]=None
            diags[e[1]]["reason"]=reason
            return None,reason
        # Hourly entries require sustained distinct exchange events, not
        # repeated polling of an unchanged quote. Revalidate at fill too.
        if self.market_duration==3600 and c.end-c.start==3600:
            event=book.exchange_ts
            prior=s.get("entry_confirmation") or {}
            target=(5. if strategy=="swing" else 8. if e[0]>=.06 else 15.)
            if self.v3_policy:
                target,waiting=v3.confirmation(f,diags[e[1]],e[0],prior.get("edge") if prior.get("slug")==c.slug and prior.get("side")==e[1] else None)
                f["opportunity_decay"]=waiting
            if (event is None or prior.get("slug")!=c.slug or prior.get("side")!=e[1]
                or prior.get("strategy")!=strategy or prior.get("version")!=self.worker_version or not 0<=t-prior.get("last",-1)<=8
                or prior.get("event") is None or event<prior["event"]):
                prior=dict(slug=c.slug,side=e[1],strategy=strategy,version=self.worker_version,first=t,last=t,first_event=event,event=event)
            elif event>prior["event"]:
                prior={**prior,"last":t,"event":event}
            prior["edge"]=e[0]
            s["entry_confirmation"]=prior
            elapsed=0. if event is None or prior["first_event"] is None else min(prior["last"]-prior["first"],prior["event"]-prior["first_event"])
            f["entry_confirmation_seconds"]=elapsed
            f["entry_confirmation_target_seconds"]=target
            # A continuously qualifying side which already met persistence
            # must not restart merely because its edge falls from >=6% to <6%.
            # Current candidate, budget and limits are still checked at fill.
            if elapsed>=target:prior["confirmed"]=True
            f["entry_confirmation_ready"]=bool(prior.get("confirmed"))
            if not ok:return None,reason
            if not prior.get("confirmed"):
                return None,"Waiting for sustained hourly entry signal"
        if not ok:return None,reason
        return e,None
    def step(self,t,c,books,errors=None,worker_id=None,candle_snapshot=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            s=self.state()
            if t<=s["last_tick"]:return
            if self.v3_policy and s.get("v3_baseline_saved")!=self.version:
                self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)",(self.version,t,encode(s)))
                s["v3_baseline_saved"]=self.version
            s["last_tick"]=t;s["worker_version"]=self.worker_version;s["worker_id"]=worker_id;s["features"]=None;s["contract"]=asdict(c) if c else None
            s["feeds"]={k:dict(age=max(0,t-b.received),exchange_age=None if b.exchange_ts is None else t-b.exchange_ts,source=b.source,cache_age=b.cache_age,latency=b.latency,valid=b.fresh(t),mid=b.mid if b.valid() else None) for k,b in books.items()}
            s["errors"]=errors or {}
            spot_candidates={k:b for k,b in books.items() if k in ("Coinbase","Kraken","Bitstamp") and b.fresh(t)}
            # A lagging third feed must not veto an otherwise aligned independent pair.
            groups=[{k:b for k,b in spot_candidates.items() if newest.received-2<=b.received<=newest.received} for newest in spot_candidates.values()]
            aligned=max(groups,key=lambda g:(len(g),min((b.received for b in g.values()),default=0)),default={})
            spots=list(aligned.values())
            spot=statistics.median(b.mid for b in spots) if len(spots)>=2 else None
            hist=self.history(t)
            tick=dict(version=self.version,spot=spot,books={k:asdict(b) for k,b in books.items()},errors=errors or {})
            # After a worker restart restore the last actually observed snapshot,
            # if still fresh, so replay and production have the same information.
            if (self.candle_snapshot is None and s.get("last_candle_tick") is not None
                and 0<=t-s.get("last_candle_receipt",0)<=CANDLE_MAX_AGE):
                prior=self.db.execute("SELECT data FROM ticks WHERE ts=?",(s["last_candle_tick"],)).fetchone()
                if prior:self.candle_snapshot=json.loads(prior[0]).get("candle_snapshot")
            if candle_snapshot is not None and 0<=candle_snapshot.get("received",float("inf"))<=t:
                if self.candle_snapshot is None or candle_snapshot["received"]>=self.candle_snapshot["received"]:
                    self.candle_snapshot=candle_snapshot
            if self.candle_snapshot is not None and s.get("last_candle_receipt")!=self.candle_snapshot["received"]:
                # Record each arrival once; replay can reconstruct identical past-only context.
                tick["candle_snapshot"]=self.candle_snapshot
                s["last_candle_receipt"]=self.candle_snapshot["received"]
                s["last_candle_tick"]=t
            self.db.execute("INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",(t,c.slug if c else "",encode(tick)))
            p=s["position"]
            if p:
                held=self.contract_by_slug(p["slug"])
                if held and held.end<=t:
                    s.setdefault("awaiting_settlement",{})[p["slug"]]=p
                    s["position"]=None;p=None
            pm=books.get("Polymarket US"); valid_pm=bool(c and pm and pm.fresh(t) and c.start<=t<c.end and pm.exchange_ts is not None and (pm.source!="rest" or pm.cache_age is not None))
            if valid_pm and s.get("last_pm_slug")==c.slug and pm.exchange_ts<s.get("last_pm_ts",0):
                valid_pm=False
                s["errors"]["Polymarket US"]="Regressed transaction timestamp"
            if valid_pm:
                s["last_pm_slug"]=c.slug;s["last_pm_ts"]=pm.exchange_ts
                executable=self.execution_book(s,c,pm)
            else:executable=None
            if c:self.db.execute("INSERT OR IGNORE INTO contracts VALUES(?,?,NULL)",(c.slug,encode(asdict(c))))
            # Mark to conservative executable liquidation only; an expired or stale book never creates an exit.
            self.mark_equity(s)
            if p and valid_pm and p["slug"]==c.slug:
                b=executable if p["side"]=="UP" else executable.opposite()
                n,g,f=sweep(b.bids,p["qty"])
                if n==p["qty"]:
                    self.mark_equity(s,g-f)
                    p["peak_net"]=max(p.get("peak_net",0.),(g-f)/n)
            
            def finish(reason,action="WAIT"):
                s["health"]=reason;self.pending=bool(s["pending"])
                if not s["features"] or (action=="WAIT" and reason not in ("Waiting for sustained hourly entry signal","Pending distinct next-book execution","Re-entry awaiting sustained recovery after loss","Reversal awaiting distinct confirming market observations")) or action in ("BUY","SELL","CANCEL","HOLD","SELL_INTENT"):s["entry_confirmation"]=None
                if not s["mark_stale"] and not s.get("pending_settlement_count"):s["peak"]=max(s["peak"],s["equity"])
                self.db.execute("INSERT INTO equity VALUES(?,?)",(t,s["equity"]))
                self.record_display_equity(s,t)
                if self.v3_policy and c and s.get("v3_shadow",{}).get("slug")==c.slug:
                    for item in s["v3_shadow"]["items"][-2:]:
                        if item["ts"]==t:
                            item.update(actual_action=action,actual_reason=reason,confirmation=(s["features"] or {}).get("entry_confirmation_seconds"))
                            self.db.execute("UPDATE v3_shadow SET data=? WHERE slug=? AND ts=? AND side=? AND outcome IS NULL",(encode(item),c.slug,t,item["side"]))
                self.decision(t,c,action,reason,s["features"]);self.save(s)
            pending=s["pending"]
            if pending and not self.enable_swing and pending.get("action")=="BUY" and pending.get("strategy")=="swing":
                self.order_event(t,pending,"CANCEL",{"reason":"Swing entries disabled; no new swing exposure"})
                s["pending"]=None;pending=None
            if pending and pending.get("version")!=self.version:
                self.order_event(t,pending,"CANCEL",{"reason":"Strategy version changed; re-evaluate fresh snapshot"})
                s["pending"]=None;pending=None
            if pending and (not c or pending["slug"]!=c.slug or t-pending["ts"]>15):
                self.order_event(t,pending,"CANCEL",{"reason":"Intent expired or window changed"})
                s["pending"]=None; pending=None
            if not c:
                s["reversal_confirmation"]=None
                if p:
                    p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish("Waiting for verified BTC contract")
            self.window_exit_memory(s,c)
            if self.market_duration and c.end-c.start!=self.market_duration and not (p and p["slug"]==c.slug):return finish("Waiting for verified configured contract; no "+("hourly" if self.market_duration==900 else "15-minute")+" entries")
            if not valid_pm:
                s["reversal_confirmation"]=None
                if p:
                    p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish("Waiting for fresh Polymarket execution book")
            if spot is None:
                s["reversal_confirmation"]=None
                if p:
                    p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish("Waiting for two time-aligned fresh spot books")
            if p and p["slug"]!=c.slug:
                p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish("Waiting for official prior-window settlement")
            if (max(b.mid for b in spots)-min(b.mid for b in spots))/spot>.003:
                s["reversal_confirmation"]=None
                if p:
                    p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish("Cross-venue basis disagreement")
            if self.enable_swing:observe(s,c.slug,t,pm,spot)
            bucket=__import__("datetime").datetime.fromtimestamp(t,__import__("datetime").timezone.utc)
            key=bucket.weekday()*24+bucket.hour
            season=self.db.execute("SELECT mean,n FROM seasonal WHERE bucket=?",(key,)).fetchone()
            try:f=feature_vector(hist,{**aligned,"Polymarket US":pm},c,t,season,self.candle_snapshot)
            except ValueError as e:
                s["reversal_confirmation"]=None
                if p:
                    p.pop("risk_confirmation",None);p.pop("value_exit_state",None)
                return finish(str(e))
            # Learn realized variance from the immediately preceding return, never from a future label.
            if hist and 0<t-hist[-1][0]<=15:
                v=math.log(spot/hist[-1][1])**2/(t-hist[-1][0])
                self.db.execute("INSERT INTO seasonal VALUES(?,1,?) ON CONFLICT(bucket) DO UPDATE SET mean=(seasonal.mean*seasonal.n+excluded.mean)/(seasonal.n+1),n=seasonal.n+1",(key,v))
            # Use only prior labels for skill gating and calibration.
            fb=int((c.end-t)//(120 if c.end-c.start==900 else 300))
            past_rows=self.db.execute("SELECT p,market,raw,outcome,ts FROM model_forecasts WHERE bucket=? AND model_version=? AND outcome IS NOT NULL AND ts<?"+(" AND EXISTS (SELECT 1 FROM decisions d WHERE d.slug=model_forecasts.slug AND d.action='SETTLEMENT' AND d.ts<?)" if self.v3_policy else "")+" ORDER BY ts",(fb,self.forecast_version,t,t) if self.v3_policy else (fb,FORECAST_VERSION,t)).fetchall() if (not self.market_duration or c.end-c.start==self.market_duration) else []
            f["historical_samples"]=len(past_rows)
            daily_skill={}
            if past_rows:
                model_brier=statistics.mean((row[0]-row[3])**2 for row in past_rows)
                market_brier=statistics.mean((row[1]-row[3])**2 for row in past_rows)
                f["historical_skill"]=(market_brier-model_brier)/max(.01,market_brier)
                for row in past_rows:
                    day=datetime.fromtimestamp(row[4],timezone.utc).date().isoformat()
                    daily_skill.setdefault(day,[]).append((row[1]-row[3])**2-(row[0]-row[3])**2)
            daily_differences=[statistics.mean(values) for values in daily_skill.values()]
            f["historical_skill_days"]=len(daily_differences)
            if len(daily_differences)>=MIN_SKILL_CONFIDENCE_DAYS:
                average=statistics.mean(daily_differences)
                standard_error=statistics.stdev(daily_differences)/math.sqrt(len(daily_differences))
                f["historical_skill_lcb"]=(average-1.645*standard_error)/max(.01,market_brier)
            calibration_rows=[(row[2],row[1],row[3],row[4],row[0]) for row in past_rows]
            calibrated,calibration=calibrate_probability(f["raw"],f["market"],calibration_rows)
            f["calibration"]=calibration
            if self.v3_policy:v3.anchor(f)
            if calibrated is not None:
                f["cold_start_p_up"]=f["p_up"]
                f["p_up"]=calibrated
            if self.v4_policy:
                v4.select_forecast(f,self.forecast_selection_scores(t))
            # Keep the cold-start forecast visible even after validated calibration.
            f["settlement_reference"]="External spot proxy; scored against official settled outcomes"
            if not p or self.v3_policy:
                realized_loss=self.db.execute("SELECT COALESCE(SUM(-pnl),0) FROM trades WHERE slug=? AND pnl<0",(c.slug,)).fetchone()[0]
                f["window_realized_losses"]=float(realized_loss)
                f["window_risk_remaining"]=max(0.,s["equity"]*PAPER_WINDOW_LOSS_CAP-f["window_realized_losses"]-(p["cost"] if p else 0))
                locked=self.pending_exposure(s)
                f["portfolio_risk_remaining"]=max(0.,(s["equity"]+locked)*PORTFOLIO_PENDING_RISK_CAP-locked-(p["cost"] if p else 0))
            if self.v4_policy:
                profit=self.profitability(s,t)
                s["profitability_summary"]=profit
                # Compact sizing input; detailed cohorts retained separately in state.
                f["profitability"]={k:profit[k] for k in ("windows","sides","realized","open_or_unmatched_realized")}
                keep=("count","net_per_risk","net_pnl","risk","avg_win","avg_loss","expectancy","profit_factor")
                f["profitability"]["windows"]={k:{j:profit["windows"][k][j] for j in keep} for k in ("last20","24h","last100")}
                f["profitability"]["sides"]={k:{j:m[j] for j in ("count","net_per_risk")} for k,m in profit["sides"].items()}
            s["features"]=f
            if self.v3_policy:
                _,shadow_d=self.policy.entry(f,executable,s["cash"],s["equity"],p)
                v3.shadow_update(self,s,t,c,f,executable,shadow_d)
            # One forecast per 2-minute 15m horizon bucket (5-minute legacy); no repeated snapshot weighting.
            fb=int((c.end-t)//(120 if c.end-c.start==900 else 300))
            if t<c.end-60 and (not self.market_duration or c.end-c.start==self.market_duration):
                self.db.execute("INSERT OR IGNORE INTO forecasts(slug,bucket,ts,p,market,raw,outcome,model_version) VALUES(?,?,?,?,?,?,NULL,?)",(c.slug,fb,t,f["p_up"],f["market"],f["raw"],self.forecast_version))
                self.db.execute("INSERT OR IGNORE INTO model_forecasts VALUES(?,?,?,?,?,?,?,NULL)",(c.slug,fb,t,self.forecast_version,f.get("candidate_probability",f["p_up"]),f["market"],f["raw"]))
                if self.v4_policy:
                    self.db.execute("INSERT OR IGNORE INTO model_forecasts VALUES(?,?,?,?,?,?,?,NULL)",
                        (c.slug,fb,t,v4.EXECUTION_FORECAST,f["p_up"],f["market"],f["raw"]))
                if "baseline_probability" in f:
                    prior_hourly=f.get("previous_hourly_probability")
                    shadow_p=f["v3_prior_probability"] if self.v3_policy else f["baseline_probability"] if prior_hourly is None else prior_hourly
                    shadow_raw=f["baseline_raw"] if prior_hourly is None else f["raw"]
                    self.db.execute("INSERT OR IGNORE INTO model_forecasts VALUES(?,?,?,?,?,?,?,NULL)",
                        (c.slug,fb,t,self.shadow_version,shadow_p,f["market"],shadow_raw))
            if pending:
                # Strictly later observation after intent; no retrospective fill at signal quote.
                if t<=pending["ts"] or pm.received<=pending["book_ts"] or (pending.get("exchange_ts") is not None and (pm.exchange_ts is None or pm.exchange_ts<=pending["exchange_ts"])):return finish("Pending distinct next-book execution")
                s["pending"]=None
                b=executable if pending["side"]=="UP" else executable.opposite()
                evidence={"book":asdict(b),"raw_book":asdict(pm),"forecast":f,"execution_ts":t,"version":self.version}
                def cancel(reason):
                    self.order_event(t,pending,"CANCEL",{"reason":reason,**evidence})
                    return finish(reason,"CANCEL")
                if pending["action"]=="BUY" and (not p or self.v3_policy and pending["side"]==p["side"]) and t<c.end-60:
                    # Revalidate edge and quantity on execution snapshot.
                    if s["equity"]<.85*s["peak"]:return cancel("Buy cancelled: drawdown protection")
                    if p and self.v3_policy:
                        exit_qty,_,_,exit_d=self.policy.exit(f,executable,p,t)
                        if exit_qty or exit_d.get("liquidation_advantage",0)>=v3.FLOOR:return cancel("Buy cancelled: exit has priority")
                    e,block=self.coherent_entry(s,t,c,f,executable)
                    diagnostics=f["entry_diagnostics"]
                    if not e or e[1]!=pending["side"] or diagnostics[e[1]].get("strategy","settlement")!=pending.get("strategy","settlement"):return cancel("Buy cancelled: "+(block or "edge or strategy changed"))
                    n,g,fees,legs=affordable_buy(b.asks,min(e[2],pending["qty"]),
                        min(s["cash"],diagnostics[e[1]]["budget"]),e[3],diagnostics[e[1]]["required_edge"],
                        limit=pending["limit"])
                    if n and pending.get("strategy")=="swing":
                        # Validate actual rounded fill and executable liquidation, not just planned lot.
                        m,v,h=sweep(b.bids,n)
                        stop=max(MIN_STOP_DISTANCE,(g+fees-v+h)/n+STOP_BUFFER)
                        target=min(e[3],pending["swing_target_net"])
                        if m!=n or stop>STOP_DISTANCE or target-(g+fees)/n<max(MIN_REWARD,stop):
                            return cancel("Swing buy cancelled: actual fill reward/risk or exit depth")
                        diagnostics[e[1]]["stop_distance"]=stop
                    if n:
                        # Smaller/partial fills can have different rounded fees.
                        # Recheck coherence using the actual all-in execution price.
                        ok,block,_,info=reentry_analysis(f,executable,e,diagnostics,s.get("exit_memory",{}),t,s.get("reversal_confirmation"),actual_cost=(g+fees)/n)
                        f["reentry_diagnostics"]=info
                        if not ok:return cancel("Buy cancelled: "+block)
                        s["reversal_confirmation"]=None
                        s["cash"]-=g+fees;new_position=dict(slug=c.slug,side=e[1],qty=n,cost=g+fees,opened=t,
                            strategy=pending.get("strategy","settlement"),entry_model_version=self.version,entry_probability=f["p_up"] if e[1]=="UP" else 1-f["p_up"],
                            entry_market_probability=f["market"] if e[1]=="UP" else 1-f["market"],
                            entry_edge=diagnostics[e[1]]["probability"]-(g+fees)/n)
                        if p:
                            new_position.update(qty=p["qty"]+n,cost=p["cost"]+g+fees,opened=p["opened"])
                        s["position"]=new_position
                        if pending.get("strategy")=="swing":
                            s["position"]["swing_target_net"]=min(e[3],pending["swing_target_net"])
                            s["position"]["swing_stop_distance"]=diagnostics[e[1]]["stop_distance"]
                        self.consume(s,e[1],"BUY",legs)
                        self.trade(t,c,e[1],"BUY",n,g,fees,None,"Swing: later-book fill" if pending.get("strategy")=="swing" else "Later-book fill")
                        self.order_event(t,pending,"FILLED" if n==pending["qty"] else "PARTIAL",{"qty":n,"gross":g,"fee":fees,"legs":legs,**evidence})
                        rb=self.execution_book(s,c,pm)
                        rb=rb if e[1]=="UP" else rb.opposite()
                        total=s["position"]["qty"];k,vg,vf=sweep(rb.bids,total)
                        self.mark_equity(s,vg-vf if k==total else None)
                        return finish("Paper buy filled","BUY")
                    return cancel("Buy cancelled: depth or limit")
                elif pending["action"]=="SELL" and p:
                    qty,reason,required,diagnostics=(swing_exit if p.get("strategy")=="swing" else self.policy.exit if self.v3_policy else exit_analysis)(f,executable,p,t)
                    f["exit_diagnostics"]=diagnostics
                    p["risk_confirmation"]=diagnostics.get("risk_confirmation");p["value_exit_state"]=diagnostics.get("value_exit_state")
                    if qty:
                        n,g,fees,legs=sweep_details(b.bids,min(qty,pending["qty"],p["qty"]),limit=pending["limit"],side="SELL")
                        if n and (g-fees)/n+1e-12>=max(pending["limit"],required):
                            allocated=p["cost"]*n/p["qty"];s["cash"]+=g-fees
                            self.consume(s,p["side"],"SELL",legs)
                            self.trade(t,c,p["side"],"SELL",n,g,fees,g-fees-allocated,reason)
                            self.order_event(t,pending,"FILLED" if n==pending["qty"] else "PARTIAL",{"qty":n,"gross":g,"fee":fees,"legs":legs,"pnl":g-fees-allocated,**evidence})
                            self.remember_exit(s,c,t,p["side"],n,g,fees,reason,f,pnl=g-fees-allocated,entry_p=p.get("entry_probability"))
                            p["cost"]-=allocated;p["qty"]-=n
                            if not p["qty"]:s["position"]=None;s["last_exit"]=t;self.mark_equity(s)
                            else:
                                remaining=self.execution_book(s,c,pm)
                                rb=remaining if p["side"]=="UP" else remaining.opposite()
                                rn,rg,rf=sweep(rb.bids,p["qty"])
                                self.mark_equity(s,rg-rf if rn==p["qty"] else None)
                            return finish("Paper sell filled","SELL")
                    return cancel("Sell cancelled: continuation value or limit")
                return cancel("Pending intent invalidated")
            if p:
                n,reason,required,diagnostics=(swing_exit if p.get("strategy")=="swing" else self.policy.exit if self.v3_policy else exit_analysis)(f,executable,p,t)
                f["exit_diagnostics"]=diagnostics
                p["risk_confirmation"]=diagnostics.get("risk_confirmation");p["value_exit_state"]=diagnostics.get("value_exit_state")
                if n and t-p["opened"]>=10:
                    b=executable if p["side"]=="UP" else executable.opposite()
                    s["pending"]=dict(version=self.version,action="SELL",slug=c.slug,side=p["side"],qty=n,ts=t,book_ts=pm.received,exchange_ts=pm.exchange_ts,limit=max(0,required,b.bids[0][0]-.04))
                    self.order_event(t,s["pending"],"INTENT",{"book":asdict(b),"forecast":f,"version":self.version})
                    return finish(reason,"SELL_INTENT")
                if not self.v3_policy or n or diagnostics.get("liquidation_advantage",0)>=v3.FLOOR or p.get("strategy")=="swing" or t-p["opened"]<20:return finish(reason,"HOLD")
                # No exit signal: evaluate independent, smaller same-side add.
            if self.market_duration and c.end-c.start!=self.market_duration:return finish("Legacy position closed; switching to configured contracts")
            if t>=c.end-60:return finish("Final averaging minute: no new entries")
            last_window_exit=max((x["ts"] for x in s.get("exit_memory",{}).values()),default=0)
            if t-last_window_exit<15:return finish("Re-entry cooldown")
            if not s["mark_stale"] and s["equity"]<.85*s["peak"]:return finish("15% drawdown pause; manual review needed")
            e,block=self.coherent_entry(s,t,c,f,executable)
            diagnostics=f["entry_diagnostics"]
            if block:return finish(block)
            
            if e:
                b=executable if e[1]=="UP" else executable.opposite()
                s["pending"]=dict(version=self.version,action="BUY",slug=c.slug,side=e[1],qty=e[2],ts=t,book_ts=pm.received,exchange_ts=pm.exchange_ts,limit=e[3]-diagnostics[e[1]]["required_edge"],strategy=diagnostics[e[1]].get("strategy","settlement"))
                if s["pending"]["strategy"]=="swing":s["pending"]["swing_target_net"]=e[3]
                self.order_event(t,s["pending"],"INTENT",{"book":asdict(b),"forecast":f,"version":self.version})
                return finish("Swing: observed dip/rebound with fee-aware target" if s["pending"]["strategy"]=="swing" else "Uncertainty-adjusted positive settlement EV after fees","BUY_INTENT")
            reasons={d["reason"] for d in diagnostics.values()}
            if self.enable_swing and f.get("swing_entry_diagnostics"):
                swing_reasons={d["reason"] for d in f["swing_entry_diagnostics"].values()}
                if len(reasons)==1:return finish(next(iter(reasons))+" · "+" / ".join(sorted(swing_reasons)))
            if p:return finish("Hold: no qualifying incremental conviction","HOLD")
            if len(reasons)==1:return finish(next(iter(reasons)))
            return finish("No qualifying entry: "+ " / ".join(sorted(reasons)))
    def dashboard(self):
        s=self.state()
        epoch=s.get("paper_epoch_start") or 0.
        rows=[dict(r) for r in self.db.execute("SELECT * FROM trades WHERE ts>=? ORDER BY id DESC LIMIT 50",(epoch,))]
        d=[dict(r) for r in self.db.execute("SELECT ts,action,reason FROM decisions WHERE ts>=? ORDER BY id DESC LIMIT 20",(epoch,))]
        agg=self.db.execute("SELECT count(*),sum(CASE WHEN pnl>0 THEN pnl ELSE 0 END),sum(CASE WHEN pnl<0 THEN -pnl ELSE 0 END),sum(CASE WHEN pnl>0 THEN 1 ELSE 0 END) FROM trades WHERE pnl IS NOT NULL AND ts>=?",(epoch,)).fetchone()
        forecast_version=v3.FORECAST if s.get("worker_version") in (v3.WORKER,v4.WORKER,v4.PREVIOUS_WORKER,v4.PATCH1_WORKER,v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS) else FORECAST_VERSION
        shadow_version=v3.BASELINE if forecast_version==v3.FORECAST else SHADOW_VERSION
        cal=self.db.execute("SELECT count(*),avg((p-outcome)*(p-outcome)),avg((market-outcome)*(market-outcome)),count(DISTINCT slug) FROM model_forecasts WHERE model_version=? AND outcome IS NOT NULL",(forecast_version,)).fetchone()
        shadow=self.db.execute("""SELECT count(*),avg((m.p-m.outcome)*(m.p-m.outcome)),
            avg((b.p-b.outcome)*(b.p-b.outcome)),count(DISTINCT m.slug)
            FROM model_forecasts m JOIN model_forecasts b ON m.slug=b.slug AND m.bucket=b.bucket AND m.ts=b.ts
            WHERE m.model_version=? AND b.model_version=? AND m.outcome IS NOT NULL AND b.outcome=m.outcome""",(forecast_version,shadow_version)).fetchone()
        s["forecast_comparison"]=dict(samples=shadow[0],model_brier=shadow[1],baseline_brier=shadow[2],windows=shadow[3],
            baseline="Previous 60% hourly model on identical observations" if forecast_version==v3.FORECAST else "Previous hourly 35% forecast on identical observations (legacy reference for other durations); no shadow trades")
        # Use identical deterministic SQL on SQLite and PostgreSQL, retaining
        # the paper-epoch parameter instead of invoking the legacy PG rewrite.
        eq=[[r[0],r[1]] for r in self.db.execute(
            """SELECT e.ts,e.value FROM equity e JOIN (
            SELECT MAX(ts) AS ts FROM equity WHERE ts>=?
            GROUP BY FLOOR(ts/60.0) ORDER BY MAX(ts) DESC LIMIT 10080
            ) sample ON sample.ts=e.ts ORDER BY e.ts""",(epoch,))]
        # Chart-only history: include all complete marks in the epoch, plus
        # independently reconciled recorded marks from before tracking began.
        # Neither historical source modifies state, raw equity, or the ledger.
        verified=[[r[0],r[1]] for r in self.db.execute(
            "SELECT ts,value FROM equity_display WHERE ts>=? ORDER BY bucket",(s.get("paper_epoch_start") or 0,))]
        s["verified_equity_history"]=verified
        before=verified[0][0] if verified else (self.db.execute("SELECT MAX(ts) FROM equity").fetchone()[0] or 0)+1e-6
        s["recovered_equity_history"]=recover_equity_history(self.db,s,before)
        # Read-only, bounded chart of recorded fresh composite spot samples.
        # Only extract the scalar spot field, not full order books, for the UI.
        as_spot=("json_extract(data, '$.spot')" if isinstance(self.db,sqlite3.Connection)
                 else "(CAST(data AS jsonb)->>'spot')::double precision")
        spot_rows=[]
        if s.get("last_tick"):
            for r in self.db.execute(
                    f"SELECT ts,{as_spot} FROM ticks WHERE ts>=? AND ts<=? ORDER BY ts DESC LIMIT 1800",
                    (max(0,s["last_tick"]-MARKET_SECONDS),s["last_tick"])):
                if isinstance(r[1],(float,int)) and math.isfinite(r[1]) and r[1]>0:
                    spot_rows.append([r[0],r[1]])
        s["spot_history"]=spot_rows[::-1]
        s["strategy_performance"]={}
        for r in self.db.execute("""SELECT CASE WHEN substr(reason,1,6)='Swing:' THEN 'swing' ELSE 'settlement' END,
              SUM(CASE WHEN action='BUY' THEN 1 ELSE 0 END), SUM(CASE WHEN pnl IS NOT NULL THEN 1 ELSE 0 END),
              COALESCE(SUM(pnl),0) FROM trades WHERE ts>=? GROUP BY 1""",(epoch,)):
            s["strategy_performance"][r[0]]=dict(entries=r[1],exits=r[2],net_pnl=r[3])
        s["dashboard_ui"]="portfolio-9.0-v5"
        # Read-only calculation also works before a V4 worker has refreshed state.
        # Include already recorded settlements newer than last tick, but never future entries.
        latest=self.db.execute("SELECT MAX(ts) FROM trades").fetchone()[0] or 0
        if s.get("worker_version") in (v4.WORKER,v4.PREVIOUS_WORKER,v4.PATCH1_WORKER,v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS):
            now=max(s.get("last_tick") or 0,latest)
            # Reuse the worker's coherent result unless a new actual fill or
            # settlement needs to be included. This avoids rescanning the
            # ledger and large order evidence on every dashboard poll.
            summary=s.get("profitability_summary") or {}
            if not summary or summary.get("as_of",0)<=latest or now-summary.get("as_of",0)>60:
                s["profitability_summary"]=self.profitability(s,math.nextafter(now,math.inf))
            s["profitability_scale"]={side:v4.sizing_factor(s["profitability_summary"],side,legacy=s.get("worker_version")==v4.PREVIOUS_WORKER)[0] for side in ("UP","DOWN")}
            # Cash plus remaining cost basis minus realized net equals the epoch
            # starting capital, including partial sales and pending payouts.
            active_cost=sum(p["cost"] for p in s.get("v5_positions",{}).values()) if s.get("worker_version") in (v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS) else (s["position"]["cost"] if s.get("position") else 0)
            basis=s["cash"]+active_cost+self.pending_exposure(s)-s["profitability_summary"]["realized"]["all"]
            if math.isfinite(basis) and basis>0:s["chart_bankroll_basis"]=round(basis,2)
        else:s.pop("profitability_summary",None)
        s["market_seconds"]=MARKET_SECONDS
        # Performance presentation is measured on the current paper ledger.
        # Use realized net P&L, not a spot-price move or unrealized position.
        now=s.get("last_tick") or 0.
        epoch=s.get("paper_epoch_start") or 0.
        goal=s.get("paper_hourly_goal",5.)
        goal=float(goal) if isinstance(goal,(int,float)) and math.isfinite(goal) and goal>0 else 5.
        cutoff=max(epoch,now-3600)
        hourly=self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE pnl IS NOT NULL AND ts>? AND ts<=?",(cutoff,now)).fetchone()[0]
        recent=[dict(r) for r in self.db.execute("SELECT slug,side,action,qty,pnl,ts FROM trades WHERE ts>=? AND ts<=? ORDER BY id DESC LIMIT 500",(epoch,now))]
        performance=completed_streak(recent[::-1],now)
        realized=round(float(hourly),2)
        s["paper_performance"]=dict(**performance,goal=goal,hourly_realized=realized,
            goal_met=bool(now and realized>=goal),as_of=now,window_seconds=min(3600,max(0,now-epoch)) if epoch else 3600)
        # API rebate is a research sensitivity only, never credited to cash or equity.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        et=ZoneInfo("America/New_York")
        promo_start=datetime(2026,11,21,0,1,tzinfo=et).timestamp()
        promo_end=datetime(2027,1,1,tzinfo=et).timestamp()
        eligible=self.db.execute("SELECT coalesce(sum(fee),0) FROM trades WHERE action IN ('BUY','SELL') AND ts>=? AND ts<?",(max(promo_start,epoch),promo_end)).fetchone()[0]
        total_fees=self.db.execute("SELECT coalesce(sum(fee),0) FROM trades WHERE ts>=?",(epoch,)).fetchone()[0]
        outcomes={r[0]:r[1] for r in self.db.execute("SELECT event,count(*) FROM order_events WHERE ts>=? GROUP BY event",(epoch,))}
        reasons=[{"action":r[0],"reason":r[1],"count":r[2]} for r in self.db.execute("SELECT action,reason,count(*) FROM (SELECT action,reason FROM decisions WHERE ts>=? ORDER BY id DESC LIMIT 300) q GROUP BY action,reason ORDER BY count(*) DESC LIMIT 8",(epoch,))]
        s.update(storage_fingerprint=self.storage_fingerprint,order_outcomes=outcomes,decision_reasons=reasons,api_taker_coefficient=v5_policy.theta_at(now) if s.get("worker_version") in (v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS) else .0695,gross_fees=total_fees,illustrative_uncredited_rebate=eligible*.7,rebate_policy="Hypothetical only; expires 2026-12-31 ET; no rebates credited",trades=rows,decisions=d,equity_history=eq,closed_exits=agg[0],gross_wins=agg[1] or 0,gross_losses=agg[2] or 0,winning_exits=agg[3] or 0,brier=cal[1],market_brier=cal[2],scored_forecasts=cal[0],scored_windows=cal[3],version=s["worker_version"].removesuffix("-multi") if s.get("worker_version") in (v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS) else v4.VERSION if s.get("worker_version")==v4.WORKER else "4.0.0-paper" if s.get("worker_version")==v4.PREVIOUS_WORKER else "4.0.1-paper" if s.get("worker_version")==v4.PATCH1_WORKER else v3.VERSION if forecast_version==v3.FORECAST else VERSION,mode="PAPER ONLY")
        if s.get("worker_version") in (v5_policy.WORKER,*v5_policy.COMPATIBLE_WORKERS):
            scores=s.get("v5_research",{}).get("forecast",{})
            hourly=scores.get("3600",scores.get(3600,{}))
            s.update(brier=hourly.get("model_brier"),market_brier=hourly.get("market_brier"),scored_windows=hourly.get("blocks",0))
            s["v5_activity"]={"last_hour_entries":self.db.execute("SELECT count(*) FROM trades WHERE action='BUY' AND ts>? AND ts<=?",(cutoff,now)).fetchone()[0],
                              "last_buy":self.db.execute("SELECT max(ts) FROM trades WHERE action='BUY'").fetchone()[0],
                              "reasons":[{"reason":r[0],"count":r[1]} for r in self.db.execute("SELECT reason,COUNT(*) FROM decisions WHERE ts>? AND ts<=? AND action IN ('WAIT','HOLD','CANCEL') GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 10",(cutoff,now))]}
            s.pop("v5_consumed",None);s.pop("v5_research_previous",None);s.pop("v5_last_event",None)
        s.pop("v3_shadow",None)
        return s








