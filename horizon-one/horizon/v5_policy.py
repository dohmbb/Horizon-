"""Shared gross paper-risk allocator, with uncertainty-aware marginal value."""
import math
from .model import clip,affordable_buy,sweep_details
from . import v4
VERSION="5.0.3-paper"
PREVIOUS_WORKER="5.0.2-paper-multi"
COMPATIBLE_WORKERS=("5.0.0-paper-multi","5.0.1-paper-multi",PREVIOUS_WORKER)
WORKER=VERSION+"-multi"
CAP=.10
FLOOR=.005

def theta_at(t):
    # Current API straight trade rate documented through EOY 2026.
    # After it expires use conservative known tier pending verification.
    return .0695 if t<1798779600 else .095

def exposure(s,exclude=None):
    positions=s.get("v5_positions",{})
    marks=s.get("v5_marks",{})
    held=sum(max(p["cost"],marks.get(k) or 0) for k,p in positions.items())
    locked=sum(p["cost"] for p in s.get("awaiting_settlement",{}).values())
    reserved=sum(x["reserve"] for k,x in s.get("v5_pending",{}).items() if k!=exclude and x["action"]=="BUY")
    return held+locked+reserved

def remaining(s,exclude=None):
    if s.get("mark_stale") or s["equity"]<.85*s["peak"]:return 0.
    return max(0,min(s["cash"]-sum(x["reserve"] for k,x in s.get("v5_pending",{}).items() if k!=exclude and x["action"]=="BUY"),
                     CAP*s["equity"]-exposure(s,exclude)))

def payoff_quality(p,price):
    """Conservative net EV over premium and full-win payoff over loss."""
    if not 0<price<1:return 0.
    return clip(min((p-price)/price/.10,math.sqrt((1-price)/price/.25)),.20,1.)

def loss_allowance(snapshot,side,base,lower,price):
    """Bound new risk by actual realized payoff asymmetry, not win-count.
    Shrink small samples; a strong forward edge earns more room but never
    more than the original dynamically sized cap. No recovery target."""
    m=snapshot.get("windows",{}).get("last20",{})
    sm=snapshot.get("sides",{}).get(side,{})
    n=m.get("count",0);win=m.get("avg_win");rate=m.get("win_rate")
    if not n or not v4.finite(m.get("expectancy")) or m["expectancy"]>=0:return base
    if not (v4.finite(win) and win>0 and v4.finite(rate)):
        return base*(1-.65*n/(n+6.))
    # Use side evidence when available but shrink heavily (not a forecast).
    sn=sm.get("count",0);sw=sm.get("avg_win");sr=sm.get("win_rate")
    w=sn/(sn+12) if v4.finite(sw) and v4.finite(sr) else 0.
    win=(1-w)*win+w*(sw or 0);rate=(1-w)*rate+w*(sr or 0)
    balanced=win*clip(rate,.10,.90)/(1-clip(rate,.10,.90))
    # Allow more for independently attractive entries; do not finance risk
    # with historical gross wins or allocate more simply after a loss.
    strength=clip((lower-price)/max(price,.01)/.20,0.,1.)
    allowance=balanced*(.75+1.25*strength)
    weight=n/(n+6.)
    return min(base,(1-weight)*base+weight*allowance)

def target(prob,price,margin,equity,validated,scale=1.):
    """Fractional Kelly using conservative value, not win probability alone.
    Gross premium budget; no loss-recovery or hourly target input."""
    lower=clip(prob-margin,0,1)
    if not 0<price<1 or lower-price<FLOOR:return 0.
    # All paper entries share the same risk ceiling. Forecast confidence,
    # conservative edge, payoff and rolling results determine actual size.
    # Validation still labels research; it does not impose a dollar cap.
    fraction=.22
    # Continuous reward/uncertainty adjustment, no fixed clock entry gates.
    quality=payoff_quality(lower,price)
    return equity*min(CAP,fraction*(lower-price)/(1-price))*quality*clip(scale,.25,1.)

def exact_allowance(s,side,slug,prob,margin,price,scale,validated):
    base=target(prob,price,margin,s["equity"],validated,scale)
    desired=loss_allowance(s.get("profitability_summary",{}),side,base,clip(prob-margin,0,1),price)
    pos=s["v5_positions"].get(slug)
    used=max(pos["cost"],s["v5_marks"].get(slug) or 0) if pos else 0.
    return max(0.,desired-used-s.get("v5_contract_losses",{}).get(slug,0.))

def candidate(f,b,side,s,slug,theta,scale,validated,exclude=None):
    p=f["p_up"] if side=="UP" else 1-f["p_up"]
    stress=f.get("stress_probability_"+side.lower(),p)
    if stress is None:stress=p
    margin=clip(.2*f.get("margin",.04),.004,.025)+.12*max(0,p-stress)
    lower=clip(p-margin,0,1)
    book=b if side=="UP" else b.opposite()
    pos=s["v5_positions"].get(slug)
    if not book.valid():return None,"No executable two-sided depth"
    if pos and (pos["side"]!=side or pos.get("strategy")=="swing"):return None,"Existing contract exposure"
    if f.get("tau",0)<=60:return None,"Final official averaging minute"
    ask=book.asks[0][0];effective=ask+theta*ask*(1-ask)
    edge=lower-effective
    if edge<FLOOR:return None,"No fee-adjusted edge"
    if pos and not (p>pos.get("entry_probability",1)+.005 and edge>pos.get("entry_edge",1)+.002):
        return None,"Incremental conviction/value not improved"
    base=target(p,effective,margin,s["equity"],validated,scale)
    desired=loss_allowance(s.get("profitability_summary",{}),side,base,lower,effective)
    used=max(pos["cost"],s["v5_marks"].get(slug) or 0) if pos else 0.
    # A close-and-reopen within the same contract must not reset loss room.
    # Only actual realized losses are charged, never unrealized gains.
    contract_loss=s.get("v5_contract_losses",{}).get(slug,0.)
    budget=min(remaining(s,exclude),max(0,desired-used-contract_loss))
    n,g,fee,_=affordable_buy(book.asks,min(10000,int(budget/ask)),budget,lower,FLOOR,theta=theta)
    while n:
        actual=(g+fee)/n
        exact=exact_allowance(s,side,slug,p,margin,actual,scale,validated)
        if g+fee<=min(budget,exact)+1e-9:break
        n,g,fee,_=affordable_buy(book.asks,n-1,budget,lower,FLOOR,theta=theta)
    if not n:return None,"Payoff-adjusted size or portfolio limit"
    return dict(side=side,qty=n,reserve=g+fee,limit=lower-FLOOR,edge=lower-(g+fee)/n,
                ev=n*lower-g-fee,prob=p,lower=lower,desired=desired,strategy="settlement",research=not validated,
                max_loss=g+fee,max_win=n-g-fee,reward_loss=(n-g-fee)/(g+fee),
                conservative_return_per_risk=(n*lower-g-fee)/(g+fee),break_even_probability=(g+fee)/n,
                payoff_quality=payoff_quality(lower,(g+fee)/n),base_budget=base,contract_realized_loss=contract_loss,
                sizing_margin=margin,sizing_scale=scale,sizing_validated=validated),"Qualifies"

def swing_candidate(f,b,side,s,slug,theta,study,hold,exclude=None):
    """Promoted paper swing only. Matched historical net profit per attempt
    is already fee-adjusted. Require similar price band, no forced entry."""
    if not study or not study["promoted"] or slug in s["v5_positions"] or f["tau"]<=hold+15:return None
    book=b if side=="UP" else b.opposite()
    if not book.valid():return None
    ask=book.asks[0][0]
    reference=study.get("mean_filled_cost_per_share")
    if reference is None:return None
    # Penalize price deterioration versus the studied filled average; never
    # extrapolate more edge simply because an untested share is cheaper.
    expected=study["holdout_lcb"]/10.-max(0,ask+theta*ask*(1-ask)-reference)
    if expected<=FLOOR:return None
    effective=ask+theta*ask*(1-ask)
    scale=v4.sizing_factor(s.get("profitability_summary",{}),side)[0]
    # No separate exploration premium cap. Size by empirically supported
    # expected net return, retaining the actual studied lot capacity.
    base=s["equity"]*CAP*scale*clip(expected/max(effective,.01)/.10,.0,1.)
    budget=min(remaining(s,exclude),max(0,loss_allowance(s.get("profitability_summary",{}),side,base,min(1.,effective+expected),effective)-s.get("v5_contract_losses",{}).get(slug,0.)))
    # Size at no more than the studied 10-contract lot until capacity validated.
    n,g,fee,_=swing_buy(book.asks,min(10,int(budget/ask)),budget,ask,theta)
    if not n:return None
    return dict(side=side,qty=n,reserve=g+fee,limit=ask,edge=expected,ev=expected*n,prob=f["p_up"] if side=="UP" else 1-f["p_up"],
                lower=None,desired=budget,strategy="swing",hold=hold,research=True,study=study)


def swing_buy(asks,qty,budget,limit,theta):
    for k in range(qty,0,-1):
        n,g,fee,legs=sweep_details(asks,k,theta=theta,limit=limit,side="BUY")
        if n and g+fee<=budget+1e-9:return n,g,fee,legs
    return 0,0.,0.,[]

def settlement_exit(f,book,p,now,theta,snapshot):
    """Confirmed economic exit, not fixed take-profit or stop-loss.
    Positive penny exits need a genuine value advantage; deteriorating
    losing trades can protect recoverable premium earlier on corroboration."""
    _,_,_,d=v4.exit(f,book,p,now,theta=theta)
    if not d:return None,"No executable exit",None,{}
    b=book if p["side"]=="UP" else book.opposite()
    n,g,fee,_=sweep_details(b.bids,p["qty"],theta=theta)
    if not n:return None,"No executable exit",None,{}
    net=(g-fee)/n;basis=p["cost"]/p["qty"];pnl=(net-basis)*n
    prob=d["probability"];market=d["market_probability"]
    hist=snapshot.get("windows",{}).get("last20",{})
    factor=hist.get("profit_factor")
    imbalance=clip(1-factor,0.,1.) if v4.finite(factor) else 0.
    entry=p.get("entry_probability");entry_market=p.get("entry_market_probability")
    # Earlier defensive reassessment only when BOTH estimates
    # actually deteriorated and both are below the paid break-even basis.
    deterioration=.035-.015*imbalance
    defense=(pnl<0 and v4.finite(entry) and v4.finite(entry_market)
             and entry-prob>=deterioration and entry_market-market>=deterioration
             and max(prob,market)<basis)
    reference=d["risk_adjusted_hold_value"]/n if defense else max(prob,d["risk_adjusted_hold_value"]/n)
    # Tiny gains are not a reason to exit; compare opportunity cost per share.
    # When market corroborates a strong remaining payoff, add a continuous,
    # bounded buffer. No minimum dollar profit and no forced settlement.
    small_gain=clip(1-max(0.,pnl)/max(p["cost"]*.25,.01),0.,1.)
    buffer=0. if defense else clip(.10*f.get("margin",.04),.002,.015)
    if pnl>=0 and market>net:
        buffer+=min(.02,.04*(1-net)*small_gain*(.5+.5*imbalance))
    required=reference+buffer+FLOOR
    advantage=net-reference-buffer
    target=clip(10-100*max(0,advantage),2,10)
    if f.get("tau",3600)<120:target=min(target,3)
    state=None;elapsed=0.
    event=book.exchange_ts;old=p.get("value_exit_state") or {}
    if advantage>=FLOOR and v4.finite(event):
        kind="v502-defense" if defense else "v502-value"
        state=dict(policy=kind,first=now,first_event=event,last=now,event=event)
        if old.get("policy")==kind and 0<=now-old["last"]<=8 and event>=old["event"]:
            state=old.copy()
            if event>old["event"]:state.update(last=now,event=event)
        elapsed=min(state["last"]-state["first"],state["event"]-state["first_event"])
    d.update(required_net=required,continuation_probability=reference,exit_buffer=buffer,
             risk_exit=defense,liquidation_advantage=advantage,value_exit_state=state,
             value_confirmation_seconds=elapsed,value_confirmation_target_seconds=target,
             cashout_pnl=pnl,history_payoff_pressure=imbalance)
    if advantage>=FLOOR and elapsed>=target:
        return n,("Sell: V5 confirmed deteriorating value" if defense else "Sell: V5 executable value exceeds continuation"),required,d
    return None,"Hold: awaiting cash-out value or confirmation",required,d

