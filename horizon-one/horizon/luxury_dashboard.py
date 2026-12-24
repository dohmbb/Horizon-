"""Compact read-only dashboard transport; the full audit API remains intact."""
from .luxury_experiments import health

ACCOUNT = ("cash","realized","fees","positions","pending","history","signals",
           "misses","samples","reason","wins","losses","equity","equity_verified",
           "mode","revision_realized","shadow_signals","entry_readiness",
           "confirmation_diagnostics")
ROOT = ("version","last_tick","started","status","worker_role","worker_error",
        "ledger_status","markets","feeds","storage","runner_latency","strategy_revision")
RUNNER = ("version","attempts","full","partial","missed","uncertain","unobservable",
          "stable_compared","stable_matches","projected_compared","projected_matches",
          "projected_full","projected_partial","projected_missed","match_pct","coverage_pct")

def pick(source, keys):
    return {k:source[k] for k in keys if k in source}

def compact_dashboard(state):
    out=pick(state,ROOT)
    out["engines"]={}
    for name,account in state["engines"].items():
        model=pick(account,ACCOUNT)
        model["health"]=health(account)
        model["trades"]=account.get("trades",[])[-12:]
        audit=account.get("entry_diagnostics")
        if audit is not None:
            model["entry_diagnostics"]=pick(audit,("counts","last"))
        match=account.get("execution_match")
        if match is not None:
            model["execution_match"]=pick(match,("runner_audit_error",))
            runner=match.get("runner")
            if runner is not None:
                model["execution_match"]["runner"]=dict(pick(runner,RUNNER),
                                                            pending_count=len(runner.get("pending",[])))
        out["engines"][name]=model
    return out


