"""Bound research storage without thinning the in-memory execution feed.
Closed trades and durable account state are never touched by this policy.
"""
import json,time,threading

MINUTE_SECONDS=48*3600
DECISION_SECONDS=7*86400
TRADE_SECONDS=30*86400
MAX_DECISIONS=4000
MAX_TRADES=1000
BATCH=500

def decision_signature(s,include_risk=False):
    """Only decision mutations, not quote counters, mark or readiness churn."""
    out=[]
    engines=list(s['engines'].items())+[(f'forward:{k}',v) for k,v in s.get('ultra_forward',{}).get('lanes',{}).items()]
    for name,v in engines:
        positions=tuple((p['id'],p['qty'],p['cost']) for p in v.get('positions',[]))
        item=(name,v.get('signals'),v.get('misses'),v.get('wins'),v.get('losses'),v.get('realized'),positions,
              json.dumps(v.get('pending'),sort_keys=True),v.get('cash'),v.get('fees'))
        if include_risk:item+=(v.get('peak'),v.get('equity_verified'))
        out.append(item)
    return tuple(out)

def trade_signature(s):
    return tuple((name,v.get('wins'),v.get('losses'),tuple(p['id'] for p in v.get('positions',[])))
                 for name,v in list(s['engines'].items())+[(f'forward:{k}',v) for k,v in s.get('ultra_forward',{}).get('lanes',{}).items()])

def retain(observations,decision=False,trade=False):
    """First-minute quotes + precise decision/trade inputs; no sampled fake fills."""
    result=[]
    for slug,ts,p in observations:
        f=p.get('features',{})
        first=f.get('minute_event')==ts
        if not (first or decision or trade):continue
        kind='trade' if trade else 'decision' if decision else 'minute'
        # Full causal inputs retained for actual decisions; regular minute records
        # keep the verified prediction features and executable contract depth.
        record=dict(p) if kind!='minute' else {k:v for k,v in p.items() if k!='spot_books'}
        record['_retention_kind']=kind
        result.append((slug,ts,record))
    return result

def protected_events(s):
    result=set()
    for v in list(s.get('engines',{}).values())+list(s.get('ultra_forward',{}).get('lanes',{}).values()):
        result.update((slug,t) for slug,t in v.get('signal_events',{}).items())
        for leg in (v.get('pending') or {}).get('legs',[]):
            if leg.get('slug') and leg.get('event') is not None:result.add((leg['slug'],leg['event']))
        match=v.get('execution_match',{})
        for audit in (match,match.get('runner',{})):
            for row in audit.get('recent',[])+audit.get('pending',[]):
                if row.get('slug') and row.get('event') is not None:result.add((row['slug'],row['event']))
    return result

def classify_legacy(rows,protected):
    keep=[];drop=[]
    for row in rows:
        slug,ts,payload=row[0],row[1],row[2]
        try:
            p=json.loads(payload); first=p.get('features',{}).get('minute_event')==ts
        except (ValueError,TypeError,AttributeError):
            # Preserve unknown format instead of irreversibly dropping it.
            keep.append(('decision',slug,ts));continue
        if (slug,ts) in protected:keep.append(('trade',slug,ts))
        elif first:keep.append(('minute',slug,ts))
        else:drop.append((slug,ts))
    return keep,drop

class Maintenance:
    """Background, separate DB connection; batches never block ledger ownership.
    PostgreSQL reuses freed pages; vacuum is not a blocking VACUUM FULL rewrite.
    """
    def __init__(self,pg,snapshot):
        self.pg=pg;self.snapshot=snapshot;self.stop_event=threading.Event();self.lock=threading.Lock()
        self.status={'policy':'bounded-minute-decision-v1','minute_hours':48,'decision_days':7,'trade_detail_days':30,'decision_cap':MAX_DECISIONS,'trade_detail_cap':MAX_TRADES,'closed_trades_retained':True}
        self.thread=threading.Thread(target=self.run,daemon=True,name='luxury-storage-maintenance');self.thread.start()
    def stop(self):self.stop_event.set();self.thread.join(1)
    def snapshot_status(self):
        with self.lock:return dict(self.status)
    def run(self):
        from .storage import Postgres
        while not self.stop_event.is_set():
            db=None
            try:
                db=Postgres(self.pg,initialize=False,schema='horizon_six',connect_timeout=3)
                db.execute('SET statement_timeout TO 5000');db.execute('SET lock_timeout TO 1000')
                last_vacuum=0.;last_stats=0.;cycles=0;deleted=0
                while not self.stop_event.is_set():
                    now=time.time()
                    # Once migrated, high-frequency inserts are already filtered.
                    rows=db.execute("SELECT slug,event_ts,payload FROM luxury_observation_v1 WHERE retention_kind='legacy' LIMIT ?",(BATCH,)).fetchall()
                    keep,drop=classify_legacy(rows,protected_events(self.snapshot())) if rows else ([],[])
                    if rows:
                        with db.conn.transaction():
                            with db.conn.cursor() as cur:
                                if keep:cur.executemany("UPDATE luxury_observation_v1 SET retention_kind=%s WHERE slug=%s AND event_ts=%s AND retention_kind='legacy'",keep)
                                if drop:cur.executemany("DELETE FROM luxury_observation_v1 WHERE slug=%s AND event_ts=%s AND retention_kind='legacy'",drop)
                        deleted+=len(drop)
                    # Bound both time and counts. Trade/settlement ledger is another table.
                    if not rows or cycles%10==0:
                        for kind,seconds,cap in [('minute',MINUTE_SECONDS,6000),('decision',DECISION_SECONDS,MAX_DECISIONS),('trade',TRADE_SECONDS,MAX_TRADES)]:
                            r=db.execute("DELETE FROM luxury_observation_v1 WHERE (slug,event_ts) IN (SELECT slug,event_ts FROM luxury_observation_v1 WHERE retention_kind=? AND event_ts<? LIMIT ?)",(kind,now-seconds,BATCH));deleted+=r.rowcount
                            r=db.execute("DELETE FROM luxury_observation_v1 WHERE (slug,event_ts) IN (SELECT slug,event_ts FROM luxury_observation_v1 WHERE retention_kind=? ORDER BY event_ts DESC LIMIT ? OFFSET ?)",(kind,BATCH,cap));deleted+=r.rowcount
                    if now-last_stats>=30:
                        count=db.execute("SELECT retention_kind,count(*) FROM luxury_observation_v1 GROUP BY retention_kind").fetchall()
                        db_size=db.execute('SELECT pg_database_size(current_database()),pg_total_relation_size(\'luxury_observation_v1\')').fetchone()
                        with self.lock:self.status.update(rows=dict((r[0],r[1]) for r in count),database_bytes=db_size[0],observation_bytes=db_size[1],checked_at=now,pruned_this_worker=deleted,error=None)
                        last_stats=now
                    if not rows and deleted and now-last_vacuum>=600:
                        db.execute('VACUUM (ANALYZE) luxury_observation_v1');last_vacuum=now;deleted=0
                    cycles+=1
                    self.stop_event.wait(.15 if rows else 15)
            except Exception as ex:
                with self.lock:self.status['error']=type(ex).__name__
                print('Observation maintenance retry:',type(ex).__name__,flush=True)
                self.stop_event.wait(5)
            finally:
                if db:
                    try:db.close()
                    except Exception:pass
