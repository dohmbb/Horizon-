"""Forward-only Horizon locked-opening recovery research. No order APIs.

Quotes are observed stream depth, not confirmed exchange fills. All amounts
include estimated retail taker fees; cash is never released before settlement.
"""
import math
from dataclasses import asdict
from decimal import Decimal, ROUND_HALF_EVEN
import os, copy

BASES=(2,3,5)
DELAYS=(3,4,5)
BASELINE=4
MAX_QUOTE_WAIT=1.0
VERSION="opening-streak-paper-v1"

def fee_theta():
    try:
        x=float(os.getenv("DUO_STREAK_RETAIL_THETA","0.11"))
        return x if math.isfinite(x) and 0<=x<=.3 else .11
    except ValueError:return .11

def account(base):
    return dict(base=base,cash=65.,equity=65.,peak=65.,drawdown=0.,min_cash=65.,
                net=0.,fees=0.,wins=0,losses=0,mode=None,debt=0.,recovery_losses=0,
                max_losses=0,largest=0.,positions={},halted=False,missed=0,
                reason="Waiting for qualifying locked Horizon streak",recent=[],loss_runs={},
                minimum_bankroll=65.,required_starting_cash=0.)

def state(d):
    bases=(5,) if os.getenv("HORIZON_DUO_ONLY","0")=="1" else BASES
    t=d.setdefault("streak_tracker",dict(version=VERSION,accounts={str(b):account(b) for b in bases},
        capture=None,seen={},started_at=None,observed=0,missing=0,locked=0,settled=0,
        result_events={},theta=fee_theta(),baseline=BASELINE))
    if bases==(5,):
        # Preserve the existing $5 ledger, including any unsettled paper position.
        a=t["accounts"].get("5")
        t["accounts"]={"5":a if a is not None else account(5)}
    return t

def event(events,key,kind,now,**data):
    events.append((key,dict(kind=kind,recorded_at=now,version=VERSION,**copy.deepcopy(data))))

def money(x):return float(Decimal(str(x)).quantize(Decimal(".01"),rounding=ROUND_HALF_EVEN))
def fee(q,p,theta):return Decimal(q)*Decimal(str(theta))*Decimal(str(p))*(1-Decimal(str(p)))
def sweep(levels,qty,theta):
    q=0;gross=Decimal(0);charge=Decimal(0);legs=[]
    for price,depth in levels:
        if not 0<price<1 or not math.isfinite(depth):continue
        take=min(qty-q,max(0,math.floor(depth)))
        if not take:continue
        f=fee(take,price,theta);charge+=f;gross+=Decimal(str(price))*take
        legs.append(dict(price=price,qty=take));q+=take
        if q==qty:break
    return q,float(gross),money(charge),legs

def buy(levels,cash,base,debt,nloss,theta):
    """Full requested integer-contract prefix, or explicit unavailable/no cash."""
    if not levels:return None,"No executable depth"
    best=levels[0][0]
    if not 0<best<1:return None,"Invalid depth"
    total=sum(max(0,math.floor(q)) for p,q in levels if 0<p<1)
    target=debt*(1+.30/2**max(0,nloss-1)) if debt>0 else None
    budget=min(cash,base) if target is None else cash
    # Top level gives optimistic cost lower bound on a recovery; do not declare
    # cash failure if insufficient depth is the only evidence.
    if target is not None:
        optimistic_qty=math.ceil(target/(1-best-theta*best*(1-best))-1e-9)
        optimistic_cost=optimistic_qty*best+money(fee(optimistic_qty,best,theta))
        if optimistic_cost>cash+1e-8:return None,"Bankroll cannot fund recovery"
    elif cash+1e-8<base:return None,"Bankroll below opening budget"
    hi=min(total,math.floor(budget/best)+1)
    lo=0
    while lo<hi:
        mid=(lo+hi+1)//2;q,g,f,_=sweep(levels,mid,theta)
        if q==mid and g+f<=budget+1e-8:lo=mid
        else:hi=mid-1
    if not lo:return None,"No affordable whole contract"
    if target is not None:
        q,g,f,_=sweep(levels,lo,theta)
        if q-g-f<target-1e-8:
            if lo==total:return None,"Insufficient observed depth for recovery"
            return None,"Bankroll cannot fund recovery"
        a,b=1,lo
        while a<b:
            mid=(a+b)//2;q,g,f,_=sweep(levels,mid,theta)
            if q-g-f>=target-1e-8:b=mid
            else:a=mid+1
        lo=a
    q,g,f,legs=sweep(levels,lo,theta)
    if target is None and q==total and g+f<budget-best-1e-8:
        return None,"Insufficient observed depth for opening budget"
    return dict(qty=q,gross=g,fee=f,cost=money(g+f),legs=legs,
                price=g/q,target=target),"Projected full observed-depth fill"

def known_results(o):
    records={r["start"]:r for r in o.get("recent",[])}
    records.update({r["start"]:r for r in o.get("pending",{}).values() if r.get("price_check")})
    return records

def result(r):
    if r.get("status") in ("won","lost"):return r["outcome"],True
    if r.get("price_check"):return r["price_check"]["outcome"],False
    return None,False

def signal(o,start):
    records=known_results(o);evidence=[];kind=None
    for i in range(1,6):
        r=records.get(start-i*900)
        if not r:break
        outcome,official=result(r)
        if outcome is None:break
        hit=r["side"]==outcome
        if kind is None:kind=hit
        if hit!=kind:break
        evidence.append(dict(start=r["start"],side=r["side"],outcome=outcome,official=official))
    return ("follow" if kind is False and len(evidence)==3 else
            "oppose" if kind is True and len(evidence)==4 else None),evidence

def stats(a):
    a["equity"]=money(a["cash"]+sum(p["cost"] for p in a["positions"].values()))
    a["peak"]=max(a["peak"],a["equity"])
    a["drawdown"]=max(a["drawdown"],money(a["peak"]-a["equity"]))
    a["min_cash"]=min(a["min_cash"],a["cash"])
    # Minimum start cash for the actually observed sequence, not unseen orders.
    a["required_starting_cash"]=max(a["required_starting_cash"],money(65-a["cash"]))

def transition(a,p,payout):
    net=money(payout-p["cost"])
    if net>0:
        k=str(a["recovery_losses"]);a["loss_runs"][k]=a["loss_runs"].get(k,0)+1
        a.update(mode=None,debt=0.,recovery_losses=0)
    else:
        a["debt"]=money(a["debt"]-net);a["recovery_losses"]+=1
        a["max_losses"]=max(a["max_losses"],a["recovery_losses"])

def close(a,p,payout,exit_fee,now,events,key,reason):
    a["cash"]=money(a["cash"]+payout);a["fees"]=money(a["fees"]+exit_fee)
    net=money(payout-p["cost"]);a["net"]=money(a["net"]+net)
    a["wins"]+=int(net>0);a["losses"]+=int(net<=0)
    if p.get("provisional") is None:transition(a,p,payout)
    elif p["provisional"]!=(net>0):
        a["halted"]=True;a["reason"]="Official settlement differed from provisional result; review required"
    item=dict(**p,closed_at=now,payout=payout,exit_fee=exit_fee,net=net,reason=reason)
    a["recent"]=(a["recent"]+[item])[-12:]
    del a["positions"][p["slug"]];stats(a)
    if not a["halted"]:a["reason"]=reason
    event(events,key,"trade_closed",now,account=a["base"],trade=item,cash=a["cash"],debt=a["debt"])

def sync(t,o,now,events):
    records=known_results(o)
    for start,r in records.items():
        if str(start) not in t["seen"]:continue
        outcome,official=result(r)
        if outcome is None:continue
        k=str(start)+(":official" if official else ":provisional")
        if k not in t["result_events"]:
            t["result_events"][k]=True;t["settled"]+=int(official)
            event(events,"result:"+k,"opening_result",now,record=r,official=official)
    for a in t["accounts"].values():
        for p in list(a["positions"].values()):
            r=records.get(p["start"])
            if not r:continue
            outcome,official=result(r)
            if outcome is None:continue
            payout=p["qty"] if p["side"]==outcome else 0
            key=f'{a["base"]}:{p["slug"]}'
            if official:close(a,p,payout,0.,now,events,key+":settle","Official settlement")
            elif p.get("provisional") is None:
                p["provisional"]=payout>p["cost"]
                transition(a,p,payout)
                event(events,key+":provisional","provisional_strategy_result",now,account=a["base"],slug=p["slug"],outcome=outcome,correct=p["provisional"],debt=a["debt"])

def observed_quote(history,target,now):
    valid=[b for b in history if b.source=="stream" and b.exchange_ts is not None
           and target<=b.exchange_ts<=b.received<=min(now,target+MAX_QUOTE_WAIT)
           and b.fresh(b.received,2)]
    return min(valid,key=lambda b:b.received,default=None)

def enter(t,cap,b,now,events):
    for a in t["accounts"].values():
        if a["halted"]:continue
        # A still unresolved trade cannot determine the next sizing decision.
        if any(p.get("provisional") is None for p in a["positions"].values()):
            a["missed"]+=1;a["reason"]="Previous trade result not yet visible"
            event(events,f'{a["base"]}:{cap["slug"]}:skip',"entry_skipped",now,account=a["base"],slug=cap["slug"],reason=a["reason"]);continue
        mode=a["mode"] or cap["signal"]
        if mode is None:continue
        a["mode"]=mode
        side=cap["side"] if mode=="follow" else ("DOWN" if cap["side"]=="UP" else "UP")
        book=b if side=="UP" else b.opposite()
        fill,why=buy(book.asks,a["cash"],a["base"],a["debt"],a["recovery_losses"],t["theta"])
        key=f'{a["base"]}:{cap["slug"]}'
        if not fill:
            a["missed"]+=1;a["reason"]=why
            if why.startswith("Bankroll"):
                a["halted"]=True
                required,_=buy(book.asks,1e9,a["base"],a["debt"],a["recovery_losses"],t["theta"])
                if required:a["required_starting_cash"]=max(a["required_starting_cash"],money(65-a["cash"]+required["cost"]))
            event(events,key+":skip","entry_skipped",now,account=a["base"],slug=cap["slug"],side=side,reason=why,cash=a["cash"],debt=a["debt"])
            continue
        p=dict(**fill,slug=cap["slug"],start=cap["start"],side=side,mode=mode,
            opening_side=cap["side"],at=now,event_ts=b.exchange_ts,received=b.received,
            target_time=cap["visible_at"]+BASELINE,provisional=None,theta=t["theta"])
        a["cash"]=money(a["cash"]-p["cost"]);a["fees"]=money(a["fees"]+p["fee"])
        a["largest"]=max(a["largest"],p["cost"]);a["positions"][p["slug"]]=p
        a["reason"]=why;stats(a)
        event(events,key+":entry","trade_entry",now,account=a["base"],trade=p,cash=a["cash"],debt=a["debt"])

def step(d,current,history,now,events,visible):
    """Called only from the committed Duo worker. No network/order calls."""
    t=state(d);o=d["opening"] if "opening" in d else {}
    t["theta"]=fee_theta()
    if t["started_at"] is None:t["started_at"]=now
    sync(t,o,now,events)
    r=o.get("latest")
    if r and visible and visible[0]==r["start"] and str(r["start"]) not in t["seen"]:
        start=r["start"];t["seen"][str(start)]=True
        t["seen"]={k:v for k,v in t["seen"].items() if int(k)>=start-900*100}
        t["result_events"]={k:v for k,v in t["result_events"].items() if int(k.split(":")[0])>=start-900*100}
        if r["status"]=="locked":
            mode,evidence=signal(o,start)
            t["locked"]+=1
            t["capture"]=dict(start=start,slug=r["slug"],side=r["side"],visible_at=visible[1],signal=mode,evidence=evidence,delays={})
            event(events,"lock:"+str(start),"opening_lock",now,record=r,visible_at=visible[1],signal=mode,evidence=evidence)
        else:
            t["capture"]=None
            event(events,"lock:"+str(start),"opening_missed",now,record=r,visible_at=visible[1])
    cap=t["capture"]
    if cap:
        for delay in DELAYS:
            key=str(delay);target=cap["visible_at"]+delay
            if key in cap["delays"] or now<target:continue
            b=observed_quote(history,target,now) if current and current.slug==cap["slug"] else None
            if b:
                cap["delays"][key]="observed";t["observed"]+=1
                event(events,f'book:{cap["slug"]}:{delay}',"reaction_depth",now,slug=cap["slug"],delay=delay,target=target,book=asdict(b),theta=t["theta"])
                if delay==BASELINE:enter(t,cap,b,now,events)
            elif now>=target+MAX_QUOTE_WAIT:
                cap["delays"][key]="missing";t["missing"]+=1
                event(events,f'book:{cap["slug"]}:{delay}',"reaction_missing",now,slug=cap["slug"],delay=delay,target=target,reason="No verified post-arrival stream update")
                if delay==BASELINE:
                    for a in t["accounts"].values():
                        if not a["halted"] and (a["mode"] or cap["signal"]):
                            a["missed"]+=1;a["reason"]="No observed entry depth"
                            a["mode"]=a["mode"] or cap["signal"]
                            event(events,f'{a["base"]}:{cap["slug"]}:skip',"entry_skipped",now,account=a["base"],slug=cap["slug"],reason=a["reason"])
    # Early exit only with enough displayed bid depth at 98c or higher.
    if current and history:
        b=history[-1]
        if b.source=="stream" and b.exchange_ts is not None and b.fresh(now,2):
            for a in t["accounts"].values():
                p=a["positions"].get(current.slug)
                if not p or p.get("provisional") is not None or b.received<=p["received"]:continue
                book=b if p["side"]=="UP" else b.opposite()
                levels=[(px,q) for px,q in book.bids if px>=.98]
                if not levels:continue
                q,g,f,legs=sweep(levels,p["qty"],t["theta"])
                if q==p["qty"]:
                    p["exit_book"]=asdict(b);p["exit_legs"]=legs
                    close(a,p,money(g-f),f,now,events,f'{a["base"]}:{p["slug"]}:exit',"Observed 98¢+ bid depth")
    return t

