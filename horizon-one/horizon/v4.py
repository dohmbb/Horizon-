"""V4 paper payoff-aware sizing and exit overlay. V3 remains the forecast and execution baseline.

All profitability evidence is from recorded, fully closed groups strictly
before a decision, with realized partial P&L separately tracked. No new entry
gate is added and no sizing can exceed its V3 executable budget.
"""
import math
from . import v3
from .model import affordable_buy, clip, sweep, API_THETA

VERSION="4.0.2-paper"
PREVIOUS_WORKER="4.0.0-paper-hourly"
PATCH1_WORKER="4.0.1-paper-hourly"
EXECUTION_FORECAST="4.0.2-paper-execution"
WORKER=VERSION+"-hourly"
# The forecast is unchanged; retain V3's official-outcome calibration samples.
FORECAST=v3.FORECAST
BASELINE=v3.BASELINE

def finite(x):
    return isinstance(x,(int,float)) and math.isfinite(x)

def select_forecast(f,window_scores):
    """Prior, officially resolved windows only, equally weighted by window.
    Track the candidate even during market fallback; never let fallback
    observations masquerade as model improvement.
    """
    count=len(window_scores)
    info=dict(windows=count,selection="model",minimum_windows=5)
    if count:
        model_brier=math.fsum(r[0] for r in window_scores)/count
        market_brier=math.fsum(r[1] for r in window_scores)/count
        model_accuracy=math.fsum(r[2] for r in window_scores)/count
        market_accuracy=math.fsum(r[3] for r in window_scores)/count
        info.update(model_brier=model_brier,market_brier=market_brier,
                    model_accuracy=model_accuracy,market_accuracy=market_accuracy)
        if count>=5 and (model_brier>market_brier+1e-12 or model_accuracy<market_accuracy-1e-12):
            info["selection"]="market"
    f["candidate_probability"]=f["p_up"]
    f["forecast_selection"]=info
    if info["selection"]=="market":
        f["p_up"]=f["market"]
        # Unvalidated model stress should not drive an executable fallback.
        for side in ("up","down"):
            key="stress_probability_"+side
            f["candidate_"+key]=f.get(key)
            f[key]=f["market"] if side=="up" else 1-f["market"]
        f["historical_skill_lcb"]=min(0,f.get("historical_skill_lcb",0))
    return f

def groups(rows, as_of):
    """Group by actual open quantity; partial exits and adds stay together.
    Ignore unknown truncated groups rather than manufacture performance.
    """
    active={}; closed=[]; seen=set(); realized=[]; unknown=0
    for r in sorted(rows,key=lambda x:(x["ts"],x["id"])):
        if r["ts"]>=as_of or r["id"] in seen:continue
        seen.add(r["id"])
        key=(r["slug"],r["side"]);qty=r["qty"];action=r["action"]
        if not finite(qty) or qty<=0 or r["side"] not in ("UP","DOWN"):continue
        if action=="BUY":
            cost=(r["gross"]+r["fee"]) if finite(r["gross"]) and finite(r["fee"]) else None
            p=active.setdefault(key,dict(qty=0,pnl=0.,risk=0.,valid=True,opened=r["ts"],exit_kind="settlement",version=r.get("version") or "unknown",entry_probability=r.get("probability"),cohort=r.get("cohort") or {}))
            p["qty"]+=qty
            if cost is None or cost<=0:p["valid"]=False
            else:p["risk"]+=cost
        elif action in ("SELL","SETTLE"):
            pnl=r["pnl"]
            if finite(pnl):realized.append((r["ts"],float(pnl)))
            p=active.get(key)
            if p is None or p["qty"]<qty:
                unknown+=1;active.pop(key,None);continue
            p["qty"]-=qty
            if action=="SELL":p["exit_kind"]="early_exit"
            if finite(pnl):p["pnl"]+=pnl
            else:p["valid"]=False
            if p["qty"]==0:
                active.pop(key)
                if p["valid"] and p["risk"]>0:
                    closed.append(dict(**p,slug=key[0],side=key[1],closed=r["ts"],close_id=r["id"]))
                else:unknown+=1
    return closed,realized,unknown

def metrics(items):
    wins=[g["pnl"] for g in items if g["pnl"]>1e-8]
    losses=[-g["pnl"] for g in items if g["pnl"]< -1e-8]
    n=len(items);risk=math.fsum(g["risk"] for g in items)
    w=math.fsum(wins);l=math.fsum(losses);net=w-l
    avgw=w/len(wins) if wins else None;avgl=l/len(losses) if losses else None
    peak=equity=drawdown=0.
    for g in items:
        equity+=g["pnl"];peak=max(peak,equity);drawdown=max(drawdown,peak-equity)
    streak=0
    for g in reversed(items):
        if g["pnl"]>=-1e-8:break
        streak+=1
    return dict(count=n,wins=len(wins),losses=len(losses),breakevens=n-len(wins)-len(losses),
        net_pnl=net,gross_wins=w,gross_losses=l,win_rate=len(wins)/n if n else None,
        avg_win=avgw,avg_loss=avgl,reward_loss=avgw/avgl if avgw is not None and avgl else None,
        profit_factor=w/l if l else None,expectancy=net/n if n else None,
        break_even_probability=avgl/(avgw+avgl) if avgw is not None and avgl is not None else None,
        risk=risk,net_per_risk=net/risk if risk>0 else None,drawdown=drawdown,loss_streak=streak)

def summarize(rows,as_of):
    closed,realized,unknown=groups(rows,as_of)
    windows={f"last{n}":metrics(closed[-n:]) for n in (20,50,100)}
    for label,secs in (("24h",86400),("7d",604800)):
        windows[label]=metrics([g for g in closed if as_of-secs<=g["closed"]<as_of])
    windows["all"]=metrics(closed)
    recent_realized={label:math.fsum(p for ts,p in realized if as_of-secs<=ts<as_of)
                         for label,secs in (("24h",86400),("7d",604800))}
    recent_realized["all"]=math.fsum(p for _,p in realized)
    sides={side:metrics([g for g in closed if g["side"]==side][-50:]) for side in ("UP","DOWN")}
    exits={kind:metrics([g for g in closed if g["exit_kind"]==kind]) for kind in ("settlement","early_exit")}
    versions={version:metrics([g for g in closed if g["version"]==version]) for version in sorted({g["version"] for g in closed})}
    cohorts={}
    for key in ("confidence","price","volatility","time","strike","liquidity"):
        vals=sorted({str(g["cohort"][key]) for g in closed if key in g["cohort"]})
        cohorts[key]={val:metrics([g for g in closed if str(g["cohort"].get(key))==val]) for val in vals}
    last=None
    if closed:
        g=closed[-1];prior=sorted((x["pnl"] for x in closed[:-1] if x["pnl"]>0),reverse=True)
        last=dict(id=g["close_id"],pnl=g["pnl"],exceptional=g["pnl"]>0 and len(prior)>=20 and g["pnl"]>=prior[math.ceil(len(prior)*.05)-1])
    return dict(last_completed=last,as_of=as_of,windows=windows,sides=sides,exits=exits,versions=versions,cohorts=cohorts,realized=recent_realized,
                unmatched=unknown,completed_net=windows["all"]["net_pnl"],open_or_unmatched_realized=recent_realized["all"]-windows["all"]["net_pnl"])

def _score(m):
    # The win rate and average loss/win are all in net_per_risk (= empirical
    # expectancy / average cost). Shrink sparse observations toward neutral.
    n=m.get("count",0);r=m.get("net_per_risk")
    return (n/(n+12))*math.tanh(3*r) if finite(r) and n>0 else 0.

def sizing_factor(snapshot,side,legacy=False):
    w=snapshot.get("windows",{});sides=snapshot.get("sides",{})
    overall=.55*_score(w.get("last20",{}))+.25*_score(w.get("24h",{}))+.20*_score(w.get("last100",{}))
    score=.8*overall+.2*_score(sides.get(side,{}))
    # Realized partial exits affect short-term loss pressure immediately, but
    # they never become a false completed win. Loss pressure can only reduce size.
    recent=snapshot.get("realized",{}).get("24h",0)
    partial=snapshot.get("open_or_unmatched_realized",0)
    risk=w.get("24h",{}).get("risk",0)
    pressure=clip(max(0,-recent)/max(20,risk),0,1)
    partial_pressure=clip(max(0,-partial)/max(20,risk),0,1)
    # Downside scales faster than upside. Do not escalate risk to recover
    # past losses or reward high win counts with negative expectancy.
    factor=(clip(.85+(.15 if score>=0 else .35)*score-.10*pressure-.05*partial_pressure,.5,1.)
            if legacy else clip(.85+(.15 if score>=0 else .65)*score-.30*pressure-.15*partial_pressure,.25,1.))
    return factor,dict(score=score,recent_loss_pressure=pressure,partial_loss_pressure=partial_pressure,
                       sample=w.get("last20",{}).get("count",0),side_sample=sides.get(side,{}).get("count",0),
                       rolling_net=w.get("last20",{}).get("net_pnl"),rolling_realized_24h=recent,
                       avg_win=w.get("last20",{}).get("avg_win"),avg_loss=w.get("last20",{}).get("avg_loss"),
                       historical_expectancy=w.get("last20",{}).get("expectancy"),
                       profit_factor=w.get("last20",{}).get("profit_factor"))

def entry(f,book,cash,equity,position=None):
    _,diagnostics=v3.entry(f,book,cash,equity,position)
    snapshot=f.get("profitability",{})
    candidates=[]
    for side,b in (("UP",book),("DOWN",book.opposite())):
        d=diagnostics[side];factor,why=sizing_factor(snapshot,side)
        d.update(profitability_scale=factor,profitability=why)
        if d.get("reason")!="Qualifies":
            if f.get("forecast_selection",{}).get("selection")=="market" and d.get("reason")=="Insufficient fee-adjusted edge":
                d["reason"]="Market fallback: no fee-adjusted edge"
            continue
        base_qty=d["qty"];base_budget=d["budget"]
        # The actual worst-case loss includes fees. Size down expensive
        # small-payoff contracts when their conservative EV per dollar risked
        # is thin, rather than targeting a dollar profit or chasing losses.
        effective=d["ask"]+d["estimated_taker_fee"]
        return_per_risk=d["best_net_edge"]/max(effective,1e-9)
        payoff_ratio=(1-effective)/max(effective,1e-9)
        quality=clip(min(return_per_risk/.10,math.sqrt(max(0,payoff_ratio)/.25)),.25,1.)
        budget=base_budget*factor*quality
        d.update(payoff_quality_scale=quality,conservative_return_per_risk=return_per_risk,quoted_reward_loss=payoff_ratio)
        n,g,fee,_=affordable_buy(b.asks,base_qty,budget,d["lower"],v3.FLOOR)
        # At indivisible one-share granularity keep the existing V3 positive-EV
        # opportunity alive; never spend beyond the original V3 budget.
        floor=False
        if not n:
            n,g,fee,_=affordable_buy(b.asks,1,base_budget,d["lower"],v3.FLOOR)
            if n:budget=g+fee;floor=True
        d.update(baseline_qty=base_qty,baseline_budget=base_budget,budget=budget,qty=n,
                 exploration_share_floor=floor,fee=fee)
        if not n:d["reason"]="No affordable positive-EV share";continue
        cost=g+fee;edge=d["lower"]-cost/n
        d.update(net_edge=edge,net_ev=n*d["lower"]-cost,max_loss=cost,max_win=n-cost,
                 break_even_probability=cost/n,reward_loss=(n-cost)/cost if cost else None)
        candidates.append((edge,side,n,d["lower"]))
    return max(candidates,default=None),diagnostics

def exit(f,book,p,now,theta=API_THETA):
    """Compare a fee-adjusted executable sale with *point* continuation value.

    V3 could sell a profitable position because its haircut on the settlement
    probability was larger than the actual benefit of selling. A small gain
    is not sufficient evidence: demand improvement over the central forecast
    and a modest uncertainty buffer. A corroborated deteriorating thesis can
    still use the risk-adjusted bound, including for losing positions.
    """
    _,_,_,prior=v3.exit(f,book,p,now,theta=theta)
    if not prior:return None,"No executable exit",None,{}
    b=book if p["side"]=="UP" else book.opposite()
    n,g,fee=sweep(b.bids,p["qty"],theta=theta)
    if not n:return None,"No executable exit",None,{}
    prob=prior["probability"];market=prior["market_probability"]
    net=(g-fee)/n;basis=p["cost"]/p["qty"]
    cash_pnl=(net-basis)*n
    tau=f.get("tau",3600)
    entry_p=p.get("entry_probability");entry_market=p.get("entry_market_probability")
    deteriorated=(finite(entry_p) and finite(entry_market)
        and entry_p-prob>=.04 and entry_market-market>=.04
        and prob<basis and market<basis)
    risk_exit=cash_pnl<0 and deteriorated
    lower=prior["continuation_probability"]
    # Near expiration a strong, corroborated probability should not be
    # discounted just to book a few cents. The official outcome is unknown.
    # Conversely, when forecast odds fall below the executable bid, a sale
    # can be correct even if its accounting profit is small.
    point=clip(prob,0,1)
    extra=0. if risk_exit else clip(.10*f.get("margin",.04),.002,.015)
    reference=lower if risk_exit else max(point,lower)
    hold=reference+extra
    required=hold+v3.FLOOR
    edge=net-hold
    target=clip(10-100*max(0,edge),2,10)
    if tau<120:target=min(target,3)
    event=book.exchange_ts;prev=p.get("value_exit_state") or {}
    state=None;elapsed=0.
    if edge>=v3.FLOOR and finite(event):
        policy="v4-risk-value" if risk_exit else "v4-point-value"
        state=dict(policy=policy,first=now,first_event=event,last=now,event=event)
        if prev.get("policy")==policy and 0<=now-prev["last"]<=8 and event>=prev["event"]:
            state=prev.copy()
            if event>prev["event"]:state.update(last=now,event=event)
        elapsed=min(state["last"]-state["first"],state["event"]-state["first_event"])
    diagnostics=dict(prior,required_net=required,hold_expected_value=point*n,
        risk_adjusted_hold_value=lower*n,continuation_probability=reference,
        cashout_pnl=cash_pnl,maximum_settlement_profit=n-basis*n,
        settlement_loss=-basis*n,point_hold_advantage=(point-net)*n,
        exit_buffer=extra,risk_exit=risk_exit,value_exit_state=state,
        value_confirmation_seconds=elapsed,value_confirmation_target_seconds=target,
        liquidation_advantage=edge)
    if edge>=v3.FLOOR and elapsed>=target:
        return n,("Sell: deteriorated thesis; executable risk-adjusted exit" if risk_exit else
                  "Sell: executable value exceeds V4 point continuation"),required,diagnostics
    return None,("Hold: awaiting distinct cash-out confirmation" if edge>=v3.FLOOR else
                 "Hold: cash-out does not improve risk-adjusted continuation"),required,diagnostics

def cohort(f,side,price):
    p=f.get("p_up");p=(p if side=="UP" else 1-p) if finite(p) else None
    def band(v,breaks):
        return str(sum(v>=b for b in breaks)) if finite(v) else "unknown"
    distance=(abs(f["spot"]-f["strike"])/f["strike"]) if finite(f.get("spot")) and finite(f.get("strike")) and f["strike"] else None
    d=f.get("entry_diagnostics",{}).get(side,{})
    return dict(confidence=band(p,[.4,.55,.7,.85]),price=band(price,[.25,.5,.75]),
        volatility=f.get("regime","unknown"),time=band(f.get("tau"),[600,1200,2400]),
        strike=band(distance,[.0005,.002,.005]),liquidity=band(d.get("spread"),[.02,.05,.10]))


