"""Experimental hourly paper swing hypothesis, separate from settlement EV.

A genuine recent contract-price dip and reversal supported by BTC movement
can justify testing a short-lived retracement. Target is a past-price
scenario, NOT a probability or a validated expectation of future profit.
"""
import math, statistics
from .model import API_THETA, affordable_buy, sweep

LOOKBACK=300
MAX_HOLD=180
MIN_REMAINING=600
PAPER_CAP=.01
MIN_REWARD=.03
STOP_DISTANCE=.065
MIN_STOP_DISTANCE=.04
STOP_BUFFER=.008

def observe(state,slug,now,book,spot):
    """Persist only distinct fresh exchange events, scoped to one contract."""
    if state.get("swing_slug")!=slug:
        state["swing_slug"]=slug
        state["swing_history"]=[]
    rows=state.setdefault("swing_history",[])
    event=book.exchange_ts
    if event is None or not book.valid() or not math.isfinite(spot) or spot<=0:
        return []
    rows=[r for r in rows if 0<=now-r[0]<=LOOKBACK]
    if rows and now-rows[-1][0]>20:rows=[]
    if not rows or event>rows[-1][1]:
        rows.append([now,event,book.mid,book.asks[0][0]-book.bids[0][0],spot])
    state["swing_history"]=rows[-150:]
    return state["swing_history"]

def swing_entry(f,book,rows,cash,equity,now):
    diag={}
    candidates=[]
    for side,b,sign in (("UP",book,1),("DOWN",book.opposite(),-1)):
        p=f["p_up"] if sign==1 else 1-f["p_up"]
        d=diag[side]=dict(strategy="swing",probability=p,reason="Waiting for observed swing history")
        if f.get("contract_seconds")!=3600 or f.get("tau",0)<MIN_REMAINING:
            d["reason"]="Swing: insufficient time before settlement";continue
        if len(rows)<12 or now-rows[0][0]<60 or now-rows[-1][0]>8:
            continue
        if not b.valid() or b.asks[0][0]-b.bids[0][0]>.035:
            d["reason"]="Swing: spread or depth unsuitable";continue
        if f.get("regime")=="high volatility":
            d["reason"]="Swing: unstable volatility";continue
        mid=b.mid
        recent=[(r[0],r[2] if sign==1 else 1-r[2],r[4]) for r in rows if now-r[0]<=90]
        prior=[r[2] if sign==1 else 1-r[2] for r in rows if now-r[0]>20]
        if len(recent)<5 or len(prior)<6:continue
        # A robust observed prior level, rather than a single high print.
        reference=statistics.quantiles(prior,n=4,method="inclusive")[2]
        trough=min(recent,key=lambda r:r[1])
        past=[r for r in recent if r[0]<=now-15]
        if not past:continue
        # Need a visible turn and BTC corroboration, not just a cheap share.
        spot_change=sign*math.log(rows[-1][4]/past[-1][2])
        dip=reference-trough[1]
        bounce=mid-trough[1]
        d.update(dip=dip,bounce=bounce,spot_change=spot_change)
        if not (dip>=.055 and .009<=bounce<=dip*.60 and mid>=past[-1][1]-.003 and spot_change>=.00004):
            d["reason"]="Swing: no corroborated dip and rebound";continue
        if not .12<=mid<=.85:
            d["reason"]="Swing: extreme contract price";continue
        # Revisit part of an observed price range, allowing for exit spread and fee.
        target_mid=trough[1]+.90*dip
        spread=max(b.asks[0][0]-b.bids[0][0],statistics.median(r[3] for r in rows))
        target_bid=target_mid-spread/2
        target_net=target_bid-API_THETA*target_bid*(1-target_bid)
        ask=b.asks[0][0]
        effective=ask+API_THETA*ask*(1-ask)
        reward=target_net-effective
        d.update(target_net=target_net,required_edge=MIN_REWARD,lower=target_net,best_net_edge=reward,exposure_cap=PAPER_CAP)
        if reward<MIN_REWARD:
            d["reason"]="Swing: retracement cannot cover round-trip costs and risk";continue
        budget=min(cash,equity*PAPER_CAP,f.get("window_risk_remaining",equity*.05),
                   f.get("portfolio_risk_remaining",float("inf")))
        q=max(0,int(budget/ask))
        n,g,fees,_=affordable_buy(b.asks,q,budget,target_net,MIN_REWARD)
        if not n:
            d["reason"]="Swing: no affordable executable depth";continue
        # Check present exit depth as well; a thin book is not a usable swing market.
        m,v,h=sweep(b.bids,n)
        initial_cost=(g+fees-v+h)/n
        stop_distance=max(MIN_STOP_DISTANCE,initial_cost+STOP_BUFFER)
        if m!=n or stop_distance>STOP_DISTANCE:
            d["reason"]="Swing: initial liquidation cost or depth too poor";continue
        edge=target_net-(g+fees)/n
        floor=max(MIN_REWARD,stop_distance)
        d.update(stop_distance=stop_distance,initial_liquidation_cost=initial_cost,required_edge=floor)
        if edge<floor:
            d["reason"]="Swing: retracement cannot cover round-trip costs and risk";continue
        d.update(reason="Qualifies",qty=n,net_edge=edge,budget=budget)
        candidates.append((edge,side,n,target_net))
    return max(candidates,default=None),diag

def swing_exit(f,book,pos,now):
    """Separate risk/target exits; do not confuse target with settlement chance."""
    b=book if pos["side"]=="UP" else book.opposite()
    n,g,fees=sweep(b.bids,pos["qty"])
    if n<=0:return None,"Swing: no executable exit",None,{}
    net=(g-fees)/n
    basis=pos["cost"]/pos["qty"]
    target=pos["swing_target_net"]
    stop=max(.005,basis-pos.get("swing_stop_distance",STOP_DISTANCE))
    age=now-pos["opened"]
    d=dict(strategy="swing",net_liquidation=net,required_net=target,
           target_net=target,stop_net=stop,age_seconds=age,net_exit_value=g-fees)
    if net>=max(target,basis+MIN_REWARD):
        return n,"Swing: realized retracement target",max(target,basis+MIN_REWARD),d
    if net<=stop or age>=MAX_HOLD or f.get("tau",0)<=300:
        d["required_net"]=max(0,net-.015)
        return n,"Swing: stop or time-limit exit",d["required_net"],d
    return None,"Swing: holding for observed-range target",target,d

