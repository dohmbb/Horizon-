"""Shared-strategy live preparation, no network/order submission.

Capture immutable selected-model entry and exit decisions; size live orders with the model risk formula.
Keep the independent planning helper for offline parity tests. Never persist a
modeled position as a real fill: only confirmed venue executions enter the real
ledger.
"""
import copy,math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from dataclasses import dataclass
from . import luxury as core
from .luxury_match import decision_key

SETTLEMENT_MODELS=("Dislocation","Echo Revised","Consensus Scaled","Consensus Ultra","Ultra Opportunity")
EARLY_EXIT_MODELS=core.luxury_experiments.NAMES
SELECTABLE=SETTLEMENT_MODELS+EARLY_EXIT_MODELS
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
    action:str="BUY"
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

def paper_entries(state,prior,books,now):
    """Immutable copies of newly filled paper positions, not a fresh strategy run."""
    out=[]
    for name in SELECTABLE:
        if name not in state["engines"] or name not in prior:continue
        ids,pending=prior[name]
        for p in state["engines"][name]["positions"]:
            if p["id"] in ids:continue
            c=p["contract"];b=books.get(c["slug"])
            if not b or b.exchange_ts is None or not b.fresh(now):continue
            leg=next((l for l in (pending or {}).get("legs",[]) if l["slug"]==c["slug"] and l["side"]==p["side"]),None)
            limit=p.get("execution_limit",leg["limit"] if leg else None)
            if limit is None:continue
            out.append(Intent(name,core.REVISION,p["id"],c["slug"],p["side"],c["long_up"],p["qty"],limit,
                now,p["cost"]-p["fee"],p["fee"],copy.deepcopy(p),
                decision_key(name,c["slug"],p["side"],"BUY",b.exchange_ts)))
    return tuple(out)

def paper_exits(events,books,now):
    """Capture only actual early paper closures, using their executable bid floor."""
    out=[]
    for key,t in events:
        name=key.split(":",1)[0]
        if name not in EARLY_EXIT_MODELS or t.get("reason") not in ("Executable sale > fresh spot proxy hold value","Executable sale > proxy hold value","Executable profit protection"):continue
        c=t["contract"];b=books.get(c["slug"])
        if not b or b.exchange_ts is None or not b.fresh(now) or now>=c["end"]:continue
        sb=b if t["side"]=="UP" else b.opposite()
        n,g,fee,legs=core.sweep_details(sb.bids,t["qty"],core.theta_at(now),participation=.25,side="SELL")
        if n!=t["qty"] or not legs or abs(g-fee-t["payout"])>1e-8 or abs(fee-t["exit_fee"])>1e-8:continue
        out.append(Intent(name,core.REVISION,"SELL:"+key,c["slug"],t["side"],c["long_up"],n,legs[-1]["price"],now,g,fee,copy.deepcopy(t),
            decision_key(name,c["slug"],t["side"],"SELL",b.exchange_ts),"SELL"))
    return tuple(out)

def copy_sell(account,intent,cash,books,now):
    if account.get("reconciliation_required"):return None,"Unreconciled live position"
    p=next((p for p in account["positions"] if p["id"]==intent.model_position["id"] and p["contract"]["slug"]==intent.market_slug and p["side"]==intent.side),None)
    if not p:return None,"No corresponding live holding to sell"
    b=books.get(intent.market_slug)
    if not b or not b.fresh(now) or now>=p["contract"]["end"]:return None,"Paper exit expired before live submission"
    limit=float(Decimal(str(intent.limit)).quantize(Decimal(".01"),rounding=ROUND_CEILING))
    if not 0<limit<1:return None,"Paper exit price cannot be matched at venue tick"
    from dataclasses import replace
    v=copy.deepcopy(account);v["cash"]=cash;v["pending"]=None
    core.mark(v,books,now)
    return Decision(intent.strategy,v,replace(intent,qty=p["qty"],limit=limit),v["peak"]),None

def maximum_debit(qty,limit,now):
    """Worst all-in debit at the approved price limit, including rounded fees."""
    q=Decimal(qty);price=Decimal(str(limit));theta=Decimal(str(core.theta_at(now)))
    fee=(q*theta*price*(1-price)).quantize(Decimal(".01"),rounding=ROUND_CEILING)
    return float(q*price+fee)

def live_budget(name,v,limit,now,position):
    exp=core.luxury_experiments
    if name in exp.NAMES and name!=exp.SPOT_RISK:
        if v["equity"]<=v["peak"]*(1-exp.STOP_DD):return 0.
        return exp.budget(v,limit,now)
    if not core.risk_allowed(name,v):return 0.
    if name==exp.SPOT_RISK:return exp.spot_risk_budget(v,limit,now)
    if name=="Consensus Ultra":return core.ultra_execution_budget(v,limit,now,position.get("execution_policy",core.ULTRA_EXECUTION_POLICY))
    return core.entry_budget(name,v,limit)

def copy_decision(account,intent,cash,books,now):
    """Mirror the selected strategy decision, not its simulated dollar debit.
    Use identical model risk budgets, actual buying power and tradable depth.
    The paper minimum already screened the signal; a smaller live bankroll may
    place fewer whole contracts, but never breach the model's hard exposure cap. Ultra Balanced may round up to one contract within that cap."""
    if intent.action=="SELL":return copy_sell(account,intent,cash,books,now)
    if account.get("reconciliation_required") or account["positions"]:return None,"Existing or unreconciled live position"
    b=books.get(intent.market_slug)
    if not b or not b.fresh(now) or now>=intent.model_position["contract"]["end"]:return None,"Paper entry expired before live submission"
    if not math.isfinite(cash) or cash<=0:return None,"Insufficient live buying power"
    from dataclasses import replace
    v=copy.deepcopy(account);v["cash"]=cash;v["pending"]=None
    if not v.get("live_initialized"):v.update(peak=cash,live_initialized=True)
    core.mark(v,books,now);peak=v["peak"]
    budget=min(cash,live_budget(intent.strategy,v,intent.limit,now,intent.model_position))
    if budget<=0:return None,"Live model risk budget exhausted"
    limit=float(Decimal(str(intent.limit)).quantize(Decimal(".01"),rounding=ROUND_FLOOR))
    if not 0<limit<1:return None,"Signal has no valid venue price tick"
    # Keep the same model-specific fee-adjusted edge threshold at the limit.
    probability=intent.model_position.get("research_probability_proxy")
    edge_floor=intent.model_position.get("research_edge_floor")
    if edge_floor is None and intent.strategy in ("Reversal","Adaptive"):edge_floor=.015
    if edge_floor is not None:
        if not isinstance(probability,(int,float)) or not math.isfinite(probability):return None,"Model probability unavailable"
        while limit>0 and limit+core.theta_at(now)*limit*(1-limit)>probability-edge_floor+1e-9:
            limit=float(Decimal(str(limit))-Decimal(".01"))
        if limit<=0:return None,"Current price exceeds model edge limit"
    sb=b if intent.side=="UP" else b.opposite()
    if not sb.asks:return None,"No executable ask in current book"
    if sb.asks[0][0]>limit+1e-9:return None,"Current ask above original model limit"
    depth_fraction=intent.model_position.get("displayed_depth_fraction",.25)
    cap=None if intent.strategy in ("Consensus Ultra","Ultra Opportunity",core.luxury_experiments.SPOT_RISK) else 500
    # Ultra Balanced's normal price-dependent budget can be smaller than
    # one indivisible contract on a small account. Allow exactly one at
    # the original limit, only within the existing 2.5% maximum and peak
    # floor. Never override its drawdown-triggered risk reduction.
    exp=core.luxury_experiments
    one=maximum_debit(1,limit,now)
    if intent.strategy=="Ultra Balanced" and budget<one and v["equity"]>=.97*v["peak"]:
        hard_cap=min(cash*exp.MAX_RISK,max(0.,cash-v["peak"]*(1-exp.STOP_DD)),cash)
        if one<=hard_cap+1e-9:budget=one;cap=1
    if budget+1e-9<one:return None,"Live risk budget below one contract including fees"
    # Same integer/fee/depth sweep as paper, with the real risk budget.
    n,g,fee=core.quote_buy(sb,budget,limit,now,quantity_cap=cap,participation=depth_fraction,min_cost=0.,worst_case_budget=True)
    if not n:return None,"Insufficient executable displayed depth at model price limit"
    if edge_floor is not None and probability-(g+fee)/n<edge_floor-1e-9:return None,"Live fill fails fee-adjusted model edge"
    p=copy.deepcopy(intent.model_position);p.update(qty=n,price=g/n,cost=g+fee,fee=fee,execution_limit=limit,
        execution_model="live risk-sized proposal")
    for k in ("cashout","last_mark","last_mark_at"):p.pop(k,None)
    i=replace(intent,qty=n,limit=limit,modeled_gross=g,modeled_fee=fee,model_position=p)
    v["positions"].append(p);v["cash"]-=g+fee;v["fees"]+=fee
    v["last_entry"][i.market_slug]=now
    return Decision(i.strategy,v,i,peak),None

def reconcile(decision,*,qty,gross,fee,books,now):
    """Apply an explicitly confirmed terminal IOC result. No inferred fills.

    Unknown outcomes require external reconciliation; do not call this method
    with guessed zero. Fees, prices and quantities come from the venue report.
    """
    i=decision.intent
    if i is None:raise ValueError("No IOC to reconcile")
    if type(qty) is not int or not 0<=qty<=i.qty or not all(math.isfinite(x) and x>=0 for x in (gross,fee)):
        raise ValueError("Invalid terminal execution")
    if i.action=="SELL":
        if (qty==0 and (gross or fee)) or (qty>0 and not (qty*i.limit-1e-8<=gross<=qty and fee<=gross)):
            raise ValueError("Unexpected sell IOC execution")
        v=copy.deepcopy(decision.next_account)
        p=next((p for p in v["positions"] if p["id"]==i.model_position["id"]),None)
        if p is None or qty>p["qty"]:raise ValueError("Sell exceeds owned position")
        if qty:core.close(v,p,qty,gross-fee,fee,now,"Venue confirmed paper-mirrored exit",[],i.strategy)
        v["reason"]="Venue confirmed exit" if qty==i.qty else "Paper exit partially filled; remainder held" if qty else "Paper exit unfilled; position retained"
        v["peak"]=decision.pre_fill_peak;core.mark(v,books,now)
        return v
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

