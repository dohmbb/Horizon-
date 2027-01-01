"""Experimental $50 paper strategies, independent BTC probability and observed-depth execution.
No authenticated API, contract prices excluded from probability inputs.
"""
from collections import deque
from dataclasses import asdict
from statistics import median, NormalDist
from . import manual_scalper, candle_pattern
import math, time, copy, threading, os

NAMES=("Quant","Profit Scalper")
BANKROLL=50.
MIN_GROSS=10.
MAX_SPEND=12.50
MAX_AGE=2.
OPEN_SECONDS=60.
OPEN_VERSION='opening-v3'
CDF=NormalDist().cdf

def account():
    return dict(cash=BANKROLL, realized=0.,fees=0.,positions=[],trades=[],wins=0,losses=0,
                reason="Waiting for fresh 15-minute market",peak=BANKROLL,equity=BANKROLL,
                pending=None,last_entry={}, history=[])

def state(s):
    d=s.setdefault("duo",dict(models={},overlay={},series=[],evaluation={},scores={},version="duo-experimental-v1"))
    if os.getenv("HORIZON_DUO_ONLY","0")=="1":
        d["models"]={}
    elif not d.get("models"):
        d["models"]={n:account() for n in NAMES}
    return d

def enable_manual(s):
    if os.getenv("HORIZON_DUO_ONLY","0")=="1":return None
    state(s)["models"].setdefault(candle_pattern.NAME, account())
    return state(s)["models"].setdefault(manual_scalper.NAME, account())

def opening_state(d):
    return d.setdefault("opening",dict(wins=0,losses=0,missed=0,pending={},recent=[],last_window=None,latest=None))

def opening_capture(records,c,ov,now):
    """Lock one independent, causal prediction in the first 60 seconds; never backfill."""
    start=int(now//900)*900
    for key in list(records):
        r=records[key]
        if r["status"]=="waiting" and now>=r["start"]+OPEN_SECONDS:
            r["status"]="missed";r.pop("candidate_side",None);r.pop("candidate_probability",None)
    key=str(start)
    if 0<=now-start<OPEN_SECONDS and key not in records:
        records[key]=dict(start=start,status="waiting")
    r=records.get(key)
    if not r or r["status"]!="waiting":return
    r.pop("candidate_side",None);r.pop("candidate_probability",None)
    r["reason"]="Waiting for verified current-window market and price to beat"
    if not c or c.start!=start:return
    r["reason"]=ov.get("status","Waiting for fresh spot forecast")
    prob=ov.get("up")
    event=ov.get("spot_event")
    if (not isinstance(prob,(float,int)) or isinstance(prob,bool) or not 0<=prob<=1 or ov.get("slug")!=c.slug
            or not isinstance(event,(float,int)) or not 0<=now-event<=MAX_AGE):return
    raw=ov.get("raw_up",prob)
    elapsed=now-start
    margin=.025 if elapsed<20 else .015 if elapsed<40 else .005 if elapsed<55 else 0.
    if prob!=.5:
        r.update(candidate_side="UP" if prob>.5 else "DOWN",candidate_probability=max(prob,1-prob))
    if not isinstance(raw,(float,int)) or not 0<=raw<=1:
        r["reason"]="Waiting for valid raw estimate";return
    if prob==.5 or (raw-.5)*(prob-.5)<=0:
        r["reason"]="Spot estimates disagree or are neutral";return
    if abs(prob-.5)+1e-12<margin:
        r["reason"]="Waiting for stronger directional signal";return
    side="UP" if prob>.5 else "DOWN"
    r.update(status="locked",slug=c.slug,contract=asdict(c),at=now,seconds=elapsed,
             side=side,initial_probability=prob if side=="UP" else 1-prob,initial_up=prob,forecast_version=OPEN_VERSION,
             source=ov.get("opening_source","multi-venue spot"),reason="Locked until settlement")

def ingest_openings(s,records):
    o=opening_state(state(s));changed=False
    for r in sorted(records,key=lambda x:x["start"]):
        if r["status"] not in ("locked","missed") or (o["last_window"] is not None and r["start"]<=o["last_window"]):continue
        r=copy.deepcopy(r);o["last_window"]=r["start"];o["latest"]=r;changed=True
        if r["status"]=="missed":o["missed"]+=1
        else:o["pending"][r["slug"]]=r
    return changed

def check_opening_rollover(d,current,now):
    """The next verified 15m strike uses the same BRTI boundary average.
    Display a provisional price result; official settlement alone updates scores.
    """
    if not current or not current.start<=now<current.end or current.end-current.start!=900:return False
    if not math.isfinite(current.strike) or current.strike<=0:return False
    changed=False
    for r in opening_state(d)["pending"].values():
        old=r["contract"]
        if old["end"]!=current.start or old["end"]-old["start"]!=900:continue
        outcome="UP" if current.strike>=old["strike"] else "DOWN"
        check=dict(outcome=outcome,correct=r["side"]==outcome,price=current.strike,source="next official price to beat")
        if r.get("price_check")!=check:r["price_check"]=check;changed=True
    return changed

def settlement_retry_delay(c,now,opening_pending,error):
    # Fast retries around the boundary; back off for rate limits and old windows.
    if getattr(error,"status",None)==429:return 15
    return 2 if opening_pending and 0<=now-c.end<60 else 15

def settlement_priority(c,now,opening_pending):
    return (not (opening_pending and 0<=now-c.end<60),c.end,c.slug)

def resolve_opening(d,c,outcome,now):
    o=opening_state(d);r=o["pending"].pop(c.slug,None)
    if r is None:return
    won=(r["side"]=="UP")==bool(outcome);o["wins"]+=int(won);o["losses"]+=int(not won)
    r={**r,"status":"won" if won else "lost","outcome":"UP" if outcome else "DOWN","resolved_at":now}
    o["recent"]=sorted(o["recent"]+[r],key=lambda x:x["start"])[-20:]
    if o["latest"] and o["latest"].get("slug")==c.slug:o["latest"]=r

def risk_meter(price,sigma,remaining):
    """Brownian two-sided barrier-excursion proxy; 0–10 scales estimated risk.
    The threshold is 0.05% of current BTC in the next 60s or until close.
    This is an uncalibrated model, not an observed frequency."""
    span=min(60.,max(0.,remaining));threshold=price*.0005
    if price<=0 or sigma<=0 or span<=0:return dict(score=0.,threshold=threshold,horizon=span)
    z=threshold/(sigma*math.sqrt(span))
    if z>=3:
        # Rare excursions: overlap of upper/lower hits negligible; union bound.
        hit=min(1.,4*CDF(-z))
    else:
        v=math.pi**2/(8*z*z)
        survival=4/math.pi*sum((-1)**k*math.exp(-(2*k+1)**2*v)/(2*k+1) for k in range(24))
        hit=max(0.,min(1.,1-survival))
    return dict(score=10*hit,threshold=threshold,horizon=span)

def fresh(book,now):
    return book is not None and book.exchange_ts is not None and 0<=now-book.exchange_ts<=MAX_AGE and book.fresh(now,MAX_AGE)

def opening_observed_at(book,now):
    """Forecast-only observation time: dated exchange event, or explicitly
    validated uncached HTTP response age. Never used as an execution timestamp."""
    if fresh(book,now):return book.exchange_ts
    if book and book.source=="rest" and book.exchange_ts is None and book.cache_age is not None and book.fresh(now,MAX_AGE):
        observed=book.received-book.cache_age
        if 0<=now-observed<=MAX_AGE:return observed
    return None

class Estimator:
    """Independent spot-only causal estimator; not empirically calibrated."""
    def __init__(self,min_venues=2,opening_only=False):
        self.min_venues=min_venues;self.opening_only=opening_only
        self.rows=deque(maxlen=3700)
        self.last_events={}
        self.filtered=None
    def observe(self,spots,now):
        active={};events={}
        for name,b in spots.items():
            if name=="Polymarket US":continue
            event=opening_observed_at(b,now) if self.opening_only else b.exchange_ts if fresh(b,now) else None
            if event is not None:active[name]=b;events[name]=event
        if len(active)<self.min_venues:return None
        if any(t<self.last_events.get(k,0) for k,t in events.items()):return None
        price=median([b.mid for b in active.values()])
        imbalance=median([b.imbalance for b in active.values()])
        dispersion=max(abs(b.mid-price) for b in active.values())
        if events!=self.last_events:
            # Timestamp observations at actual receipt; never backdate into the settlement average.
            if not self.rows or int(now)>int(self.rows[-1][0]):self.rows.append((now,price))
            self.last_events=events
        return price,imbalance,dispersion,len(active),min(events.values())
    def forecast(self,c,spots,now):
        r=self.observe(spots,now)
        blank=dict(status="Waiting for fresh spot books" if self.min_venues==1 else "Waiting for two fresh spot books",up=None,down=None,at=now,
                   slug=c.slug,start=c.start,end=c.end,strike=c.strike,method="Stabilized uncalibrated spot proxy; official BRTI average not directly observed")
        if not r or not c.start<=now<c.end:return blank
        price,imbalance,dispersion,count,spot_event=r
        blank.update(spot=price,difference=price-c.strike,venues=count,imbalance=imbalance,spot_event=spot_event)
        rows=[(t,p) for t,p in self.rows if now-180<=t<=now]
        moves=[((p-q),t-u) for (u,q),(t,p) in zip(rows,rows[1:]) if 0<t-u<=3]
        short=[(t,p) for t,p in rows if now-20<=t<=now]
        if len(moves)<30 or len(short)<12:
            blank["status"]="Warming up spot volatility and momentum";return blank
        sig=max(price*.000025,math.sqrt(sum(d*d for d,dt in moves)/sum(dt for d,dt in moves)))
        momentum=(price-short[0][1])/max(1,now-short[0][0])
        blank.update(volatility=sig,momentum=momentum,risk=risk_meter(price,sig,c.end-now))
        # Blend short and longer spot moves. Avoid projecting a brief
        # reversal or pressure spike as if it persists to settlement.
        long=[(t,p) for t,p in rows if now-60<=t<=now]
        long_momentum=(price-long[0][1])/max(1,now-long[0][0])
        drift=max(-sig*.20,min(sig*.20,momentum*.06+long_momentum*.14+imbalance*sig*.05))
        future=[];past=[]
        for t in range(int(c.end)-60,int(c.end)):
            if t>now:future.append(t-now)
            else:
                sample=next((p for u,p in reversed(rows) if u<=t and t-u<=1),None)
                if sample is None:
                    blank["status"]="Missing samples in final settlement averaging interval";return blank
                past.append(sample)
        mean=(sum(past)+sum(price+drift*min(t,20) for t in future))/60
        n=len(future)
        variance=sig*sig*sum((2*(n-i)-1)*t for i,t in enumerate(future))/3600
        # Proxy/model error floor remains even if spot path is known.
        uncertainty=math.sqrt(variance+max(price*.00025,dispersion)**2)
        baseline=(sum(past)+sum(price for _ in future))/60
        baseline_up=max(.01,min(.99,CDF((baseline-c.strike+.005)/uncertainty)))
        raw=max(.01,min(.99,CDF((mean-c.strike+.005)/uncertainty)))
        remaining=c.end-now
        # Conservative shrinkage is a prior, not a calibrated win rate.
        # Reduce shrinkage and lag near settlement, where the known average matters.
        weight=.70+.22*max(0.,1-remaining/180)
        target=.5+weight*(raw-.5)
        last=self.filtered
        if last and last[0]==c.slug and 0<=now-last[1]<=15:
            dt=now-last[1]
            half_life=2.+6.*min(1.,remaining/120.)
            alpha=1-math.exp(-math.log(2)*dt/half_life)
            rate=.025+.055*max(0.,1-remaining/60.)
            change=max(-rate*dt,min(rate*dt,alpha*(target-last[2])))
            prob=last[2]+change
        else:prob=target
        self.filtered=(c.slug,now,prob)
        return dict(blank,status="Stabilized experimental estimate",up=prob,down=1-prob,raw_up=raw,forecast_version="conservative-v2",volatility=sig,
                    momentum=momentum,forecast_mean=mean,uncertainty=uncertainty,
                    proxy_samples=len(past),spot=price,baseline_up=baseline_up,spot_event=spot_event,risk=risk_meter(price,sig,c.end-now))

def complete(v,p,payout,fee,now,reason,events=None,name=None,qty=None):
    qty=p["qty"] if qty is None else qty
    if not 0<qty<=p["qty"]:raise ValueError("Invalid close quantity")
    cost=p["cost"]*qty/p["qty"];entry_fee=p["fee"]*qty/p["qty"]
    net=payout-cost;v["cash"]+=payout;v["realized"]+=net;v["fees"]+=fee
    trade=dict(p,qty=qty,cost=cost,fee=entry_fee,net=net,payout=payout,closed=now,reason=reason,exit_fee=fee)
    v["trades"].append(trade)
    if events is not None:events.append((f'duo:{name}:{p["contract"]["slug"]}:{p["at"]}:{now}:{qty}',trade))
    v["trades"]=v["trades"][-100:];v["history"].append([now,v["realized"]])
    v["history"]=v["history"][-500:]
    p["qty"]-=qty;p["cost"]-=cost;p["fee"]-=entry_fee;p["closed_net"]=p.get("closed_net",0)+net
    if not p["qty"]:
        v["wins"]+=int(p["closed_net"]>0);v["losses"]+=int(p["closed_net"]<0)
        v["positions"].remove(p);v["equity"]=v["cash"];v["peak"]=max(v["peak"],v["cash"])

def arrival_quote(intent,b,history,now):
    candidates=[q for q in (*history,b) if q.source=="stream" and q.exchange_ts is not None
                and intent["arrival"]<=q.exchange_ts<=min(now,intent["arrival"]+2)
                and q.received<=now and q.exchange_ts>intent["event"] and q.valid()]
    return min(candidates,key=lambda q:q.exchange_ts,default=None)

def resolve(s,c,outcome,now,events=None):
    if outcome not in (0,1) or now<c.end:raise ValueError("Invalid official outcome")
    d=state(s)
    resolve_opening(d,c,outcome,now)
    record=d.setdefault("evaluation",{}).pop(c.slug,None)
    if record:
        for horizon,p in record["samples"].items():
            sc=d.setdefault("scores",{}).setdefault(horizon,dict(n=0,brier_sum=0.,correct=0))
            sc["n"]+=1;sc["brier_sum"]+=(p-outcome)**2;sc["correct"]+=int((p>=.5)==bool(outcome))
            base=record.get("baseline",{}).get(horizon)
            if base is not None:
                sc["baseline_n"]=sc.get("baseline_n",0)+1;sc["baseline_brier_sum"]=sc.get("baseline_brier_sum",0.)+(base-outcome)**2
                sc["paired_brier_sum"]=sc.get("paired_brier_sum",0.)+(p-outcome)**2
    for name,v in d["models"].items():
        if (v.get("pending") or {}).get("slug")==c.slug:
            v["pending"]=None;v["unobservable"]=v.get("unobservable",0)+1
        for p in list(v["positions"]):
            if p["contract"]["slug"]==c.slug:
                payout=p["qty"]*int((p["side"]=="UP")==bool(outcome))
                if name==manual_scalper.NAME:manual_scalper.close(v,p,payout,0,now,"Official settlement",events,p["qty"],complete)
                else:complete(v,p,payout,0,now,"Official settlement",events,name)

def tick(s,c,b,overlay,now,events=None,latency=None,history=()):
    """First fresh quote creates an intent; later quote confirms it.
    Orders are paper, displayed-depth simulations, not real exchange fills.
    """
    from .model import sweep_details
    from .luxury_quote_policy import theta_at
    from dataclasses import asdict
    d=state(s);d["overlay"]=overlay
    if overlay.get("up") is not None:
        records=d.setdefault("evaluation",{})
        if c.slug in records or len(records)<128:
            rec=records.setdefault(c.slug,dict(contract=asdict(c),samples={}))
            for seconds in (300,180,60,15):
                if seconds-5<c.end-now<=seconds:
                    key=str(seconds)+("-v2" if overlay.get("forecast_version")=="conservative-v2" else "")
                    rec["samples"].setdefault(key,overlay["up"])
                    if overlay.get("baseline_up") is not None:rec.setdefault("baseline",{}).setdefault(key,overlay["baseline_up"])

    if overlay.get("spot") is not None:
        point=[int(now),overlay["spot"],overlay.get("up"),overlay.get("contract_up_mid")]
        series=d["series"]
        if series and series[-1][0]<c.start:series.clear()
        if not series or point[0]>=series[-1][0]+5:series.append(point)
        d["series"]=series[-181:]
    for name,v in d["models"].items():
        if name==manual_scalper.NAME:
            manual_scalper.tick(v,c,b,overlay,now,events,latency,history,arrival_quote,complete);continue
        if name==candle_pattern.NAME:
            candle_pattern.tick(v,c,b,overlay,now,events,latency,history,arrival_quote,complete,fresh);continue
        p=v["positions"][0] if v["positions"] else None
        if p:
            if p["contract"]["slug"]!=c.slug or not fresh(b,now) or b.source!="stream":
                v["reason"]="Holding; awaiting fresh quote or official settlement";continue
            sb=b if p["side"]=="UP" else b.opposite()
            exit_order=p.get("exit_order")
            if exit_order:
                quote=arrival_quote(exit_order,b,history,now)
                if quote is None:
                    if now-exit_order["arrival"]>2:
                        p.pop("exit_order");v["unobservable"]=v.get("unobservable",0)+1
                    v["reason"]="Waiting for observable exit arrival";continue
                p.pop("exit_order")
                ex=quote if p["side"]=="UP" else quote.opposite()
                q,g,fee,_=sweep_details(ex.bids,exit_order["qty"],theta_at(exit_order["arrival"]),participation=1.,limit=exit_order["limit"],side="SELL")
                if q:
                    complete(v,p,g-fee,fee,now,exit_order["reason"],events,name,qty=q)
                    v["reason"]="Projected exit full" if q==exit_order["qty"] else "Projected exit partial"
                else:v["reason"]="Projected exit missed; position retained"
                continue
            q,g,fee,legs=sweep_details(sb.bids,p["qty"],theta_at(now),participation=1.,side="SELL")
            if q!=p["qty"]:v["reason"]="Insufficient full exit depth";continue
            net=g-fee-p["cost"];v["equity"]=v["cash"]+g-fee
            v["peak"]=max(v["peak"],v["equity"])
            delay=(latency or {}).get("arrival_p50_ms")
            if name=="Profit Scalper" and b.exchange_ts>p["event"] and delay is not None and 0<=delay<=1500:
                if net>=1.25 or (net<=-1.00 and now-p["at"]>=2) or c.end-now<=12 or now-p["at"]>=60:
                    p["exit_order"]=dict(qty=q,limit=legs[-1]["price"],event=b.exchange_ts,at=now,arrival=now+delay/1000,
                                         reason="Scalp profit" if net>=1.25 else "Scalp risk/time exit")
                    v["reason"]="Projected scalp exit in flight";continue
            v["reason"]="Holding paper position";continue
        v["equity"]=v["cash"];v["peak"]=max(v["peak"],v["equity"])
        if not v.get("pending") and (not fresh(b,now) or b.source!="stream" or overlay.get("up") is None or c.end-now<75):
            v["reason"]="No fresh independent estimate / entry window closed";continue
        if not v.get("pending") and (v["cash"]<MIN_GROSS+1 or v["cash"]<v["peak"]-15 or c.slug in v["last_entry"]):
            v["pending"]=None;v["reason"]="Bankroll/risk limit or already entered this window";continue
        old=v["pending"]
        if old:
            if old["slug"]!=c.slug or now-old["at"]>3:
                v["pending"]=None;v["reason"]="Order arrival evidence expired";v["unobservable"]=v.get("unobservable",0)+1;continue
            if now<old["arrival"]:continue
            quote=arrival_quote(old,b,history,now)
            if quote is None:continue
            v["pending"]=None;side=old["side"];sb=quote if side=="UP" else quote.opposite()
            q,g,fee,_=sweep_details(sb.asks,old["qty"],theta_at(old["arrival"]),participation=1.,limit=old["limit"],side="BUY")
            if q and g+fee<=min(v["cash"],MAX_SPEND)+1e-9:
                v["cash"]-=g+fee;v["fees"]+=fee
                v["positions"].append(dict(contract=asdict(c),side=side,qty=q,cost=g+fee,fee=fee,price=g/q,at=now,event=quote.exchange_ts,prob=old["prob"],requested_qty=old["qty"],order_at=old["at"],estimated_arrival=old["arrival"],execution="projected post-arrival L2"))
                v["last_entry"]={c.slug:now};v["reason"]="Projected full fill" if q==old["qty"] else "Projected partial fill"
                key="full" if q==old["qty"] else "partial";v[key]=v.get(key,0)+1
            else:v["reason"]="Projected IOC missed";v["missed"]=v.get("missed",0)+1
            continue
        delay=(latency or {}).get("arrival_p50_ms")
        if delay is None or not 0<=delay<=1500:
            v["reason"]="Waiting for measured market transport latency";continue
        options=[]
        for side,prob,sb in (("UP",overlay["up"],b),("DOWN",overlay["down"],b.opposite())):
            ask=sb.asks[0][0];spread=ask-sb.bids[0][0];cost=ask+theta_at(now)*ask*(1-ask)
            directional=overlay["momentum"]*(1 if side=="UP" else -1)
            pressure=overlay["imbalance"]*(1 if side=="UP" else -1)
            roundtrip=theta_at(now)*2*ask*(1-ask)+spread
            if spread>.04+1e-9 or prob-cost<.08 or not .10<=ask<=.90:continue
            if name=="Profit Scalper" and not(directional>overlay["volatility"]*.12 and pressure>.10 and prob-ask>=roundtrip+.10):continue
            qty=math.ceil(MIN_GROSS/ask-1e-9)
            # Order size follows the requested $10 minimum, not maximum spend.
            if qty>math.floor(sb.asks[0][1]*.10):continue
            q,g,fee,_=sweep_details(sb.asks,qty,theta_at(now),participation=1.,limit=ask,side="BUY")
            if q==qty and g+fee<=min(v["cash"],MAX_SPEND)+1e-9 and g>=MIN_GROSS-1e-9:
                options.append((prob-(g+fee)/q,side,prob,ask,qty))
        if not options:v["reason"]="No qualifying net edge / executable $10 depth";continue
        _,side,prob,limit,qty=max(options)
        v["pending"]=dict(slug=c.slug,side=side,event=b.exchange_ts,at=now,limit=limit,qty=qty,prob=prob,arrival=now+delay/1000)
        v["attempts"]=v.get("attempts",0)+1;v["reason"]="Projected IOC in flight"

# Fast independent reader: shares existing feed connections, never accesses DB.
_lock=threading.Condition()
_latest=None
_seq=0
def publish(s,committed=False):
    global _latest
    with _lock:
        d=state(s)
        if _latest is None:_latest={"overlay":{},"series":[]}
        if committed:
            _latest.update(models=copy.deepcopy(d["models"]),scores=copy.deepcopy(d.get("scores",{})),opening=copy.deepcopy(opening_state(d)),streak_tracker=copy.deepcopy(d.get("streak_tracker",{})))
        _lock.notify_all()

def opening_snapshot():
    """Read only committed opening results for the isolated watch alert worker."""
    with _lock:
        return copy.deepcopy((_latest or {}).get("opening",{}))

def latest(now,after=None):
    with _lock:
        if after is not None:_lock.wait_for(lambda:_seq>after,timeout=1.)
        if _latest is None:return None
        view={"overlay":copy.deepcopy(_latest.get("overlay",{})),"series":copy.deepcopy(_latest.get("series",[])),
              "spot_candles":copy.deepcopy(_latest.get("spot_candles",[])),"candle_seconds":CANDLE_SECONDS,
              "sequence":_seq,"models":{},"scores":copy.deepcopy(_latest.get("scores",{})),"opening":copy.deepcopy(_latest.get("opening",{})),"opening_live":copy.deepcopy(_latest.get("opening_live")), "streak_tracker":copy.deepcopy(_latest.get("streak_tracker",{}))}
        for name,v in _latest.get("models",{}).items():
            view["models"][name]={k:copy.deepcopy(v.get(k)) for k in ("cash","equity","realized","fees","wins","losses","reason","positions","attempts","full","partial","missed","unobservable","protected_profit","delay_ms","reference","estimated_resale_win_rate","sample_n","mean_return")}
            view["models"][name]["trades"]=copy.deepcopy(v.get("trades",[])[-4:])
        return view

CANDLE_SECONDS=15

def record_spot_candle(candles, now, price):
    """Observed composite spot midpoint OHLC, bucketed by receipt time.
    No interpolation, rollover carry, or construction from contract price.
    Row: [bucket_start, open, high, low, close, first_at, last_at, max_gap].
    """
    if not isinstance(price,(int,float)) or not math.isfinite(price) or price<=0:return
    start=int(now//CANDLE_SECONDS)*CANDLE_SECONDS
    if candles and now<candles[-1][6]:return
    if not candles or candles[-1][0]!=start:
        candles.append([start,price,price,price,price,now,now,0.])
    else:
        row=candles[-1]
        row[2]=max(row[2],price);row[3]=min(row[3],price);row[4]=price
        row[7]=max(row[7],now-row[6]);row[6]=now

class FastOverlay:
    def __init__(self,spot_stream,market_stream,clock=time.time,spot_recovery=None):
        self.spot_stream=spot_stream;self.market_stream=market_stream;self.clock=clock
        self.estimator=Estimator();self.opening_estimator=Estimator(min_venues=1,opening_only=True);self.spot_recovery=spot_recovery;self.stop_event=threading.Event()
        self.series=[];self.candles=[];self.slug=None;self.fast_rows=deque(maxlen=100);self.fast_event=None;self.openings={};self.opening_lock=threading.Lock();self.thread=threading.Thread(target=self.run,daemon=True,name="duo-fast-overlay")
    def capture_opening(self,c,ov,now):
        with self.opening_lock:
            opening_capture(self.openings,c,ov,now)
            for k in sorted(self.openings,key=int)[:-8]:self.openings.pop(k,None)
    def opening_records(self):
        with self.opening_lock:return copy.deepcopy(list(self.openings.values()))
    def step(self):
        now=self.clock()
        spots,_=self.spot_stream.snapshot()
        # Opening-only recovery uses the existing nonblocking REST cache.
        # HTTP-age-verified REST books are forecast-only, never an execution timestamp.
        opening_spots=dict(spots)
        if self.spot_recovery is not None:
            recovered,_=self.spot_recovery.snapshot(None)
            for name,b in recovered.items():
                if name!="Polymarket US" and opening_observed_at(b,now) is not None and opening_observed_at(opening_spots.get(name),now) is None:
                    opening_spots[name]=b
        with self.market_stream.lock:c=self.market_stream.contract
        if not c or not c.start<=now<c.end:
            self.estimator.observe(spots,now);self.opening_estimator.observe(opening_spots,now);self.series=[];self.candles=[];self.slug=None;self.fast_rows.clear();self.fast_event=None
            ov=dict(status="Awaiting verified 15-minute market",at=now,up=None,down=None)
            self.capture_opening(None,ov,now);return ov
        ov=self.estimator.forecast(c,spots,now)
        fallback=self.opening_estimator.forecast(c,opening_spots,now)
        opening_forecast=copy.deepcopy(ov)
        available=sum(name!="Polymarket US" and opening_observed_at(b,now) is not None for name,b in opening_spots.items())
        if ov.get("up") is None:
            if fallback.get("up") is not None and (fallback.get("venues",0)>=2 or now-c.start>=30):
                opening_forecast={**fallback,"opening_source":("recovered multi-venue spot fallback" if fallback["venues"]>=2 else "single-venue spot fallback")+(" · HTTP-age verified REST" if any(b.source=="rest" and opening_observed_at(b,now) is not None for b in opening_spots.values()) else "")}
            elif available==1 and now-c.start<30:
                opening_forecast["status"]="One fresh spot venue; fallback available after 30s"
            elif not available:
                opening_forecast["status"]="No fresh verified BTC spot books"
            else:
                opening_forecast["status"]=fallback.get("status","Warming up spot forecast")
        self.capture_opening(c,opening_forecast,now)
        ov["opening_up"]=opening_forecast.get("up")
        ov["opening_spot_event"]=opening_forecast.get("spot_event")
        ov["opening_source"]=opening_forecast.get("opening_source","multi-venue spot")
        ov["opening_status"]=opening_forecast.get("status")
        ov["opening_venues"]=available
        b,_=self.market_stream.snapshot(c)
        if self.slug!=c.slug:
            self.fast_rows.clear();self.fast_event=None
        if ov.get("spot") is not None:
            ov["manual_context"]=manual_scalper.context(self.estimator.rows,ov["spot"],now,c.strike,self.fast_rows)
            event=(ov.get("spot_event"),ov["spot"])
            if event!=self.fast_event:
                self.fast_rows.append((now,ov["spot"]));self.fast_event=event
        if not b or b.source!="stream" or b.exchange_ts is None or not 0<=now-b.exchange_ts<=8 or not b.fresh(now,8):
            ov.update(up=None,down=None,status="Waiting for verified streamed market")
        else:
            ov.update(market_event=b.exchange_ts,market_source=b.source)
            if fresh(b,now):ov["contract_up_mid"]=b.mid
            if not fresh(b,now) and ov.get("up") is not None:
                ov["status"]="Spot estimate current; venue quote aged, bots paused"
        if self.slug!=c.slug:self.series=[];self.candles=[];self.slug=c.slug
        if ov.get("spot") is not None:record_spot_candle(self.candles,now,ov["spot"])
        ov["candle_signal"]=candle_pattern.signal(self.candles,now)
        if ov.get("spot") is not None or ov.get("contract_up_mid") is not None:
            point=[int(now),ov.get("spot"),ov.get("up"),ov.get("contract_up_mid")]
            if not self.series or point[0]>self.series[-1][0]:self.series.append(point)
            self.series=self.series[-901:]
        return ov
    def run(self):
        global _latest,_seq
        while not self.stop_event.is_set():
            try:ov=self.step()
            except Exception:ov=dict(status="Overlay feed unavailable",at=self.clock(),up=None,down=None)
            with _lock:
                if _latest is None:_latest={}
                _seq+=1;series=[p for i,p in enumerate(self.series) if i%5==0 or p[0]>=int(ov.get("at",0))-90]
                if self.series and series[-1]!=self.series[-1]:series.append(self.series[-1])
                opening_live=next((r for r in self.opening_records() if r["start"]==int(self.clock()//900)*900),None)
                _latest.update(overlay=ov,series=series,spot_candles=copy.deepcopy(self.candles),opening_live=opening_live);_lock.notify_all()
            self.stop_event.wait(.10)
    def start(self):
        # The committed opening ledger is published before starting this thread.
        # Restore the decision after a restart; never let a new local forecast
        # replace a previously locked/missed opening for the same window.
        with _lock:
            saved=copy.deepcopy((_latest or {}).get("opening",{}))
        with self.opening_lock:
            for r in (*saved.get("pending",{}).values(),saved.get("latest")):
                if r and r.get("status") in ("locked","missed","won","lost"):
                    self.openings[str(r["start"])]=r
        self.thread.start()
    def stop(self):self.stop_event.set();self.thread.join(timeout=2)

