"""Hidden forward-only Ultra comparison. Never submits orders or changes main accounts.

All three ledgers start together at $1,000 and use the same causal engine,
book snapshots, fees, original entry/confirmation rules and settlement service.
No retroactive history or candidate promotion. Frozen research version.
"""
import copy, math
from . import luxury as core

VERSION="ultra-forward-1"
BASE="Consensus Ultra"
LANES=("control","confirmation","adaptive")

def state(s,now):
    if "ultra_forward" not in s:
        s["ultra_forward"]=dict(version=VERSION,started=now,
                                lanes={k:core.new_account() for k in LANES},
                                protocol=dict(min_days=30,min_closed=200,
                                  promotion="Manual review only; compare net P&L, weekly consistency, drawdown and quote-match coverage against control"))
    return s["ultra_forward"]

def accounts(s):
    return list(s.get("ultra_forward",{}).get("lanes",{}).values())

def bounded(v,fraction):
    cash=max(0.,v["cash"])
    if v["equity"]<=.85*v["peak"]:fraction=min(fraction,.01)
    return max(0.,min(cash*fraction,cash*.10,cash-.78*v["peak"]))

def confirmation_budget(v,book,leg,now):
    # Historical exploratory hypothesis, NOT a validated forward advantage.
    price=book.asks[0][0];limit=leg["limit"]
    frac=.06 if limit<.88 else .02
    if .84<=price<.88 and limit<.88:frac=.08
    if price>=.92:frac=min(frac,.01)
    if price<.83:frac=min(frac,.03)
    return bounded(v,frac)

def adaptive_budget(v,book,leg,now):
    # Market-implied midpoint prior; strictly past, locally weighted settlement
    # error with shrinkage. 2% paper exploration, quarter Kelly up to 8%.
    price=book.asks[0][0]
    total=25.;residual=0.
    for t in v["trades"][-100:]:
        if t.get("reason")!="Official settlement" or t["closed"]>now:continue
        px=t["price"];y=float(t["net"]>0)
        w=math.exp(-.5*((px-price)/.05)**2)*math.exp(-(now-t["closed"])/(14*86400))
        residual+=w*(y-px);total+=w
    prob=max(.01,min(.99,book.mid+residual/total))
    cost=price+core.theta_at(now)*price*(1-price)
    kelly=max(0.,(prob-cost)/max(1e-9,1-cost))
    return bounded(v,min(.08,max(.02,.25*kelly)))

POLICIES={"control":None,"confirmation":confirmation_budget,"adaptive":adaptive_budget}

def tick(s,markets,books,now,events):
    exp=state(s,now)
    if exp.get("version")!=VERSION or set(exp.get("lanes",{}))!=set(LANES):
        exp["status"]="Version mismatch; preserved for review";return
    for lane,v in exp["lanes"].items():
        if v.get("forward_fault"):continue
        # Failure isolation: research cannot take down the active paper worker.
        work=copy.deepcopy(v)
        local={"engines":{BASE:work},"strategy_revision":core.REVISION}
        closed=[]
        try:core.tick(local,markets,books,now,closed,ultra_budget=POLICIES[lane],ultra_execution=core.ULTRA_LEGACY_POLICY)
        except Exception as exc:
            v["forward_fault"]=type(exc).__name__;continue
        exp["lanes"][lane]=work
        events.extend((f"{VERSION}:{lane}:{k}",t) for k,t in closed)

def resolve(s,c,outcome,now,events):
    for lane,v in s.get("ultra_forward",{}).get("lanes",{}).items():
        closed=[]
        work=copy.deepcopy(v)
        try:core.resolve({"engines":{BASE:work}},c,outcome,now,closed)
        except Exception as exc:
            v["forward_fault"]=type(exc).__name__;continue
        s["ultra_forward"]["lanes"][lane]=work
        events.extend((f"{VERSION}:{lane}:{k}",t) for k,t in closed)

