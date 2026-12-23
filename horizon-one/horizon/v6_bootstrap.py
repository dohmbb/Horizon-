"""Import historical research observations, never legacy trades or cash.
All raw source access is a read-only transaction. Separate V6 ledger.
"""
import argparse,json,os,time,statistics
from collections import deque
from .inspect_data import _source
from .rebuild_audit import sample_market
from .feeds import Book,Contract
from .v6_model import feature,combine
from .v6_execution_fit import quotes

def seed(source,engine,before=None):
    before=time.time() if before is None else before
    db,pg=_source(source)
    if not pg:db.execute("BEGIN")
    inserted=0;skipped=0;seen=set();hist=deque();previous={};candles=None
    try:
        contracts={r[0]:json.loads(r[1]) for r in db.execute("SELECT slug,data FROM contracts")}
        official={}
        for r in db.execute("SELECT slug,data,ts FROM decisions WHERE action='SETTLEMENT' AND ts<? ORDER BY ts",(before,)):
            if r[0] not in contracts or r[2]<contracts[r[0]]["end"]:continue
            y=json.loads(r[1]).get("outcome")
            if y in (0,1):official.setdefault(r[0],(y,r[2]))
        # All chronological raw ticks from the captured source. Historical
        # feature construction uses only earlier receipts; outcome is not input.
        for row in db.execute("SELECT ts,slug,data FROM ticks WHERE ts<? ORDER BY ts,id",(before,)):
            t,slug,data=row[0],row[1],json.loads(row[2])
            while hist and hist[0][0]<t-1800:hist.popleft()
            spot=data.get("spot")
            if data.get("candle_snapshot") is not None and data["candle_snapshot"].get("received",float("inf"))<=t:candles=data["candle_snapshot"]
            for c,books in sample_market(data,slug,contracts):
                if c["end"]-c["start"]!=3600 or not c["start"]<=t<c["end"]:continue
                slug=c["slug"];key=(slug,int(t//60))
                try:
                    b=Book(**books["Polymarket US"])
                    if not b.fresh(t) or b.exchange_ts is None or (b.source=="rest" and b.cache_age is None):continue
                    venues={k:Book(**v) for k,v in books.items() if k in ("Coinbase","Kraken","Bitstamp")}
                    venues={k:v for k,v in venues.items() if v.fresh(t)}
                    aligned=max(({k:v for k,v in venues.items() if 0<=x.received-v.received<=2} for x in venues.values()),key=len,default={})
                    if len(aligned)<2:continue
                    mids=[v.mid for v in aligned.values()]
                    if (max(mids)-min(mids))/statistics.median(mids)>.003:continue
                    if not all(0<p<1 for levels in (b.bids,b.asks) for p,q in levels):continue
                    if key in seen or slug not in official:
                        previous={slug:dict(ts=t,spot=statistics.median(mids),market=b.mid,flow=statistics.median(v.imbalance for v in aligned.values()))}
                        continue
                    f=feature(hist,{**aligned,"Polymarket US":b},Contract(**c),t,previous.get(slug),candles)
                    previous={slug:dict(ts=t,spot=f["spot"],market=f["market"],flow=f["imbalance"])}
                    seen.add(key); y,arrival=official[slug]
                    if arrival<=t:continue
                    f=combine(f,{})
                    f["entry_quotes"]=quotes(b)
                    engine.db.execute("INSERT OR IGNORE INTO v5_predictions VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (slug,key[1],t,3600,f["candidate_probability"],f["market"],f["p_up"],json.dumps(f,allow_nan=False),y,arrival))
                    inserted+=1
                except (KeyError,ValueError,TypeError,ZeroDivisionError):skipped+=1
            if isinstance(spot,(int,float)) and spot>0:hist.append((t,spot))
        # Previous shadow attempts have actual later-book simulated fills and
        # fee accounting. Preserve raw outcomes, but do not treat overlapping
        # counterfactuals as portfolio profit.
        tables={r[0] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()" if pg else "SELECT name FROM sqlite_master WHERE type='table'")}
        shadows=0
        if "v5_shadow" in tables:
            for r in db.execute("SELECT slug,bucket,side,hold_seconds,ts,pattern,status,data,pnl,closed_ts FROM v5_shadow WHERE closed_ts<?",(before,)):
                if not str(r[5]).startswith("3600/") or r[0] not in official:continue
                engine.db.execute("INSERT OR IGNORE INTO v5_shadow VALUES(?,?,?,?,?,?,?,?,?,?)",tuple(r[i] for i in range(10)))
                shadows+=1
        engine.db.commit()
        return dict(hourly_observations=inserted,shadow_rows=shadows,official_hourly_contracts=sum(contracts[s]["end"]-contracts[s]["start"]==3600 for s in official),skipped=skipped,
                    legacy_trades_imported=0,source_read_only=True)
    finally:
        db.execute("ROLLBACK");db.close()


def enrich_quotes(source,engine,schema="horizon_one"):
    """Attach actual raw quotes to already-frozen observations, never rewrite forecasts."""
    import collections
    targets=collections.defaultdict(dict)
    for r in engine.db.execute("SELECT slug,bucket,ts,data FROM v5_predictions WHERE horizon=3600"):
        f=json.loads(r[3])
        if not f.get("entry_quotes"):targets[r[2]][r[0]]=(r[1],f)
    if not targets:return 0
    db,pg=_source(source,schema)
    if not pg:db.execute("BEGIN")
    count=0
    try:
        contracts={r[0]:json.loads(r[1]) for r in db.execute("SELECT slug,data FROM contracts")}
        times=sorted(targets)
        # Bounded indexed batches; avoid rereading the entire capture.
        for i in range(0,len(times),250):
            batch=times[i:i+250]
            sql="SELECT ts,slug,data FROM ticks WHERE ts IN ("+",".join("?" for _ in batch)+") ORDER BY ts,id"
            for r in db.execute(sql,tuple(batch)):
                t,slug,data=r[0],r[1],json.loads(r[2])
                for c,books in sample_market(data,slug,contracts):
                    k=c["slug"]
                    if k not in targets[t] or c["end"]-c["start"]!=3600 or not c["start"]<=t<c["end"]:continue
                    try:
                        b=Book(**books["Polymarket US"])
                        if not b.fresh(t) or b.exchange_ts is None or (b.source=="rest" and b.cache_age is None):continue
                        q=quotes(b)
                        if not q:continue
                        bucket,f=targets[t].pop(k)
                        f["entry_quotes"]=q
                        engine.db.execute("UPDATE v5_predictions SET data=? WHERE slug=? AND bucket=? AND ts=?",(json.dumps(f,allow_nan=False),k,bucket,t))
                        count+=1
                    except (KeyError,ValueError,TypeError):continue
        engine.db.commit()
        return count
    finally:
        db.execute("ROLLBACK");db.close()

if __name__=="__main__":
    from .v6_engine import EngineV6
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--source-sqlite");p.add_argument("--target-sqlite")
    a=p.parse_args(); pg=os.getenv("DATABASE_URL");source=a.source_sqlite or pg
    if not source or (not a.target_sqlite and not pg):p.error("Provide source and distinct target, or DATABASE_URL")
    e=EngineV6(a.target_sqlite or "unused",None if a.target_sqlite else pg)
    try:print(json.dumps(seed(source,e),indent=2))
    finally:e.db.close()

