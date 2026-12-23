"""Horizon One V3: provisional paper policy and causal opportunity journal.

No return target, swing entries or live execution. The observed 11-window
comparison favors the market; shrink unvalidated forecasts and cap risk.
Parameter choices are hypotheses, not fitted estimates of profitability.
"""
import math
from dataclasses import asdict
from .model import clip, logit, sigmoid, affordable_buy, sweep, API_THETA

VERSION = "3.0.0-paper"
WORKER = VERSION + "-hourly"
FORECAST = VERSION + "-settlement"
BASELINE = VERSION + "-shadow-v0614"
FLOOR = .005

def anchor(f):
    """Use weaker prior hourly weight (35% vs 60%) until validated.
    Never increase the weight of a countertrend hypothesis."""
    old=f["p_up"]
    weight=min(.35, f.get("model_weight",.35))
    f["v3_prior_probability"]=old
    if all(k in f for k in ("raw","market")):
        f["p_up"]=clip(sigmoid(logit(f["market"])+weight*(logit(f["raw"])-logit(f["market"]))),.005,.995)
    f["v3_model_weight"]=weight
    tau=f.get("tau",3600)
    elapsed=3600-tau
    f["phase"]=("discovery" if elapsed<600 else "development" if elapsed<1500 else
                "execution" if elapsed<2400 else "reassessment" if elapsed<3000 else "settlement")
    return f

def entry(f,book,cash,equity,position=None):
    """Continuous eligibility; uncertainty controls size, not a clock gate."""
    candidates=[]; diagnostics={}
    for side,b in (("UP",book),("DOWN",book.opposite())):
        p=f["p_up"] if side=="UP" else 1-f["p_up"]
        stress=f.get("stress_probability_"+side.lower())
        # Calibrated stress is unavailable. A bounded reserve, plus adverse
        # scenario sensitivity, avoids treating raw tails as hard vetoes.
        reserve=clip(.20*f.get("margin",.04),.004,.025)
        if stress is not None:reserve+=.12*max(0,p-stress)
        lower=clip(p-reserve,0,1)
        d=diagnostics[side]=dict(probability=p,margin=reserve,lower=lower,required_edge=FLOOR,
            strategy="settlement",entry_tier="v3_research",phase=f.get("phase"))
        if not b.valid():d["reason"]="No valid two-sided executable depth";continue
        ask=b.asks[0][0];effective=ask+API_THETA*ask*(1-ask)
        edge=lower-effective
        spread=ask-b.bids[0][0]
        d.update(ask=ask,estimated_taker_fee=effective-ask,point_net_edge=p-effective,best_net_edge=edge,
                 conservative_net_edge=edge,spread=spread)
        if edge<FLOOR:d["reason"]="Insufficient fee-adjusted edge";continue
        if f.get("tau",0)<=60:d["reason"]="Final official averaging minute unavailable";continue
        if position:
            if position["side"]!=side:d["reason"]="Opposing position: no simultaneous netting";continue
            # Independent incremental EV and stronger thesis; never average down
            # merely because price fell. No add until position has evidence of improvement.
            if (p<=position.get("entry_probability",1)+.015 or
                p-effective<=position.get("entry_edge",1)+.005):
                d["reason"]="Incremental conviction not improved";continue
        validated=f.get("historical_skill_lcb",0)>0 and f.get("calibration",{}).get("active",False)
        cap=.04 if validated else .012
        fraction=.20 if validated else .10
        risk=clip(1-reserve/.06,.25,1)
        budget=min(cash,max(0,equity*cap-(position["cost"] if position else 0)),
            equity*fraction*risk*max(0,edge/(1-effective)),
            f.get("window_risk_remaining",equity*.05), f.get("portfolio_risk_remaining",equity*.08))
        d.update(budget=budget,exposure_cap=cap,kelly_fraction=fraction*risk)
        n,g,fee,_=affordable_buy(b.asks,min(10000,max(0,math.floor(budget/ask))),budget,lower,FLOOR)
        if not n:d["reason"]="No affordable depth within fee-adjusted limit";continue
        edge=lower-(g+fee)/n
        d.update(reason="Qualifies",qty=n,net_edge=edge,fee=fee)
        candidates.append((edge,side,n,lower))
    return max(candidates,default=None),diagnostics

def confirmation(f,d,edge,prior_edge=None):
    """Heuristic cost of waiting: only historical observations enter it.
    Shorter confirmation for rapidly decaying executable edge; never bypass
    a genuinely newer executable book. No fixed phase restrictions."""
    decay=max(0,(prior_edge or edge)-edge)
    spread=d.get("spread",.01)
    uncertainty=d["margin"]
    wait=clip(3+180*uncertainty+40*spread-80*edge-100*decay,2,16)
    return wait,dict(net_edge_now=edge,observed_edge_decay=decay,confirmation_target=wait,
        estimated_wait_edge=max(0,edge-decay),fill_probability="not yet estimated")

def shadow_update(engine,s,t,c,f,book,diagnostics):
    """At most one pair per minute per contract, sized in 10-contract lots.
    A later, distinct exchange book must actually offer the price; no hindsight
    fills. Track executable liquidation extremes, never pooled with cash P&L."""
    journal=s.setdefault("v3_shadow",{})
    if journal.get("slug")!=c.slug:
        for item in journal.get("items",[]):
            engine.db.execute("UPDATE v3_shadow SET data=? WHERE slug=? AND ts=? AND side=? AND outcome IS NULL",
                (engine.encode_shadow(item),journal["slug"],item["ts"],item["side"]))
        journal.clear();journal.update(slug=c.slug,items=[],bucket=-1)
    event=book.exchange_ts
    if event is None:return
    for item in journal["items"]:
        b=book if item["side"]=="UP" else book.opposite()
        if item.get("fill_status")=="pending" and t-item["ts"]>15:item["fill_status"]="missed"
        if item.get("fill_status")=="pending" and event>item["exchange_ts"] and t>item["ts"] and book.received>item["depth"]["received"]:
            n,g,fee=sweep(b.asks,10,limit=item["ask"],side="BUY")
            item.update(fill_status="filled" if n else "missed",qty=n,cost=g+fee,fill_ts=t,fill_fee=fee,fill_exchange_ts=event)
        if item.get("fill_status")=="filled":
            n,g,fee=sweep(b.bids,item["qty"])
            if n==item["qty"]:
                pnl=g-fee-item["cost"]
                item["mfe"]=max(item.get("mfe",pnl),pnl)
                item["mae"]=min(item.get("mae",pnl),pnl)
    bucket=int((t-c.start)//60)
    if bucket!=journal["bucket"]:
        journal["bucket"]=bucket
        for side in ("UP","DOWN"):
            d=diagnostics.get(side,{})
            b=book if side=="UP" else book.opposite()
            if not b.valid():continue
            item=dict(ts=t,exchange_ts=event,side=side,ask=b.asks[0][0],bid=b.bids[0][0],
                depth={"bids":b.bids[:10],"asks":b.asks[:10],"received":b.received,"exchange_ts":event},diagnostics=d.copy(),spot=f.get("spot"),strike=c.strike,
                phase=f.get("phase"),confirmation=f.get("entry_confirmation_seconds"),
                probability=f["p_up"] if side=="UP" else 1-f["p_up"],fill_status="pending")
            journal["items"].append(item)
            engine.db.execute("INSERT OR IGNORE INTO v3_shadow(slug,bucket,side,ts,data) VALUES(?,?,?,?,?)",
                (c.slug,bucket,side,t,engine.encode_shadow(item)))
    # Persist at most once per minute; the state itself is saved transactionally each tick.
    if journal.get("persisted_bucket")!=bucket or c.end-t<10:
        journal["persisted_bucket"]=bucket
        for item in journal["items"]:
            engine.db.execute("UPDATE v3_shadow SET data=? WHERE slug=? AND bucket=? AND side=?",
                (engine.encode_shadow(item),c.slug,int((item["ts"]-c.start)//60),item["side"]))

def exit(f,book,p,now,theta=API_THETA):
    """Forward net value comparison; cost basis is accounting, not a forecast.
    Confirmation shrinks when settlement nears or the advantage is substantial.
    Stress is a sensitivity, not a certified probability interval."""
    b=book if p["side"]=="UP" else book.opposite()
    n,g,fee=sweep(b.bids,p["qty"],theta=theta)
    if not n:return None,"No executable exit",None,{}
    side=p["side"]
    prob=f["p_up"] if side=="UP" else 1-f["p_up"]
    market=f.get("market",f["p_up"]);market=market if side=="UP" else 1-market
    stress=f.get("stress_probability_"+side.lower())
    tau=f.get("tau",3600)
    net=(g-fee)/n
    # With only spot proxy in the last minute let market corroborate uncertainty;
    # do not classify an unofficial spot tick as a guaranteed payout.
    if tau<=60:prob=min(prob,market)
    reserve=clip(.18*f.get("margin",.04),.003,.025)
    if stress is not None:reserve+=.12*max(0,prob-stress)
    hold=clip(prob-reserve,0,1)
    # Do not sell solely because a temporary model divergence discounts a
    # strong market-supported terminal payout.
    hold=max(hold,min(prob,market)-.005)
    edge=net-hold
    target=clip(10-100*max(0,edge),2,10)
    if tau<120:target=min(target,3)
    event=book.exchange_ts
    prev=p.get("value_exit_state") or {}
    state=None;elapsed=0
    if edge>=FLOOR and event is not None:
        state=dict(policy="v3-value",first=now,first_event=event,last=now,event=event)
        if prev.get("policy")=="v3-value" and 0<=now-prev["last"]<=8 and event>=prev["event"]:
            state=prev.copy()
            if event>prev["event"]:state.update(last=now,event=event)
        elapsed=min(state["last"]-state["first"],state["event"]-state["first_event"])
    required=hold+FLOOR
    diagnostics=dict(probability=prob,market_probability=market,net_liquidation=net,required_net=required,
        hold_expected_value=hold*n,net_exit_value=g-fee,maximum_settlement_payout=n,
        continuation_probability=hold,value_exit_state=state,value_confirmation_seconds=elapsed,
        value_confirmation_target_seconds=target,liquidation_advantage=edge)
    if edge>=FLOOR and elapsed>=target:
        return n,"Sell: executable net value exceeds V3 risk-adjusted settlement",required,diagnostics
    return None,("Hold: awaiting distinct cash-out confirmation" if edge>=FLOOR else
                 "Hold: settlement value outweighs net exit"),required,diagnostics

