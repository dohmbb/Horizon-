"""Hourly paper opportunity research: pool thin observations by independent contract.
The target is telemetry, not an order quota. No outcome may be used before receipt.
"""
import json,math,statistics
from collections import defaultdict
from .model import clip


def regime_keys(f):
    m=f['market']; phase=min(2,max(0,int((3600-f['tau'])//1200)))
    band=min(4,max(0,int(m*5)))
    lean=int(f['experts']['diffusion']>=m)
    return ((band,), (band,phase), (band,phase,lean))


def groups(rows):
    buckets=defaultdict(lambda:defaultdict(list))
    for slug,f,y in rows:
        if y not in (0,1):continue
        for k in regime_keys(f):buckets[k][slug].append(y-f['market'])
    return {k:tuple(statistics.mean(x) for x in v.values()) for k,v in buckets.items()}


def contextual(f,table):
    # Partial pooling: each hour has equal influence, not each observed tick.
    residual=0.; support=0
    for k in regime_keys(f):
        x=table.get(k,());n=len(x)
        if n:
            weight=n/(n+12.)
            residual=(1-weight)*residual+weight*statistics.mean(x)
            support=n
    return clip(f['market']+residual,.005,.995),support


def learn(db,t):
    rows=[]
    for r in db.execute("SELECT slug,ts,data,outcome,settled_ts FROM v5_predictions WHERE horizon=3600 AND settled_ts<? AND ts>=? ORDER BY ts",(t,t-90*86400)):
        f=json.loads(r[2]);
        if 'experts' in f and 'tau' in f and 'market' in f:rows.append((r[0],r[1],f,r[3],r[4]))
    order=list(dict.fromkeys(r[0] for r in rows));cut=int(len(order)*.7)
    train=set(order[:cut]);test=set(order[cut:]);boundary=min((r[1] for r in rows if r[0] in test),default=t)
    tab=groups((s,f,y) for s,ts,f,y,a in rows if s in train and a<boundary)
    errors=defaultdict(list)
    for s,ts,f,y,a in rows:
        if s in test:
            p,_=contextual(f,tab);errors[s].append(((f['market']-y)**2-(p-y)**2))
    skill=statistics.mean([statistics.mean(v) for v in errors.values()]) if errors else None
    # Provisional paper hypothesis: adapt influence continuously with observed
    # holdout skill. Negative evidence reduces, rather than erases, research.
    strength=clip(.5+(skill or 0.)*5,.15,.75)*len(order)/(len(order)+12.)
    return groups((s,f,y) for s,ts,f,y,a in rows),dict(windows=len(order),holdout=len(errors),skill=skill,weight=strength)


def swing_keys(pattern):
    # Partial pooling between comparable price bands and same directional pattern.
    h,side,direction,band=pattern.split('/')
    return (pattern,'/'.join((h,side,direction,'coarse'+str(int(band)//2))),'/'.join((h,'both',direction,'coarse'+str(int(band)//2))))


def pooled_swings(db,t):
    groups_=defaultdict(lambda:defaultdict(list))
    for r in db.execute("SELECT slug,pattern,hold_seconds,ts,pnl,data,closed_ts FROM v5_shadow WHERE closed_ts<? AND ts>=?",(t,t-30*86400)):
        if not r[1].startswith('3600/') or r[4] is None:continue
        d=json.loads(r[5]);q=d.get('requested',10);qty=d.get('qty') or 0
        if not isinstance(q,(int,float)) or q<=0:continue
        paid=d.get('cost')/qty if qty>0 and isinstance(d.get('cost'),(int,float)) else None
        for key in swing_keys(r[1]):groups_[(key,r[2])][r[0]].append((r[3],r[4]/q,paid,r[6]))
    out={}
    for (k,hold),g in groups_.items():
        blocks=sorted(g.values(),key=lambda x:min(y[0] for y in x));n=len(blocks)
        vals=[statistics.mean(x[1] for x in b) for b in blocks]
        prices=[x[2] for b in blocks for x in b if x[2] is not None]
        if not prices:continue
        cut=int(n*.7);boundary=min((x[0] for b in blocks[cut:] for x in b),default=t)
        train=[statistics.mean(x[1] for x in b) for b in blocks[:cut] if max(x[3] for x in b)<boundary]
        test=vals[cut:];mean=statistics.mean(vals)
        # No fixed sample-count gate; shrink risk with uncertainty. Negative
        # observed returns never become positive through shrinkage.
        se=statistics.stdev(vals)/math.sqrt(n) if n>1 else .08
        edge=mean*n/(n+5)-.35*se
        promoted=bool(len(test)>=5 and train and statistics.mean(train)>0 and statistics.mean(test)>0 and mean-se>0)
        wins=[x for x in vals if x>0];losses=[-x for x in vals if x<0]
        out[k+'/'+str(hold)]=dict(contracts=n,mean_per_attempt=mean,avg_net_win=statistics.mean(wins) if wins else None,avg_net_loss=statistics.mean(losses) if losses else None,conservative_edge=edge,mean_filled_cost_per_share=statistics.mean(prices),holdout_mean=statistics.mean(test) if test else None,promoted=promoted,holdout_contracts=len(test),confidence=n/(n+8),pooled=True)
    return out


