"""Paper-only calibrated IOC arrival audit. No order calls or credentials.

Network RTT is measured on read-only market connections, not exchange order
acknowledgments. Half RTT assumes symmetric network travel. We observe both
sides of estimated exchange arrival, flag differences as uncertain, and never
turn this research audit into a real fill or change paper positions.
"""
import math
from statistics import median
from collections import deque
from .model import sweep_details
from .luxury_quote_policy import theta_at

VERSION="runner-arrival-proxy-v1"
SAMPLE_AGE=120.
MIN_SAMPLES=3
EVIDENCE_WAIT=8.  # observation timeout, not order execution latency
MAX_RECENT=100

class Calibration:
    def __init__(self):
        self.rest=deque(maxlen=120)
        self.seen={}
    def observe_rest(self,slug,book):
        if book.source!="rest" or not math.isfinite(book.latency) or not 0<book.latency<=3:return
        if book.received<=self.seen.get(slug,0):return
        self.seen[slug]=book.received;self.rest.append((book.received,book.latency))
        self.seen={k:t for k,t in self.seen.items() if book.received-t<SAMPLE_AGE}
    def estimate(self,now,stream_samples):
        for source,samples in (("market WebSocket ping/pong",stream_samples),("public market REST round trip",self.rest)):
            values=sorted(rtt for t,rtt in samples if 0<=now-t<=SAMPLE_AGE and math.isfinite(rtt) and 0<rtt<=3)
            if len(values)<MIN_SAMPLES:continue
            p50=median(values);p90=values[math.ceil(.9*len(values))-1]
            return dict(source=source,samples=len(values),rtt_p50_ms=round(p50*1000,3),
                        rtt_p90_ms=round(p90*1000,3),arrival_p50_ms=round(p50*500,3),
                        arrival_p90_ms=round(p90*500,3),actual_order_latency_ms=None,
                        assumption="Symmetric network path; matching-engine latency unmeasured")
        return dict(source=None,samples=0,arrival_p50_ms=None,arrival_p90_ms=None,actual_order_latency_ms=None)

def state(match):
    return match.setdefault("runner",dict(version=VERSION,attempts=0,full=0,partial=0,missed=0,
        uncertain=0,unobservable=0,stable_compared=0,stable_matches=0,projected_compared=0,
        projected_matches=0,projected_full=0,projected_partial=0,projected_missed=0,match_pct=None,coverage_pct=None,recent=[],pending=[]))

def quote(book,row,now):
    sb=book if row["side"]=="UP" else book.opposite()
    levels=sb.asks if row["action"]=="BUY" else sb.bids
    n,g,f,_=sweep_details(levels,row["qty"],theta_at(now),participation=1.,
                         limit=row["limit"],side=row["action"])
    return dict(qty=n,gross=g,fee=f,price=g/n if n else None,event=book.exchange_ts,
                received=book.received,source=book.source)

def agrees(a,b):
    return a["qty"]==b["qty"] and abs(a["gross"]-b["gross"])<.005 and abs(a["fee"]-b["fee"])<.005

def classify(q,n):
    return "full" if q["qty"]==n else "partial" if q["qty"] else "missed"

def finish(r,row):
    r["recent"].append(row);r["recent"]=r["recent"][-MAX_RECENT:]
    r["match_pct"]=100*r["stable_matches"]/r["stable_compared"] if r["stable_compared"] else None
    r["coverage_pct"]=100*r["stable_compared"]/r["attempts"] if r["attempts"] else None

def record(match,order,book,calibration):
    r=state(match);r["attempts"]+=1
    row={k:order[k] for k in ("id","slug","end","side","action","qty","limit","at","paper")}
    row.update(calibration=calibration,actual_fill=None,actual_order_latency_ms=None)
    delay=(calibration or {}).get("arrival_p50_ms")
    if delay is None:
        row["status"]="No recent calibrated latency";r["unobservable"]+=1;finish(r,row);return
    row["arrival"]=row["at"]+delay/1000
    # Clock conflict: prevent future exchange timestamps from passing for prior evidence.
    if book.exchange_ts is None or book.exchange_ts>row["at"] or row["arrival"]>=row["end"]:
        row["status"]="Clock or contract boundary unobservable";r["unobservable"]+=1;finish(r,row);return
    row["before"]=quote(book,row,row["arrival"])
    row["status"]="Awaiting arrival bracket";r["pending"].append(row)

def advance(match,books,history,now):
    r=state(match);keep=[]
    for row in r["pending"]:
        arrival=row["arrival"];before=row["before"];after=row.get("after")
        candidates=list(history.get(row["slug"],()))
        if row["slug"] in books:candidates.append(books[row["slug"]])
        for book in candidates:
            ts=book.exchange_ts
            # Evaluate original event times, never manufacture timestamp freshness.
            if ts is None or not book.valid() or ts>book.received or book.received>now:continue
            if ts<=arrival and ts>=before["event"]:
                before=quote(book,row,arrival)
            elif arrival<ts<=min(row["end"],arrival+EVIDENCE_WAIT) and (after is None or ts<after["event"]):
                after=quote(book,row,arrival)
        row["before"]=before
        if after is not None and now>=arrival:
            row["after"]=after;row["bracket_ms"]=round((after["event"]-before["event"])*1000,3)
            if arrival-before["event"]>EVIDENCE_WAIT:
                row["status"]="Stale pre-arrival evidence";r["unobservable"]+=1
            else:
                outcome=classify(before,row["qty"]);row["projected_fill"]=outcome
                r["projected_compared"]+=1;r["projected_matches"]+=int(agrees(before,row["paper"]))
                key="projected_"+outcome;r[key]=r.get(key,0)+1
                if agrees(before,after) and row["bracket_ms"]<=EVIDENCE_WAIT*1000:
                    row["status"]="Stable observed "+outcome;r[outcome]+=1;r["stable_compared"]+=1
                    r["stable_matches"]+=int(agrees(before,row["paper"]))
                else:
                    row["status"]="Uncertain: book changed or observation gap";r["uncertain"]+=1
            finish(r,row)
        elif now>=row["end"] or now>arrival+EVIDENCE_WAIT:
            row["status"]="No post-arrival evidence";r["unobservable"]+=1;finish(r,row)
        else:keep.append(row)
    r["pending"]=keep
    r["coverage_pct"]=100*r["stable_compared"]/r["attempts"] if r["attempts"] else None

