"""Out-of-sample evaluation of settled forecasts and realized paper P&L."""
import argparse
import json
import math
import random
import sqlite3
import statistics
from datetime import datetime, timezone
from .engine import FORECAST_VERSION

MIN_HOLDOUT_WINDOWS = 100
MIN_HOLDOUT_DAYS = 20
BOOTSTRAP_SAMPLES = 2000


def _logloss(p,y):
    p=min(.999999,max(.000001,p))
    return -math.log(p if y else 1-p)

def _brier(rows, field):
    return statistics.mean(row[field] for row in rows)


def _profit_interval(windows):
    by_day = {}
    for row in windows:
        day = datetime.fromtimestamp(row["end"], timezone.utc).date().isoformat()
        by_day.setdefault(day, []).append(row["pnl"])
    days = list(by_day.values())
    if not days:
        return None, 0
    rng = random.Random(20261219)
    estimates = []
    for _ in range(BOOTSTRAP_SAMPLES):
        sample = [value for _ in days for value in rng.choice(days)]
        estimates.append(statistics.mean(sample))
    estimates.sort()
    return [estimates[int(.025 * len(estimates))],
            estimates[min(len(estimates) - 1, int(.975 * len(estimates)))]], len(days)


def evaluate(path, model_version=FORECAST_VERSION):
    postgres = path.startswith(("postgres://", "postgresql://"))
    if postgres:
        from .storage import Postgres
        con = Postgres(path, initialize=False)
        con.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
    try:
        if postgres:
            tables = {
                row[0] for row in con.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"
                )
            }
        else:
            tables = {
                row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        version_counts = []
        if "model_forecasts" in tables:
            version_counts = [dict(row) for row in con.execute(
                """SELECT model_version,count(*) AS rows,
                          sum(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END) AS settled
                   FROM model_forecasts GROUP BY model_version ORDER BY model_version"""
            )]
        legacy_forecasts = con.execute("SELECT count(*) FROM forecasts").fetchone()[0] if "forecasts" in tables else 0
        resolved_contracts = con.execute(
            "SELECT count(*) FROM contracts WHERE outcome IS NOT NULL"
        ).fetchone()[0] if "contracts" in tables else 0
        forecasts = {}
        if "model_forecasts" in tables:
            for row in con.execute(
                """SELECT slug,ts,p,market,outcome FROM model_forecasts
                   WHERE model_version=? AND outcome IS NOT NULL ORDER BY ts""",
                (model_version,),
            ):
                forecasts.setdefault(row["slug"], []).append(dict(row))
        contracts = {}
        if "contracts" in tables:
            for row in con.execute("SELECT slug,data,outcome FROM contracts WHERE outcome IS NOT NULL"):
                contract = json.loads(row["data"])
                contracts[row["slug"]] = {"end": contract["end"], "outcome": row["outcome"]}
        pnl = {}
        if "trades" in tables:
            pnl = {row["slug"]: row["pnl"] or 0.0 for row in con.execute(
                """SELECT slug,sum(pnl) AS pnl FROM trades
                   WHERE pnl IS NOT NULL GROUP BY slug"""
            )}
    finally:
        if postgres:
            con.execute("ROLLBACK")
        con.close()

    windows = []
    matched_forecast_windows = 0
    for slug, observations in forecasts.items():
        contract = contracts.get(slug)
        if not contract:
            continue
        matched_forecast_windows += 1
        outcome = contract["outcome"]
        windows.append({
            "slug": slug,
            "end": contract["end"],
            "model_brier": statistics.mean((row["p"] - outcome) ** 2 for row in observations),
            "market_brier": statistics.mean((row["market"] - outcome) ** 2 for row in observations),
            "model_logloss": statistics.mean(_logloss(row["p"],outcome) for row in observations),
            "market_logloss": statistics.mean(_logloss(row["market"],outcome) for row in observations),
            "pnl": pnl.get(slug, 0.0),
        })
    windows.sort(key=lambda row: row["end"])
    if len(windows) < 2:
        reason = "Need at least two settled, version-matched forecast windows"
        if not forecasts and legacy_forecasts:
            versions = {row["model_version"] for row in version_counts}
            if model_version not in versions:
                reason = "No settled forecasts for requested version; legacy forecasts require replay under that version"
        elif not forecasts:
            reason = "No settled forecast rows exist for the requested model version"
        return {
            "status": "insufficient_data",
            "reason": reason,
            "model_version": model_version,
            "settled_windows": len(windows),
            "inventory": {
                "resolved_contracts": resolved_contracts,
                "legacy_forecast_rows": legacy_forecasts,
                "versioned_forecasts": version_counts,
                "matched_settled_forecast_windows": matched_forecast_windows,
            },
        }

    split = max(1, int(len(windows) * .7))
    training, holdout = windows[:split], windows[split:]
    interval, holdout_days = _profit_interval(holdout)
    model_brier = _brier(holdout, "model_brier")
    market_brier = _brier(holdout, "market_brier")
    supported = (
        len(holdout) >= MIN_HOLDOUT_WINDOWS
        and holdout_days >= MIN_HOLDOUT_DAYS
        and interval[0] > 0
        and model_brier < market_brier
    )
    return {
        "status": "positive_out_of_sample_evidence" if supported else "not_established",
        "model_version": model_version,
        "settled_windows": len(windows),
        "inventory": {
            "resolved_contracts": resolved_contracts,
            "legacy_forecast_rows": legacy_forecasts,
            "versioned_forecasts": version_counts,
            "matched_settled_forecast_windows": matched_forecast_windows,
        },
        "training_windows": len(training),
        "holdout_windows": len(holdout),
        "holdout_days": holdout_days,
        "holdout_model_brier": model_brier,
        "holdout_market_brier": market_brier,
        "holdout_model_logloss": _brier(holdout,"model_logloss"),
        "holdout_market_logloss": _brier(holdout,"market_logloss"),
        "holdout_mean_net_pnl_per_window": statistics.mean(row["pnl"] for row in holdout),
        "holdout_total_net_pnl": sum(row["pnl"] for row in holdout),
        "holdout_net_pnl_95pct_daily_block_bootstrap": interval,
        "profitability_supported": supported,
        "warning": "Paper fills and reported P&L remain subject to the simulator's execution assumptions.",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("--version", default=FORECAST_VERSION)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.database, args.version), indent=2))


if __name__ == "__main__":
    main()

