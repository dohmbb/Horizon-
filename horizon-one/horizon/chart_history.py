"""Read-only recovery of historical chart marks; never used for trading.

Before complete-mark tracking, the equity table sometimes stored cash alone
while positions were unpriced. Reconcile recorded values against the actual
cash flows and outstanding contracts rather than plotting those false losses.
"""
import json
import math


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def recover_equity_history(db, state, before):
    epoch = state.get("paper_epoch_start") or 0
    if before <= epoch or not _finite(state.get("cash")):
        return []
    if db.execute("SELECT 1 FROM equity WHERE ts>=? AND ts<? LIMIT 1",(epoch,before)).fetchone() is None:
        return []
    # Exactly the session's recorded cash flows. No invented exit or settlement.
    trades = list(db.execute(
        "SELECT ts,slug,side,action,qty,gross,fee FROM trades WHERE ts>=? ORDER BY ts,id",
        (epoch,)))
    outstanding = {}
    flows = []
    for ts, slug, side, action, qty, gross, fee in (tuple(r[i] for i in range(7)) for r in trades):
        if (action not in ("BUY", "SELL", "SETTLE") or side not in ("UP", "DOWN")
                or not slug or not all(_finite(x) for x in (ts,qty,gross,fee))
                or qty <= 0 or gross < 0 or fee < 0):
            return []
        key = (slug,side)
        delta = qty if action == "BUY" else -qty
        outstanding[key] = outstanding.get(key,0) + delta
        if outstanding[key] < 0:
            return []
        if not outstanding[key]:
            del outstanding[key]
        cash_flow = -(gross+fee) if action == "BUY" else gross-fee
        flows.append((ts,key,delta,cash_flow))
    # If there was a position carried into a reset or a missing ledger record,
    # the replay must not silently infer the historical valuation.
    expected = {}
    positions = list(state.get("awaiting_settlement",{}).values())
    if "v5_positions" in state and state.get("worker_version","").startswith("5."):
        positions.extend(state["v5_positions"].values())
    elif state.get("position"):
        positions.append(state["position"])
    for p in positions:
        if not all(k in p for k in ("slug","side","qty")):
            return []
        key = (p["slug"],p["side"])
        expected[key] = expected.get(key,0) + p["qty"]
    if outstanding != expected:
        return []
    cash = state["cash"] - math.fsum(f[3] for f in flows)
    if not _finite(cash) or cash < 0:
        return []
    ends = {}
    for row in db.execute("""SELECT c.slug,c.data FROM contracts c
        WHERE EXISTS (SELECT 1 FROM trades t WHERE t.slug=c.slug AND t.ts>=?)""",(epoch,)):
        try:
            end = json.loads(row[1])["end"]
            if _finite(end):
                ends[row[0]] = end
        except (ValueError,TypeError,KeyError):
            continue
    # Select real first/last samples in each minute, not arbitrary GROUP BY
    # value selection (SQLite permissive behavior differs from PostgreSQL).
    # No LIMIT on the oldest history, and epoch boundaries apply before grouping.
    recorded = db.execute("""SELECT e.ts,e.value FROM equity e JOIN (
        SELECT MIN(ts) AS ts FROM equity WHERE ts>=? AND ts<? GROUP BY FLOOR(ts/60.0)
        UNION
        SELECT MAX(ts) AS ts FROM equity WHERE ts>=? AND ts<? GROUP BY FLOOR(ts/60.0)
        ) sample ON sample.ts=e.ts ORDER BY e.ts""",(epoch,before,epoch,before))
    recovered = []
    outstanding = {}
    i = 0
    for row in recorded:
        ts,value = row[0],row[1]
        while i < len(flows) and flows[i][0] <= ts:
            _,key,delta,flow = flows[i]
            cash += flow
            outstanding[key] = outstanding.get(key,0)+delta
            if not outstanding[key]:
                del outstanding[key]
            i += 1
        if not _finite(value):
            continue
        if not outstanding:
            if abs(value-cash) <= .005:
                recovered.append([ts,value])
            continue
        if len(outstanding) != 1:
            continue  # active plus pending, or an unknown portfolio state
        (slug,_),qty = next(iter(outstanding.items()))
        if slug not in ends or ts >= ends[slug]:
            continue  # includes the entire delay until official payout
        mark = value-cash
        if .000001 < mark <= qty+.005:
            recovered.append([ts,value])
        # A zero mark with open risk is ambiguous, so leave an honest gap.
    return recovered



# One-time presentation reset requested 2026-12-20 Pacific time.
# This is not a ledger or bankroll reset; future restarts retain this boundary.
REALIZED_CHART_RESET = 1797838063


def realized_pnl_history(db, state, reset_at=REALIZED_CHART_RESET):
    """Cumulative realized P&L since the chart reset (or newer paper epoch).

    A closing fill's recorded P&L already includes the allocated entry cost
    and fees. Never subtract fees twice and never count an open purchase,
    quote, mark, or outstanding settlement. Read the complete ledger.
    """
    start = max(state.get("paper_epoch_start") or 0, reset_at)
    points = [[start, 0.0]]
    total = 0.0
    for ts, pnl in (tuple(r[i] for i in range(2)) for r in db.execute(
        """SELECT ts,pnl FROM trades
           WHERE action IN ('SELL','SETTLE') AND pnl IS NOT NULL AND ts>?
           ORDER BY ts,id""", (start,))):
        if not _finite(ts) or not _finite(pnl):
            raise ValueError("Invalid realized ledger record")
        total += pnl
        value = round(total, 2)
        if points[-1][0] == ts:
            points[-1][1] = value
        elif value != points[-1][1]:
            points.append([ts,value])
    return points

