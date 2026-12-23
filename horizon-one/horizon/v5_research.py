"""Causal, paper-only pattern journal. No historical mid-price fills."""
import math, statistics, json, sqlite3
from .model import sweep, clip, logit, sigmoid
VERSION="5.0.0-research"
HORIZONS=(30,60,180,300)
MIN_BLOCKS=100

def cohort(c,side,f,b,prior=None):
    sign=1 if side=="UP" else -1
    p=b.mid;move=(p-prior["mid"]) if prior else 0.
    spotmove=sign*math.log(f["spot"]/prior["spot"]) if prior and prior["spot"]>0 else 0.
    imbalance=b.imbalance
    direction="reversal" if p<.45 and move>0 and spotmove>0 else "momentum" if move>.005 and spotmove>0 else "other"
    return dict(horizon=int(c.end-c.start),side=side,price_band=int(p*10),
        time_band=int((c.end-f.get("as_of",c.start))/(c.end-c.start)*4),
        regime=f.get("regime","unknown"),direction=direction,mid=p,spot=f["spot"],
        quote_move=move,spot_move=spotmove,imbalance=imbalance,spread=b.asks[0][0]-b.bids[0][0],
        depth_bid=sum(q for _,q in b.bids[:5]),depth_ask=sum(q for _,q in b.asks[:5]),
        signed_strike=sign*math.log(f["spot"]/c.strike),sigma=f.get("sigma"),
        microprice_gap=b.microprice-p)

def key(x):
    return "%s/%s/%s/%s"%(x["horizon"],x["side"],x["direction"],x["price_band"])

def block_summary(rows):
    """Equal UTC-hour blocks, including attempts with no fills as zero P&L.
    Missing pending labels excluded but counted separately by caller."""
    grouped={}
    for r in rows:
        grouped.setdefault(int(r["ts"]//3600),[]).append(r["pnl"])
    return [(k,statistics.mean(v)) for k,v in sorted(grouped.items())]

def bounds(values):
    if not values:return None,None
    mean=statistics.mean(values)
    return mean,(mean-1.645*statistics.stdev(values)/math.sqrt(len(values)) if len(values)>1 else None)

def evidence_blocks(blocks,attempts,fills,wins,mean):
    n=len(blocks);split=int(n*.7)
    train=blocks[:split];hold=[x for x in blocks[split:] if train and x[0]>train[-1][0]+1]
    if hold:train=[x for x in train if len(x)<3 or x[2]<hold[0][0]*3600]
    tm,tl=bounds([x[1] for x in train]);hm,hl=bounds([x[1] for x in hold])
    return dict(blocks=n,train_blocks=len(train),holdout_blocks=len(hold),train_mean=tm,holdout_mean=hm,
        holdout_lcb=hl,promoted=bool(n>=MIN_BLOCKS and len(hold)>=20 and tl is not None and hl is not None and tl>0 and hl>0),
        attempts=attempts,fills=fills,wins=wins,mean_per_attempt=mean)

def evidence(rows):
    """Frozen chronological split, equal time-block weight and one-hour purge."""
    return evidence_blocks(block_summary(rows),len(rows),sum(r["filled"] for r in rows),
        sum(r["pnl"]>0 for r in rows),statistics.mean(r["pnl"] for r in rows) if rows else None)

def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS v5_market_events(slug TEXT,event_ts REAL,received REAL,data TEXT,PRIMARY KEY(slug,event_ts));
    CREATE TABLE IF NOT EXISTS v5_predictions(slug TEXT,bucket INTEGER,ts REAL,horizon INTEGER,candidate REAL,market REAL,active REAL,data TEXT,outcome INTEGER,settled_ts REAL,PRIMARY KEY(slug,bucket));
    CREATE TABLE IF NOT EXISTS v5_shadow(slug TEXT,bucket INTEGER,side TEXT,hold_seconds INTEGER,ts REAL,pattern TEXT,status TEXT,data TEXT,pnl REAL,closed_ts REAL,PRIMARY KEY(slug,bucket,side,hold_seconds));
    CREATE INDEX IF NOT EXISTS v5_shadow_status ON v5_shadow(slug,status);
    CREATE INDEX IF NOT EXISTS v5_shadow_closed ON v5_shadow(closed_ts,pattern,hold_seconds);
    CREATE INDEX IF NOT EXISTS v5_pred_settled ON v5_predictions(settled_ts,horizon);
    """)

def write_shadow(db,x):
    db.execute("UPDATE v5_shadow SET status=?,data=?,pnl=?,closed_ts=? WHERE slug=? AND bucket=? AND side=? AND hold_seconds=?",
        (x["status"],json.dumps(x,allow_nan=False),x.get("pnl"),x.get("closed_ts"),x["slug"],x["bucket"],x["side"],x["hold_seconds"]))

def journal(db,c,t,f,b,theta,rows,previous,*,cohort_fn=cohort,key_fn=key,budget=None):
    """Create one pattern observation/minute/side/holding horizon, advance
    only on subsequent fresh books. Each alternative is an independent
    counterfactual, not simultaneous portfolio volume."""
    event=b.exchange_ts
    for row in rows:
        x=json.loads(row[0]);side=b if x["side"]=="UP" else b.opposite()
        if x["status"]=="pending":
            if t>x["ts"]+15:
                x.update(status="missed",pnl=0.,closed_ts=t,qty=0);write_shadow(db,x);continue
            if t<=x["ts"] or event<=x["event"] or b.received<=x["received"]:continue
            n,g,fees=sweep(side.asks,x["requested"],theta=theta,limit=x["ask"],side="BUY")
            if not n or (x.get("budget") is not None and (g+fees<10 or g+fees>x["budget"]+1e-9 or sweep(side.bids,n,theta=theta)[0]!=n)):
                x.update(status="missed",pnl=0.,closed_ts=t,qty=0)
            else:
                x.update(status="filled",qty=n,cost=g+fees,fill_ts=t,fill_event=event,fill_received=b.received,entry_fee=fees)
            write_shadow(db,x)
        elif x["status"]=="filled":
            if event<=x["fill_event"] or b.received<=x["fill_received"]:continue
            n,g,fee=sweep(side.bids,x["qty"],theta=theta)
            if n==x["qty"]:
                pnl=g-fee-x["cost"]
                x["mfe"]=max(x.get("mfe",pnl),pnl);x["mae"]=min(x.get("mae",pnl),pnl)
                # The policy is time exit at first executable fresh observation
                # after the predeclared deadline, never hindsight maximum.
                if t>=x["fill_ts"]+x["hold_seconds"]:
                    x.update(status="closed",pnl=pnl,closed_ts=t,exit_fee=fee,exit_event=event,exit_delay=t-x["fill_ts"]-x["hold_seconds"])
                write_shadow(db,x)
    bucket=int(t//60)
    if previous.get("bucket")==bucket:return
    previous["bucket"]=bucket
    for side,book in (("UP",b),("DOWN",b.opposite())):
        x=cohort_fn(c,side,f,book,previous.get(side));previous[side]=x
        for hold in HORIZONS:
            if t+hold+15>=c.end:continue
            requested=10 if budget is None else int(budget/(book.asks[0][0]+theta*book.asks[0][0]*(1-book.asks[0][0])))
            sample=dict(slug=c.slug,bucket=bucket,side=side,hold_seconds=hold,ts=t,event=event,
                received=b.received,ask=book.asks[0][0],requested=requested,status="pending",pattern=key_fn(x),features=x,
                fee_coefficient=theta)
            if budget is not None:sample["budget"]=budget
            db.execute("INSERT OR IGNORE INTO v5_shadow VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                (c.slug,bucket,side,hold,t,key_fn(x),"pending",json.dumps(sample,allow_nan=False)))

def settle(db,c,t,outcome):
    db.execute("UPDATE v5_predictions SET outcome=?,settled_ts=? WHERE slug=? AND outcome IS NULL",(outcome,t,c.slug))
    for row in db.execute("SELECT data FROM v5_shadow WHERE slug=? AND status IN ('pending','filled')",(c.slug,)).fetchall():
        x=json.loads(row[0])
        if x["status"]=="pending":x.update(status="missed",pnl=0.,qty=0,closed_ts=t)
        else:x.update(status="settled",pnl=x["qty"]*int((x["side"]=="UP")==bool(outcome))-x["cost"],closed_ts=t)
        write_shadow(db,x)

def research_stats(db,t):
    groups={}
    cost_expr="json_extract(data, '$.cost')" if isinstance(db,sqlite3.Connection) else "(data::jsonb->>'cost')::double precision"
    qty_expr="json_extract(data, '$.qty')" if isinstance(db,sqlite3.Connection) else "(data::jsonb->>'qty')::double precision"
    rows=db.execute(f"""SELECT pattern,hold_seconds,FLOOR(ts/3600.0),AVG(pnl),COUNT(*),
        SUM(CASE WHEN status IN ('closed','settled') THEN 1 ELSE 0 END),
        SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),SUM(pnl),MAX(closed_ts),SUM(COALESCE({cost_expr},0)),SUM(COALESCE({qty_expr},0))
        FROM v5_shadow WHERE closed_ts<? AND ts>=? GROUP BY pattern,hold_seconds,FLOOR(ts/3600.0)
        ORDER BY FLOOR(ts/3600.0)""",(t,t-30*86400))
    for r in rows:
        a=groups.setdefault((r[0],r[1]),[[],0,0,0,0.,0.,0.])
        a[0].append((int(r[2]),r[3],r[8]));a[1]+=r[4];a[2]+=r[5];a[3]+=r[6];a[4]+=r[7];a[5]+=r[9];a[6]+=r[10]
    result={k+"/"+str(h):dict(evidence_blocks(a[0],a[1],a[2],a[3],a[4]/a[1]),mean_filled_cost_per_share=a[5]/a[6] if a[6] else None) for (k,h),a in groups.items()}
    # Require the pattern to outperform the non-pattern timed-exit cohort
    # in matched hour blocks, same horizon, side, price bucket and hold time.
    for (k,h),a in groups.items():
        z=result[k+"/"+str(h)]
        parts=k.split("/")
        if len(parts)!=4: z["promoted"]=False;continue
        base="/".join([parts[0],parts[1],"other",parts[3]])
        if base==k:
            z["promoted"]=False;continue
        reference=groups.get((base,h))
        other={x[0]:x[1] for x in reference[0]} if reference else {}
        paired=[(x[0],x[1]-other[x[0]]) for x in a[0] if x[0] in other]
        split=int(len(a[0])*.7)
        boundary=a[0][split][0] if split<len(a[0]) else float("inf")
        hold=[x[1] for x in paired if x[0]>boundary+1]
        mean,lcb=bounds(hold)
        z.update(baseline=base,paired_holdout_blocks=len(hold),incremental_lcb=lcb)
        z["promoted"]=bool(z["promoted"] and len(hold)>=20 and lcb is not None and lcb>0)
    return result

def forecast_scores(db,t,horizon):
    # Same frozen candidate and market snapshots, grouped by independent hour,
    # with only officially arrived labels. A quiet hour has equal weight.
    groups={}
    for r in db.execute("SELECT ts,candidate,market,outcome FROM v5_predictions WHERE settled_ts<? AND ts>=? AND horizon=? ORDER BY ts",(t,t-30*86400,horizon)):
        _,p,m,y=r[0],r[1],r[2],r[3]
        def ll(q):return -(y*math.log(clip(q,.001,.999))+(1-y)*math.log(clip(1-q,.001,.999)))
        def acc(q):return .5 if q==.5 else float((q>.5)==bool(y))
        groups.setdefault(int(r[0]//3600),[]).append(((p-y)**2,(m-y)**2,ll(p),ll(m),acc(p),acc(m)))
    blocks=[tuple(statistics.mean(x[i] for x in rows) for i in range(6)) for _,rows in sorted(groups.items())]
    n=len(blocks)
    if not n:return dict(blocks=0,promoted=False,fallback=False)
    vals=[statistics.mean(x[i] for x in blocks) for i in range(6)]
    _,lcb=bounds([x[1]-x[0] for x in blocks[-max(20,n//3):]])
    return dict(blocks=n,model_brier=vals[0],market_brier=vals[1],model_logloss=vals[2],market_logloss=vals[3],
                model_accuracy=vals[4],market_accuracy=vals[5],skill_lcb=lcb,
                fallback=n>=5 and (vals[0]>vals[1] or vals[4]<vals[5]),
                promoted=n>=MIN_BLOCKS and lcb is not None and lcb>0 and vals[2]<vals[3] and vals[4]>=vals[5])


def calibration_fit(db,t,horizon):
    """Regularized market-anchored candidate calibration. Fixed grid is fit
    solely on prior independent blocks, then checked on a purged holdout.
    Each prediction is frozen before outcome; late labels cannot train across
    the split. Returns no fitted adjustment without positive holdout evidence.
    """
    rows=[]
    for x in db.execute("SELECT ts,market,candidate,outcome,settled_ts,data FROM v5_predictions WHERE settled_ts<? AND ts>=? AND horizon=? ORDER BY ts",(t,t-30*86400,horizon)):
        d=json.loads(x[5]);raw=d.get("v5_unadjusted_probability",x[2])
        rows.append((x[0],x[1],raw,x[3],x[4]))
    grouped={}
    for row in rows:grouped.setdefault(int(row[0]//3600),[]).append(row)
    keys=sorted(grouped);n=len(keys);info=dict(blocks=n,active=False)
    if n<MIN_BLOCKS:return info
    split=int(n*.7);hold_keys=[k for k in keys[split:] if k>keys[split-1]+1]
    if len(hold_keys)<20:return info
    cut=hold_keys[0]*3600
    train=[[x for x in grouped[k] if x[4]<cut] for k in keys[:split]]
    train=[x for x in train if x];hold=[grouped[k] for k in hold_keys]
    if len(train)<50:return info
    def pred(m,q,a,b):return sigmoid(logit(m)+a+b*(logit(q)-logit(m)))
    def metrics(block,a,b):
        out=[]
        for _,m,q,y,_ in block:
            probability=clip(pred(m,q,a,b),.001,.999)
            loss=-(y*math.log(probability)+(1-y)*math.log(1-probability))
            out.append(((probability-y)**2,loss))
        return tuple(statistics.mean(v[i] for v in out) for i in range(2))
    params=[(a,b) for a in (-.1,0.,.1) for b in (0.,.25,.5,.75,1.,1.25)]
    a,b=min(params,key=lambda z:statistics.mean(metrics(x,*z)[0] for x in train)+.001*(z[0]**2+(z[1]-1)**2))
    fit=[metrics(x,a,b) for x in hold];market=[metrics(x,0.,0.) for x in hold];raw=[metrics(x,0.,1.) for x in hold]
    _,lcb=bounds([m[0]-f[0] for m,f in zip(market,fit)])
    bm=statistics.mean(x[0] for x in fit);lm=statistics.mean(x[1] for x in fit)
    active=lcb is not None and lcb>0 and bm<statistics.mean(x[0] for x in raw) and lm<min(statistics.mean(x[1] for x in raw),statistics.mean(x[1] for x in market))
    return dict(info,active=active,intercept=a,slope=b,train_blocks=len(train),holdout_blocks=len(hold),holdout_brier=bm,market_brier=statistics.mean(x[0] for x in market),skill_lcb=lcb)

