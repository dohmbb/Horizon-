"""Independent hourly decision engine; reuse audited ledger/fill infrastructure.
Paper only, isolated from V5. No order-placement connector.
"""
import math,os,sqlite3
from statistics import NormalDist
from .v5_engine import EngineV5
from .model import affordable_buy,sweep,clip
from .chart_history import realized_pnl_history
from . import v6_model, v6_execution_fit as execution_fit, v6_opportunity as opportunity, v5_research as research, v5_policy as infrastructure

VERSION="6.0.0-paper"; PREVIOUS_WORKER=VERSION+"-hourly"; WORKER=VERSION+"-hourly-payoff.1"
CAP=.10; FLOOR=.005
MIN_BUY=10.; MIN_WIN=3.; MIN_REWARD_RISK=.50; MIN_EV_RETURN=.02

def theta_at(t):
    # Full API fee without rebates; conservative low-volume fallback after EOY.
    return .0695 if t<1798779600 else .117

def quality(s,side):
    m=s.get("profitability_summary",{}).get("windows",{}).get("last20",{})
    n=m.get("count",0);ev=m.get("expectancy")
    base=max(.35,1-1.8*max(0.,1-s["equity"]/max(s["peak"],1.)))
    if n and isinstance(ev,(float,int)):
        # Relative realized losses and winners, shrink noisy small samples.
        loss=m.get("avg_loss") or 0;win=m.get("avg_win") or 0
        pf=m.get("profit_factor")
        if ev<0:
            penalty=clip(-ev/max(loss,win,.01),0,1)
            base*=1-.65*penalty*n/(n+8)
        if isinstance(pf,(float,int)) and pf<1:
            base*=1-.35*(1-pf)*n/(n+8)
    return clip(base,.20,1.)

def timing_assessment(samples,t,tau,p,price):
    """Short extrapolation of *observed* net advantage, never a guarantee.
    Use a prior same-contract sample at least 8s old, no future observations.
    Positive opportunities can still enter immediately: timing changes sizing,
    never creates eligibility or an artificial time gate.
    """
    edge=p-price
    prior=next((v for v in samples if 8<=t-v[0]<=60),None)
    if prior is None:return dict(wait_edge=edge,urgency=0.,development=0.,reason="Collecting timing context")
    elapsed=t-prior[0]
    wait=min(15.,max(0.,tau/4))
    # Bound one short extrapolation to avoid reacting to one price jump.
    movement=clip((edge-(prior[1]-prior[2]))*wait/elapsed,-.025,.025)
    forecast=edge+movement
    scale=max(.005,abs(edge))
    urgency=clip(-movement/scale,0,1)
    development=clip(movement/scale,0,1)
    return dict(wait_edge=forecast,urgency=urgency,development=development,
                reason="Advantage narrowing; size now" if urgency>.2 else
                       "Advantage developing; stage exposure" if development>.2 else "Advantage broadly stable")

def stress_assessment(f,prob,price):
    """Reprice directional confidence after a typical adverse short-term move.
    This is a sensitivity scenario, not a tail probability or loss guarantee.
    """
    variance=f.get("variance");sigma=f.get("sigma");tau=f.get("tau",0)
    if not (isinstance(variance,(int,float)) and isinstance(sigma,(int,float)) and
            math.isfinite(variance) and math.isfinite(sigma) and variance>0 and sigma>0 and tau>0):
        return dict(probability=prob,shock_sigma=0.,scale=1.,available=False)
    # 90-second volatility shock, shortened near the settlement boundary.
    shock=math.sqrt(variance*min(90.,tau))/sigma
    shock=clip(shock,0.,3.)
    normal=NormalDist()
    stressed=normal.cdf(normal.inv_cdf(clip(prob,.005,.995))-shock)
    # Loss sensitivity as a fraction of the remaining estimated loss chance.
    # A fragile high-priced position loses its extra sizing allowance.
    relative=clip((prob-stressed)/max(1-prob,.05),0,1)
    scale=1-.40*relative
    return dict(probability=stressed,shock_sigma=shock,scale=scale,available=True,
                stressed_net_edge=stressed-price)

def sizing_fraction(prob,lower,price,timing,validated=False,stress_scale=1.):
    """Continuously raise the Kelly fraction for economically strong entries.
    Discount likely improving entry conditions, never buy nonpositive net EV.
    Provisional paper forecasts are scaled more cautiously than validated ones.
    """
    if not 0<price<1 or lower-price<FLOOR:return 0.
    # Edge relative to premium measures expected return per dollar. Absolute
    # win chance alone must not promote expensive nearly settled contracts.
    strength=clip((lower-price)/price/.06,0,1)
    conviction=clip((lower-price)/max(prob-price,FLOOR),0,1)
    fraction=.42+.23*strength+.08*conviction*timing.get("urgency",0)-.10*timing.get("development",0)
    if validated:fraction+=.07*strength
    return clip(fraction,.30,.80 if validated else .70)*clip(stress_scale,.6,1.)

def desired(s,side,slug,lower,price,fraction=.35,cap_scale=1.):
    if not 0<price<1 or lower-price<FLOOR:return 0.
    # Fractional Kelly on worst-case premium, payoff-aware automatically.
    budget=s["equity"]*min(CAP*clip(cap_scale,.6,1.),clip(fraction,0,.80)*(lower-price)/(1-price))*quality(s,side)
    p=s.get("v5_positions",{}).get(slug)
    used=max(p["cost"],s.get("v5_marks",{}).get(slug) or 0.) if p else 0.
    losses=s.get("v5_contract_losses",{}).get(slug,0.)
    return max(0.,min(budget,profit_risk_cap(s))-used-losses)

def profit_risk_cap(s):
    """Keep a single new window from losing more than earned net profit once
    the account has a usable profit cushion. Cold-start paper risk is separate."""
    net=s.get("profitability_summary",{}).get("realized",{}).get("all",0.) or 0.
    return min(CAP*s["equity"],max(MIN_BUY,net)) if net>=MIN_BUY else CAP*s["equity"]

def late_qualified(f,p,lower,price,stress):
    # Late does not mean safe: require independently stress-tested advantage.
    return (0<f.get("tau",3600)<=600 and p>=.94 and lower>=.92 and
            stress.get("available") and stress["probability"]-price>=FLOOR)

def trade_economics(qty,cost,lower,edge=None,late=False,position=None):
    """Fee-inclusive executable economics. Never round a weak bet up to $10."""
    if qty<=0 or cost<=0:return {}, "No executable quantity"
    win=qty-cost
    ev=qty*lower-cost if lower is not None else qty*edge
    roi=ev/cost
    d=dict(cost=cost,win_profit=win,max_loss=cost,reward_risk=win/cost,
           break_even_probability=cost/qty,conservative_ev=ev,conservative_return=roi)
    if lower is not None:d.update(expected_win=lower*win,expected_loss=(1-lower)*cost,
                                  full_wins_to_offset_loss=cost/win if win>0 else None)
    if cost+1e-9<MIN_BUY:return d,"Below $10 minimum executable purchase"
    # A high-confidence late add can accept a lower marginal payout only
    # when the actual dollar win and aggregate position payoff still matter.
    combined_cost=cost+(position["cost"] if position else 0.)
    combined_win=qty+(position["qty"] if position else 0)-combined_cost
    ratio_ok=win/cost+1e-9>=MIN_REWARD_RISK
    if late:
        ratio_ok=win/cost+1e-9>=.08 and (not position or combined_win/combined_cost+1e-9>=.25)
    if win+1e-9<MIN_WIN or not ratio_ok:
        return d,"Full-win payoff too small relative to capital at risk"
    if roi+1e-9<MIN_EV_RETURN:return d,"Conservative net expected return below 2%"
    # A swing must stand on its own measured executable exit advantage;
    # settlement upside alone does not establish a meaningful swing payoff.
    if lower is None and ev+1e-9<1.:return d,"Historical swing expected profit below $1"
    return d,None

def swing_payoff_ok(study,qty,cost):
    if not qty or not study:return False
    avgwin=study.get("avg_net_win")
    avgloss=study.get("avg_net_loss")
    ref=study.get("mean_filled_cost_per_share")
    if avgwin is None or ref is None:return False
    extra=max(0.,cost/qty-ref)
    return (avgwin-extra)*qty>=MIN_WIN and (not avgloss or avgwin-extra>=MIN_REWARD_RISK*(avgloss+extra))

class EngineV6(EngineV5):
    def __init__(self,path,postgres_url=None,initialize=True):
        # A mistaken SQLite path must NEVER migrate or replace an older ledger.
        if not postgres_url and os.path.exists(path) and os.path.getsize(path):
            with sqlite3.connect("file:"+os.path.abspath(path)+"?mode=ro",uri=True) as db:
                marker=db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='v6_identity'").fetchone()
                if not marker:raise ValueError("V6 requires a new isolated SQLite file")
        super().__init__(path,postgres_url,initialize,schema="horizon_six")
        self.version=VERSION;self.worker_version=WORKER
        self._fit={};self._prior={};self._scores={};self._context={};self._context_fit={};self._timing_samples={}
        if initialize:
            self.db.execute("CREATE TABLE IF NOT EXISTS v6_identity(id INTEGER PRIMARY KEY)")
            self.db.execute("INSERT OR IGNORE INTO v6_identity VALUES(1)")
            self.db.commit()
    def migrate(self,s,t):
        if s.get("worker_version")==WORKER:return
        if s.get("worker_version")==PREVIOUS_WORKER:
            # Same ledger and forecast history; invalidate only stale order intents.
            from .engine import encode
            self.db.execute("INSERT OR IGNORE INTO v3_baseline VALUES(?,?,?)",(WORKER,t,encode(s)))
            for slug in list(s.get("v5_pending",{})):
                self.cancel(s,slug,t,"Payoff-policy upgrade: requalify under $10 minimum")
            s.update(worker_version=WORKER,pending=None)
            return
        if s.get("worker_version") or s.get("position") or s.get("pending") or s.get("cash")!=1000:
            raise ValueError("Refusing migration of a nonempty ledger")
        super().migrate(s,t)
        s.update(paper_epoch_start=t,worker_version=WORKER)
    def fee_theta(self,t):return theta_at(t)
    def entry_floor(self):return FLOOR
    def reentry_ready(self,s,slug,t):return True # no legacy time cooldown; requalify economics instead
    def remaining(self,s,exclude=None):
        if s.get("mark_stale"):return 0.
        held=infrastructure.exposure(s,exclude)
        reserved=sum(x["reserve"] for k,x in s.get("v5_pending",{}).items() if k!=exclude and x["action"]=="BUY")
        return max(0.,min(s["cash"]-reserved,profit_risk_cap(s)-held))
    def exact_allowance(self,s,side,slug,x,price):
        return desired(s,side,slug,x["lower"],price,x.get("sizing_fraction",.35),x.get("stress_cap_scale",1.))
    def acceptable_buy(self,x,qty,cost):
        late=x.get("late_qualified",False) and x.get("stress_probability",0.)-cost/qty>=FLOOR
        return (trade_economics(qty,cost,x["lower"],x["edge"],late,x.get("existing_position"))[1] is None
                and (x["lower"] is not None or swing_payoff_ok(x.get("study"),qty,cost)))
    def refresh_research(self,t):
        self._fit=v6_model.fit_db(self.db,t)
        self._research=opportunity.pooled_swings(self.db,t)
        self._context,self._context_fit=opportunity.learn(self.db,t)
        self._fit["contextual_research"]=self._context_fit
        self._fit["execution_research"]=execution_fit.fit_db(self.db,t)
        self._scores={3600:dict(blocks=self._fit.get("contracts",0),model_brier=self._fit.get("holdout_brier"),
                                market_brier=self._fit.get("market_brier"),promoted=self._fit.get("validated",False))}
        self._calibration={3600:self._fit}
    def features_for(self,s,t,c,b,spotbooks,history,candles):
        f=v6_model.feature(history,{**spotbooks,"Polymarket US":b},c,t,self._prior.get(c.slug),candles)
        self._prior={c.slug:dict(ts=t,spot=f["spot"],market=f["market"],flow=f["imbalance"])}
        f=v6_model.combine(f,self._fit)
        if self._context:
            q,n=opportunity.contextual(f,self._context);w=self._context_fit.get("weight",0.)
            p=clip((1-w)*f["p_up"]+w*q,.005,.995)
            f.update(p_up=p,context_probability=q,context_windows=n,context_weight=w,
                stress_probability_up=max(0.,p-f["margin"]),stress_probability_down=max(0.,1-p-f["margin"]))
        f["entry_quotes"]=execution_fit.quotes(b)
        ex=self._fit.get("execution_research",{})
        if ex.get("selected_blend") is not None:
            # Use the fee-screened ensemble for both entry and hold/exit decisions.
            p=execution_fit.probability(f,ex["selected_blend"])
            f.update(p_up=p,model_weight=ex["selected_blend"],forecast_policy="v6-fee-screened",
                     execution_fit_validated=ex["validated"],stress_probability_up=max(0.,p-f["margin"]),
                     stress_probability_down=max(0.,1-p-f["margin"]))
        # Cache only same-market observations from this worker's actual feed.
        # Alternatives is called multiple times during evaluation and execution,
        # so collect once here, not inside the side-selection loop.
        theta=self.fee_theta(t);old=self._timing_samples.get(c.slug,{})
        updated={};f["v6_timing"]={}
        for side,book in (("UP",b),("DOWN",b.opposite())):
            prob=f["p_up"] if side=="UP" else 1-f["p_up"]
            ask=book.asks[0][0];price=ask+theta*ask*(1-ask)
            history=[v for v in old.get(side,[]) if 0<t-v[0]<=60]
            f["v6_timing"][side]=timing_assessment(history,t,f["tau"],prob,price)
            updated[side]=history+[(t,prob,price)]
        self._timing_samples={c.slug:updated}
        return f
    def alternatives(self,s,t,c,b,f,theta,exclude=None,prior=None):
        out=[];reasons=[];diagnostics={}
        for side,book in (("UP",b),("DOWN",b.opposite())):
            p=f["p_up"] if side=="UP" else 1-f["p_up"]
            # Research uncertainty reduces the position rather than vetoing every
            # positive point estimate. Validated evidence keeps more conviction.
            point=p-(book.asks[0][0]+theta*book.asks[0][0]*(1-book.asks[0][0]))
            uncertainty=f["margin"]
            margin=min(uncertainty,max(0.,point)*.5) if point>0 else uncertainty
            lower=clip(p-margin,0,1)
            pos=s["v5_positions"].get(c.slug)
            ask=book.asks[0][0]
            price=ask+theta*ask*(1-ask)
            edge=lower-price
            d=diagnostics[side]=dict(probability=p,lower=lower,best_net_edge=edge,point_net_edge=point,applied_margin=margin,ask=ask,profitability_scale=quality(s,side),strategy="settlement")
            timing=f.get("v6_timing",{}).get(side,{})
            validated=f.get("execution_fit_validated",self._fit.get("validated",False))
            stress=stress_assessment(f,p,price)
            fraction=sizing_fraction(p,lower,price,timing,validated,stress["scale"])
            late=late_qualified(f,p,lower,price,stress)
            if late:fraction=max(fraction,.72*stress["scale"])
            d.update(timing=timing,sizing_fraction=fraction,stress=stress,exposure_cap=CAP*stress["scale"],
                     late_qualified=late,profit_risk_cap=profit_risk_cap(s),
                     min_buy=MIN_BUY,min_win=MIN_WIN,min_reward_risk=MIN_REWARD_RISK)
            reason=None
            if f["tau"]<=60 and f.get("final_average_coverage",0)<.7:reason="Final averaging coverage insufficient"
            elif pos and (pos["side"]!=side or pos.get("strategy")=="swing"):reason="Existing exposure"
            elif edge<FLOOR:reason="Conservative settlement edge below half a cent"
            ref=s.get("v5_exit_reference",{}).get(c.slug)
            if not reason and ref and ref["side"]==side and p<=ref["probability"] and price>=ref.get("net_sale",price):
                reason="Re-entry offers neither improved probability nor cheaper net cost"
            budget=min(self.remaining(s,exclude),desired(s,side,c.slug,lower,price,fraction,stress["scale"]))
            d["incremental_budget"]=budget
            market=f["market"] if side=="UP" else 1-f["market"]
            deterioration=max(.01,f["margin"]*.5)
            if not reason and pos and p<pos["entry_probability"]-deterioration and market<pos.get("entry_market_probability",market)-deterioration:
                reason="Add blocked: model and market conviction deteriorated"
            if not reason and pos and not (p>pos["entry_probability"] or edge>pos["entry_edge"]):
                reason="Incremental probability and payoff not improved"
            if not reason and budget+1e-9<MIN_BUY:
                reason="Qualified risk allocation below $10; waiting for stronger confidence"
            if not reason and not late and (1-price)/price+1e-9<MIN_REWARD_RISK:
                reason="Quoted payoff too small relative to capital at risk"
            if not reason:
                n,g,fee,_=affordable_buy(book.asks,min(10000,int(budget/ask)),budget,lower,FLOOR,theta=theta)
                while n and g+fee>desired(s,side,c.slug,lower,(g+fee)/n,fraction,stress["scale"])+1e-9:
                    n,g,fee,_=affordable_buy(book.asks,n-1,budget,lower,FLOOR,theta=theta)
                exact_late=bool(n and late and stress["probability"]-(g+fee)/n>=FLOOR)
                economics,blocked=trade_economics(n,g+fee,lower,late=exact_late,position=pos)
                d.update(economics)
                if n and not blocked:
                    out.append(dict(side=side,qty=n,reserve=g+fee,limit=lower-FLOOR,edge=lower-(g+fee)/n,
                                    ev=n*lower-g-fee,prob=p,lower=lower,strategy="settlement",
                                    research=not validated,desired=budget,sizing_fraction=fraction,stress_cap_scale=stress["scale"],
                                    late_qualified=exact_late,stress_probability=stress["probability"],existing_position=pos))
                    reason="Qualifies"
                else:reason=blocked or "No fee/depth-adjusted risk capacity"
            d["reason"]=reason;reasons.append(reason)
            # A short-horizon exit candidate requires historic executable
            # evidence and stays separate from terminal probability estimates.
            # Reuse shadow execution validation, not V5's settlement strategy.
            if not pos:
                ctx=f.get("v5_pattern_features",{}).get(side) or research.cohort(c,side,f,book,(prior or {}).get(side))
                for hold in research.HORIZONS:
                    # Prefer the most specific supported group; use broader comparable
                    # history if it is sparse. Never cherry-pick the best of three.
                    studies=[self._research.get(k+"/"+str(hold)) for k in opportunity.swing_keys(research.key(ctx))]
                    study=next((x for x in studies if x and x["contracts"]>=5),None) or next((x for x in reversed(studies) if x),None)
                    x=self.swing_candidate(f,book,side,s,c,theta,study,hold,exclude)
                    if x:out.append(x)
        f["entry_diagnostics"]=diagnostics
        return out,reasons
    def swing_candidate(self,f,book,side,s,c,theta,study,hold,exclude):
        if not study or f["tau"]<=hold or not book.valid():return None
        ref=study.get("mean_filled_cost_per_share")
        if ref is None:return None
        ask=book.asks[0][0];effective=ask+theta*ask*(1-ask)
        edge=study["conservative_edge"]-max(0.,effective-ref)
        # Weak evidence and small advantage continuously shrink size. No
        # legacy 10-share limit; actual entry/exit displayed depth still bounds fills.
        if edge<=FLOOR:return None
        budget=min(self.remaining(s,exclude),s["equity"]*min(CAP,.25*edge/max(effective,.01))*quality(s,side)*study.get("confidence",1.))
        budget=min(budget,max(0.,profit_risk_cap(s)-s.get("v5_contract_losses",{}).get(c.slug,0.)))
        n,g,fee,_=infrastructure.swing_buy(book.asks,min(10000,int(budget/ask)),budget,ask,theta)
        if not n or trade_economics(n,g+fee,None,edge)[1]:return None
        # Historical swing winners must have earned meaningful net dollars,
        # not simply frequent tiny marks. Charge today's extra all-in premium.
        if not swing_payoff_ok(study,n,g+fee):return None
        return dict(side=side,qty=n,reserve=g+fee,limit=ask,edge=edge,ev=n*edge,
                    prob=f["p_up"] if side=="UP" else 1-f["p_up"],lower=None,strategy="swing",hold=hold,
                    research=not study["promoted"],study=study)
    def exit_choice(self,s,t,c,b,f,p,theta):
        book=b if p["side"]=="UP" else b.opposite()
        n,g,fee=sweep(book.bids,p["qty"],theta=theta)
        if not n:return None
        net=(g-fee)/n;prob=f["p_up"] if p["side"]=="UP" else 1-f["p_up"]
        basis=p["cost"]/p["qty"]
        market=f["market"] if p["side"]=="UP" else 1-f["market"]
        # Cash-out competes with continuation, not historical cost or pennies.
        # Corroborating adverse movement reduces uncertainty buffer; do not
        # sell merely because held position is temporarily red.
        adverse=prob<p["entry_probability"]-.025 and market<p.get("entry_market_probability",market)-.025
        required=clip(prob+(0. if adverse else f["margin"]*.30)+FLOOR,0,1)
        f["v6_exit_diagnostics"]=dict(net_cashout=net,settlement_probability=prob,required_net=required,
                                    entry_basis=basis,adverse=adverse)
        if p.get("strategy")=="swing" and t-p["opened"]>=p.get("hold",60):
            return dict(side=p["side"],qty=n,reserve=0.,limit=max(0,net-.005),reason="Swing: tested timed exit",strategy="swing")
        # Independent fresh event confirmation for value exits. Intent then
        # requires another later book under the reused execution mechanism.
        old=p.get("v6_exit_confirmation")
        if net>=required:
            if not old or t-old["last"]>8 or b.exchange_ts<old["event"]:
                old=dict(first=t,last=t,event=b.exchange_ts,first_event=b.exchange_ts)
            elif b.exchange_ts>old["event"]:old.update(last=t,event=b.exchange_ts)
            p["v6_exit_confirmation"]=old
            if min(t-old["first"],b.exchange_ts-old["first_event"])>=min(5,max(1,f["tau"]*.025)):
                return dict(side=p["side"],qty=n,reserve=0.,limit=required,reason="V6: executable exit exceeds continuation",strategy=p.get("strategy","settlement"))
        else:p.pop("v6_exit_confirmation",None)
        if not s.get("mark_stale") and not s.get("pending_settlement_count"):
            breach=infrastructure.exposure(s)-CAP*s["equity"]
            if breach>1e-8:
                amount=math.ceil(breach/max(basis,net,.01))
                return dict(side=p["side"],qty=min(n,amount),reserve=0.,limit=max(0,net-.005),
                            reason="V6: portfolio cap trim",strategy=p.get("strategy","settlement"))
        return None
    def step_multi(self,t,inputs,errors=None,worker_id=None,candle_snapshot=None):
        return super().step_multi(t,{h:v for h,v in inputs.items() if h==3600},errors,worker_id,candle_snapshot)
    def record_settlement(self,c,outcome,t):
        if c.end-c.start!=3600:raise ValueError("V6 hourly only")
        return super().record_settlement(c,outcome,t)
    def dashboard(self):
        state=self.state();s=super().dashboard()
        s.update(version=VERSION,policy_revision="6.4-meaningful-payoff",hourly_entry_target=1,market_seconds=3600,dashboard_ui="horizon-six-terminal-1.0",chart_bankroll_basis=1000.,
                 profitability_summary=self.profitability(state,math.nextafter(max(state.get("last_tick",0),self.db.execute("SELECT COALESCE(MAX(ts),0) FROM trades").fetchone()[0]),math.inf)),
                 api_taker_coefficient=theta_at(state.get("last_tick",0)),mode="PAPER ONLY",v6_fit=state.get("v5_research",{}).get("calibration",{}).get("3600",{}))
        s["realized_pnl_history"]=realized_pnl_history(self.db,state)
        fit=s["v6_fit"];s.update(brier=fit.get("holdout_brier"),market_brier=fit.get("market_brier"),scored_windows=fit.get("contracts",0))
        for k in ("v5_consumed","v5_last_event","v5_research_previous"):s.pop(k,None)
        entries=self.db.execute("SELECT count(*) FROM trades WHERE action='BUY' AND ts>?",(max(state.get("paper_epoch_start") or 0,(state.get("last_tick") or 0)-3600),)).fetchone()[0]
        s["v5_activity"]={"last_hour_entries":entries,"hourly_entry_target":1,"target_met":entries>=1,"reasons":s["decision_reasons"]}
        return s


