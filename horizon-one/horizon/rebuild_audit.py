"""Research-only inventory and pattern study; never imports the trading engine.
Run against a read-only snapshot: python -m horizon.rebuild_audit
DATABASE_URL is read from the environment, never printed. No database writes.
"""
import argparse
import json
import math
import os
from collections import Counter, defaultdict
from statistics import mean
from .inspect_data import _source
from .feeds import Book
from .db_identity import fingerprint


def sample_market(data, slug, contracts):
    # Older captures store one market at top level; new captures nest all markets.
    if data.get("markets"):
        for entry in data["markets"].values():
            yield entry["contract"], entry.get("books", {})
    elif slug in contracts:
        yield contracts[slug], data.get("books", {})


def describe(groups):
    result = {}
    for key, rows in sorted(groups.items()):
        by_contract = defaultdict(list)
        for slug, value in rows:
            by_contract[slug].append(value)
        values = [mean(v) for v in by_contract.values()]
        result[key] = {"contracts": len(values), "observations": len(rows),
                       "contract_weighted_mean": round(mean(values), 6)}
    return result


def audit(source):
    db, pg = _source(source)
    try:
        if not pg:
            db.execute("BEGIN")
        tables = {r[0] for r in db.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"
            if pg else "SELECT name FROM sqlite_master WHERE type='table'")}
        counts = {name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in ("ticks", "decisions", "contracts", "trades", "order_events",
                               "forecasts", "model_forecasts", "v3_shadow",
                               "v5_market_events", "v5_predictions", "v5_shadow") if name in tables}
        contracts, outcomes = {}, {}
        for r in db.execute("SELECT slug,data,outcome FROM contracts"):
            contracts[r[0]] = json.loads(r[1])
            if r[2] in (0, 1): outcomes[r[0]] = int(r[2])
        settled = {}
        for r in db.execute("SELECT slug, MIN(ts) FROM decisions WHERE action='SETTLEMENT' GROUP BY slug"):
            settled[r[0]] = r[1]
        official = {s: y for s, y in outcomes.items()
                    if s in settled and settled[s] >= contracts[s]["end"]}
        horizon_counts = Counter(str(int(c["end"]-c["start"])//60) for s,c in contracts.items() if s in official)
        coverage, seen, groups = Counter(), set(), defaultdict(list)
        previous, samples = {}, []
        for r in db.execute("SELECT ts,slug,data FROM ticks ORDER BY ts,id"):
            t, slug, data = r[0], r[1], json.loads(r[2])
            coverage["tick_rows"] += 1
            for c, books in sample_market(data, slug, contracts):
                s = c["slug"]
                horizon = int(c["end"]-c["start"])//60
                if not c["start"] <= t < c["end"]: continue
                coverage[f"{horizon}m market snapshots"] += 1
                try:
                    b = Book(**books["Polymarket US"])
                    if (not b.fresh(t) or b.exchange_ts is None or
                        (b.source == "rest" and b.cache_age is None) or
                        any(not 0 < p < 1 for levels in (b.bids,b.asks) for p,q in levels)):
                        continue
                    # Feed capture is already Up-normalized by the market stream.
                    spots = [Book(**books[k]) for k in ("Coinbase","Kraken","Bitstamp") if k in books]
                    spots = [x for x in spots if x.fresh(t)]
                    aligned = max(([x for x in spots if 0 <= newest.received-x.received <= 2]
                                   for newest in spots), key=len, default=[])
                    if len(aligned) < 2: continue
                    mids = sorted(x.mid for x in aligned)
                    spot = (mids[len(mids)//2] + mids[(len(mids)-1)//2])/2
                    if (max(mids)-min(mids))/spot > .003: continue
                except (KeyError, ValueError, TypeError, ZeroDivisionError): continue
                coverage[f"{horizon}m valid aligned snapshots"] += 1
                key = (s, int(t//60))
                if key in seen: continue
                seen.add(key)
                prior = previous.get(s)
                previous[s] = (t, spot, b.mid)
                if s not in official or t >= settled[s]: continue
                phase = min(3, int(4*(t-c["start"])/(c["end"]-c["start"])))
                for side, book in (("UP", b), ("DOWN", b.opposite())):
                    sign = 1 if side == "UP" else -1
                    y = int(bool(official[s]) == (side == "UP"))
                    price = book.mid
                    distance = sign * math.log(spot/c["strike"])
                    momentum = "unknown"
                    if prior and t-prior[0] <= 120:
                        momentum = "aligned" if sign*(spot-prior[1])>0 and sign*(b.mid-prior[2])>0 else "other"
                    labels = ["all", f"price_decile/{min(9,int(price*10))}", f"phase/{phase}",
                              f"strike_side/{'above' if distance>=0 else 'below'}",
                              f"imbalance/{'positive' if book.imbalance>0 else 'nonpositive'}",
                              f"momentum/{momentum}"]
                    if momentum == "aligned" and price < .45: labels.append("cheap_aligned_reversal")
                    for label in labels:
                        samples.append((s,t,horizon,side,label,y-price,(y-price)**2))
        # Frozen chronological split, with actual settlement arrival embargo.
        starts = sorted({contracts[s]["start"] for s in official})
        boundary = starts[int(len(starts)*.7)] if starts else 0
        for s,t,h,side,label,residual,brier in samples:
            split = "development" if settled[s] < boundary else "holdout" if contracts[s]["start"] >= boundary else "purged"
            if split == "purged": continue
            for metric, value in (("outcome_minus_mid",residual),("mid_brier",brier)):
                groups[f"{h}m/{side}/{split}/{label}/{metric}"].append((s,value))
        trade_groups = defaultdict(list)
        fees = 0.
        for r in db.execute("SELECT slug,side,action,fee,pnl,reason FROM trades ORDER BY ts,id"):
            fees += r[3] or 0
            if r[4] is not None:
                trade_groups[(r[0],r[1])].append(r[4])
        realized = [sum(v) for v in trade_groups.values()]
        wins, losses = [x for x in realized if x>0], [-x for x in realized if x<0]
        shadows = defaultdict(list)
        if "v5_shadow" in tables:
            for r in db.execute("SELECT slug,pattern,hold_seconds,pnl,status FROM v5_shadow WHERE pnl IS NOT NULL"):
                shadows[f"{r[1]}/{r[2]}/{r[4]}"].append((r[0],r[3]))
        return {"read_only":True,"fingerprint":fingerprint(source),"counts":counts,
                "official_settlements_by_minutes":dict(horizon_counts),"coverage":dict(coverage),
                "chronological_split_ts":boundary,"settlement_patterns":describe(groups),
                "shadow_patterns_descriptive_only":describe(shadows),
                "trade_contract_side_groups_including_partial_realizations":len(realized),
                "realized_pnl":sum(realized),"logged_fees":fees,"average_positive_group":mean(wins) if wins else None,
                "average_negative_group":mean(losses) if losses else None,
                "profit_factor":sum(wins)/sum(losses) if losses else None,
                "limitations":["Cohorts are exploratory, not validated or adjusted for multiple comparisons.",
                  "Midpoint residuals are forecast diagnostics, not executable P&L.",
                  "Overlapping 15m and 60m contracts are correlated; further time-block validation required.",
                  "Shadow alternatives cannot be combined into simultaneous portfolio returns."]}
    finally:
        db.execute("ROLLBACK")
        db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sqlite", help="Existing read-only SQLite snapshot")
    args = p.parse_args()
    source = args.sqlite or os.environ.get("DATABASE_URL")
    if not source: p.error("Set DATABASE_URL in the environment or supply --sqlite")
    print(json.dumps(audit(source), indent=2, allow_nan=False))

