"""Run the current market-only paper policy over 1, 7, and 30 day windows of recorded data.

Uses only real recorded ticks and official settlement events (no synthetic books).
Requires a source SQLite or Postgres ledger that already contains capture history.

Examples:
  python -m horizon.backtest_windows data/horizon.sqlite
  python -m horizon.backtest_windows "$DATABASE_URL" --out /tmp/backtests
  python -m horizon.backtest_windows data/horizon.sqlite --days 1,7
"""
from __future__ import annotations
import argparse, json, os, sqlite3, tempfile, time
from pathlib import Path
from .replay import replay

DEFAULT_DAYS = (1, 7, 30)


def _source_time_range(source: str):
    postgres = source.startswith(("postgres://", "postgresql://"))
    if postgres:
        from .storage import Postgres
        con = Postgres(source, initialize=False)
        con.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        con = sqlite3.connect("file:" + os.path.abspath(source) + "?mode=ro", uri=True)
    try:
        row = con.execute("SELECT min(ts), max(ts), count(*) FROM ticks").fetchone()
        settle = con.execute(
            "SELECT count(*) FROM decisions WHERE action='SETTLEMENT'"
        ).fetchone()[0]
        resolved = con.execute(
            "SELECT count(*) FROM contracts WHERE outcome IS NOT NULL"
        ).fetchone()[0]
    finally:
        if postgres:
            con.execute("ROLLBACK")
        con.close()
    return {
        "min_ts": row[0],
        "max_ts": row[1],
        "tick_count": row[2] or 0,
        "settlement_events": settle or 0,
        "resolved_contracts": resolved or 0,
    }


def run_windows(source: str, out_dir: str, days=DEFAULT_DAYS, policy="market-only"):
    info = _source_time_range(source)
    if not info["tick_count"] or info["min_ts"] is None or info["max_ts"] is None:
        return {
            "status": "no_data",
            "reason": "Source has no ticks. Collect live data first, then re-run.",
            "source": source,
            "inventory": info,
        }

    max_ts = float(info["max_ts"])
    results = []
    Path(out_dir).mkdir(parents=True, exist_ok=True)

    for d in days:
        since = max_ts - d * 86400
        target = os.path.join(out_dir, f"replay_{d}d.sqlite")
        if os.path.exists(target):
            os.remove(target)
        started = time.time()
        try:
            if policy == "market-only":
                report = replay(
                    source,
                    target,
                    market_only=True,
                    since_ts=since,
                    until_ts=max_ts,
                )
            elif policy == "v6":
                report = replay(
                    source,
                    target,
                    v6_policy=True,
                    since_ts=since,
                    until_ts=max_ts,
                )
            else:
                raise ValueError(f"Unknown policy {policy}")
        except Exception as ex:
            report = {"error": type(ex).__name__, "detail": str(ex)[:200]}
        elapsed = time.time() - started

        equity = report.get("equity")
        cash = report.get("cash")
        closed = report.get("closed_exits") or 0
        wins = report.get("gross_wins") or 0
        losses = report.get("gross_losses") or 0
        net = None
        if isinstance(equity, (int, float)):
            net = equity - 1000.0
        ret = (net / 1000.0) if net is not None else None

        results.append({
            "days": d,
            "window_hours": d * 24,
            "since_ts": since,
            "until_ts": max_ts,
            "elapsed_sec": round(elapsed, 2),
            "processed_ticks": report.get("processed_tick_events"),
            "processed_settlements": report.get("processed_settlement_events"),
            "closed_exits": closed,
            "gross_wins": wins,
            "gross_losses": losses,
            "equity": equity,
            "cash": cash,
            "net_pnl": net,
            "return_on_1k": ret,
            "activity": (
                "none" if not closed and not report.get("processed_settlement_events")
                else "low" if closed < 3
                else "moderate" if closed < 20
                else "high"
            ),
            "diagnostic": report.get("replay_diagnostic") or report.get("error"),
            "target_db": target,
        })

    return {
        "status": "ok",
        "policy": policy,
        "source": source,
        "inventory": info,
        "windows": results,
        "interpretation": (
            "Net P&L is paper-only under fee/depth/freshness rules. "
            "If closed_exits stays near zero across 7–30d, the policy is not finding "
            "fee-adjusted edges in the recorded books — activity problem is signal, not CAP."
        ),
    }


def main():
    p = argparse.ArgumentParser(description="1/7/30-day market-only paper backtests")
    p.add_argument("source", help="SQLite path or postgres URL with recorded ticks")
    p.add_argument("--out", default="data/backtests", help="Directory for replay DBs")
    p.add_argument("--days", default="1,7,30", help="Comma-separated day windows")
    p.add_argument("--policy", choices=("market-only", "v6"), default="market-only")
    args = p.parse_args()
    days = tuple(int(x.strip()) for x in args.days.split(",") if x.strip())
    report = run_windows(args.source, args.out, days=days, policy=args.policy)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

