"""Manual-style BTC 15m PAPER experiment. No order endpoints or signing.
Spot median is an uncalibrated proxy for the official BRTI reference.
"""
import math
from dataclasses import asdict
from .model import sweep_details, fee
from .luxury_quote_policy import theta_at

NAME="Manual Scalper"
START=50.
LOCK=.75

def context(rows, spot, now, strike, fast_rows=()):
    """Causal 1s history; current received spot can ignite between seconds."""
    x={"spot":spot,"distance":spot-strike,"at":now}
    def at(t):
        return next((p for u,p in reversed(rows) if u<=t and t-u<=1.5),None)
    p2,p4=at(now-2),at(now-4)
    flat=[p for t,p in rows if now-10<=t<=now-2]
    if p2 is not None and p4 is not None and len(flat)>=6:
        x.update(move=spot-p2,prior=p2-p4,flat=max(flat)-min(flat))
    # Separate subsecond event trace: previous points must already have
    # been received, never a future local maximum/minimum.
    recent=[(t,p) for t,p in fast_rows if now-6<=t<now]
    prior_tick=next(((t,p) for t,p in reversed(recent) if p!=spot),None)
    if len(recent)>=2 and prior_tick and now-prior_tick[0]<=1.25:
        high=max(recent,key=lambda item:(item[1],item[0]))
        low=min(recent,key=lambda item:(item[1],-item[0]))
        x.update(fast_move=spot-prior_tick[1],fast_age=now-prior_tick[0],
                 high=high[1],high_at=high[0],low=low[1],low_at=low[0],
                 rise_before_high=high[1]-min((p for t,p in recent if t<=high[0]),default=high[1]),
                 fall_before_low=max((p for t,p in recent if t<=low[0]),default=low[1])-low[1])
    h=next(((t,p) for t,p in rows if now-3700<=t<=now-2700),None)
    if h:x["hour_move"]=spot-h[1];x["hour_coverage"]=now-h[0]
    return x

def delay_ms(latency):
    p=(latency or {}).get("arrival_p90_ms")
    if p is None:p=(latency or {}).get("arrival_p50_ms")
    if p is None or not 0<=p<=1500:return None
    # Measured network proxy plus explicit processing/matching uncertainty.
    # Not a measured order latency.
    return max(250.,p+150.)

def candidate(c,book,ov,now):
    x=ov.get("manual_context") or {}
    if ov.get("slug")!=c.slug or not 0<=now-ov.get("spot_event",-1)<=1.5:return None,"Waiting for fresh spot proxy"
    if not 0<=now-x.get("at",-1)<=.5:return None,"Waiting for current spot context"
    remaining=c.end-now;elapsed=now-c.start
    # First counter-move from an ALREADY observed local extremum. No
    # 10/20-second directional confirmation and no near-strike restriction.
    reversals=[];rejections=[]
    for side,sb,direction in (("UP",book,1),("DOWN",book.opposite(),-1)):
        ask,bid=sb.asks[0][0],sb.bids[0][0]
        if not .15<=ask<=.65:continue
        if remaining<12 or elapsed<0:rejections.append(side+": insufficient time");continue
        if ask-bid>.035+1e-9:rejections.append(side+": wide spread");continue
        if "fast_move" not in x:rejections.append(side+": warming fast event trace");continue
        scale=max(.50,ov.get("volatility",.35)*.70)
        extreme=x["low"] if direction==1 else x["high"]
        extreme_at=x["low_at"] if direction==1 else x["high_at"]
        prior=x["fall_before_low"] if direction==1 else x["rise_before_high"]
        snap=direction*(x["spot"]-extreme)
        if not 0<now-extreme_at<=2.0 or prior<scale*2 or snap<scale or direction*x["fast_move"]<=0:
            rejections.append(side+": no fresh turn");continue
        tier="standard" if ask-bid<=.025+1e-9 else "probe"
        reversals.append((snap,side,"reversal",tier,sb))
    if reversals:
        _,side,mode,tier,sb=max(reversals,key=lambda o:o[0])
        return (side,mode,tier,sb),"Fast observed reversal (paper)"
    trend_reason="Fast reversal rejected: "+"; ".join(rejections) if rejections else None
    if "move" not in x:return None,trend_reason or "Warming short momentum"
    if not (0<=elapsed<=300 or 30<=remaining<=90):return None,trend_reason or "No fast reversal; underdog window closed"
    late=30<=remaining<=90
    if late and not 2<=abs(x["distance"])<=10:return None,trend_reason or "Late: proxy not $2–$10 from strike"
    if late and x["flat"]>2:return None,trend_reason or "Late: waiting for flatness"
    if not late and "hour_move" not in x:return None,trend_reason or "Early: warming prior-hour context"
    opts=[]
    for side,sb,direction in (("UP",book,1),("DOWN",book.opposite(),-1)):
        move=x["move"]*direction;accel=(x["move"]-x["prior"])*direction
        if move<.75 or accel<.5 or direction*x["distance"]>=0:continue
        if not late and direction*x["hour_move"]<0 and x["flat"]<3:continue
        ask=sb.asks[0][0];bid=sb.bids[0][0]
        if not .05<=ask<=(.20 if late else .35):continue
        if ask-bid>.04:continue
        tier="strong" if move>=1.25 and ask-bid<=.02 else "standard" if ask-bid<=.025 else "probe"
        opts.append((move,side,"late" if late else "early",tier,sb))
    if not opts:return None,trend_reason or "No qualifying underdog ignition or fast reversal"
    _,side,mode,tier,sb=max(opts,key=lambda o:o[0])
    return (side,mode,tier,sb),"Signal"

def budget(v,mode,tier):
    peak=v.setdefault("capital_peak",START);reserve=round(LOCK*max(0.,peak-START),2)
    available=max(0.,v["cash"]-reserve)
    risk=2.5 if tier=="probe" else 5.
    group=[t["net"]/t["risk"] for t in v.get("completed",[]) if t["mode"]==mode and t["tier"]==tier and t["risk"]>0]
    v["protected_profit"]=reserve
    v["estimated_resale_win_rate"]=sum(i>0 for i in group)/len(group) if group else None
    v["sample_n"]=len(group)
    v["mean_return"]=sum(group)/len(group) if group else None
    if len(group)>=30:
        mean=sum(group)/len(group)
        if mean<=0:return 0.
        from statistics import stdev
        if tier=="strong" and mean-1.96*stdev(group)/math.sqrt(len(group))>0 and v["cash"]>=peak-1e-8:risk=7.5
    if v["cash"]<peak*.9-1e-8:risk*=.5
    return math.floor(min(risk,available*(.15 if risk>5 else .10))*100)/100

def entry_plan(sb,risk,now):
    ask=sb.asks[0][0];theta=theta_at(now)
    if risk<1:return None
    qty=min(math.floor(risk/ask),int(sb.asks[0][1]))
    while qty and qty*ask+fee(qty,ask,theta)>risk+1e-9:qty-=1
    if not qty:return None
    q,g,f,_=sweep_details(sb.asks,qty,theta,participation=1.,limit=ask,side="BUY")
    if q!=qty or g+f<risk-max(.25,ask+fee(1,ask,theta)+.01):return None
    n,payout,ef,_=sweep_details(sb.bids,qty,theta,participation=1.,side="SELL")
    cost=g+f;scenario=min(.95,ask*2)
    if n!=qty or cost-payout+ef>.4*cost or qty*scenario-fee(qty,scenario,theta)-cost<.4*cost:return None
    return qty,ask

def close(v,p,payout,fee_paid,now,reason,events,qty,complete):
    final=qty==p["qty"];risk=p["initial_risk"];mode=p["mode"];tier=p["tier"]
    net=p.get("closed_net",0)+payout-p["cost"]*qty/p["qty"]
    complete(v,p,payout,fee_paid,now,reason,events,NAME,qty)
    if final:
        v["completed"]=(v.get("completed",[])+[dict(net=net,risk=risk,mode=mode,tier=tier)])[-200:]
        v["capital_peak"]=max(v.get("capital_peak",START),v["cash"])
        v["protected_profit"]=round(LOCK*max(0.,v["capital_peak"]-START),2)
        v["last_close"]=now

def tick(v,c,b,ov,now,events,latency,history,arrival_quote,complete):
    v.setdefault("capital_peak",START);v.setdefault("protected_profit",0.)
    v["delay_ms"]=delay_ms(latency);v["reference"]="Uncalibrated spot proxy (not BRTI)"
    delay=v["delay_ms"]
    fresh=b is not None and b.source=="stream" and b.exchange_ts is not None and 0<=now-b.exchange_ts<=1.5 and b.fresh(now,1.5)
    p=v["positions"][0] if v["positions"] else None
    if p:
        if p["contract"]["slug"]!=c.slug or not fresh:
            v["reason"]="Holding; awaiting fresh quote or official settlement";return
        sb=b if p["side"]=="UP" else b.opposite()
        if p.get("exit_order"):
            intent=p["exit_order"];quote=arrival_quote(intent,b,history,now)
            if quote is None:
                if now-intent["arrival"]>2:p.pop("exit_order");v["unobservable"]=v.get("unobservable",0)+1
                v["reason"]="Waiting for post-arrival exit evidence";return
            p.pop("exit_order");ex=quote if p["side"]=="UP" else quote.opposite()
            q,g,f,_=sweep_details(ex.bids,intent["qty"],theta_at(intent["arrival"]),participation=1.,limit=intent["limit"],side="SELL")
            if q:
                close(v,p,g-f,f,now,intent["reason"],events,q,complete);v["reason"]="Projected exit "+("full" if q==intent["qty"] else "partial")
            else:v["missed"]=v.get("missed",0)+1;v["reason"]="Projected exit missed; risk remains"
            return
        q,g,f,legs=sweep_details(sb.bids,p["qty"],theta_at(now),participation=1.,side="SELL")
        pnl=(g-f-p["cost"] if q==p["qty"] else None)
        if pnl is not None:
            v["equity"]=v["cash"]+g-f;p["peak_net"]=max(p.get("peak_net",0.),pnl)
        risk=p["initial_risk"];age=now-p["at"];late=p["mode"]=="late"
        trend=p["mode"] in ("trend","reversal")
        stop=risk*(.25 if trend else .30 if risk>5 else .60)
        why=None
        if pnl is not None:
            if pnl>=risk*(.35 if trend else 1):why="Fast reward capture"
            elif pnl<=-stop:why="Risk exit"
            elif p["peak_net"]>=.25*risk and pnl<=p["peak_net"]-.10*risk:why="Profit retracement"
            elif pnl>=.25*risk and ((ov.get("manual_context") or {}).get("fast_move",(ov.get("manual_context") or {}).get("move",0)))*(1 if p["side"]=="UP" else -1)<0:why="Momentum reversed"
        if not why and (age>=(8 if late else 90 if trend else 180) or c.end-now<=8):why="Time risk exit"
        if why and delay is not None and q and now+delay/1000<c.end and b.exchange_ts>p["event"]:
            p["exit_order"]=dict(qty=q,limit=legs[-1]["price"],event=b.exchange_ts,at=now,arrival=now+delay/1000,reason=why)
            v["reason"]="Projected exit in flight: "+why
        else:v["reason"]="Monitoring executable paper cash-out"
        return
    v["equity"]=v["cash"]
    old=v.get("pending")
    if old:
        if old["slug"]!=c.slug or now-old["at"]>3 or c.end-now<=8:
            v["pending"]=None;v["unobservable"]=v.get("unobservable",0)+1;v["reason"]="Entry evidence expired";return
        # Cancel a fast reversal only on observed invalidation BEFORE
        # projected arrival. Do not use later spot information to erase a fill.
        if old["mode"]=="reversal" and now<old["arrival"]:
            x=ov.get("manual_context") or {}
            direction=1 if old["side"]=="UP" else -1
            if (ov.get("slug")==c.slug and 0<=now-x.get("at",-1)<=.5
                    and direction*(x.get("spot",old["signal_spot"])-old["signal_spot"])<-old["invalidate"]):
                v["pending"]=None;v["missed"]=v.get("missed",0)+1;v["reason"]="Fast turn invalidated before arrival";return
        if not fresh:return
        quote=arrival_quote(old,b,history,now)
        if quote is None:return
        v["pending"]=None
        if old["mode"]=="trend":
            signal,_=candidate(c,quote,ov,now)
            if not signal or signal[0]!=old["side"] or signal[1]!="reversal":
                v["missed"]=v.get("missed",0)+1;v["reason"]="Trend no longer confirmed at observed arrival";return
        sb=quote if old["side"]=="UP" else quote.opposite()
        q,g,f,_=sweep_details(sb.asks,old["qty"],theta_at(old["arrival"]),participation=1.,limit=old["limit"],side="BUY")
        if not q or g+f>min(old["budget"],v["cash"]-v["protected_profit"])+1e-9:
            v["missed"]=v.get("missed",0)+1;v["reason"]="Projected entry missed";return
        v["cash"]-=g+f;v["fees"]+=f
        v["positions"].append(dict(contract=asdict(c),side=old["side"],qty=q,cost=g+f,fee=f,price=g/q,at=now,event=quote.exchange_ts,mode=old["mode"],tier=old["tier"],initial_risk=g+f,peak_net=0.,order_at=old["at"],estimated_arrival=old["arrival"],execution="Projected post-arrival L2"))
        if old["mode"]=="reversal":v["last_reversal"]=old.get("reversal_key")
        v["last_entry"]={c.slug:now};key="full" if q==old["qty"] else "partial";v[key]=v.get(key,0)+1;v["reason"]="Projected "+key+" entry"
        return
    if not fresh or delay is None:
        v["reason"]="Awaiting fresh stream and measured transport";return
    if now-v.get("last_close",0)<.25 or ov.get("spot_event",0)<=v.get("last_signal_event",0):
        v["reason"]="Waiting for a new momentum event";return
    sig,reason=candidate(c,b,ov,now)
    if sig is None:v["reason"]=reason;return
    side,mode,tier,sb=sig
    x=ov.get("manual_context") or {}
    key=[c.slug,side,x.get("low_at" if side=="UP" else "high_at")]
    if mode=="reversal" and v.get("last_reversal")==key:
        v["reason"]="Waiting for a new local turn";return
    amount=budget(v,mode,tier);plan=entry_plan(sb,amount,now)
    if not plan:v["reason"]="Capital, spread or exit-depth gate";return
    qty,limit=plan
    v["pending"]=dict(slug=c.slug,side=side,mode=mode,tier=tier,event=b.exchange_ts,at=now,arrival=now+delay/1000,limit=limit,qty=qty,budget=amount)
    if mode=="reversal":
        v["pending"].update(signal_spot=x["spot"],invalidate=max(.50,ov.get("volatility",.35)*.70),reversal_key=key)
    v["last_signal_event"]=ov["spot_event"];v["attempts"]=v.get("attempts",0)+1;v["reason"]="Projected "+mode+" entry in flight"
