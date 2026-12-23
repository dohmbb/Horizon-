"""Frozen original Echo strategy from commit 208141bd (Dec 22).
Only invoked against Echo Original's isolated account. Reuses the legacy feature,
decision, sizing, confirmation and exit rules, including original volatility
behavior, for faithful forward comparison. Not a validated strategy.
"""
import math
from collections import deque
from dataclasses import asdict
from statistics import median, NormalDist
from .model import sweep_details
from .luxury_quote_policy import theta_at
CAP=.10
MIN_COST=5
POLICIES={"Echo":(.012,.7)}
def clamp(x,a=.015,b=.985):return max(a,min(b,x))
def phi(x):return NormalDist().cdf(x)
class Features:
    """Causal state, event deduplication, Kalman local level and Hawkes-style excitation.
    All predictors are hypotheses, not empirically calibrated probabilities."""
    def __init__(self):
        self.rows={};self.kalman={};self.spots={};self.clock={}
    def observe(self,c,b,spots,now):
        rows=self.rows.setdefault(c.slug,deque(maxlen=240))
        if rows and b.exchange_ts<=rows[-1]["ts"]:return None
        fresh={k:v for k,v in spots.items() if k!="Polymarket US" and v.fresh(now)}
        spot=median([v.mid for v in fresh.values()]) if fresh else None
        mid=b.mid;prev=rows[-1] if rows else None
        dt=max(.1,min(30,b.exchange_ts-prev["ts"])) if prev else 1.
        tau=max(1,c.end-now)
        # Clock-dependent digital price, using causal realized spot volatility and a heavy-tail mixture.
        rs=[math.log(x["spot"]/y["spot"])/math.sqrt(max(.1,x["ts"]-y["ts"])) for y,x in zip(list(rows)[-90:-1],list(rows)[-89:]) if x["spot"] and y["spot"] and x["ts"]>y["ts"]]
        sigma=max(.000035,min(.002,math.sqrt(sum(r*r for r in rs)/len(rs)))) if len(rs)>=4 else .00015
        z=math.log(spot/c.strike)/(sigma*math.sqrt(max(30,tau))) if spot else 0
        fair=.85*phi(z)+.15*phi(z/2.5) if spot else mid
        delta=mid-prev["mid"] if prev else 0.
        level,var=self.kalman.get(c.slug,(mid,.005))
        var+=.000025*dt;gain=var/(var+.0025);level+=gain*(mid-level);var*=1-gain
        self.kalman[c.slug]=(level,var)
        excitation=(prev["exc"]*math.exp(-dt/18) if prev else 0)+abs(delta)
        displacement=mid-level
        # Cross-exchange first mover versus peer median, plus causal return.
        lead=0.;returns=[]
        for k,v in fresh.items():
            old=self.spots.get((c.slug,k))
            if old and v.exchange_ts is not None and v.exchange_ts>old[0]:
                returns.append(math.log(v.mid/old[1]))
            if v.exchange_ts is not None:self.spots[(c.slug,k)]=(v.exchange_ts,v.mid)
        if len(returns)>=2:lead=max(returns,key=abs)-median(returns)
        drift=math.log(spot/prev["spot"]) if spot and prev and prev["spot"] else 0
        f=dict(ts=b.exchange_ts,spot=spot,mid=mid,delta=delta,exc=excitation,spread=b.asks[0][0]-b.bids[0][0],
               imbalance=b.imbalance,source=b.source,tau=tau,fair=fair,sigma=sigma,lead=lead,drift=drift,z=z,
               kalman=level,innovation=displacement)
        rows.append(f)
        pred={}
        if len(rows)>=3:
            pred["Dislocation"]=clamp(mid-.8*displacement+.45*(fair-mid))
            pred["Exhaustion"]=clamp(mid-.7*delta*(1+min(2,excitation*8))+.06*b.imbalance)
            pred["Spread"]=clamp(mid+(b.microprice-mid)*2.5+.055*b.imbalance)
        if spot and len(fresh)>=2 and len(rows)>=3:
            pred["Echo"]=clamp(mid+.40*(fair-mid)+clamp(lead*350+drift*100,-.16,.16))
        if spot and len(rows)>=5:
            pred["Curvature"]=clamp(fair)
            # Time-dependent calibration against book, with probability only increasing
            # in weight late in a window, not forced to enter.
            w=.25+.65*(1-tau/(c.end-c.start))
            pred["Clock"]=clamp(mid+w*(fair-mid))
            # First passage proxy: probability crossing strike in remaining time.
            hit=min(1.,2*phi(-abs(z)))
            barrier=(1-.5*hit) if z>=0 else .5*hit
            pred["Path"]=clamp(.65*fair+.35*barrier)
        if len(pred)>=4:pred["Consensus"]=clamp(sum(pred.values())/len(pred))
        f["predictions"]=pred
        return f

def mark(v,books,now):
    total=v["cash"]
    for p in v["positions"]:
        b=books.get(p["contract"]["slug"])
        p["cashout"]=None
        if b and b.fresh(now):
            n,g,fee,_=sweep_details((b if p["side"]=="UP" else b.opposite()).bids,p["qty"],theta_at(now))
            if n==p["qty"]:p["cashout"]=g-fee
        total+=p["cashout"] if p["cashout"] is not None else p["cost"]
    v["equity"]=total;v["peak"]=max(v["peak"],total)
def close(v,p,qty,payout,fee,now,why,events,name):
    cost=p["cost"]*qty/p["qty"];entry_fee=p["fee"]*qty/p["qty"];net=payout-cost
    v["cash"]+=payout;v["realized"]+=net;v["fees"]+=fee
    v["wins"]+=int(net>0);v["losses"]+=int(net<0)
    t={**p,"qty":qty,"cost":cost,"fee":entry_fee,"payout":payout,"net":net,"closed":now,"reason":why,"exit_fee":fee}
    v["trades"].append(t);v["trades"]=v["trades"][-100:]
    v["history"].append([now,v["realized"]]);v["history"]=v["history"][-5000:]
    events.append((f'{name}:{p["id"]}:{p["qty"]}:{now}',t))
    p["qty"]-=qty;p["cost"]-=cost;p["fee"]-=entry_fee
    p.pop("last_mark",None);p.pop("last_mark_at",None)
    if not p["qty"]:v["positions"].remove(p)
def resolve(s,c,outcome,now,events):
    if outcome not in (0,1) or now<c.end:raise ValueError("Invalid resolution")
    for name,v in s["engines"].items():
        for p in list(v["positions"]):
            if p["contract"]["slug"]==c.slug:
                close(v,p,p["qty"],p["qty"]*int((p["side"]=="UP")==bool(outcome)),0,now,"Official settlement",events,name)
def position(c,side,n,g,fee,now,p,tag):
    return dict(id=f"{c.slug}:{side}:{now}",contract=asdict(c),side=side,qty=n,cost=g+fee,price=g/n,fee=fee,at=now,prob=p,tag=tag,cashout=None)
def choose(name,markets,now):
    floor,_=POLICIES[name];out=[]
    for c,b,f in markets:
        p=f["predictions"].get(name)
        if p is None or c.end-now<12:continue
        for side,prob,book in (("UP",p,b),("DOWN",1-p,b.opposite())):
            ask=book.asks[0][0];edge=prob-ask-theta_at(now)*ask*(1-ask)
            if edge>=floor:out.append((edge,c,side,prob,ask,b.exchange_ts))
    return max(out,key=lambda x:x[0],default=None)
def pair_candidate(markets,now):
    # Contract graph: for same official end/underlying, A lower strike UP
    # dominates B higher strike UP. UP(A)+DOWN(B) has >= $1 payout.
    for a,ba,_ in markets:
        for b,bb,_ in markets:
            if a.slug==b.slug or a.end!=b.end or a.strike>b.strike or a.end-now<12:continue
            x=ba.asks[0][0];y=bb.opposite().asks[0][0]
            cost=x+y+theta_at(now)*(x*(1-x)+y*(1-y))
            if cost<.985:return [(a,"UP",x,ba.exchange_ts),(b,"DOWN",y,bb.exchange_ts)]
    return None
def buy(book,budget,limit,prob,floor,now):
    # Limit constrains raw trade price; fees separately constrain net edge.
    q=min(500,int(budget/max(.01,limit)))
    for k in range(q,0,-1):
        n,g,fee,_=sweep_details(book.asks,k,theta_at(now),limit=limit,side="BUY")
        if n and MIN_COST<=g+fee<=budget+1e-9 and (g+fee)/n<=prob-floor:
            return n,g,fee
    return 0,0.,0.
def tick(s,markets,books,now,events,*,allow_entry=True):
    markets=[(c,b,f) for c,b,f in markets if c.start<=now<c.end and b.exchange_ts is not None and b.fresh(now)]
    mapping={c.slug:(c,b,f) for c,b,f in markets}
    for name,v in s["engines"].items():
        mark(v,books,now)
        new_events=v.setdefault("last_events",{})
        for c,b,f in markets:
            if b.exchange_ts>new_events.get(c.slug,0):
                v["samples"]+=1;new_events[c.slug]=b.exchange_ts
        v["last_events"]={slug:t for slug,t in new_events.items() if now-t<7200}
        # Do not early-exit a guaranteed-payout graph leg independently.
        for p in list(v["positions"]):
            m=mapping.get(p["contract"]["slug"])
            if not m or name=="Paradox":continue
            c,b,f=m;prob=f["predictions"].get(name)
            if prob is None:continue
            prob=prob if p["side"]=="UP" else 1-prob
            sidebook=b if p["side"]=="UP" else b.opposite()
            n,g,fee,_=sweep_details(sidebook.bids,p["qty"],theta_at(now))
            if n and now-p["at"]>=8 and b.exchange_ts>p.get("last_exit_event",0) and g-fee>n*(prob+(.008 if name in ("Echo","Spread","Exhaustion") else .02)):
                p["last_exit_event"]=b.exchange_ts
                close(v,p,n,g-fee,fee,now,"Executable sale > hold EV",events,name)
        if not allow_entry:
            v["pending"]=None
            continue
        intent=v["pending"]
        if intent:
            if now-intent["at"]>10:
                v["misses"]+=1;v["pending"]=None;v["reason"]="Intent expired without fresh confirmation"
            elif all(l["slug"] in mapping and mapping[l["slug"]][1].exchange_ts>l["event"] for l in intent["legs"]):
                v["pending"]=None;fills=[]
                budget=min(v["cash"],max(0,CAP*(1000+v["realized"])-sum(p["cost"] for p in v["positions"])))
                if name=="Paradox":
                    legs=intent["legs"];books2=[mapping[l["slug"]][1] if l["side"]=="UP" else mapping[l["slug"]][1].opposite() for l in legs]
                    q=min(500,int(budget/max(.01,sum(l["limit"] for l in legs))))
                    for k in range(q,0,-1):
                        f=[sweep_details(b.asks,k,theta_at(now),limit=l["limit"],side="BUY") for b,l in zip(books2,legs)]
                        cost=sum(g+fee for n,g,fee,_ in f)
                        if all(n==k for n,g,fee,_ in f) and MIN_COST<=cost<=budget and cost<k*.994:
                            fills=[position(mapping[l["slug"]][0],l["side"],n,g,fee,now,None,"paired dominance") for l,(n,g,fee,_) in zip(legs,f)];break
                else:
                    l=intent["legs"][0];c,b,f=mapping[l["slug"]];p=f["predictions"].get(name)
                    if p is not None and c.end-now>=8:
                        p=p if l["side"]=="UP" else 1-p
                        sb=b if l["side"]=="UP" else b.opposite()
                        budget=min(budget,intent["budget"])
                        n,g,fee=buy(sb,budget,l["limit"],p,POLICIES[name][0],now)
                        if n and g+fee>=MIN_COST:fills=[position(c,l["side"],n,g,fee,now,p,name)]
                if fills and all(now< p["contract"]["end"] for p in fills):
                    for p in fills:
                        v["cash"]-=p["cost"];v["fees"]+=p["fee"];v["positions"].append(p);v["last_entry"][p["contract"]["slug"]]=now
                    v["reason"]="Paper fill confirmed against later executable depth"
                else:v["misses"]+=1;v["reason"]="Confirmation failed price, edge or available depth"
            continue
        if v["cash"]<=0 or (v["positions"] and name=="Paradox"):
            v["reason"]="Managing open ticket / awaiting official settlement";continue
        if v["cash"]<.85*v["peak"]:
            v["reason"]="15% drawdown pause";continue
        eligible=[m for m in markets if now-v["last_entry"].get(m[0].slug,0)>30]
        if v["positions"]:
            eligible=[m for m in eligible if all(p["contract"]["slug"]==m[0].slug for p in v["positions"])]
            if not eligible:
                v["reason"]="Managing open ticket / awaiting official settlement";continue
        if name=="Paradox":
            pair=pair_candidate(eligible,now)
            legs=[dict(slug=c.slug,side=side,limit=ask,event=ts) for c,side,ask,ts in pair] if pair else []
            budget=v["cash"]*CAP
        else:
            a=choose(name,eligible,now)
            legs=[];budget=0
            if a:
                edge,c,side,p,ask,ts=a
                legs=[dict(slug=c.slug,side=side,limit=ask,event=ts)]
                budget=min(v["cash"]*CAP*POLICIES[name][1]*clamp(edge/.065,.15,1.),
                           CAP*(1000+v["realized"])-sum(x["cost"] for x in v["positions"]))
                if v["positions"] and (any(pos["side"]!=side or p<(pos["prob"] or 1)+.025 for pos in v["positions"]) or edge<.025):
                    legs=[]
        if legs and budget>=MIN_COST and any(l["event"]>v.get("signal_events",{}).get(l["slug"],0) for l in legs):
            v["signal_events"]={l["slug"]:l["event"] for l in legs}
            v["signals"]+=1;v["pending"]=dict(at=now,legs=legs,budget=budget);v["reason"]="Signal; waiting for later book confirmation"
        else:v["reason"]="No fee-adjusted edge" if markets else "Waiting for new verified market data"
        # Keep bounded account metadata; closed orders remain in event table.
        v["last_entry"]={k:t for k,t in v["last_entry"].items() if now-t<7200}
    for v in s["engines"].values():mark(v,books,now)


