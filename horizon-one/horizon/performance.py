"""Read-only paper performance presentation, never an execution signal."""
import math

def completed_streak(rows, now):
    """Count consecutive profitable fully closed paper positions.

    Rows must be chronological. A partial sell is not a new win. Separate
    slugs/sides support rollover with an older position awaiting settlement.
    An unmatched close (bounded history) is unknown, not a fabricated win.
    """
    positions={}
    closed=[]
    for r in rows:
        key=(r["slug"],r["side"])
        qty=r["qty"]
        if not isinstance(qty,(int,float)) or qty<=0:continue
        if r["action"]=="BUY":
            p=positions.setdefault(key,{"qty":0,"pnl":0.})
            p["qty"]+=qty
        elif r["action"] in ("SELL","SETTLE"):
            p=positions.get(key)
            pnl=r["pnl"]
            if p is None or qty>p["qty"] or pnl is None or not math.isfinite(pnl):
                positions.pop(key,None)
                closed.append((r["ts"],None));continue
            p["qty"]-=qty
            p["pnl"]+=pnl
            if p["qty"]==0:
                closed.append((r["ts"],round(p["pnl"],2)))
                positions.pop(key,None)
    streak=0
    for _,pnl in reversed(closed):
        if pnl is None or pnl<=0:break
        streak+=1
    latest=closed[-1][0] if closed else None
    return dict(win_streak=streak,last_closed_at=latest,
                streak_active=bool(streak>=3 and latest is not None and 0<=now-latest<=3600))

