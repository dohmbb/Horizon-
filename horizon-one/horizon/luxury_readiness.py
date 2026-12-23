"""Read-only entry proximity for the dashboard. Not a probability or order gate."""
from .luxury_quote_policy import active_rule, allowed_contract, theta_at
from . import luxury_echo_original as original

def bounded(x):return max(0.,min(1.,x))
def band(x,low,high,margin):return bounded(1-max(low-x,x-high,0)/margin)
def above(x,target,margin):return bounded(1-max(0,target-x)/margin)
def within_time(minute,low,high):
    if minute>high:return 0.
    return above(minute,low,max(1.,low))
def result(now,score,state,label):
    return dict(at=now,pct=round(max(0,min(100,score))),state=state,label=label)
def closest(candidates,now,empty):
    if not candidates:return result(now,0,"waiting",empty)
    score,label=max(candidates,key=lambda p:p[0])
    return result(now,min(94,score*94),"scanning",label)
def quote_progress(rule,c,b,f):
    minute=f.get("minute");prior=f.get("prior_mid")
    if minute is None or prior is None:return 0.,"Warming quote history",b.asks[0][0]
    low,high=rule.start*rule.horizon/60,rule.end*rule.horizon/60
    timing=within_time(minute,low,high)
    spread=b.asks[0][0]-b.bids[0][0]
    spread_score=above(.04,spread,.04)
    scores=[]
    for sb,prev in ((b,prior),(b.opposite(),1-prior)):
        mid=sb.mid
        direction=1 if rule.trend>=0 else -1
        factors=[(timing,"Entry window"),(band(mid,rule.low,rule.high,.15),"Price band"),
                 (above(direction*(mid-prev),abs(rule.trend),.06),"Price movement"),
                 (spread_score,"Spread")]
        score,label=min(factors,key=lambda p:p[0])
        if score>=1 and (f.get("reused_event") or f.get("minute_event")!=b.exchange_ts):
            score,label=.88,"Next minute quote"
        elif score>=1:label="Criteria aligned"
        scores.append((score,label,sb.asks[0][0]))
    return max(scores,key=lambda p:p[0])

def readiness(name,v,markets,now,*,risk_allowed,entry_budget,ultra_budget):
    if v.get("positions"):return result(now,100,"holding","Position open")
    if v.get("mode") in ("shadow research","retired"):return result(now,0,"waiting","Inactive")
    markets=[(c,b,f) for c,b,f in markets if c.start<=now<c.end and b.exchange_ts is not None and b.fresh(now)]
    if v.get("pending"):
        slugs={l["slug"] for l in v["pending"].get("legs",[])}
        if any(c.slug in slugs for c,b,f in markets):return result(now,96,"pending","Awaiting confirmation")
        return result(now,0,"waiting","Confirmation feed missing")
    cash=v["cash"]
    if name=="Echo Original":
        if cash<=0 or cash<.85*v["peak"]:return result(now,0,"paused","Risk pause")
        candidates=[]
        for c,b,f in markets:
            if c.end-now<12 or now-v["last_entry"].get(c.slug,0)<=30:continue
            d=f.get("echo_original") or {};p=d.get("predictions",{}).get("Echo")
            if p is None:continue
            floor,fraction=original.POLICIES["Echo"]
            for sb,prob in ((b,p),(b.opposite(),1-p)):
                ask=sb.asks[0][0];edge=prob-ask-theta_at(now)*ask*(1-ask)
                budget=min(cash*original.CAP*fraction*original.clamp(edge/.065,.15,1.),
                           original.CAP*(1000+v["realized"]))
                score,label=min((above(edge,floor,.05),"Fee-adjusted edge"),(bounded(budget/original.MIN_COST),"Order budget"),key=lambda x:x[0])
                candidates.append((score,label if score<1 else "Criteria aligned"))
        return closest(candidates,now,"Waiting for prediction")
    if cash<5 or not v.get("equity_verified") or not risk_allowed(name,v):
        return result(now,0,"paused","Risk or balance pause")
    if name=="Ultra Opportunity":
        candidates=[]
        for c,b,f in markets:
            if c.end-c.start!=900 or c.slug in v["last_entry"] or c.end-now<8:continue
            d=f.get("ultra_opportunity") or {}
            if not d.get("fresh_venues") or not d.get("spot_venues") or d.get("spot_z") is None:continue
            if f.get("reused_event") or d.get("event")!=b.exchange_ts:continue
            for q in d.get("sides",{}).values():
                edge=q.get("proxy_edge")
                if q.get("baseline_signal") or edge is None:continue
                required=.04 if d.get("caution") else .03
                score,label=min((within_time(d["minute"],2,13),"Entry window"),(above(edge,required,.06),"Spot edge"),
                                (above(.04,q["spread"],.04),"Spread"),(bounded(entry_budget(name,v)/5),"Order budget"),key=lambda x:x[0])
                candidates.append((score,label if score<1 else "Criteria aligned"))
        return closest(candidates,now,"Waiting for spot signal")
    rule=active_rule(name,now)
    if not rule:return result(now,0,"waiting","Inactive")
    candidates=[]
    for c,b,f in markets:
        if not allowed_contract(name,c.start,c.end) or c.slug in v["last_entry"]:continue
        score,label,ask=quote_progress(rule,c,b,f)
        # This is a visual estimate only; actual executable depth/IOC is
        # evaluated exclusively by the existing order code, not a new sweep.
        budget=ultra_budget(v,ask,now) if name=="Consensus Ultra" else entry_budget(name,v,ask) if name=="Consensus Scaled" else entry_budget(name,v)
        if budget<5:score,label=0.,"Order budget"
        candidates.append((score,label))
    return closest(candidates,now,"Waiting for eligible slot" if markets else "Awaiting feed")

