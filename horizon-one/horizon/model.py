"""Experimental, transparent, shrinkage-based probability model.
All coefficients are initial hypotheses, not fitted or certified trading edges."""
import math, statistics
from .context import market_context, final_average, stress_probability
from decimal import Decimal, ROUND_HALF_EVEN
API_THETA=.0695
ENTRY_EDGE_FLOOR=.01
PAPER_EXPOSURE_CAP=.04
PAPER_KELLY_FRACTION=.20
PAPER_LATE_EXPOSURE_CAP=.05
PAPER_LATE_KELLY_FRACTION=.30
PAPER_WINDOW_LOSS_CAP=.05
BASE_MODEL_WEIGHT=.60
COUNTERTREND_MODEL_WEIGHT=.12
ENTRY_BASE_MARGIN=.018
# Paper-only early-hour research tier. Keep the normal entry/exit forecast
# and conservative tier intact; uncertain but positive settlement EV may be
# explored at substantially smaller risk, never as a quota or swing trade.
HOURLY_RESEARCH_EDGE_FLOOR=.005
HOURLY_RESEARCH_EXPOSURE_CAP=.015
HOURLY_RESEARCH_KELLY_FRACTION=.12

def hourly_research_margin(full_margin):
    return min(full_margin,.003+.15*full_margin)
EXIT_ADVANTAGE_BASE=.015
EXIT_ADVANTAGE_MIN=.01
EXIT_ADVANTAGE_MAX=.035
EARLY_HOLD_SECONDS=90
SHORT_EARLY_HOLD_SECONDS=30
PORTFOLIO_PENDING_RISK_CAP=.08
EARLY_EXIT_ADVANTAGE=.05
FINAL_HOLD_WINDOW_SECONDS=180
FINAL_HOLD_MIN_CONFIDENCE=.80
FINAL_HOLD_MIN_EV_ADVANTAGE=.01
REENTRY_IMPROVEMENT=.015
REVERSAL_CONFIRM_SECONDS=5.
REVERSAL_MIN_CHANGE=.02
from datetime import datetime, timezone
def clip(x,lo,hi): return max(lo,min(hi,x))
def normal(x): return .5*(1+math.erf(x/math.sqrt(2)))
def logit(p):
    p=clip(p,.001,.999);return math.log(p/(1-p))
def sigmoid(x): return 1/(1+math.exp(-clip(x,-30,30)))

def market_anchored_probability(raw,market,trend,base_weight=BASE_MODEL_WEIGHT):
    """Symmetric cold-start shrinkage; do not mistake cheap countertrend odds for skill.
    Trend is a standardized signed spot return, not a separate settlement probability.
    Coefficients are hypotheses pending chronological replay.
    """
    disagreement=logit(raw)-logit(market)
    direction=1 if disagreement>0 else -1 if disagreement<0 else 0
    contrary_market=direction*(market-.5)<-.25
    contrary_trend=direction*trend<-.35
    # A strong observed reversal can restore the ordinary weight. A falling
    # knife (or mirrored rising market) cannot acquire edge from variance alone.
    weight=COUNTERTREND_MODEL_WEIGHT if (contrary_market and direction*trend<1.0) or contrary_trend else base_weight
    return clip(sigmoid(logit(market)+weight*disagreement),.005,.995),weight

def feature_vector(history,books,contract,now,seasonal=None,candle_snapshot=None,*,hourly_policy=True):
    # history entries (receipt-second, median spot); irregular time accounted for.
    s=[b for k,b in books.items() if k!="Polymarket US"]
    spot=statistics.median(b.mid for b in s)
    disagreement=(max(b.mid for b in s)-min(b.mid for b in s))/spot
    hist=[(t,p) for t,p in history if t<=now and now-t<=1800]
    if len(hist)<35 or now-hist[0][0]<120: raise ValueError("Volatility warmup: need >=120 seconds and 35 samples")
    returns=[(math.log(b/a),t2-t1) for (t1,a),(t2,b) in zip(hist,hist[1:]) if 0<t2-t1<=15]
    if len(returns)<30: raise ValueError("Insufficient contiguous returns")
    def variance(rows,decay):
        ages=[]; age=0.
        for _,dt in reversed(rows):
            ages.append(age); age+=dt
        w=[decay**(a/3.) for a in reversed(ages)]
        return sum(a*r*r/dt for a,(r,dt) in zip(w,rows))/sum(w)
    fast=variance(returns[-60:],.94); slow=variance(returns,.995)
    var=max(.000025**2,.65*fast+.35*slow)
    # Historical hour-of-week adjustment is estimated from earlier observations only.
    bucket=datetime.fromtimestamp(now,timezone.utc).weekday()*24+datetime.fromtimestamp(now,timezone.utc).hour
    if seasonal and seasonal[1]>=100:
        var=.85*var+.15*seasonal[0]
    def mom(sec):
        eligible=[x for x in hist if x[0]<=now-sec]
        if not eligible:return 0.
        past=eligible[-1]
        return math.log(spot/past[1]) if now-sec-past[0]<15 else 0.
    imbalance=statistics.mean(b.imbalance for b in s)
    micro=statistics.mean(math.log(b.microprice/b.mid) for b in s)
    tau=max(1,contract.end-now)
    # Final 60-second average: Brownian variance approximately t-40 outside last minute.
    # Inside last minute disable entries; approximation cannot reconstruct official samples.
    sigma=math.sqrt(var*max(20,tau-40)+max(.00025,disagreement)**2)
    short=contract.end-contract.start==900
    hourly=hourly_policy and contract.end-contract.start==3600
    n1,n2,n3=(15,60,150) if short else (60,300,900) if hourly else (30,120,300)
    m1,m2,m3=mom(n1),mom(n2),mom(n3)
    trend=clip(.30*m1/math.sqrt(var*n1)+.45*m2/math.sqrt(var*n2)+.25*m3/math.sqrt(var*n3),-3,3)
    # Modest, bounded trend continuation; avoid extrapolating a short shock
    # linearly across the full remaining contract.
    momentum=clip(.25*m1+.20*m2+.10*m3+.12*trend*sigma,-sigma*.5,sigma*.5)
    base_drift=momentum+clip(micro*4+imbalance*.08*sigma,-sigma*.2,sigma*.2)
    baseline_z=(math.log(spot/contract.strike)+base_drift)/sigma
    baseline_raw=.8*normal(baseline_z)+.2*normal(baseline_z/2.5)
    baseline_probability,_=market_anchored_probability(baseline_raw,books["Polymarket US"].mid,trend)
    context=market_context(hist,candle_snapshot,now,spot,var,tau,hourly=hourly)
    # Long-horizon variance cannot be inferred from a quiet last minute.
    # Blend only completed candles, bounded against transient spot variance.
    if hourly and context["minute_variance"] is not None:
        long_var=clip(context["minute_variance"],var*.5,var*4.)
        var=.70*var+.30*long_var
        sigma=math.sqrt(var*max(20,tau-40)+max(.00025,disagreement)**2)
        context=market_context(hist,candle_snapshot,now,spot,var,tau,hourly=True)
    # Longer trends provide context, not linear extrapolation. Their effect
    # shrinks with the remaining time and partial/gapped coverage.
    clock_weight=clip((tau-60)/(2400. if hourly else 540.),0.,1.)
    volume=context["relative_traded_volume"]
    volume_weight=1. if volume is None else clip(1.+.12*math.log(max(.1,volume)),.8,1.2)
    context_drift=clip(.18*context["context_score"]*context["context_coverage"]*clock_weight*volume_weight,-.25,.25)*sigma
    drift=momentum+context_drift+clip(micro*4+imbalance*.08*sigma,-sigma*.2,sigma*.2)
    proxy_average=None;proxy_coverage=0.
    forecast_spot=spot
    if (short or hourly) and tau<60:
        proxy_average,proxy_coverage=final_average(hist,now,contract.end,spot)
        if proxy_average is not None:
            # Settlement is a 60-second arithmetic mean, not the last tick.
            forecast_spot=(proxy_average*(60-tau)+spot*tau)/60.
            sigma=math.sqrt(var*tau**3/(3*60**2)+max(.00025,disagreement)**2)
            drift*=tau/60.
    z=(math.log(forecast_spot/contract.strike)+drift)/sigma
    # Model asymmetric shock scenarios and blend with a heavy-tail baseline.
    # Inside the averaging minute, a jump affects only the remaining fraction.
    shock_context=context
    if proxy_average is not None:
        shock_context={**context,"shock_up":context["shock_up"]*tau/60.,
                       "shock_down":context["shock_down"]*tau/60.}
    raw,down_stress,up_stress=stress_probability(z,sigma,shock_context)
    # Double the adverse scenario weight for sizing and recovery diagnostics;
    # this is an experimental conservative sensitivity, not a confidence bound.
    stress_up=max(0.,raw-max(0.,raw-down_stress)*min(.35,2*context["crash_scenario_probability"]))
    stress_down=max(0.,1-raw-max(0.,1-raw-up_stress)*min(.35,2*context["surge_scenario_probability"]))
    pm=books["Polymarket US"].mid
    combined_trend=clip(trend+.35*context["context_score"]*context["context_coverage"]*clock_weight,-3,3)
    prob,model_weight=market_anchored_probability(raw,pm,combined_trend,base_weight=BASE_MODEL_WEIGHT)
    previous_hourly_probability=market_anchored_probability(raw,pm,combined_trend,base_weight=.35)[0] if hourly else None
    regime="high volatility" if fast>2*slow else "quiet" if fast<.6*slow else "normal"
    uncertainty=disagreement*25+(.025 if regime=="high volatility" else 0)
    if context["jump_sample_count"]>=60:
        uncertainty+=min(.02,.15*(context["surge_scenario_probability"]+context["crash_scenario_probability"]))
    margin=min(.20,ENTRY_BASE_MARGIN+uncertainty)
    exit_advantage=clip(EXIT_ADVANTAGE_BASE+uncertainty*.25,EXIT_ADVANTAGE_MIN,EXIT_ADVANTAGE_MAX)
    if hourly:
        prior=feature_vector(history,books,contract,now,seasonal,candle_snapshot,hourly_policy=False)
        baseline_probability,baseline_raw=prior["p_up"],prior["raw"]
    return dict(p_up=clip(prob,.005,.995),raw=raw,market=pm,margin=margin,exit_advantage=exit_advantage,spot=spot,strike=contract.strike,disagreement=disagreement,
        sigma=sigma,variance=var,bucket=bucket,regime=regime,momentum30=mom(30),momentum120=mom(120),momentum300=mom(300),trend_horizons=[n1,n2,n3],contract_seconds=contract.end-contract.start,trend_score=combined_trend,model_weight=model_weight,forecast_policy="hourly-v0613" if hourly else "multi-horizon-v0611",imbalance=imbalance,microprice=micro,tau=tau,
        baseline_probability=baseline_probability,baseline_raw=baseline_raw,previous_hourly_probability=previous_hourly_probability,market_context=context,context_drift=context_drift,forecast_spot=forecast_spot,final_average_proxy=proxy_average,
        final_average_coverage=proxy_coverage,stress_probability_up=stress_up,stress_probability_down=stress_down)
def exact_fee(q,p,theta=API_THETA):
    d=Decimal(str(p));return Decimal(str(q))*Decimal(str(theta))*d*(1-d)
def round_fee(x):
    return x.quantize(Decimal(".01"),rounding=ROUND_HALF_EVEN)
def fee(q,p,theta=API_THETA):
    return float(round_fee(exact_fee(q,p,theta)))
def sweep_details(levels,qty,theta=API_THETA,participation=.25,*,limit=None,side=None):
    """Paper depth only. Per-price limits, integer contracts, rounded fee cap.
    Aggregated L2 is not individual counterparties. Fee assumed per level and
    cumulative cap; no rebate credited. Not proof of fills."""
    if qty<0 or not 0<=participation<=1:raise ValueError("Invalid quantity or participation")
    if limit is not None and side not in ("BUY","SELL"):raise ValueError("Specify action with limit")
    filled=0;gross=Decimal(0); exact=Decimal(0); fees=Decimal(0);legs=[]
    for price,depth in levels:
        if limit is not None and (side=="BUY" and price>limit or side=="SELL" and price<limit):break
        if not 0<price<1 or depth<=0:continue
        take=min(qty-filled,math.floor(depth*participation))
        if take<=0:continue
        gross+=Decimal(str(price))*take
        ex=exact_fee(take,price,theta);exact+=ex
        charged=min(round_fee(ex),max(Decimal(0),round_fee(exact)-fees));fees+=charged
        legs.append({"price":price,"qty":take,"fee":float(charged)})
        filled+=take
        if filled==qty:break
    return filled,float(gross),float(fees),legs
def sweep(*args,**kwargs):return sweep_details(*args,**kwargs)[:3]
def affordable_buy(levels,qty,budget,bound,floor,theta=API_THETA,*,limit=None):
    """Largest executable integer prefix satisfying both original limit and
    current fee-adjusted edge/cash budget; never simulate a worse quote."""
    limit=min(bound-floor,limit) if limit is not None else bound-floor
    n,_,_=sweep(levels,qty,theta,limit=limit,side="BUY")
    for candidate in range(n,0,-1):
        n2,g,f,legs=sweep_details(levels,candidate,theta,limit=limit,side="BUY")
        if n2 and g+f<=budget+1e-9 and (g+f)/n2<=limit+1e-12:
            return n2,g,f,legs
    return 0,0.,0.,[]

def entry_analysis(features,book,cash,equity,theta=API_THETA):
    """Return executable paper candidate and candid per-side rejection diagnostics."""
    out=[]; diagnostics={}
    hourly=features.get("contract_seconds")==3600
    late_window=600 if hourly else 180
    for side,b,p in [("UP",book,features["p_up"]),("DOWN",book.opposite(),1-features["p_up"])]:
        lower=clip(p-features["margin"],0,1)
        stress=features.get("stress_probability_"+side.lower())
        if (features.get("contract_seconds") in (900,3600) and 60<features.get("tau",float("inf"))<=late_window
            and stress is not None):
            lower=min(lower,clip(stress-features["margin"],0.,1.))
        d=diagnostics[side]={"probability":p,"margin":features["margin"],"lower":lower,"required_edge":ENTRY_EDGE_FLOOR}
        if not b.valid():
            d["reason"]="No valid two-sided executable depth";continue
        ask=b.asks[0][0]; effective=ask+theta*ask*(1-ask)
        net=lower-effective
        d.update(ask=ask,estimated_taker_fee=effective-ask,best_net_edge=net,
                 point_net_edge=p-effective,conservative_net_edge=net,
                 entry_tier="conservative")
        floor=ENTRY_EDGE_FLOOR
        cap=PAPER_EXPOSURE_CAP;fraction=PAPER_KELLY_FRACTION
        if net+1e-12<floor:
            # Retain the full uncertainty gate for volatile, divergent,
            # countertrend or late-window observations. Require explicit
            # measured inputs; incomplete snapshots cannot use the tier.
            raw=features.get("raw")
            directional_raw=None if raw is None else raw if side=="UP" else 1-raw
            if (hourly and features.get("tau",0)>late_window
                and features.get("regime") in ("normal","quiet")
                and features.get("disagreement",float("inf"))<=.001
                and features.get("model_weight",0)>=BASE_MODEL_WEIGHT
                and directional_raw is not None and directional_raw+1e-12>=p
                and stress is not None):
                reserve=hourly_research_margin(features["margin"])
                research_lower=clip(min(p,stress)-reserve,0.,1.)
                research_net=research_lower-effective
                d.update(research_margin=reserve,research_net_edge=research_net,
                         research_required_edge=HOURLY_RESEARCH_EDGE_FLOOR)
                if research_net+1e-12>=HOURLY_RESEARCH_EDGE_FLOOR:
                    lower,net,floor=research_lower,research_net,HOURLY_RESEARCH_EDGE_FLOOR
                    cap=HOURLY_RESEARCH_EXPOSURE_CAP
                    fraction=HOURLY_RESEARCH_KELLY_FRACTION*clip(.04/max(.04,features["margin"]),.35,1.)
                    d.update(entry_tier="hourly_research",lower=lower,
                             best_net_edge=net,required_edge=floor)
            if net+1e-12<floor:
                d["reason"]="Insufficient fee-adjusted edge";continue
        boost=0.
        context=features.get("market_context") or {}
        tau=features.get("tau",float("inf"))
        stress=features.get("stress_probability_"+side.lower())
        market=features.get("market")
        side_market=None if market is None else market if side=="UP" else 1-market
        # Only scale entries before the final averaging minute, with complete
        # long-context data and strong independent, stress-tested support.
        if (features.get("contract_seconds") in (900,3600) and 60<tau<=late_window and stress is not None
            and side_market is not None and side_market>=.85 and context.get("completed_candle_count",0)>=240
            and context.get("context_coverage",0)>=.65 and {"3600","14400"}<=set(context.get("timeframes",{}))
            and features.get("regime")!="high volatility"):
            confidence=min(lower,stress-features["margin"])
            tail=context.get("crash_scenario_probability" if side=="UP" else "surge_scenario_probability",1.)
            if confidence>=.90 and tail<=.08 and (not hourly or features.get("historical_skill_lcb",0)>0) and confidence-effective>=ENTRY_EDGE_FLOOR:
                boost=clip((confidence-.90)/.05,0.,1.)*clip((late_window-tau)/(late_window-60.),0.,1.)
                cap+=boost*(PAPER_LATE_EXPOSURE_CAP-cap)
                fraction+=boost*(PAPER_LATE_KELLY_FRACTION-fraction)
                lower=min(lower,confidence)
                d["lower"]=lower
        kelly=max(0,(lower-effective)/(1-effective))
        window_budget=max(0,features.get("window_risk_remaining",equity*PAPER_WINDOW_LOSS_CAP))
        budget=min(cash,equity*cap,equity*fraction*kelly,window_budget,features.get("portfolio_risk_remaining",float("inf")))
        bound=lower
        d.update(exposure_cap=cap,kelly_fraction=fraction,late_confidence_boost=boost,kelly=kelly,budget=budget,window_risk_remaining=window_budget,required_edge=floor,lower=bound)
        # Gross best ask is an upper bound on affordable quantity. Do
        # not add a fictitious per-contract cent that can reject a valid lot.
        q=min(10000,math.floor((budget+1e-9)/max(.000001,ask)))
        if q<1:
            d["reason"]="Contract loss budget exhausted" if window_budget<=0 else "Pending settlement risk cap" if features.get("portfolio_risk_remaining",1)<=0 else "Budget below one contract";continue
        n,g,f,_=affordable_buy(b.asks,q,budget,bound,floor,theta)
        if n:
            edge=bound-(g+f)/n
            out.append((edge,side,n,bound))
            d.update(reason="Qualifies",qty=n,net_edge=edge,fee=f)
        else:
            d["reason"]="No affordable depth within fee-adjusted limit"
    return max(out,default=None),diagnostics

def entry(features,book,cash,equity,theta=API_THETA):
    return entry_analysis(features,book,cash,equity,theta)[0]

def reentry_analysis(features,book,candidate,diagnostics,exits,now,confirmation=None,*,actual_cost=None):
    """Compare fresh entry with the actual last net sale; never chase a worse thesis.
    Scope to current contract. A reversal needs a new, persistent signal, not
    an arbitrary one-trade-per-window ban. Fees are included on both legs.
    """
    if not candidate:return False,"No qualifying entry",None,{}
    _,side,_,_=candidate
    d=diagnostics[side]
    p=d["probability"]
    # Use the actual planned sweep average, including rounded fees.
    cost=d["lower"]-d["net_edge"] if actual_cost is None else actual_cost
    market=features.get("market")
    raw=features.get("raw")
    if side=="DOWN":
        market=None if market is None else 1-market
        raw=None if raw is None else 1-raw
    last=exits.get(side)
    latest=max(exits.values(),key=lambda x:x["ts"],default=None)
    info={"side":side,"all_in_entry":cost,"probability":p}
    if last:
        info.update(previous_exit=last,improvement=(p-cost)-(last["probability"]-last["net_sale"]))
        # A materially better price or materially stronger probability must
        # create a genuine incremental value improvement after both fees.
        if info["improvement"]+1e-12<REENTRY_IMPROVEMENT:
            return False,"Re-entry blocked: opportunity has not materially improved",None,info
        if last.get("adverse") and p<last["probability"]+REVERSAL_MIN_CHANGE and cost>=last["net_sale"]-.02:
            return False,"Re-entry blocked: previous thesis has not recovered",None,info
    # A loss is not a fresh baseline: compare a proposed retry against the
    # original all-in entry, not merely against the depressed sale quote.
    losing_retry=bool(last and last.get("pnl") is not None and last["pnl"]<0)
    if losing_retry:
        basis,original_p=last.get("basis"),last.get("entry_probability")
        penalty=.015+min(.025,.005*max(0,last.get("loss_count",1)-1))
        improvement=None if basis is None or original_p is None else (p-cost)-(original_p-basis)
        info.update(loss_retry=True,original_entry_improvement=improvement,required_improvement=penalty)
        # When historical probability is unavailable, require an actual price
        # improvement rather than assuming the original forecast was weaker.
        if (improvement is not None and improvement+1e-12<penalty) or (improvement is None and (basis is None or cost>basis-.03-penalty)):
            return False,"Re-entry blocked: retry does not improve original losing entry",None,info
        rp,mp=last.get("raw"),last.get("market")
        if rp is None or mp is None or raw is None or market is None or raw-rp<.02-1e-12 or market-mp<.02-1e-12:
            return False,"Re-entry blocked: loss recovery needs market and forecast confirmation",None,info
        event=book.exchange_ts
        target=min(90.,max(20.,features.get("tau",600)/30.)) if features.get("contract_seconds")==3600 else min(25.,max(8.,features.get("tau",600)/30.))
        if not confirmation or confirmation.get("kind")!="loss-retry" or confirmation.get("side")!=side or confirmation.get("exit_ts")!=last["ts"] or not 0<=now-confirmation["last_seen"]<=8 or event is None or confirmation["last_event"] is None or event<confirmation["last_event"]:
            confirmation=dict(kind="loss-retry",side=side,exit_ts=last["ts"],first_seen=now,last_seen=now,first_event=event,last_event=event)
        elif event>confirmation["last_event"]:
            confirmation={**confirmation,"last_seen":now,"last_event":event}
        elapsed=0. if event is None or confirmation["first_event"] is None else min(confirmation["last_seen"]-confirmation["first_seen"],confirmation["last_event"]-confirmation["first_event"])
        info.update(confirmation_seconds=elapsed,confirmation_target_seconds=target)
        if elapsed<target:
            return False,"Re-entry awaiting sustained recovery after loss",confirmation,info
    if latest and latest["side"]!=side:
        # Require corroboration from BOTH raw forecast and market since exit.
        # Incomplete legacy metadata requires persistence but not invented values.
        rp,mp=latest.get("raw"),latest.get("market")
        if rp is not None and mp is not None and (raw is None or market is None or
            raw-(1-rp)<REVERSAL_MIN_CHANGE-1e-12 or market-(1-mp)<REVERSAL_MIN_CHANGE-1e-12):
            return False,"Reversal blocked: independent forecast and market have not confirmed change",None,info
        if losing_retry:return True,"Re-entry confirmed",confirmation,info
        event_ts=book.exchange_ts
        # Keep timestamps tied to real observed exchange events, not loop count.
        hourly=features.get("contract_seconds")==3600
        if not confirmation or confirmation.get("side")!=side or confirmation.get("exit_ts")!=latest["ts"] or now-confirmation["last_seen"]>8 or (hourly and (event_ts is None or confirmation.get("last_event") is None or event_ts<confirmation["last_event"])):
            confirmation={"side":side,"exit_ts":latest["ts"],"first_seen":now,"first_event":event_ts,"last_seen":now,"last_event":event_ts}
        elif not hourly or event_ts>confirmation["last_event"]:
            confirmation={**confirmation,"last_seen":now,"last_event":event_ts}
        info["confirmation_seconds"]=min(confirmation["last_seen"]-confirmation["first_seen"],confirmation["last_event"]-confirmation["first_event"]) if hourly and confirmation["first_event"] is not None and confirmation["last_event"] is not None else (0. if hourly else now-confirmation["first_seen"])
        if info["confirmation_seconds"]<(25. if features.get("contract_seconds")==3600 else REVERSAL_CONFIRM_SECONDS) or event_ts is None or confirmation["first_event"] is None or event_ts<=confirmation["first_event"]:
            return False,"Reversal awaiting distinct confirming market observations",confirmation,info
    return True,"Re-entry confirmed",confirmation,info

def exit_analysis(features,book,position,now,theta=API_THETA):
    """Compare actual net liquidation with fair continuation, not a double haircut.

    A temporary red mark or small profit is not itself an exit signal. Exit only
    when the executable proceeds materially exceed the forward settlement value,
    or a sharply deteriorated forecast and market corroborate an invalidated thesis.
    All thresholds are paper-research hypotheses, not fitted performance claims.
    """
    b=book if position["side"]=="UP" else book.opposite()
    p=features["p_up"] if position["side"]=="UP" else 1-features["p_up"]
    market=features.get("market")
    side_market=None if market is None else (market if position["side"]=="UP" else 1-market)
    final_minute=features.get("tau",float("inf"))<=60
    if final_minute and not features.get("verified_index_samples") and side_market is not None:
        p=min(p,side_market)
    n,g,f=sweep(b.bids,position["qty"],theta)
    if not n:
        return None,"No executable exit",None,{}
    liquidation=(g-f)/n
    basis=position.get("cost",0)/max(1,position["qty"])
    age=max(0,now-position.get("opened",now-EARLY_HOLD_SECONDS))
    advantage=features.get("exit_advantage",EXIT_ADVANTAGE_BASE)
    advantage=clip(advantage,EXIT_ADVANTAGE_MIN,EXIT_ADVANTAGE_MAX)
    required=p+advantage
    entry_p=position.get("entry_probability")
    entry_market=position.get("entry_market_probability")
    # Only corroborated, material thesis deterioration triggers a risk exit.
    adverse=(entry_p is not None and entry_market is not None and side_market is not None
             and entry_p-p>=max(.015,min(.12,entry_p*.25))
             and entry_market-side_market>=max(.01,min(.08,entry_market*.25))
             and basis>0 and liquidation<=basis*.80 and p<basis)
    # Fifteen-minute exits distinguish a temporary drawdown from sustained
    # invalidation. Time and distance are recovery *proxies*, not a guarantee.
    adverse_candidate=adverse
    risk_confirmation=None
    risk_elapsed=risk_target=0.
    risk_override_allowed=True
    risk_persistent=False
    emergency=False
    hourly=features.get("contract_seconds")==3600
    short=features.get("contract_seconds")==900
    supported=short or hourly
    recovery_window=600 if hourly else 180
    tau=features.get("tau",0)
    raw=features.get("raw",features["p_up"])
    raw_side=raw if position["side"]=="UP" else 1-raw
    spot,strike,sigma=(features.get(k) for k in ("spot","strike","sigma"))
    distance=None
    if all(isinstance(x,(int,float)) and math.isfinite(x) and x>0 for x in (spot,strike,sigma)):
        distance=math.log(spot/strike)/sigma*(1 if position["side"]=="UP" else -1)
    stress_side=features.get("stress_probability_"+position["side"].lower())
    recovery_bound=None if stress_side is None else min(p,stress_side)
    recovery_value_guard=bool(supported and tau>recovery_window and liquidation<basis and recovery_bound is not None
        and recovery_bound>=.30 and recovery_bound-liquidation>=max(.025,advantage))
    recovery_plausible=raw_side>=.25 and (distance is None or distance>=-1.)
    if supported and tau>60:
        # A genuinely severe, independently corroborated loss is not delayed.
        emergency=bool(adverse and liquidation<=basis*.60 and p<=.20
                       and side_market<=.25 and raw_side<=.25)
        # Near strike with substantial time left, 30 seconds is not enough
        # to abandon positive continuation value. Only a materially displaced
        # and independently weak forecast may override EV before three minutes.
        risk_override_allowed=bool(emergency or tau<=recovery_window or
            (distance is not None and distance<=-.75 and raw_side<=.30 and p<=.35 and side_market is not None and side_market<=.35))
        risk_target=min(120. if hourly else 45.,max(5.,tau/20.))
        if recovery_plausible:risk_target=min(240. if hourly else 95.,max(8.,tau/10.+10.))
        elif raw_side<.20 or (distance is not None and distance<-1.):risk_target=max(5.,risk_target*.5)
        if adverse and not emergency:
            event=book.exchange_ts
            prev=position.get("risk_confirmation") or {}
            if event is not None and math.isfinite(event):
                first=last=now;first_event=last_event=event;count=1
                if (prev.get("policy")=="recovery-v2" and
                    0<=now-prev["last"]<=8 and event>=prev["last_event"]):
                    first,first_event=prev["first"],prev["first_event"]
                    last,last_event,count=prev["last"],prev["last_event"],prev["count"]
                    if event>last_event:last,last_event,count=now,event,count+1
                risk_confirmation=dict(policy="recovery-v2",first=first,last=last,first_event=first_event,last_event=last_event,count=count)
                risk_elapsed=max(0.,min(last-first,last_event-first_event))
                risk_persistent=count>=2 and risk_elapsed>=risk_target
                adverse=risk_persistent and risk_override_allowed
            else:adverse=False
        if recovery_value_guard and not emergency:
            adverse=False;risk_override_allowed=False
            required=max(required,recovery_bound+advantage)
        # A losing exit remains available when net proceeds clearly beat the
        # modeled continuation value; small price wiggles do not force a sale.
        if liquidation<basis and recovery_plausible and tau>recovery_window and not adverse:
            required=max(required,p+max(advantage,min(.05,.015+tau/18000.)))
    # A meaningful executable gain that subsequently gives back 35% of its
    # peak profit can be protected without turning every small uptick into a sale.
    peak_net=position.get("peak_net",basis)
    peak_profit=max(0.,peak_net-basis)
    trailing=(basis>0 and peak_profit>=.20*basis and peak_profit*position["qty"]>=2.
              and peak_net-liquidation>=.35*peak_profit and (peak_net-liquidation)*position["qty"]>=1.)
    early=age<(SHORT_EARLY_HOLD_SECONDS if features.get("contract_seconds")==900 else EARLY_HOLD_SECONDS) and not final_minute
    if early and not adverse and not trailing:
        required=max(required,p+max(advantage,EARLY_EXIT_ADVANTAGE))
    # Late-window settlement protection: a peak-profit retracement alone
    # must not override a material, independently corroborated continuation
    # advantage. The public spot forecast cannot reconstruct the official
    # BRTI average, so require BOTH the side forecast and market probability.
    # This is symmetric and does not claim a guaranteed payout.
    guard_window=600 if hourly else FINAL_HOLD_WINDOW_SECONDS if short else 60
    conservative_hold=min(p,side_market) if side_market is not None else None
    settlement_guard=(features.get("tau",float("inf"))<=guard_window and
                      conservative_hold is not None and
                      conservative_hold>=FINAL_HOLD_MIN_CONFIDENCE and
                      conservative_hold-liquidation>=max(FINAL_HOLD_MIN_EV_ADVANTAGE,advantage) and
                      not adverse)
    # A strong independent stress-sensitive forecast can corroborate a late
    # hold even when the market lags, provided its side still has meaningful
    # market support. In the final averaging minute require adequate observed
    # spot-average coverage; it is still not an official index observation.
    untrimmed=features["p_up"] if position["side"]=="UP" else 1-features["p_up"]
    late_context_probability=None if stress_side is None else min(untrimmed,stress_side)
    late_context_guard=bool(supported and tau<=guard_window and not emergency and
        side_market is not None and side_market>=.65 and late_context_probability is not None and
        late_context_probability>=.85 and late_context_probability-liquidation>=max(.025,advantage)
        and (tau>60 or features.get("final_average_coverage",0)>=.85))
    if late_context_guard:
        adverse=False
        settlement_guard=True
        conservative_hold=max(conservative_hold or 0.,late_context_probability)
    trailing_triggered=trailing
    # Do not trigger a profit-protection sale while the very same forecast,
    # margin and fee-adjusted executable ask would justify buying more.
    # Material risk exits remain independent and take precedence.
    entry_conflict=False
    loss_trailing_guard=bool(supported and tau>60 and liquidation<basis and not adverse)
    if loss_trailing_guard:trailing=False
    if trailing and not adverse and supported and b.asks:
        ask=b.asks[0][0]
        entry_conflict=(p-features.get("margin",ENTRY_BASE_MARGIN)-ask-theta*ask*(1-ask)>=ENTRY_EDGE_FLOOR
                        and p>liquidation+advantage)
        if entry_conflict:trailing=False
    if hourly and not adverse and liquidation<p+advantage:trailing=False
    if settlement_guard:
        trailing=False
        # A regular value exit must not supersede this guard either.
        required=max(required,conservative_hold+advantage)
    # All discretionary low-return exits use one continuation check. In
    # particular, an ordinary value sale must not bypass recovery protection.
    # Smooth only the exit forecast, not the entry model or emergency signal.
    value_state=None
    value_elapsed=value_target=0.
    value_wait=False
    tiny_profit_guard=False
    continuation=p
    if supported and tau>60 and not adverse and not settlement_guard:
        profit=liquidation-basis
        tiny_profit=0<=profit<=(.35 if hourly else .25)*max(0.,1-basis)
        vulnerable=liquidation<basis or tiny_profit
        supportive=side_market is not None and min(p,side_market)>=.55
        # Protect a small fraction of the available payout while both signals
        # still favor the held side; retain late protection when support fades.
        tiny_profit_guard=bool(tiny_profit and supportive and
            (tau>recovery_window or min(p,side_market)>=.65))
        if tiny_profit_guard:trailing=False
        event=book.exchange_ts
        prev=position.get("value_exit_state") or {}
        if event is not None and math.isfinite(event):
            fresh=(prev.get("policy")=="continuation-v1" and
                   0<=now-prev["last"]<=8 and event>=prev["event"])
            smooth=p
            if fresh:
                smooth=prev["smooth"]
                if event>prev["event"]:
                    dt=min(now-prev["last"],event-prev["event"])
                    smooth+= (1-math.exp(-max(0.,dt)/(45. if hourly else 15.)))*(p-smooth)
            last,event_last=(prev["last"],prev["event"]) if fresh and event==prev["event"] else (now,event)
            value_state=dict(policy="continuation-v1",last=last,event=event_last,smooth=smooth)
        else:
            fresh=False;smooth=p
        if vulnerable and not trailing:
            # Market corroboration and the recent forecast prevent a single
            # downward model jump from creating an apparent exit edge.
            continuation=max(p,smooth)
            if side_market is not None:continuation=max(continuation,(p+side_market)/2.)
            extra=max(advantage,.025 if tiny_profit_guard else advantage)
            required=max(required,continuation+extra)
            value_target=min(90. if hourly else 30.,max(6.,tau/25.))
            if liquidation+1e-12>=required:
                if value_state is not None:
                    first,first_event=now,event
                    if fresh and prev.get("candidate_first") is not None:
                        first,first_event=prev["candidate_first"],prev["candidate_event"]
                    value_state.update(candidate_first=first,candidate_event=first_event)
                    value_elapsed=max(0.,min(last-first,event_last-first_event))
                value_wait=value_elapsed<value_target
    if adverse or trailing:
        # Once both independent signals invalidate the position, do not let
        # the very forecast that lost credibility veto a risk exit. Preserve
        # a real later-book price limit with at most bounded quote slippage.
        required=max(0,liquidation-max(.005,.10*liquidation))
    diagnostics=dict(probability=p,market_probability=side_market,
                     net_liquidation=liquidation,cost_per_contract=basis,
                     liquidation_advantage=liquidation-p,required_net=required,
                     age_seconds=age,thesis_invalidated=adverse,peak_net=peak_net,profit_trailing=trailing,
                     adverse_candidate=adverse_candidate,risk_confirmation=risk_confirmation,risk_confirmation_seconds=risk_elapsed,
                     risk_confirmation_target_seconds=risk_target,emergency_risk_exit=emergency,remaining_seconds=tau,
                     risk_persistent=risk_persistent,risk_override_allowed=risk_override_allowed,entry_probability=entry_p,
                     value_exit_state=value_state,value_confirmation_seconds=value_elapsed,value_confirmation_target_seconds=value_target,
                     value_confirmation_pending=value_wait,tiny_profit_guard=tiny_profit_guard,continuation_probability=continuation,
                     instant_hold_expected_value=p*n,
                     raw_side_probability=raw_side,signed_strike_distance_sigma=distance,recovery_plausible=recovery_plausible,
                     recovery_value_guard=recovery_value_guard,stress_side_probability=stress_side,recovery_probability_bound=recovery_bound,loss_trailing_guard=loss_trailing_guard,
                     trailing_triggered=trailing_triggered,entry_exit_conflict=entry_conflict,late_settlement_guard=settlement_guard,
                     settlement_guard_window_seconds=guard_window,conservative_hold_probability=conservative_hold,
                     late_context_guard=late_context_guard,
                     hold_expected_value=(conservative_hold if settlement_guard else continuation)*n,net_exit_value=g-f,maximum_settlement_payout=n)
    if liquidation+1e-12>=required and not value_wait:
        reason=("Sell: corroborated thesis deterioration" if adverse else
                "Sell: protect meaningful peak profit" if trailing else
                "Sell: material net advantage over settlement")
        return n,reason,required,diagnostics
    if settlement_guard:
        return None,"Hold: late-window settlement advantage outweighs trailing-profit exit",required,diagnostics
    if entry_conflict:
        return None,"Hold: trailing sale contradicts positive continuation edge",required,diagnostics
    if recovery_value_guard and not emergency:
        return None,"Hold: stress-tested recovery value exceeds current cash-out",required,diagnostics
    if value_wait:
        return None,"Hold: awaiting sustained cash-out advantage",required,diagnostics
    if tiny_profit_guard:
        return None,"Hold: small profit does not justify giving up settlement upside",required,diagnostics
    if adverse_candidate and not adverse:
        if risk_persistent and not risk_override_allowed:
            return None,"Hold: recovery remains plausible; risk alone does not justify exit",required,diagnostics
        return None,"Hold: awaiting sustained thesis deterioration",required,diagnostics
    return None,"Hold: settlement value outweighs net exit",required,diagnostics

def exit_decision(features,book,position,now,theta=API_THETA):
    n,reason,_,_=exit_analysis(features,book,position,now,theta)
    return n,reason


