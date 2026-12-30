"""Experimental Data Trader six-pattern adaptation to 15-second BTC spot proxies.
Reference: https://www.youtube.com/watch?v=m4WOwgUMQuc (8:05–22:04).
The video favors >=1h; all numeric detection thresholds and 15s adaptation
are uncalibrated engineering choices. Paper execution only.
"""
from dataclasses import asdict
from statistics import median
import math

NAME = "Candle Pattern"
INTERVAL = 15
MIN_GROSS = 10.
MAX_SPEND = 12.50

def body(r): return abs(r[4]-r[1])
def span(r): return r[2]-r[3]
def direction(r): return (r[4]>r[1])-(r[4]<r[1])
def big(r, avg): return span(r)>0 and body(r)>=max(avg, .6*span(r))
def covered(r):
    return (len(r)>=8 and all(isinstance(x,(float,int)) and math.isfinite(x) for x in r[:8])
            and r[2]>=max(r[1],r[4]) and r[3]<=min(r[1],r[4])
            and 0<=r[5]-r[0]<=2 and 0<r[0]+INTERVAL-r[6]<=2 and 0<=r[7]<=2)

def patterns(rows):
    """Return (name, sign, stop, pattern_length) using only fully closed bars."""
    if len(rows)<8:return []
    a,b,c,d=rows[-4:]
    avg=max(.01,median(body(r) for r in rows[:-4][-12:]))
    out=[]
    s=direction(d)
    if not s:return out
    lo=lambda r: min(r[1],r[4])
    hi=lambda r: max(r[1],r[4])
    stop=lambda r:r[3] if s==1 else r[2]
    # Bullish/bearish engulfing: opposite colors; second body covers first.
    if direction(c)==-s and body(d)>body(c) and lo(d)<=lo(c) and hi(d)>=hi(c) and big(d,avg):
        out.append(("Engulfing",s,stop(d),2))
    # Pin bar confirmed by another same-direction closed candle.
    if direction(c)==s and span(c)>0 and body(c)<=.30*span(c):
        wick=lo(c)-c[3] if s==1 else c[2]-hi(c)
        other=c[2]-hi(c) if s==1 else lo(c)-c[3]
        if wick>=.55*span(c) and other<=.25*span(c):
            out.append(("Pin bar",s,stop(c),2))
    # Large impulse, <= half opposite pullback, large resumption.
    if direction(b)==s and direction(c)==-s and big(b,avg) and big(d,avg) and body(c)<=.5*body(b) and s*(d[4]-c[4])>0:
        out.append(("Three-bar continuation",s,stop(c),3))
    if direction(b)==direction(c)==-s and big(b,avg) and body(c)<=.5*body(b) and big(d,avg) and body(d)>=body(b):
        out.append(("Three-bar reversal",s,stop(c),3))
    # Three or more small consolidation bars; close outside their full range.
    tiny=rows[-4:-1]
    if all(body(r)<=.7*avg for r in tiny) and big(d,avg) and body(d)>=1.5*avg:
        bound=max(r[2] for r in tiny) if s==1 else min(r[3] for r in tiny)
        if s*(d[4]-bound)>0:
            out.append(("Consolidation breakout",s,d[1],4))
    if direction(a)==direction(b)==direction(c)==-s and body(a)>body(b)>body(c)>0 and big(d,avg) and s*(d[4]-b[4])>0:
        out.append(("Shrinking-candle reversal",s,stop(c),4))
    return out

def key_levels(prior,tol):
    """Confirmed swing pivots only, with at least two distinct touches."""
    lows=[];highs=[]
    for i in range(1,len(prior)-1):
        l,r,n=prior[i-1:i+2]
        if r[3]<=min(l[3],n[3]) and r[3]<max(l[3],n[3]):lows.append((i,r[3]))
        if r[2]>=max(l[2],n[2]) and r[2]>min(l[2],n[2]):highs.append((i,r[2]))
    def cluster(points):
        return [median([v,w]) for i,v in points for j,w in points if j-i>=2 and abs(v-w)<=tol]
    return cluster(lows),cluster(highs)

def signal(candles,now):
    """Evaluate only the last completed interval, never a forming/partial bar."""
    if not candles:return {"status":"Waiting for complete candles"}
    closed=[r for r in candles if r[0]+INTERVAL<=now]
    if not closed or now-closed[-1][0]-INTERVAL>INTERVAL:
        return {"status":"Waiting for fresh closed candle"}
    rows=[]
    for r in reversed(closed):
        if not covered(r) or (rows and rows[-1][0]-r[0]!=INTERVAL):break
        rows.append(r)
    rows=rows[::-1]
    if len(rows)<10:return {"status":"Building contiguous candle and key-level history"}
    candidates=patterns(rows)
    if not candidates:return {"status":"No confirmed six-pattern setup"}
    for name,s,stop,n in candidates:
        prior=rows[:-n][-24:]
        if len(prior)<6:continue
        tol=max(1.,median(span(r) for r in prior)*.5)
        supports,resistances=key_levels(prior,tol)
        recent=prior[-6:]
        trend=recent[-1][4]-recent[0][4]
        legs=rows[-n:];trigger=legs[-1][4]
        # Support/resistance must be established BEFORE the pattern.
        if name=="Consolidation breakout":
            levels=resistances if s==1 else supports
            hit=[v for v in levels if s*(trigger-v)>0 and s*(legs[-1][1]-v)<=tol and abs(trigger-v)<=3*tol]
            trend_ok=s*trend>=-tol
        elif name=="Three-bar continuation":
            levels=supports if s==1 else resistances
            edge=min(r[3] for r in legs) if s==1 else max(r[2] for r in legs)
            hit=[v for v in levels if abs(edge-v)<=tol and s*(trigger-v)>0]
            trend_ok=s*trend>tol
        else:
            edge=min(r[3] for r in legs) if s==1 else max(r[2] for r in legs)
            # Include previously broken opposite levels as support/resistance flips.
            levels=(supports+resistances) if s==1 else (resistances+supports)
            hit=[v for v in levels if abs(edge-v)<=tol and s*(trigger-v)>0]
            trend_ok=s*trend<-tol
        if not hit or not trend_ok:continue
        risk=s*(trigger-stop)
        if risk<=max(.25,tol*.15):continue
        return dict(status="Confirmed pattern + key level",pattern=name,side="UP" if s==1 else "DOWN",
                    confirmed_at=legs[-1][0]+INTERVAL,entry_spot=trigger,stop=stop,target=trigger+2*s*risk,
                    level=min(hit,key=lambda v:abs(trigger-v)),spot_risk=risk)
    return {"status":"Pattern seen; waiting for matching trend and established key level","pattern":candidates[0][0]}

def tick(v,c,b,ov,now,events,latency,history,arrival_quote,complete,fresh):
    from .model import sweep_details
    from .luxury_quote_policy import theta_at
    delay=(latency or {}).get("arrival_p50_ms")
    if not isinstance(delay,(int,float)) or not math.isfinite(delay) or not 0<=delay<=1500:delay=None
    v["delay_ms"]=delay
    fresh_book=fresh(b,now) and b.source=="stream"
    spot=ov.get("spot")
    spot_ok=(ov.get("slug")==c.slug and isinstance(spot,(int,float)) and math.isfinite(spot)
             and 0<=now-ov.get("at",-1)<=.5 and 0<=now-ov.get("spot_event",-1)<=2)
    p=v["positions"][0] if v["positions"] else None
    if p:
        if p["contract"]["slug"]!=c.slug or not fresh_book:
            v["reason"]="Holding; waiting for executable quote or actual settlement";return
        sb=b if p["side"]=="UP" else b.opposite()
        order=p.get("exit_order")
        if order:
            quote=arrival_quote(order,b,history,now)
            if quote is None:
                if now-order["arrival"]>2:
                    p.pop("exit_order");v["unobservable"]=v.get("unobservable",0)+1
                v["reason"]="Waiting for observed exit-arrival depth";return
            p.pop("exit_order")
            ex=quote if p["side"]=="UP" else quote.opposite()
            q,g,f,_=sweep_details(ex.bids,order["qty"],theta_at(order["arrival"]),participation=.10,limit=order["limit"],side="SELL")
            if q:
                complete(v,p,g-f,f,now,order["reason"],events,NAME,qty=q)
                v["reason"]="Projected full exit" if q==order["qty"] else "Projected partial exit"
            else:
                v["missed"]=v.get("missed",0)+1;v["reason"]="Exit missed; position still exposed"
            return
        q,g,f,legs=sweep_details(sb.bids,p["qty"],theta_at(now),participation=.10,side="SELL")
        if q==p["qty"]:v["equity"]=v["cash"]+g-f
        s=1 if p["side"]=="UP" else -1
        why=p.get("exit_trigger")
        if spot_ok and not why:
            if s*(spot-p["spot_stop"])<=0:why="Pattern invalidation"
            elif s*(spot-p["spot_target"])>=0:why="Spot 2R target"
            if why:p["exit_trigger"]=why
        if why and delay is not None and q and now+delay/1000<c.end and b.exchange_ts>p["event"]:
            p["exit_order"]=dict(qty=q,limit=legs[-1]["price"],event=b.exchange_ts,at=now,arrival=now+delay/1000,reason=p["pattern"]+" · "+why)
            v["reason"]="Projected exit in flight: "+why
        else:v["reason"]=p["pattern"]+" · "+("exit waiting for depth" if why else "monitoring spot stop and target")
        return
    v["equity"]=v["cash"];v["peak"]=max(v["peak"],v["cash"])
    old=v.get("pending")
    if old:
        if old["slug"]!=c.slug or now-old["at"]>3:
            v["pending"]=None;v["unobservable"]=v.get("unobservable",0)+1;v["reason"]="Entry arrival not observable";return
        s=1 if old["side"]=="UP" else -1
        if now<old["arrival"]:
            if spot_ok and (s*(spot-old["spot_stop"])<=0 or s*(spot-old["spot_target"])>=0):
                v["pending"]=None;v["missed"]=v.get("missed",0)+1;v["reason"]="Pattern invalidated before projected arrival"
            return
        if not fresh_book:return
        quote=arrival_quote(old,b,history,now)
        if quote is None:return
        v["pending"]=None
        sb=quote if old["side"]=="UP" else quote.opposite()
        q,g,f,_=sweep_details(sb.asks,old["qty"],theta_at(old["arrival"]),participation=.10,limit=old["limit"],side="BUY")
        if not q or g+f>min(old["budget"],v["cash"])+1e-9:
            v["missed"]=v.get("missed",0)+1;v["reason"]="No executable post-arrival fill";return
        v["cash"]-=g+f;v["fees"]+=f
        v["positions"].append(dict(contract=asdict(c),side=old["side"],qty=q,cost=g+f,fee=f,price=g/q,at=now,event=quote.exchange_ts,
            pattern=old["pattern"],spot_stop=old["spot_stop"],spot_target=old["spot_target"],signal_spot=old["signal_spot"],
            signal_at=old["signal_at"],order_at=old["at"],estimated_arrival=old["arrival"],execution="Projected post-arrival L2"))
        v["last_entry"]={c.slug:now}
        key="full" if q==old["qty"] else "partial";v[key]=v.get(key,0)+1;v["reason"]="Projected "+key+" "+old["pattern"]+" entry";return
    sig=ov.get("candle_signal") or {}
    if not (fresh_book and spot_ok and delay is not None and c.end-now>30):
        v["reason"]="Waiting for fresh spot, streamed depth, measured latency and time remaining";return
    if v["cash"]<MIN_GROSS or v["cash"]<v["peak"]-15:
        v["reason"]="Independent bankroll risk limit";return
    t=sig.get("confirmed_at")
    if not isinstance(t,(int,float)) or not 0<=now-t<=4 or t<=v.get("last_signal_at",0):
        v["reason"]=sig.get("status","Waiting for newly confirmed pattern");return
    s=1 if sig["side"]=="UP" else -1
    # An underlying stop and 2R target are not the same as 2R in contract P&L.
    if s*(spot-sig["stop"])<=0 or s*(sig["target"]-spot)<=0 or abs(spot-sig["entry_spot"])>.35*sig["spot_risk"]:
        v["reason"]="Price moved beyond pattern entry tolerance";return
    sb=b if s==1 else b.opposite()
    if not sb.asks or not sb.bids:return
    ask=sb.asks[0][0];bid=sb.bids[0][0]
    if not .10<=ask<=.80 or ask-bid>.04+1e-9:
        v["reason"]="Contract price or spread outside execution limits";return
    qty=math.ceil(MIN_GROSS/ask-1e-9);budget=min(MAX_SPEND,v["cash"])
    q,g,f,_=sweep_details(sb.asks,qty,theta_at(now),participation=.10,limit=ask,side="BUY")
    q_exit,_,_,_=sweep_details(sb.bids,qty,theta_at(now),participation=.10,side="SELL")
    if q!=qty or q_exit!=qty or g<MIN_GROSS-1e-9 or g+f>budget+1e-9:
        v["reason"]="Insufficient actual entry/exit depth or fee-inclusive budget";return
    v["pending"]=dict(slug=c.slug,side=sig["side"],qty=qty,limit=ask,budget=budget,event=b.exchange_ts,at=now,arrival=now+delay/1000,
        pattern=sig["pattern"],signal_at=t,signal_spot=sig["entry_spot"],spot_stop=sig["stop"],spot_target=sig["target"])
    v["last_signal_at"]=t;v["attempts"]=v.get("attempts",0)+1
    v["reason"]="Projected "+sig["pattern"]+" IOC in flight"
