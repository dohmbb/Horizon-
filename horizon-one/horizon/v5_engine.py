"""V5 paper portfolio. One writer, shared cash, distinct later-book fills.
Legacy state remains a read-only ticket projection; v5_positions is authoritative.
"""
import json,math,statistics
from dataclasses import asdict
from .engine import Engine,encode
from .feeds import Contract,Book
from .model import feature_vector,sweep,sweep_details,affordable_buy,logit,sigmoid
from . import v3,v4,v5_policy as policy,v5_research as research

class EngineV5(Engine):
    def __init__(self,path,postgres_url=None,initialize=True,schema="horizon_one"):
        super().__init__(path,postgres_url,initialize,schema=schema)
        self.version=policy.VERSION;self.worker_version=policy.WORKER
        self._research_at=None;self._research={};self._scores={};self._calibration={}
        if initialize:research.initialize(self.db);self.db.commit()

    def migrate(self,s,t):
        if s.get("worker_version")==self.worker_version:return
        if s.get("worker_version")in policy.COMPATIBLE_WORKERS:
            # In-place paper upgrade: preserve cash, holdings, liabilities and
            # authoritative ledger. Requalify old pending intents under new rules.
            self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)",(self.version,t,encode(s)))
            for slug in list(s.get("v5_pending",{})):
                self.cancel(s,slug,t,"V5.0.3 policy upgrade; requalification required")
            for p in s.get("v5_positions",{}).values():
                p.pop("trim_confirmation",None)
                p.pop("value_exit_state",None)
            s.update(worker_version=self.worker_version,pending=None)
            return
        if s.get("v5_positions") or s.get("v5_pending"):
            raise ValueError("Cannot migrate ambiguous multi-position state")
        # Preserve exact costs and liabilities; old intent must be requalified.
        self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)",(self.version,t,encode(s)))
        s["v5_positions"]={}
        if s.get("position"):
            p=s["position"].copy();s["v5_positions"][p["slug"]]=p
        if s.get("pending"):self.order_event(t,s["pending"],"CANCEL",{"reason":"V5 migration revalidation"})
        prior_consumed={s["liquidity_slug"]:s["consumed"]} if s.get("liquidity_slug") and s.get("consumed") else {}
        s.update(v5_pending={},v5_marks={},v5_consumed=prior_consumed,v5_last_event={},v5_research_previous={},
                 v5_last_exit={},position=None,pending=None,worker_version=self.worker_version)

    def exposure_cap(self,s):return policy.CAP*s["equity"]

    def mark(self,s,markets,t,theta):
        marks={}
        for slug,p in s["v5_positions"].items():
            m=markets.get(slug)
            if not m:marks[slug]=None;continue
            b=m[1] if p["side"]=="UP" else m[1].opposite()
            n,g,fees=sweep(b.bids,p["qty"],theta=theta)
            marks[slug]=g-fees if n==p["qty"] else None
        s["v5_marks"]=marks;s["mark_stale"]=any(v is None for v in marks.values())
        s["pending_settlement_cost"]=self.pending_exposure(s)
        s["pending_settlement_count"]=len(s.get("awaiting_settlement",{}))
        s["equity"]=s["cash"]+sum(v for v in marks.values() if v is not None)
        if not s["mark_stale"] and not s["pending_settlement_count"]:s["peak"]=max(s["peak"],s["equity"])
        s["v5_exposure"]=policy.exposure(s);s["v5_cap"]=self.exposure_cap(s)
        s["v5_cap_breach"]=s["v5_exposure"]>s["v5_cap"]+1e-8
        # Keep old ticket a truthful projection of just one selected position.
        primary=next(iter(sorted(s["v5_positions"])),None)
        s["position"]=s["v5_positions"].get(primary)
        s["position_liquidation"]=marks.get(primary)
        s["pending"]=s["v5_pending"].get(primary) if primary else next(iter(s["v5_pending"].values()),None)

    def available(self,s,c,b):
        state=s["v5_consumed"].setdefault(c.slug,{"bids":{},"asks":{}})
        def levels(rows,k):
            return [(p,q-4*state[k].get(str(p),0)) for p,q in rows if q-4*state[k].get(str(p),0)>=4]
        return Book(levels(b.bids,"bids"),levels(b.asks,"asks"),b.received,b.latency,b.exchange_ts,b.source,b.cache_age)

    def use(self,s,slug,side,action,legs):
        used=s["v5_consumed"][slug]["asks" if (side=="UP")== (action=="BUY") else "bids"]
        for leg in legs:
            k=str(leg["price"] if side=="UP" else round(1-leg["price"],8));used[k]=used.get(k,0)+leg["qty"]

    def cancel(self,s,slug,t,reason):
        p=s["v5_pending"].pop(slug,None)
        if p:self.order_event(t,p,"CANCEL",{"reason":reason});self.decision(t,self.contract_by_slug(slug),"CANCEL",reason)

    def intent(self,s,c,t,b,action,x):
        p=dict(x,slug=c.slug,action=action,ts=t,event=b.exchange_ts,received=b.received,version=self.version,id=f"{c.slug}:{t}:{action}")
        s["v5_pending"][c.slug]=p;self.order_event(t,p,"INTENT",{"book":asdict(b)})
        self.decision(t,c,action+"_INTENT",x.get("reason","V5 "+x.get("strategy","settlement")+" qualifies"),x)

    def settle_legacy_shadow(self,c,t,outcome,s):
        for r in self.db.execute("SELECT bucket,side,data FROM v3_shadow WHERE slug=? AND outcome IS NULL",(c.slug,)).fetchall():
            x=json.loads(r[2])
            if s.get("v3_shadow",{}).get("slug")==c.slug:
                x=next((a for a in s["v3_shadow"]["items"] if a["ts"]==x["ts"] and a["side"]==x["side"]),x).copy()
            if x.get("fill_status")=="pending":x["fill_status"]="missed"
            x["settlement_pnl"]=x["qty"]*int((r[1]=="UP")==bool(outcome))-x["cost"] if x.get("fill_status")=="filled" else None
            self.db.execute("UPDATE v3_shadow SET data=?,outcome=?,settled_ts=? WHERE slug=? AND bucket=? AND side=?",
                            (encode(x),outcome,t,c.slug,r[0],r[1]))

    def record_settlement(self,c,outcome,t):
        if outcome not in (0,1) or t<c.end:raise ValueError("Invalid official settlement")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE");s=self.state();self.migrate(s,t)
            row=self.db.execute("SELECT outcome FROM contracts WHERE slug=?",(c.slug,)).fetchone()
            if row and row[0] is not None:
                if row[0]!=outcome:raise ValueError("Conflicting settlement")
                return
            self.db.execute("INSERT OR REPLACE INTO contracts VALUES(?,?,?)",(c.slug,encode(asdict(c)),outcome))
            for table in ("forecasts","model_forecasts"):
                self.db.execute("UPDATE "+table+" SET outcome=? WHERE slug=?",(outcome,c.slug))
            research.settle(self.db,c,t,outcome);self.settle_legacy_shadow(c,t,outcome,s)
            self.cancel(s,c.slug,t,"Official settlement")
            p=s["v5_positions"].pop(c.slug,None) or s.get("awaiting_settlement",{}).pop(c.slug,None)
            self.decision(t,c,"SETTLEMENT","Official settlement",{"outcome":outcome})
            if p:
                g=p["qty"]*int((p["side"]=="UP")==bool(outcome));s["cash"]+=g
                self.trade(t,c,p["side"],"SETTLE",p["qty"],g,0,g-p["cost"],"Swing: official settlement" if p.get("strategy")=="swing" else "Official settlement")
            s.get("v5_exit_reference",{}).pop(c.slug,None)
            s["v5_marks"].pop(c.slug,None);s["v5_consumed"].pop(c.slug,None);s["v5_last_event"].pop(c.slug,None);s["v5_research_previous"].pop(c.slug,None)
            # Other active positions retain last mark only for accounting; no
            # historical mark is minted until next jointly fresh tick.
            s["position"]=next(iter(s["v5_positions"].values()),None)
            s["pending"]=s["v5_pending"].get(s["position"]["slug"]) if s["position"] else next(iter(s["v5_pending"].values()),None)
            s["position_liquidation"]=s["v5_marks"].get(s["position"]["slug"]) if s["position"] else None
            s["mark_stale"]=bool(s["v5_positions"]);s["pending_settlement_count"]=len(s.get("awaiting_settlement",{}))
            s["pending_settlement_cost"]=self.pending_exposure(s)
            s["equity"]=s["cash"]+sum(v for v in s["v5_marks"].values() if v is not None)
            s["v5_exposure"]=policy.exposure(s);s["v5_cap"]=self.exposure_cap(s)
            s["v5_cap_breach"]=s["v5_exposure"]>s["v5_cap"]+1e-8
            if not s["mark_stale"] and not s["pending_settlement_count"]:
                s["peak"]=max(s["peak"],s["equity"]);self.db.execute("INSERT OR REPLACE INTO equity VALUES(?,?)",(t,s["equity"]));self.record_display_equity(s,t)
            self.save(s)

    def features_for(self,s,t,c,b,spotbooks,history,candles):
        f=feature_vector(history,{**spotbooks,"Polymarket US":b},c,t,candle_snapshot=candles)
        f["as_of"]=t;f=v3.anchor(f);f["phase"]="final average" if f.get("tau",0)<=60 else "continuous"
        candidate=f["p_up"];h=int(c.end-c.start);score=self._scores.get(h,{})
        f["v5_unadjusted_probability"]=candidate
        calibration=self._calibration.get(h,{})
        if calibration.get("active"):
            candidate=sigmoid(logit(f["market"])+calibration["intercept"]+calibration["slope"]*(logit(candidate)-logit(f["market"])))
            f["p_up"]=candidate
        f["v5_calibration"]=calibration
        # The recorded V4 candidate comparison is useful prior evidence for the
        # hourly cold start only; don't confuse it with 15m evidence.
        if h==3600 and score.get("blocks",0)<5:
            old=self.forecast_selection_scores(t)
            if len(old)>=5:
                v4.select_forecast(f,old)
                score={**score,"fallback":f["forecast_selection"]["selection"]=="market","prior_v4_windows":len(old)}
        f["candidate_probability"]=candidate
        # Conservative hysteresis: a demoted candidate needs promotion, not
        # just a single favorable new hour, to displace the market again.
        old_mode=s.setdefault("v5_forecast_mode",{}).get(str(h))
        fallback=score.get("fallback") or (old_mode=="market" and not score.get("promoted"))
        s["v5_forecast_mode"][str(h)]="market" if fallback else "model"
        f["forecast_selection"]={**score,"selection":"market" if fallback else "model"}
        if fallback:
            f["p_up"]=f["market"];f["stress_probability_up"]=f["market"];f["stress_probability_down"]=1-f["market"]
        return f

    def alternatives(self,s,t,c,b,f,theta,exclude=None,prior=None):
        candidates=[];reasons=[];ds={}
        for side in ("UP","DOWN"):
            scale=v4.sizing_factor(s.get("profitability_summary",{}),side)[0]
            validated=f["forecast_selection"].get("promoted",False) and f["forecast_selection"]["selection"]=="model"
            x,reason=policy.candidate(f,b,side,s,c.slug,theta,scale,validated,exclude)
            ref=s.get("v5_exit_reference",{}).get(c.slug)
            if x and ref and ref["adverse"] and ref["side"]==side:
                market=f["market"] if side=="UP" else 1-f["market"]
                if x["prob"]<ref["probability"]+.025 or market<ref["market"]+.015:
                    x=None;reason="Reentry needs renewed model and market conviction"
            ds[side]={"reason":reason,"profitability_scale":scale}
            reasons.append(reason)
            if x:candidates.append(x);ds[side].update(x,reason="Qualifies")
            book=b if side=="UP" else b.opposite()
            if not book.valid():continue
            ctx=f.get("v5_pattern_features",{}).get(side) or research.cohort(c,side,f,book,(prior or {}).get(side))
            for hold in research.HORIZONS:
                study=self._research.get(research.key(ctx)+"/"+str(hold))
                y=policy.swing_candidate(f,b,side,s,c.slug,theta,study,hold,exclude)
                if y:candidates.append(y)
        f["entry_diagnostics"]=ds
        return candidates,reasons

    def exit_choice(self,s,t,c,b,f,p,theta):
        side=p["side"];book=b if side=="UP" else b.opposite()
        n,g,fee=sweep(book.bids,p["qty"],theta=theta)
        if not n:return None
        net=(g-fee)/n;prob=f["p_up"] if side=="UP" else 1-f["p_up"]
        if p.get("strategy")=="swing":
            # Same fixed horizon as research. Earliest actual later-book sale;
            # no optimistic maximum or hypothetical midpoint fill.
            if t-p["opened"]>=p.get("hold",60) or f["tau"]<=15:
                return dict(side=side,qty=n,reserve=0.,limit=max(0,net-.01),reason="Swing: fixed research horizon",strategy="swing")
            return None
        qty,reason,required,d=policy.settlement_exit(f,b,p,t,theta,s.get("profitability_summary",{}))
        p["value_exit_state"]=d.get("value_exit_state")
        f["v5_exit_diagnostics"]=dict(d,net_executable_per_share=net,hold_probability=prob,position_qty=p["qty"])
        if qty and net>=required:return dict(side=side,qty=min(n,qty),reserve=0.,limit=required,reason=reason,strategy="settlement")
        # Do not repeatedly liquidate a fraction merely because odds remain
        # below the original entry. That is one persistent observation, not
        # fresh evidence, and can ratchet a holding to zero at poor prices.
        # V4's confirmed net-value exit above already responds to deteriorating
        # conviction, including losing positions. Only a genuine portfolio-cap
        # breach can independently require a trim.
        p.pop("trim_confirmation",None)
        if s.get("mark_stale") or s.get("pending_settlement_count"):
            return None  # incomplete equity must not create fictitious breach
        breach=max(0,policy.exposure(s)-policy.CAP*s["equity"])
        if breach>1e-8:
            amount=math.ceil(breach/max(net,p["cost"]/p["qty"],.01))
            return dict(side=side,qty=min(n,amount),reserve=0.,limit=max(0,net-.01),reason="V5: portfolio cap trim",strategy="settlement")
        return None

    def remaining(self,s,exclude=None):return policy.remaining(s,exclude)

    def exact_allowance(self,s,side,slug,x,price):
        return policy.exact_allowance(s,side,slug,x["prob"],x["sizing_margin"],price,x["sizing_scale"],x["sizing_validated"])

    def fee_theta(self,t):return policy.theta_at(t)
    def reentry_ready(self,s,slug,t):return t-s["v5_last_exit"].get(slug,-1e12)>=15
    def entry_floor(self):return policy.FLOOR

    def acceptable_buy(self,x,qty,cost):return True
    def projected_cap(self,s,projected):return policy.CAP*projected

    def execute(self,s,t,c,b,f,markets,theta,previous):
        p=s["v5_pending"].get(c.slug)
        if not p:return False
        if t-p["ts"]>15:self.cancel(s,c.slug,t,"Intent expired");return True
        if not (t>p["ts"] and b.exchange_ts>p["event"] and b.received>p["received"]):return True
        old=s["v5_positions"].get(c.slug);book=b if p["side"]=="UP" else b.opposite()
        if p["action"]=="BUY":
            xs,_=self.alternatives(s,t,c,b,f,theta,exclude=c.slug,prior=previous)
            x=next((x for x in xs if x["side"]==p["side"] and x["strategy"]==p["strategy"] and x.get("hold")==p.get("hold")),None)
            if not x:self.cancel(s,c.slug,t,"Buy requalification failed");return True
            budget=min(x["reserve"],p["reserve"],self.remaining(s,c.slug))
            bound=x["lower"] if x["lower"] is not None else min(1.,x["limit"]+theta*x["limit"]*(1-x["limit"])+x["edge"])
            def buy(q):
                if x["strategy"] in ("swing","settlement_probe"):return policy.swing_buy(book.asks,q,budget,min(p["limit"],x["limit"]),theta)
                return affordable_buy(book.asks,q,budget,bound,self.entry_floor(),theta=theta,limit=p["limit"])
            n,g,fee,legs=buy(min(p["qty"],x["qty"]))
            # Evaluate new exposure and equity after execution, conservatively
            # stress-mark the actual resulting quantity on executable bids.
            while n:
                cost=g+fee;total=n+(old["qty"] if old else 0);basis=cost+(old["cost"] if old else 0)
                m,vg,vf=sweep(book.bids,total,theta=theta)
                if m==total:
                    newmark=vg-vf;oldmark=s["v5_marks"].get(c.slug) or 0
                    projected=s["equity"]-cost-oldmark+newmark
                    observed=policy.exposure(s,c.slug)-(max(old["cost"],oldmark) if old else 0)+max(basis,newmark)
                    exact=budget if x["strategy"] in ("swing","settlement_probe") else self.exact_allowance(s,p["side"],c.slug,x,cost/n)
                    if observed<=self.projected_cap(s,projected)+1e-9 and cost<=min(budget,exact)+1e-9 and self.acceptable_buy(x,n,cost):break
                n,g,fee,legs=buy(n-1)
            if not n:self.cancel(s,c.slug,t,"Projected exposure, depth or cost limit");return True
            s["cash"]-=g+fee
            new=dict(slug=c.slug,side=p["side"],qty=n+(old["qty"] if old else 0),cost=g+fee+(old["cost"] if old else 0),
                     opened=old["opened"] if old else t,entry_probability=x["prob"],entry_market_probability=f["market"] if p["side"]=="UP" else 1-f["market"],
                     entry_edge=x["edge"],strategy=x["strategy"],entry_model_version=self.version,research=x["research"],hold=x.get("hold"))
            s["v5_positions"][c.slug]=new;reason=x.get("fill_reason") or ("Swing: later-book research fill" if x["strategy"]=="swing" else self.version+": provisional settlement" if x["research"] else self.version+": calibrated settlement")
            pnl=None
        elif old and old["side"]==p["side"]:
            x=self.exit_choice(s,t,c,b,f,old,theta)
            if not x:self.cancel(s,c.slug,t,"Exit requalification failed");return True
            n,g,fee,legs=sweep_details(book.bids,min(p["qty"],x["qty"],old["qty"]),theta=theta,limit=p["limit"],side="SELL")
            if not n or (g-fee)/n+1e-9<max(p["limit"],x["limit"]):self.cancel(s,c.slug,t,"Exit depth or value changed");return True
            allocated=old["cost"]*n/old["qty"];pnl=g-fee-allocated;s["cash"]+=g-fee
            old["cost"]-=allocated;old["qty"]-=n;old["last_trim"]=t
            if not old["qty"]:
                s["v5_positions"].pop(c.slug);s["v5_last_exit"][c.slug]=t
                s.setdefault("v5_exit_reference",{})[c.slug]=dict(side=old["side"],ts=t,
                    probability=f["p_up"] if old["side"]=="UP" else 1-f["p_up"],
                    market=f["market"] if old["side"]=="UP" else 1-f["market"],
                    adverse=pnl<0 or x["reason"].endswith("portfolio cap trim"),net_sale=(g-fee)/n)
            reason=x["reason"]
        else:self.cancel(s,c.slug,t,"Position unavailable");return True
        self.use(s,c.slug,p["side"],p["action"],legs);s["v5_pending"].pop(c.slug,None)
        self.trade(t,c,p["side"],p["action"],n,g,fee,pnl,reason)
        if pnl is not None and pnl<0:
            losses=s.setdefault("v5_contract_losses",{});losses[c.slug]=losses.get(c.slug,0.)-pnl
        self.order_event(t,p,"FILLED" if n==p["qty"] else "PARTIAL",dict(qty=n,gross=g,fee=fee,legs=legs,pnl=pnl,forecast=f,version=self.version))
        self.decision(t,c,p["action"],reason,f)
        return True

    def refresh_research(self,t):
        self._research=research.research_stats(self.db,t)
        self._scores={h:research.forecast_scores(self.db,t,h) for h in (900,3600)}
        self._calibration={h:research.calibration_fit(self.db,t,h) for h in (900,3600)}

    def needs_spot_feeds(self):return True
    def pattern_features(self,c,side,f,b,prior):return research.cohort(c,side,f,b,prior)
    def journal_research(self,c,t,f,b,theta,rows,prev):research.journal(self.db,c,t,f,b,theta,rows,prev)

    def step_multi(self,t,inputs,errors=None,worker_id=None,candle_snapshot=None):
        """inputs = {duration: (verified Contract, {venue: Book})}."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE");s=self.state()
            if t<=s.get("last_tick",0):return
            self.migrate(s,t);s.update(last_tick=t,worker_version=self.worker_version,worker_id=worker_id,errors=errors or {},features=None)
            theta=self.fee_theta(t)
            for slug,p in list(s["v5_positions"].items()):
                c=self.contract_by_slug(slug)
                if c and c.end<=t:
                    s.setdefault("awaiting_settlement",{})[slug]=s["v5_positions"].pop(slug);self.cancel(s,slug,t,"Contract expired; official payout pending")
            for slug,p in list(s["v5_pending"].items()):
                if t-p["ts"]>15:self.cancel(s,slug,t,"Intent expired")
            if self._research_at is None or t-self._research_at>=300:
                self.refresh_research(t)
                self._research_at=t
            profit=self.profitability(s,t);s["profitability_summary"]=profit
            # Only open verified contracts need an allowance; include old
            # version losses and partial sales in that same contract.
            s["v5_contract_losses"]={}
            for c,_ in inputs.values():
                if c is not None:
                    s["v5_contract_losses"][c.slug]=float(self.db.execute(
                        "SELECT COALESCE(SUM(-pnl),0) FROM trades WHERE slug=? AND pnl<0 AND ts<?",(c.slug,t)).fetchone()[0])
            hist=self.history(t);valid={};feat={};allspots={};markets={};s["feeds"]={}
            for duration,(c,books) in sorted(inputs.items()):
                if c is None or c.end-c.start!=duration or not c.start<=t<c.end or duration not in (900,3600):continue
                self.db.execute("INSERT OR IGNORE INTO contracts VALUES(?,?,NULL)",(c.slug,encode(asdict(c))))
                outcome=self.db.execute("SELECT outcome FROM contracts WHERE slug=?",(c.slug,)).fetchone()[0]
                if outcome is not None:continue
                b=books.get("Polymarket US")
                spots={k:v for k,v in books.items() if k in ("Coinbase","Kraken","Bitstamp") and v.fresh(t)}
                groups=[{k:v for k,v in spots.items() if newest.received-2<=v.received<=newest.received} for newest in spots.values()]
                aligned=max(groups,key=len,default={})
                allspots.update(aligned)
                for k,v in books.items():
                    name=k if k!="Polymarket US" else k+" "+str(duration//60)+"m"
                    s["feeds"][name]=dict(age=max(0,t-v.received),exchange_age=None if v.exchange_ts is None else t-v.exchange_ts,source=v.source,cache_age=v.cache_age,latency=v.latency,valid=v.fresh(t),mid=v.mid if v.valid() else None)
                markets[c.slug]=dict(contract=asdict(c),books={k:asdict(v) for k,v in books.items()})
                if not b or not b.fresh(t) or b.exchange_ts is None or not all(0<price<1 for rows in (b.bids,b.asks) for price,_ in rows) or (b.source=="rest" and b.cache_age is None):
                    self.decision(t,c,"WAIT","Waiting for fresh Polymarket execution book");continue
                last=s["v5_last_event"].get(c.slug)
                if last is not None and b.exchange_ts<last:
                    self.decision(t,c,"WAIT","Regressed market event");continue
                if last is None or b.exchange_ts>last:
                    self.db.execute("INSERT OR IGNORE INTO v5_market_events VALUES(?,?,?,?)",(c.slug,b.exchange_ts,b.received,encode(dict(contract=asdict(c),book=asdict(b),spots={k:asdict(v) for k,v in aligned.items()}))))
                    s["v5_last_event"][c.slug]=b.exchange_ts
                executable=self.available(s,c,b)
                if executable.valid():valid[c.slug]=(c,executable)
                if self.needs_spot_feeds() and len(aligned)<2:
                    self.decision(t,c,"WAIT","Waiting for aligned spot feeds");continue
                mids=[v.mid for v in aligned.values()]
                if self.needs_spot_feeds() and mids and (max(mids)-min(mids))/statistics.median(mids)>.003:
                    self.decision(t,c,"WAIT","Cross venue disagreement");continue
                try:f=self.features_for(s,t,c,b,aligned,hist,candle_snapshot)
                except ValueError as e:self.decision(t,c,"WAIT",str(e));continue
                if not executable.valid():continue
                feat[c.slug]=f
                bucket=int(t//60)
                self.db.execute("INSERT OR IGNORE INTO v5_predictions VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                    (c.slug,bucket,t,duration,f["candidate_probability"],f["market"],f["p_up"],encode(f)))
                prev=s["v5_research_previous"].setdefault(c.slug,{})
                f["v5_pattern_features"]={side:self.pattern_features(c,side,f,b if side=="UP" else b.opposite(),prev.get(side)) for side in ("UP","DOWN")}
                rows=self.db.execute("SELECT data FROM v5_shadow WHERE slug=? AND status IN ('pending','filled')",(c.slug,)).fetchall()
                # Separate counterfactual shadow liquidity; never shared with cash.
                self.journal_research(c,t,f,b,theta,rows,prev)
            spot=statistics.median(v.mid for v in allspots.values()) if len(allspots)>=2 else None
            # Single spot history row per tick, independent of market count.
            tick=dict(version=self.version,spot=spot,markets=markets,books={},errors=errors or {})
            if candle_snapshot is not None and candle_snapshot.get("received",0)<=t and candle_snapshot.get("received")!=s.get("v5_candle_receipt"):
                tick["candle_snapshot"]=candle_snapshot;s["v5_candle_receipt"]=candle_snapshot["received"]
            self.db.execute("INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",(t,"",encode(tick)))
            self.mark(s,valid,t,theta)
            acted=set()
            for slug,(c,b) in valid.items():
                if slug not in feat:continue
                f=feat[slug];prev=s["v5_research_previous"].get(slug,{})
                if self.execute(s,t,c,b,f,valid,theta,prev):
                    acted.add(slug)
                    # Rebuild remaining book capacity after consumption.
                    raw=Book(**markets[slug]["books"]["Polymarket US"])
                    valid[slug]=(c,self.available(s,c,raw));self.mark(s,valid,t,theta)
            proposals=[]
            for slug,(c,b) in valid.items():
                if slug not in feat or slug in acted or slug in s["v5_pending"] or not b.valid():continue
                f=feat[slug];p=s["v5_positions"].get(slug)
                if p:
                    exitx=self.exit_choice(s,t,c,b,f,p,theta)
                    if exitx:self.intent(s,c,t,b,"SELL",exitx);continue
                if not self.reentry_ready(s,slug,t):continue
                xs,reasons=self.alternatives(s,t,c,b,f,theta,prior=s["v5_research_previous"].get(slug))
                if not xs:self.decision(t,c,"HOLD" if p else "WAIT"," / ".join(sorted(set(reasons))),f)
                proposals.extend((x["ev"],slug,x) for x in xs)
            # Rank net marginal value, atomically reserve across both horizons.
            for _,slug,x in sorted(proposals,key=lambda z:(-z[0],z[1],z[2]["side"])):
                if slug in s["v5_pending"]:continue
                c,b=valid[slug];f=feat[slug]
                xs,_=self.alternatives(s,t,c,b,f,theta,prior=s["v5_research_previous"].get(slug))
                x=next((y for y in xs if y["side"]==x["side"] and y["strategy"]==x["strategy"] and y.get("hold")==x.get("hold")),None)
                if x and x["reserve"]<=self.remaining(s)+1e-9:self.intent(s,c,t,b,"BUY",x)
            self.mark(s,valid,t,theta)
            selected=s["position"]["slug"] if s["position"] else next(iter(s["v5_pending"]),None) or next(iter(feat),None) or next(iter(markets),None)
            s["contract"]=markets.get(selected,{}).get("contract");s["features"]=feat.get(selected)
            # Presentation-only projection; never read by allocation or execution.
            s["v5_market_status"]={slug:dict(contract=m["contract"],fresh=slug in valid,forecast=feat.get(slug,{}).get("forecast_selection"),
                display={k:feat[slug].get(k) for k in ("p_up","market","candidate_probability","as_of","entry_diagnostics")} if slug in feat else None) for slug,m in markets.items()}
            s["v5_research"]={"patterns":self._research,"forecast":self._scores,"calibration":self._calibration,"as_of":self._research_at,"shadow_only_patterns":sum(not x["promoted"] for x in self._research.values())}
            s["health"]=self.version+": "+("order pending" if s["v5_pending"] else "monitoring qualified opportunities" if feat else "waiting for verified data")
            self.pending=bool(s["v5_pending"])
            self.db.execute("INSERT INTO equity VALUES(?,?)",(t,s["equity"]));self.record_display_equity(s,t);self.save(s)


