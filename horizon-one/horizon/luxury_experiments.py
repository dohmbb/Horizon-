"""Independent forward-only paper experiments. No calibrated edge claimed."""
import math
from .luxury_quote_policy import RULES, qualifies, confirmation, theta_at
from .model import sweep_details

SPOT_RISK="Ultra Spot Risk"
NAMES=("Dip Buyer Plus","Ultra Balanced","Reversal","Adaptive",SPOT_RISK)
MIN_COST=10.
MAX_RISK=.025
STOP_DD=.08

def rule_for(name,c,f):
    if name=="Dip Buyer Plus":
        return RULES["Dislocation"] if c.end-c.start==3600 else None
    if name=="Ultra Balanced":
        return RULES["Consensus Ultra"] if c.end-c.start==900 else None
    if name=="Reversal":
        from .luxury_quote_policy import Rule
        return Rule(900,3/15,11/15,.35,.78,-.04) if c.end-c.start==900 else None
    if c.end-c.start!=900 or f.get("vol_returns",0)<4 or not f.get("spot"):
        return None
    # Directional spot displacement relative to remaining time volatility.
    from .luxury_quote_policy import Rule
    return (Rule(900,3/15,12/15,.45,.84,.03) if abs(f.get("z",0))>=.8
            else Rule(900,3/15,11/15,.35,.78,-.04))

def proxy(f,side,mid):
    # Uncalibrated, conservative proxy: shrink spot-implied value to market.
    if not f.get("spot") or f.get("vol_returns",0)<4 or f.get("fair") is None:
        return None
    fair=f["fair"] if side=="UP" else 1-f["fair"]
    if not math.isfinite(fair) or not 0<=fair<=1:return None
    return .65*mid+.35*fair

def budget(v,ask,now):
    if not 0<ask<1:return 0.
    cost=ask+theta_at(now)*ask*(1-ask)
    reward=max(0.,1-cost)
    # Max loss falls as payoff shrinks. Never scale up after losses.
    cap=min(MAX_RISK,.01+.035*reward)
    if v["equity"]<.97*v["peak"]:cap=min(cap,.0125)
    return max(0.,min(v["cash"]*cap,v["cash"]-v["peak"]*(1-STOP_DD)))

def qualify(name,c,b,f,side,rule):
    if f.get("reused_event") or f.get("minute_event")!=b.exchange_ts:return False
    m=f.get("minute");prior=f.get("prior_mid")
    if m is None or prior is None:return False
    sb=b if side=="UP" else b.opposite()
    if not qualifies(rule,m*60/rule.horizon,sb.mid,prior if side=="UP" else 1-prior,sb.asks[0][0]-sb.bids[0][0]):return False
    if name in ("Reversal","Adaptive"):
        p=proxy(f,side,sb.mid)
        ask=sb.asks[0][0]
        if p is None or p-ask-theta_at(b.received)*ask*(1-ask)<.015:return False
    return True

def record(v,reason):
    counts=v.setdefault("confirmation_diagnostics",{})
    counts[reason]=counts.get(reason,0)+1

def spot_risk_budget(v,ask,now):
    """Exploratory replay policy: reduce cost-at-risk when upside is smaller."""
    if not 0<ask<1:return 0.
    cost=ask+theta_at(now)*ask*(1-ask)
    return max(0.,v["cash"]*min(.025,.008+.035*(1-cost)))

def spot_risk_tick(v,markets,now,events):
    from . import luxury as core
    had_position=bool(v["positions"])
    core.ultra_opportunity_tick(v,markets,now,budget_fn=spot_risk_budget)
    v["mode"]="experimental paper only"
    if not had_position:
        for p in v["positions"]:p["execution_policy"]="ultra-spot-risk-v1"
        return
    mapping={c.slug:(c,b,f) for c,b,f in markets}
    for p in list(v["positions"]):
        entry=mapping.get(p["contract"]["slug"])
        if not entry:continue
        c,b,f=entry
        d=f.get("ultra_opportunity") or {}
        if c.end-now<=2 or now-p["at"]<15 or f.get("reused_event") or not b.fresh(now):continue
        if d.get("event")!=b.exchange_ts or not d.get("fresh_venues") or not d.get("spot_venues") or d.get("spot_z") is None:continue
        probability=d.get("sides",{}).get(p["side"],{}).get("proxy_probability")
        if not isinstance(probability,(int,float)) or not math.isfinite(probability) or not 0<=probability<=1:continue
        sb=b if p["side"]=="UP" else b.opposite()
        qty,g,fee,_=sweep_details(sb.bids,p["qty"],theta_at(now),participation=.25,side="SELL")
        if qty!=p["qty"] or qty<=0:continue
        payout=g-fee
        if payout/qty>probability+.02:
            core.close(v,p,qty,payout,fee,now,"Executable sale > fresh spot proxy hold value",events,SPOT_RISK)
            v["reason"]="Paper exit at executable bid depth"

def tick(name,v,markets,books,now,events):
    if name==SPOT_RISK:return spot_risk_tick(v,markets,now,events)
    from . import luxury as core
    v["mode"]="experimental paper only"
    v["last_entry"]={k:t for k,t in v["last_entry"].items() if now-t<7200}
    seen=v.setdefault("last_events",{})
    for c,b,f in markets:
        if b.exchange_ts>seen.get(c.slug,0):
            seen[c.slug]=b.exchange_ts;v["samples"]+=1
    v["last_events"]={k:t for k,t in seen.items() if now-t<7200}
    mapping={c.slug:(c,b,f) for c,b,f in markets}
    if v["positions"]:
        v["reason"]="Managing experimental position / official settlement"
        for p in list(v["positions"]):
            entry=mapping.get(p["contract"]["slug"])
            if not entry:continue
            c,b,f=entry
            if c.end-now<=2 or now-p["at"]<15 or f.get("reused_event"):continue
            sb=b if p["side"]=="UP" else b.opposite()
            qty,g,fee,_=sweep_details(sb.bids,p["qty"],theta_at(now),participation=.25)
            if qty!=p["qty"]:continue
            payout=g-fee
            expected=proxy(f,p["side"],sb.mid)
            net=payout-p["cost"]
            max_gain=p["qty"]-p["cost"]
            # Exit only at actually executable full depth. No fabricated stop.
            protect=net>0 and max_gain>0 and net>=.85*max_gain
            proxy_exit=expected is not None and payout>p["qty"]*expected+.02*p["qty"]
            if protect or proxy_exit:
                core.close(v,p,qty,payout,fee,now,"Executable sale > proxy hold value" if proxy_exit else "Executable profit protection",events,name)
                v["reason"]="Paper exit at executable bid depth"
        return
    if v["cash"]<MIN_COST or not v["equity_verified"] or v["equity"]<=v["peak"]*(1-STOP_DD):
        v["pending"]=None;v["reason"]="Experimental drawdown risk pause";return
    intent=v["pending"]
    if intent:
        leg=intent["legs"][0];entry=mapping.get(leg["slug"])
        if now-intent["at"]>110:
            v["pending"]=None;v["misses"]+=1;record(v,"expired")
        elif not entry:return
        else:
            c,b,f=entry;minute=f.get("minute",-1)
            if minute<=leg["minute"] or f.get("reused_event") or b.exchange_ts<=leg["event"]:return
            v["pending"]=None
            # Preserve the signal's exact rule, never retrospectively choose a regime.
            from .luxury_quote_policy import Rule
            rule=Rule(**intent["rule"])
            sb=b if leg["side"]=="UP" else b.opposite()
            cap=min(intent["budget"],budget(v,leg["limit"],now))
            n=g=fee=0
            if minute==leg["minute"]+1 and f.get("minute_event")==b.exchange_ts and c.end-now>=8 and confirmation(rule,minute*60/rule.horizon,sb.mid,sb.asks[0][0]-sb.bids[0][0]):
                n,g,fee=core.quote_buy(sb,cap,leg["limit"],now)
            p_proxy=proxy(f,leg["side"],sb.mid)
            if n and g+fee>=MIN_COST and (name not in ("Reversal","Adaptive") or (p_proxy is not None and p_proxy-(g+fee)/n>=.015)):
                p=core.position(c,leg["side"],n,g,fee,now,None,core.REVISION+":experimental")
                p.update(execution_limit=leg["limit"],signal_at=intent["at"],order_ready_at=now,paper_fill_at=now,execution_model="confirmed-book IOC proxy",research_probability_proxy=p_proxy)
                v["cash"]-=p["cost"];v["fees"]+=fee;v["positions"].append(p);v["last_entry"][c.slug]=now
                record(v,"filled");v["reason"]="Paper fill at original limit; real fills unverified";return
            v["misses"]+=1;record(v,"limit_price" if sb.asks[0][0]>leg["limit"] else "depth_risk_or_confirmation")
            if (minute==leg["minute"]+1 and f.get("minute_event")==b.exchange_ts and c.end-now>=8
                and sb.asks[0][0]>leg["limit"] and confirmation(rule,minute*60/rule.horizon,sb.mid,sb.asks[0][0]-sb.bids[0][0])
                and name in ("Dip Buyer Plus","Ultra Balanced")):
                record_missed_limit(v,c,leg["side"],sb,budget(v,sb.asks[0][0],now),now)
    from dataclasses import asdict
    for c,b,f in markets:
        if c.slug in v["last_entry"] or c.end-now<68:continue
        rule=rule_for(name,c,f)
        if not rule:continue
        for side in ("UP","DOWN"):
            if not qualify(name,c,b,f,side,rule):continue
            sb=b if side=="UP" else b.opposite()
            limit=sb.asks[0][0];cap=budget(v,limit,now)
            if cap<MIN_COST:continue
            if b.exchange_ts<=v.get("signal_events",{}).get(c.slug,0):continue
            v["signal_events"]={c.slug:b.exchange_ts};v["signals"]+=1
            v["pending"]=dict(at=now,budget=cap,rule=asdict(rule),legs=[dict(slug=c.slug,side=side,limit=limit,event=b.exchange_ts,minute=f["minute"])])
            v["reason"]="Signal; waiting for original-limit confirmation";return
    v["reason"]="Scanning verified market / eligible signal" if markets else "Waiting for verified market data"

def record_missed_limit(v,c,side,sb,cap,now):
    """One observed alternate-limit counterfactual per contract; never credited."""
    from . import luxury as core
    pending=v.setdefault("missed_limit_shadow",{})
    if c.slug in pending or len(pending)>=16:return
    limit=sb.asks[0][0]
    n,g,fee=core.quote_buy(sb,cap,limit,now)
    if n:
        from dataclasses import asdict
        pending[c.slug]=dict(contract=asdict(c),side=side,qty=n,cost=g+fee,price=g/n,at=now,event=sb.exchange_ts)
def resolve_missed(v,c,outcome):
    row=v.get("missed_limit_shadow",{}).pop(c.slug,None)
    if not row:return
    payout=row["qty"]*int((row["side"]=="UP")==bool(outcome))
    stats=v.setdefault("missed_limit_results",dict(count=0,wins=0,net=0.))
    stats["count"]+=1;stats["wins"]+=int(payout>row["cost"]);stats["net"]+=payout-row["cost"]

def health(v):
    # Bounded recent trade panel, not lifetime or a backtest.
    trades=v.get("trades",[]);ns=[t["net"] for t in trades if isinstance(t.get("net"),(int,float))]
    wins=[n for n in ns if n>0];losses=[-n for n in ns if n<0]
    avg_win=sum(wins)/len(wins) if wins else None
    avg_loss=sum(losses)/len(losses) if losses else None
    scored=[(t["research_probability_proxy"],float(t["payout"]>0)) for t in trades
            if t.get("reason")=="Official settlement" and isinstance(t.get("research_probability_proxy"),(float,int))]
    return dict(sample=len(ns),proxy_sample=len(scored),proxy_brier=sum((p-y)**2 for p,y in scored)/len(scored) if scored else None,
                missed_limit=v.get("missed_limit_results",{}),avg_win=avg_win,avg_loss=avg_loss,profit_factor=sum(wins)/sum(losses) if losses else None,
                break_even=avg_loss/(avg_loss+avg_win) if avg_win and avg_loss else None,
                drawdown=max(0.,1-v.get("equity",v["cash"])/max(1.,v["peak"])))
