"""Shared-strategy live preparation, no network/order submission.

Run the actual decision function on a separate account snapshot; return the
exact modeled IOC order, or the same no-order state. The caller must never
persist the modeled position as a real fill. Only confirmed venue executions
can be reconciled into a real ledger. No references to the paper ledger.
"""
import copy,math
from dataclasses import dataclass
from . import luxury as core
from .luxury_match import decision_key

SELECTABLE=("Dislocation","Echo Revised","Consensus","Consensus Scaled","Consensus Medium","Consensus Ultra","Ultra Opportunity")
@dataclass(frozen=True)
class Intent:
    strategy:str
    strategy_revision:str
    order_id:str
    market_slug:str
    side:str
    long_up:bool
    qty:int
    limit:float
    decision_at:float
    modeled_gross:float
    modeled_fee:float
    model_position:dict
    decision_key:str|None=None
    @property
    def yes_side(self):return (self.side=="UP")==self.long_up

@dataclass
class Decision:
    strategy:str
    next_account:dict
    intent:Intent|None
    pre_fill_peak:float
    # The next account is a proposal only until reconcile() confirms actual fill.

def plan(strategy,account,markets,books,now):
    if strategy not in SELECTABLE:raise ValueError("Not an active selectable strategy")
    # Immutable input, independently sourced live balance/pending/risk state.
    if account.get("reconciliation_required"):raise ValueError("Unreconciled account")
    v=copy.deepcopy(account)
    pre=copy.deepcopy(v);core.mark(pre,books,now)
    before={p["id"] for p in v["positions"]}
    pending=copy.deepcopy(v.get("pending"))
    state={"engines":{strategy:v},"strategy_revision":core.REVISION}
    core._strategy_tick(state,markets,books,now,[])
    positions=[p for p in v["positions"] if p["id"] not in before]
    if len(positions)>1:raise ValueError("Multiple entry intents not supported")
    if not positions:return Decision(strategy,v,None,pre["peak"])
    p=positions[0];c=p["contract"]
    limit=p.get("execution_limit")
    if limit is None:
        legs=[l for l in (pending or {}).get("legs",[]) if l["slug"]==c["slug"] and l["side"]==p["side"]]
        if len(legs)!=1:raise ValueError("Missing immutable signal limit")
        limit=legs[0]["limit"]
    intent=Intent(strategy,core.REVISION,p["id"],c["slug"],p["side"],c["long_up"],p["qty"],
                  limit,now,p["cost"]-p["fee"],p["fee"],copy.deepcopy(p),
                  decision_key(strategy,c["slug"],p["side"],"BUY",books[c["slug"]].exchange_ts) if c["slug"] in books else None)
    return Decision(strategy,v,intent,pre["peak"])

def reconcile(decision,*,qty,gross,fee,books,now):
    """Apply an explicitly confirmed terminal IOC result. No inferred fills.

    Unknown outcomes require external reconciliation; do not call this method
    with guessed zero. Fees, prices and quantities come from the venue report.
    """
    i=decision.intent
    if i is None:raise ValueError("No IOC to reconcile")
    if type(qty) is not int or not 0<=qty<=i.qty or not all(math.isfinite(x) and x>=0 for x in (gross,fee)):
        raise ValueError("Invalid terminal execution")
    if (qty==0 and (gross or fee)) or (qty>0 and not 0<gross<=qty*i.limit+1e-8):
        raise ValueError("Unexpected IOC price or fee, reconcile manually")
    v=copy.deepcopy(decision.next_account)
    v["positions"]=[p for p in v["positions"] if p["id"]!=i.order_id]
    v["cash"]+=i.modeled_gross+i.modeled_fee;v["fees"]-=i.modeled_fee
    if qty:
        p=copy.deepcopy(i.model_position)
        exact=(qty==i.qty and abs(gross-i.modeled_gross)<1e-9 and abs(fee-i.modeled_fee)<1e-9)
        if not exact:
            p.update(qty=qty,price=gross/qty,cost=gross+fee,fee=fee)
            for k in ("cashout","last_mark","last_mark_at"):p.pop(k,None)
        # This is a confirmed execution, not a paper mark.
        p["execution_model"]="venue terminal IOC"
        v["positions"].append(p);v["cash"]-=gross+fee;v["fees"]+=fee
        if qty<i.qty:v["reason"]="Venue confirmed partial fill"
        if v["cash"]<0:v["reconciliation_required"]=True
    else:
        v["last_entry"].pop(i.market_slug,None)
        v["misses"]+=1;v["reason"]="Venue confirmed no fill"
        counts=v.get("confirmation_diagnostics",{})
        if counts.get("filled"):counts["filled"]-=1
    v["peak"]=decision.pre_fill_peak
    core.mark(v,books,now)
    return v

def switch_preference(state,new):
    """Pure switch transition, subject to durable authorization in a future
    live worker. Retain all venue position ownership and settlement metadata.
    """
    if new not in SELECTABLE:raise ValueError("Inactive strategy")
    if state.get("unresolved_order"):raise ValueError("Reconcile outstanding order before switching")
    result=copy.deepcopy(state)
    old=result.get("selected")
    if old!=new and old in result.get("accounts",{}):
        account=result["accounts"][old]
        account["pending"]=None
    result["selected"]=new
    return result

