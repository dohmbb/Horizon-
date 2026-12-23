"""Offline receipt-time lead/lag diagnostics.
Non-overlapping per-window samples, chronological 70/30 split, never modifies paper results."""
import argparse,sqlite3,math,json,statistics,bisect
def analyze(path):
    con=sqlite3.connect("file:"+__import__("os").path.abspath(path)+"?mode=ro",uri=True)
    grouped={}
    for t,slug,d in con.execute("SELECT ts,slug,data FROM ticks WHERE slug<>'' ORDER BY ts"):
        d=json.loads(d); books=d["books"]; pm=books.get("Polymarket US")
        if not pm or not pm["asks"] or not pm["bids"]:continue
        def mid(b):return (b["bids"][0][0]+b["asks"][0][0])/2
        if t-pm["received"]>8:continue
        spot={k:mid(b) for k,b in books.items() if k!="Polymarket US" and b["bids"] and b["asks"] and 0<=t-b["received"]<=8}
        grouped.setdefault(slug,[]).append((t,mid(pm),spot))
    con.close()
    result=[]
    windows=sorted(grouped.values(),key=lambda r:r[0][0]); split=int(len(windows)*.7)
    for venue in ("Coinbase","Kraken","Bitstamp"):
        for lag in (3,6,12,24):
            samples=[[],[]]
            for j,rows in enumerate(windows):
                times=[r[0] for r in rows]; last=-math.inf
                for i,(t,p,spot) in enumerate(rows):
                    if t-last<lag*2 or i==0 or venue not in spot:continue
                    prev=rows[i-1]; ix=bisect.bisect_left(times,t+lag)
                    if ix>=len(rows) or times[ix]-t-lag>4 or t-prev[0]>6 or venue not in prev[2]:continue
                    x=math.log(spot[venue]/prev[2][venue]);y=rows[ix][1]-p
                    samples[int(j>=split)].append((x,y));last=t
            def corr(a):
                if len(a)<30:return None
                try:return statistics.correlation(*zip(*a))
                except statistics.StatisticsError:return None
            result.append(dict(venue=venue,lag_seconds=lag,train_n=len(samples[0]),test_n=len(samples[1]),train_corr=corr(samples[0]),test_corr=corr(samples[1])))
    return dict(windows=len(windows),split_windows=split,results=result,warning="Associations are not tradeable returns; no fees, multiplicity correction or timestamp synchronization beyond receipt time. Require forward executable-fill testing.")
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("db");a=p.parse_args();print(json.dumps(analyze(a.db),indent=2))

