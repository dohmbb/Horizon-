"""Deterministically replay recorded arrival-time books + actual settlement notifications.
Never synthesize a historical Polymarket book or settle via spot prices."""
import argparse,sqlite3,json,os
from .engine import Engine
from .feeds import Contract,Book,MARKET_SECONDS
def replay(source,target,market_duration=MARKET_SECONDS,v3_policy=False,v4_policy=False,v5_policy=False,v6_policy=False,market_only=False,since_ts=None,until_ts=None):
    if os.path.exists(target): raise ValueError("Replay destination must be a new database")
    os.makedirs(os.path.dirname(os.path.abspath(target)) or ".",exist_ok=True)
    postgres=source.startswith(("postgres://","postgresql://"))
    if postgres:
        from .storage import Postgres
        con=Postgres(source,initialize=False)
        con.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    else:
        con=sqlite3.connect("file:"+os.path.abspath(source)+"?mode=ro",uri=True)
    dest=None
    try:
        source_counts = {
            "ticks": con.execute("SELECT count(*) FROM ticks").fetchone()[0],
            "settlement_events": con.execute(
                "SELECT count(*) FROM decisions WHERE action='SETTLEMENT'"
            ).fetchone()[0],
            "contracts": con.execute("SELECT count(*) FROM contracts").fetchone()[0],
            "resolved_contracts": con.execute(
                "SELECT count(*) FROM contracts WHERE outcome IS NOT NULL"
            ).fetchone()[0],
            "legacy_forecasts": con.execute("SELECT count(*) FROM forecasts").fetchone()[0],
        }
        if postgres:
            has_versioned = con.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='model_forecasts'"
            ).fetchone()[0] > 0
        else:
            has_versioned = con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='model_forecasts'"
            ).fetchone()[0] > 0
        if has_versioned:
            source_counts["versioned_forecasts"] = con.execute(
                "SELECT count(*) FROM model_forecasts"
            ).fetchone()[0]
        else:
            source_counts["versioned_forecasts"] = None
        contracts={row[0]:Contract(**json.loads(row[1])) for row in con.execute("SELECT slug,data FROM contracts")}
        if market_only:
            from .market_policy import EngineMarket
            dest=EngineMarket(target)
        elif v6_policy:
            from .v6_engine import EngineV6
            dest=EngineV6(target)
        elif v5_policy:
            from .v5_engine import EngineV5
            dest=EngineV5(target)
        else:dest=Engine(target,market_duration=market_duration,v3_policy=v3_policy,v4_policy=v4_policy)
        latest_candle=None
        processed_ticks=0
        processed_settlements=0
        skipped_window=0
        events=con.execute("""SELECT ts,0 AS kind,slug,data FROM ticks UNION ALL
           SELECT ts,1,slug,data FROM decisions WHERE action='SETTLEMENT' ORDER BY ts,kind""")
        for row in events:
            t,kind,slug,data=(row[i] for i in range(4))
            if since_ts is not None and t<since_ts:
                skipped_window+=1;continue
            if until_ts is not None and t>until_ts:
                skipped_window+=1;continue
            data=json.loads(data)
            if kind:
                if (v6_policy or market_only) and contracts[slug].end-contracts[slug].start!=3600:continue
                dest.record_settlement(contracts[slug],data["outcome"],t)
                processed_settlements+=1
            else:
                if data.get("candle_snapshot") is not None:latest_candle=data["candle_snapshot"]
                if v5_policy or v6_policy or market_only:
                    inputs={}
                    for value in data.get("markets",{}).values():
                        c=Contract(**value["contract"])
                        inputs[int(c.end-c.start)]=(c,{k:Book(**v) for k,v in value["books"].items()})
                    if not inputs and slug in contracts:
                        c=contracts[slug];inputs[int(c.end-c.start)]=(c,{k:Book(**v) for k,v in data["books"].items()})
                    dest.step_multi(t,inputs,data.get("errors"),candle_snapshot=latest_candle)
                else:
                    c=contracts.get(slug);books={k:Book(**v) for k,v in data.get("books",{}).items()}
                    for value in data.get("markets",{}).values():
                        candidate=Contract(**value["contract"])
                        if candidate.end-candidate.start==market_duration:c=candidate;books={k:Book(**v) for k,v in value["books"].items()};break
                    dest.step(t,c,books,data.get("errors"),candle_snapshot=latest_candle)
                processed_ticks+=1
        result=dest.dashboard()
    finally:
        if dest:dest.db.close()
        if postgres:con.execute("ROLLBACK")
        con.close()
    return {
        **{k:result[k] for k in ("equity","cash","gross_wins","gross_losses","closed_exits","brier","market_brier","scored_windows") if k in result},
        "source_counts": source_counts,
        "processed_tick_events": processed_ticks,
        "processed_settlement_events": processed_settlements,
        "skipped_outside_window": skipped_window,
        "policy": "market-only" if market_only else ("v6" if v6_policy else ("v5" if v5_policy else "legacy")),
        "window": {"since_ts": since_ts, "until_ts": until_ts},
        "replay_diagnostic": (
            "No source ticks; nothing was replayed."
            if source_counts["ticks"] == 0 else
            "No ticks inside the requested time window."
            if processed_ticks == 0 and (since_ts is not None or until_ts is not None) else
            "No official settlement events; replay cannot score settled windows."
            if source_counts["settlement_events"] == 0 else
            "Replay completed; inspect scored_windows and equity."
        ),
    }
if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("source");p.add_argument("target")
    p.add_argument("--minutes",type=int,choices=(15,60),default=60)
    p.add_argument("--v3",action="store_true");p.add_argument("--v4",action="store_true")
    p.add_argument("--v5",action="store_true");p.add_argument("--v6",action="store_true")
    p.add_argument("--market-only",action="store_true",help="Replay with EngineMarket (current aggressive paper policy)")
    p.add_argument("--since-ts",type=float,default=None,help="Only replay events at/after this unix timestamp")
    p.add_argument("--until-ts",type=float,default=None,help="Only replay events at/before this unix timestamp")
    a=p.parse_args()
    print(json.dumps(replay(a.source,a.target,a.minutes*60,a.v3,a.v4,a.v5,a.v6,a.market_only,a.since_ts,a.until_ts),indent=2))

