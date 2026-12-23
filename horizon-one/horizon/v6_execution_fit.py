"""Fee-inclusive chronological quote screening, separate from probability Brier fit.

One first qualifying meaningful-size quote per independent hourly market. No-fill
hours count as zero; this is a quote screen, not a realized-fill backtest.
The live engine still requires a separate advancing execution book.
"""
import json, math, statistics
from collections import defaultdict
from .model import clip,affordable_buy
from .v6_model import NAMES

BLENDS=(.15,.35,.55,.8,1.)
def quotes(book):
    if not book.valid():return {}
    return {side:[b.asks[0][0],b.asks[0][1]] for side,b in (("UP",book),("DOWN",book.opposite()))}

def probability(f,blend):
    return clip(f["market"]+blend*(statistics.mean(f["experts"][k] for k in NAMES)-f["market"]),.005,.995)

def fee(t,p):
    return (.0695 if t<1798779600 else .117)*p*(1-p)

def screen(group,blend):
    for t,f,y,arrival in sorted(group,key=lambda row:row[0]):
        if f.get("tau",0)<=60 and f.get("final_average_coverage",0)<.7:continue
        p=probability(f,blend)
        candidates=[]
        for side,prob,win in (("UP",p,y),("DOWN",1-p,1-y)):
            ask,depth=f["entry_quotes"].get(side,(0,0))
            if not 0<ask<1 or depth<4:continue
            theta=.0695 if t<1798779600 else .117
            cost=ask+fee(t,ask)
            point=prob-cost
            lower=prob-min(f.get("margin",.012),max(0.,point)*.5) if point>0 else prob
            if lower-cost<.005 or (1-cost)/cost<.50:continue
            # Standard, not exceptional late, policy screen. Uses observed
            # displayed depth and fee-rounded dollars; no assumed future fill.
            budget=1000*min(.10,.42*(lower-cost)/(1-cost))
            n,g,fees,_=affordable_buy([(ask,depth)],int(budget/ask),budget,lower,.005,theta=theta)
            paid=g+fees
            if n and paid>=10 and n-paid>=3 and (n-paid)/paid>=.50 and (n*lower-paid)/paid>=.02:
                candidates.append((n*lower-paid,n*win-paid))
        if candidates:return max(candidates)[1],True
    return 0.,False

def fit(rows):
    groups=defaultdict(list)
    for slug,t,f,y,arrival in rows:
        if y not in (0,1) or arrival<=t or not f.get("entry_quotes") or not all(k in f.get("experts",{}) for k in NAMES):continue
        groups[slug].append((t,f,y,arrival))
    ordered=sorted(groups.values(),key=lambda g:min(r[0] for r in g))
    n=len(ordered); result=dict(contracts=n,selected_blend=None,validated=False,method="first qualifying meaningful-size standard ask per hour; quote screen only")
    if n<8:return result
    cut=int(n*.7);boundary=min(r[0] for r in ordered[cut])
    train=[g for g in ordered[:cut] if max(r[3] for r in g)<boundary]
    test=ordered[cut:]
    if len(train)<4:return result
    def metrics(groups,a):
        vals=[screen(g,a) for g in groups]
        return dict(hours=len(vals),entries=sum(x[1] for x in vals),net_per_hour=statistics.mean(x[0] for x in vals),net=sum(x[0] for x in vals))
    # Selection uses training outcomes only; no optimizing over the held-out period.
    candidates=[(a,metrics(train,a)) for a in BLENDS]
    a,m=max(candidates,key=lambda x:(x[1]["net_per_hour"],-x[0]))
    h=metrics(test,a)
    result.update(training_candidates=[dict(blend=b,**s) for b,s in candidates],train=m,holdout=h,trained_blend=a)
    # Unvalidated but nonnegative out-of-sample hypotheses can be tested in paper.
    # Negative holdout is adverse evidence, not permission to fabricate an edge.
    if m["net"]>0 and h["net"]>=0 and h["entries"]:
        result.update(selected_blend=a,validated=bool(len(test)>=12 and h["entries"]>=5 and h["net"]>0))
    else:
        # Predefined lowest-weight fallback. Screening it against the already
        # observed holdout is exploratory, NOT independent validation. Keep it
        # explicitly paper-only and require later fresh fills for evaluation.
        low=BLENDS[0];lm=metrics(train,low);lh=metrics(test,low)
        result["fallback_screen"]=dict(blend=low,train=lm,holdout=lh)
        if lm["net"]>0 and lh["net"]>=0 and lh["entries"]:
            result.update(selected_blend=low,validated=False,selection="provisional conservative fallback")
    return result

def fit_db(db,t):
    rows=[]
    for r in db.execute("SELECT slug,ts,data,outcome,settled_ts FROM v5_predictions WHERE horizon=3600 AND settled_ts<? AND ts>=? ORDER BY ts",(t,t-90*86400)):
        rows.append((r[0],r[1],json.loads(r[2]),r[3],r[4]))
    return fit(rows)


