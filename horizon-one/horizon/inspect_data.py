"""Read-only inventory of Horizon capture and forecast history."""
import argparse
import json
import os
import sqlite3
from .db_identity import fingerprint


TABLES = (
    "ticks",
    "decisions",
    "contracts",
    "forecasts",
    "model_forecasts",
    "trades",
    "order_events",
)


def _source(source,schema="horizon_one"):
    if source.startswith(("postgres://", "postgresql://")):
        from .storage import Postgres
        con = Postgres(source, initialize=False,schema=schema)
        con.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return con, True
    con = sqlite3.connect("file:" + os.path.abspath(source) + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con, False


def inspect_data(source,schema="horizon_one"):
    con, postgres = _source(source,schema)
    try:
        if postgres:
            existing = {
                row[0] for row in con.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema()"
                )
            }
        else:
            existing = {
                row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }

        counts = {}
        for table in TABLES:
            counts[table] = con.execute(
                f"SELECT count(*) FROM {table}"
            ).fetchone()[0] if table in existing else None

        tick_range = None
        tick_coverage = None
        if "ticks" in existing:
            row = con.execute("SELECT min(ts),max(ts) FROM ticks").fetchone()
            if row[0] is not None:
                tick_range = {"first": row[0], "last": row[1]}
            if postgres:
                row = con.execute(
                    """SELECT count(DISTINCT NULLIF(slug,'')),
                              count(*) FILTER (WHERE (data::jsonb)->>'spot' IS NOT NULL),
                              count(*) FILTER (WHERE jsonb_exists((data::jsonb)->'books','Polymarket US')),
                              count(*) FILTER (WHERE jsonb_exists((data::jsonb)->'books','Coinbase')
                                                   AND jsonb_exists((data::jsonb)->'books','Kraken')),
                              count(*) FILTER (WHERE (data::jsonb)->>'version' IS NOT NULL)
                       FROM ticks"""
                ).fetchone()
            else:
                row = con.execute(
                    """SELECT count(DISTINCT NULLIF(slug,'')),
                              sum(CASE WHEN json_extract(data,'$.spot') IS NOT NULL THEN 1 ELSE 0 END),
                              sum(CASE WHEN json_type(data,'$.books."Polymarket US"') IS NOT NULL THEN 1 ELSE 0 END),
                              sum(CASE WHEN json_type(data,'$.books.Coinbase') IS NOT NULL
                                         AND json_type(data,'$.books.Kraken') IS NOT NULL THEN 1 ELSE 0 END),
                              sum(CASE WHEN json_extract(data,'$.version') IS NOT NULL THEN 1 ELSE 0 END)
                       FROM ticks"""
                ).fetchone()
            tick_coverage = {
                "distinct_contract_slugs": row[0] or 0,
                "with_spot_composite": row[1] or 0,
                "with_polymarket_snapshot": row[2] or 0,
                "with_coinbase_and_kraken_snapshots": row[3] or 0,
                "with_capture_version": row[4] or 0,
            }

        contract_summary = None
        if "contracts" in existing:
            row = con.execute(
                """SELECT count(*),sum(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END),
                          sum(CASE WHEN outcome IS NULL THEN 1 ELSE 0 END)
                   FROM contracts"""
            ).fetchone()
            contract_summary = {
                "total": row[0],
                "settled": row[1] or 0,
                "unsettled": row[2] or 0,
            }

        settlement_events = None
        decision_reasons = []
        if "decisions" in existing:
            settlement_events = con.execute(
                "SELECT count(*) FROM decisions WHERE action='SETTLEMENT'"
            ).fetchone()[0]
            decision_reasons = [
                dict(row) for row in con.execute(
                    """SELECT action,reason,count(*) AS rows FROM decisions
                       GROUP BY action,reason ORDER BY rows DESC LIMIT 20"""
                )
            ]

        forecast_versions = []
        if "model_forecasts" in existing:
            forecast_versions = [
                dict(row) for row in con.execute(
                    """SELECT model_version,count(*) AS rows,
                              sum(CASE WHEN outcome IS NOT NULL THEN 1 ELSE 0 END) AS settled
                       FROM model_forecasts GROUP BY model_version ORDER BY model_version"""
                )
            ]
        elif "forecasts" in existing:
            forecast_versions = [{
                "model_version": "legacy/unversioned",
                "rows": con.execute("SELECT count(*) FROM forecasts").fetchone()[0],
                "settled": con.execute(
                    "SELECT count(*) FROM forecasts WHERE outcome IS NOT NULL"
                ).fetchone()[0],
            }]

        sample_ticks = []
        if "ticks" in existing:
            rows = con.execute(
                "SELECT ts,slug,data FROM ticks ORDER BY ts DESC LIMIT 50"
            )
            for row in rows:
                try:
                    data = json.loads(row["data"])
                except (TypeError, ValueError):
                    data = {}
                books = data.get("books") or {}
                sample_ticks.append({
                    "ts": row["ts"],
                    "slug_present": bool(row["slug"]),
                    "spot_present": data.get("spot") is not None,
                    "polymarket_book_present": "Polymarket US" in books,
                    "spot_books_present": sum(
                        name in books for name in ("Coinbase", "Kraken", "Bitstamp")
                    ),
                    "version": data.get("version"),
                })
        sample_ticks.reverse()
    finally:
        if postgres:
            con.execute("ROLLBACK")
        con.close()

    return {
        "database_fingerprint": fingerprint(source),
        "runtime_hint": "deployment" if os.getenv("REPLIT_DEPLOYMENT") else "development_or_local",
        "read_only": True,
        "schema": schema if postgres else "sqlite_file",
        "tables_present": {table: table in existing for table in TABLES},
        "row_counts": counts,
        "tick_time_range": tick_range,
        "tick_snapshot_coverage": tick_coverage,
        "contracts": contract_summary,
        "settlement_decision_events": settlement_events,
        "decision_reason_counts": decision_reasons,
        "forecast_versions": forecast_versions,
        "latest_tick_sample_coverage": sample_ticks,
        "interpretation": {
            "no_ticks": "Replay has no captured observations to process.",
            "no_settlements": "Replay cannot score windows without official settlement records.",
            "no_versioned_forecasts": "Evaluate requires versioned forecasts generated during replay.",
            "history_is_not_replayed_from_forecast_rows": True,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="SQLite path or Postgres URL; credentials are never printed")
    args = parser.parse_args()
    print(json.dumps(inspect_data(args.database), indent=2))


if __name__ == "__main__":
    main()

