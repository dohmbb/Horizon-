"""Read-only paired order audit. No credentials, order endpoint or submit function.

Each accepted paper order is mirrored as a fixed-size limit IOC *intent*. We
compare displayed L2 depth at decision and at the first later observed event.
Neither is an exchange fill or a measured order transport latency.
"""
import hashlib,json
from .model import sweep_details
from . import luxury_latency
from .luxury_quote_policy import theta_at

VERSION = "dry-ioc-observation-v1"
MAX_RECENT = 100
MAX_WAIT = 30

def decision_key(strategy,slug,side,action,event):
    """Same event/strategy key in paper and live, not a claim of equal fills."""
    if event is None:return None
    payload=json.dumps([strategy,slug,side,action,float(event)],separators=(",",":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:24]

def state(v):
    return v.setdefault("execution_match", dict(version=VERSION, attempts=0,
        same_book_matches=0, compared=0, matches=0, unavailable=0,
        recent=[], pending=[], live_compared=0, live_match_pct=None))

def result(book, side, action, qty, limit, now):
    sb = book if side == "UP" else book.opposite()
    levels = sb.asks if action == "BUY" else sb.bids
    n,g,fee,_ = sweep_details(levels,qty,theta_at(now),participation=1.,
                                limit=limit,side=action)
    return dict(qty=n,gross=g,fee=fee,price=g/n if n else None)

def agrees(a,b):
    return a["qty"]==b["qty"] and abs(a["gross"]-b["gross"])<.005 and abs(a["fee"]-b["fee"])<.005

def before(s):
    return {name: (set(p["id"] for p in v["positions"]), v.get("pending"))
            for name,v in s["engines"].items()}

def finish(m,row):
    m["recent"].append(row)
    m["recent"]=m["recent"][-MAX_RECENT:]

def observe(s,prior,books,now,new_closed,calibration=None,history=None):
    for name,v in s["engines"].items():
        m=state(v)
        if calibration is not None or "runner" in m:
            try:luxury_latency.advance(m,books,history or {},now)
            except Exception as ex:m["runner_audit_error"]=type(ex).__name__
        keep=[]
        for row in m["pending"]:
            b=books.get(row["slug"])
            if now>=row["end"] or now-row["at"]>MAX_WAIT:
                row["later_status"]="No timely distinct quote";m["unavailable"]+=1;finish(m,row)
            elif b and b.fresh(now) and b.exchange_ts is not None and b.exchange_ts>row["event"] and b.received>=row["at"]:
                later=result(b,row["side"],row["action"],row["qty"],row["limit"],now)
                row.update(later=later,later_event=b.exchange_ts,
                           later_observation_ms=round((now-row["at"])*1000,1),
                           later_status="Observed",match=agrees(row["paper"],later))
                m["compared"]+=1;m["matches"]+=int(row["match"]);finish(m,row)
            else:keep.append(row)
        m["pending"]=keep
        ids,intent=prior[name]
        legs={l["slug"]:l for l in (intent or {}).get("legs",[]) if "slug" in l}
        for p in v["positions"]:
            if p["id"] in ids:continue
            leg=legs.get(p["contract"]["slug"])
            limit=leg["limit"] if leg else p.get("execution_limit")
            if limit is not None:
                record(m,p,"BUY",p["qty"],p["cost"]-p["fee"],p["fee"],
                       limit,books,now,calibration=calibration,strategy=name)
        for key,t in new_closed:
            if not key.startswith(("Echo:" if name=="Echo Original" else name+":")):continue
            if t.get("reason") not in ("Executable sale > hold EV","Executable sale > proxy hold value","Executable profit protection"):continue
            b=books.get(t["contract"]["slug"])
            if not b or not b.fresh(now):continue
            sb=b if t["side"]=="UP" else b.opposite()
            # The original paper order sweeps only its own modeled depth.
            # Its worst actually consumed price is the mirrored sell limit.
            _,_,_,legs_sell=sweep_details(sb.bids,t["qty"],theta_at(now))
            if legs_sell:
                record(m,t,"SELL",t["qty"],t["payout"]+t["exit_fee"],t["exit_fee"],
                       legs_sell[-1]["price"],books,now,calibration=calibration,strategy=name)
        m["match_pct"]=100*m["matches"]/m["compared"] if m["compared"] else None

def record(m,p,action,qty,gross,fee,limit,books,now,calibration=None,strategy=None):
    slug=p["contract"]["slug"];b=books.get(slug)
    if not b or b.exchange_ts is None or not b.fresh(now):return
    paper=dict(qty=qty,gross=gross,fee=fee,price=gross/qty)
    same=result(b,p["side"],action,qty,limit,now)
    row=dict(id=f'{action}:{p["id"]}:{now}',slug=slug,end=p["contract"]["end"],
        side=p["side"],action=action,qty=qty,limit=limit,time_in_force="IOC",
        at=now,event=b.exchange_ts,source=b.source,decision_key=decision_key(strategy,slug,p["side"],action,b.exchange_ts) if strategy else None,
        feed_age_ms=round((now-b.received)*1000,1),
        exchange_event_age_ms=round((now-b.exchange_ts)*1000,1),
        paper=paper,same_book=same,same_match=agrees(paper,same),
        later_status="Awaiting new quote",actual_fill=None,actual_order_latency_ms=None,
        paired_leg="paired" in p.get("tag",""))
    m["attempts"]+=1;m["same_book_matches"]+=int(row["same_match"])
    m["pending"].append(row)
    if calibration is not None:
        try:luxury_latency.record(m,row,b,calibration)
        except Exception as ex:m["runner_audit_error"]=type(ex).__name__


