"""Hourly binary probability experts; all initial coefficients are hypotheses.
Frozen arrival-time features, contract-weighted walk-forward scoring, no
future settlement labels, no external dependencies or network calls.
"""
import math,json,statistics
from collections import defaultdict
from .model import clip,normal,logit,sigmoid
from .context import final_average
from .candles import validate_candles,CANDLE_MAX_AGE

NAMES=("diffusion","momentum","reversal","flow","leadlag")
def median(x):return statistics.median(x)

def feature(history,books,c,t,previous=None,candles=None):
    if c.end-c.start!=3600 or not c.start<=t<c.end:raise ValueError("Hourly contract only")
    pm=books["Polymarket US"]; venues=[b for k,b in books.items() if k!="Polymarket US"]
    if len(venues)<2:raise ValueError("Need two aligned spot books")
    spot=median([b.mid for b in venues]);market=pm.mid
    hist=[(ts,p) for ts,p in history if t-1800<=ts<t and p>0]
    returns=[(math.log(b/a),v-u) for (u,a),(v,b) in zip(hist,hist[1:]) if 0<v-u<=15]
    if len(returns)<25 or not hist or t-hist[0][0]<90:raise ValueError("Hourly volatility warmup")
    fast=returns[-60:];slow=returns
    # Robust winsorization avoids a single corrupt feed print dominating variance.
    per_sec=[r*r/d for r,d in slow]; cap=max(2.5e-9,median(per_sec)*25)
    vf=statistics.mean(min(r*r/d,cap) for r,d in fast)
    vs=statistics.mean(min(r*r/d,cap) for r,d in slow)
    var=max(6.25e-10,.6*vf+.4*vs)
    # Optional completed trade candles are actual volume evidence, not
    # invented volume from book snapshots. Reject future/stale snapshots.
    bars=[]; volume_ratio=None; hour_context=0.
    if candles and isinstance(candles.get("received"),(int,float)) and 0<=t-candles["received"]<=CANDLE_MAX_AGE:
        try:bars=[r for r in validate_candles(candles.get("rows",[]),candles["received"]) if r[0]+60<=t]
        except (ValueError,TypeError):bars=[]
    if len(bars)>=30 and t-(bars[-1][0]+60)<=CANDLE_MAX_AGE:
        recent=bars[-60:]
        rr=[math.log(r[4]/r[3])**2/60 for r in recent if r[3]>0 and r[4]>0]
        if rr:var=.8*var+.2*clip(statistics.mean(rr),var*.5,var*4)
        hour_context=clip(math.log(recent[-1][4]/recent[0][3])/math.sqrt(var*60*len(recent)),-3,3)
        if len(bars)>=30:
            current=sum(r[5] for r in bars[-15:]);prior_volume=sum(r[5] for r in bars[-30:-15])
            if prior_volume>0:volume_ratio=current/prior_volume
    def move(n):
        xs=[x for x in hist if x[0]<=t-n]
        return math.log(spot/xs[-1][1]) if xs and t-n-xs[-1][0]<=15 else 0.
    tau=c.end-t;disagreement=(max(b.mid for b in venues)-min(b.mid for b in venues))/spot
    sigma=math.sqrt(var*max(20,tau-40)+max(.00025,disagreement)**2)
    proxy=spot;coverage=0.
    if tau<=60:
        avg,coverage=final_average(hist,t,c.end,spot)
        if avg is not None:
            proxy=(avg*(60-tau)+spot*tau)/60
            sigma=math.sqrt(var*tau**3/(3*60**2)+max(.00025,disagreement)**2)
    z=math.log(proxy/c.strike)/sigma
    short=clip(move(30)/math.sqrt(var*30),-3,3)
    mid=clip(move(300)/math.sqrt(var*300),-3,3)
    long=clip(move(900)/math.sqrt(var*900),-3,3)
    trend=.2*short+.4*mid+.25*long+.15*hour_context if bars else .2*short+.5*mid+.3*long
    # Exhaustion requires short-term movement opposing the prior move.
    turn=(short*mid<0)
    flow=median([b.imbalance for b in venues])
    micro=median([math.log(b.microprice/b.mid) for b in venues])
    flow_change=clip(flow-previous.get("flow",flow),-1.,1.) if previous and 0<t-previous["ts"]<=15 else 0.
    # This is a latency-sensitive candidate, not a claim of measured lead.
    lag=0.
    if previous and 0<t-previous["ts"]<=15:
        spot_change=math.log(spot/previous["spot"])/sigma
        implied_change=(logit(market)-logit(previous["market"]))/4
        lag=clip(.4*(spot_change-implied_change),-.4,.4)
    calm=clip(vf/max(vs,1e-12),.2,4.)
    time_scale=min(1.,tau/60)
    drifts={"diffusion":0.,"momentum":.35*trend,
            "reversal":(-.45*mid if turn else -.10*mid),
            "flow":.30*flow+.20*flow_change+clip(micro/sigma,-.3,.3),
            "leadlag":lag}
    experts={k:clip(.8*normal(z+clip(d,-.85,.85)*time_scale)+.2*normal((z+clip(d,-.85,.85)*time_scale)/2.5),.005,.995) for k,d in drifts.items()}
    return dict(spot=spot,strike=c.strike,market=market,tau=tau,sigma=sigma,variance=var,
                raw=experts["diffusion"],experts=experts,trend_score=trend,imbalance=flow,
                microprice=spot*math.exp(micro),momentum30=move(30),momentum120=move(120),momentum300=move(300),
                regime="high volatility" if calm>2 else "quiet" if calm<.6 else "normal",
                disagreement=disagreement,forecast_spot=proxy,final_average_coverage=coverage,
                as_of=t,contract_seconds=3600,phase="final average" if tau<=60 else "continuous",
                reversal_confirmed=turn,leadlag_signal=lag,book_imbalance_change=flow_change,
                market_context={"completed_candle_count":len(bars),"relative_traded_volume":volume_ratio,
                                "candle_age_seconds":t-(bars[-1][0]+60) if bars else None,"timeframes":{}})

def combine(f,fit):
    weights=fit.get("weights") or {k:1/len(NAMES) for k in NAMES}
    model=sum(weights[k]*f["experts"][k] for k in NAMES)
    blend=fit.get("blend",.35)
    p=clip(f["market"]+blend*(model-f["market"]),.005,.995)
    spread=statistics.pstdev(f["experts"].values())
    margin=clip(.012+.22*spread+8*f["disagreement"]+.012*(f["regime"]=="high volatility"),.012,.12)
    # Disagreement is uncertainty, not a guarantee of a statistical bound.
    return dict(f,p_up=p,candidate_probability=model,margin=margin,model_weight=blend,
                stress_probability_up=max(0.,p-margin),stress_probability_down=max(0.,1-p-margin),
                forecast_selection={"selection":"ensemble","promoted":fit.get("validated",False),"blocks":fit.get("contracts",0)},
                v6_expert_weights=weights,forecast_policy="v6-hourly-experts")

def fit(rows):
    """Rows: (slug, ts, market, expert dict, official outcome, arrival).
    Caller limits labels to arrival strictly before now. Chronological split
    by first observation; discard train labels arriving in holdout.
    No per-tick pseudo-replication: each settled contract gets one vote.
    """
    grouped=defaultdict(list)
    for slug,t,m,e,y,arrival in rows:
        if y in (0,1) and arrival>=t and all(k in e for k in NAMES):
            grouped[slug].append((t,m,e,y,arrival))
    groups=sorted(grouped.values(),key=lambda g:min(x[0] for x in g))
    n=len(groups); prior={k:1/len(NAMES) for k in NAMES}
    if n<8:return dict(contracts=n,weights=prior,blend=.35,validated=False)
    cut=max(4,int(n*.7)); boundary=min(x[0] for x in groups[cut])
    train=[g for g in groups[:cut] if max(x[4] for x in g)<boundary]
    test=groups[cut:]
    if len(train)<4:return dict(contracts=n,weights=prior,blend=.35,validated=False)
    def brier(g,fn):return statistics.mean((fn(m,e)-y)**2 for _,m,e,y,_ in g)
    def logloss(g,fn):
        return statistics.mean(-math.log(clip(fn(m,e) if y else 1-fn(m,e),.001,.999)) for _,m,e,y,_ in g)
    loss={k:statistics.mean(brier(g,lambda m,e:e[k]) for g in train) for k in NAMES}
    # Shrink estimated skill toward equal weights with small samples.
    w={k:math.exp(-20*loss[k]*len(train)/(len(train)+20)) for k in NAMES}
    weights={k:v/sum(w.values()) for k,v in w.items()}
    base=lambda m,e:m
    model=lambda m,e:sum(weights[k]*e[k] for k in NAMES)
    predict=lambda a:lambda m,e:m+a*(model(m,e)-m)
    a=min((0.,.15,.35,.55,.8,1.),key=lambda a:statistics.mean(brier(g,predict(a)) for g in train)+.004*a*a)
    differences=[brier(g,base)-brier(g,predict(a)) for g in test]
    skill=statistics.mean(differences); lcb=skill-1.645*statistics.stdev(differences)/math.sqrt(len(differences)) if len(differences)>1 else None
    ml=statistics.mean(logloss(g,predict(a)) for g in test); bl=statistics.mean(logloss(g,base) for g in test)
    validated=bool(len(test)>=12 and lcb is not None and lcb>0 and ml<bl)
    # Weak/unproven evidence remains a labeled paper hypothesis, with
    # continuous shrinkage rather than an arbitrary premium ceiling.
    blend=a if validated else min(.35,max(.05,a*.5)) if skill>0 else .10
    return dict(contracts=n,train_contracts=len(train),holdout_contracts=len(test),weights=weights,
                blend=blend,validated=validated,holdout_brier=statistics.mean(brier(g,predict(a)) for g in test),
                market_brier=statistics.mean(brier(g,base) for g in test),holdout_logloss=ml,
                market_logloss=bl,skill_lcb=lcb,trained_blend=a)

def fit_db(db,t):
    rows=[]
    for r in db.execute("SELECT slug,ts,market,data,outcome,settled_ts FROM v5_predictions WHERE horizon=3600 AND settled_ts<? AND ts>=? ORDER BY ts",(t,t-90*86400)):
        f=json.loads(r[3]);rows.append((r[0],r[1],r[2],f.get("experts",{}),r[4],r[5]))
    return fit(rows)

def swing_fit(db,t):
    """Independent, fee-inclusive exit-value research, one vote per contract.
    No hardcoded V5 block promotion rule. Uncertain groups have wider
    uncertainty and therefore less estimated risk budget.
    """
    cohorts=defaultdict(lambda:defaultdict(list))
    for r in db.execute("SELECT slug,pattern,hold_seconds,ts,pnl,status,data,closed_ts FROM v5_shadow WHERE closed_ts<? AND ts>=?",(t,t-30*86400)):
        if not r[1].startswith("3600/") or r[4] is None:continue
        data=json.loads(r[6]); requested=data.get("requested",10)
        cost=data.get("cost");qty=data.get("qty") or 0
        if not isinstance(requested,(int,float)) or requested<=0:continue
        cohorts[(r[1],r[2])][r[0]].append((r[3],r[4]/requested,cost/qty if cost is not None and qty>0 else None,r[7]))
    result={}
    for (pattern,hold),group in cohorts.items():
        blocks=sorted(group.values(),key=lambda g:min(x[0] for x in g))
        values=[statistics.mean(x[1] for x in g) for g in blocks]
        n=len(values);mu=statistics.mean(values)
        paid=[x[2] for g in blocks for x in g if x[2] is not None]
        cut=int(n*.7);test=values[cut:]
        boundary=min(x[0] for x in blocks[cut]) if cut<n else float("inf")
        train=[statistics.mean(x[1] for x in g) for g in blocks[:cut] if max(x[3] for x in g)<boundary]
        # Shrink toward no edge; standard error is contract-level.
        uncertainty=(statistics.stdev(values)/math.sqrt(n) if n>1 else .08)
        edge=mu*n/(n+5)-uncertainty
        validated=bool(len(test)>=5 and train and statistics.mean(train)>0 and statistics.mean(test)>0 and edge>0)
        result[pattern+"/"+str(hold)]=dict(contracts=n,mean_per_attempt=mu,conservative_edge=edge,
            mean_filled_cost_per_share=statistics.mean(paid) if paid else None,holdout_mean=statistics.mean(test) if test else None,
            promoted=validated,holdout_contracts=len(test))
    return result

