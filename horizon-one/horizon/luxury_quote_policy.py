"""Frozen minute-quote paper hypotheses. Price/fee screening is not proof of edge."""
from dataclasses import dataclass
import math

@dataclass(frozen=True)
class Rule:
    horizon: int
    start: float
    end: float
    low: float
    high: float
    trend: float
    mode: str = "settlement"

def qualifies(rule, elapsed, mid, prior, spread):
    if prior is None or not rule.start <= elapsed <= rule.end or not rule.low-1e-9 <= mid <= rule.high+1e-9 or spread > .04+1e-9:
        return False
    change=mid-prior
    return change>=rule.trend-1e-9 if rule.trend>=0 else change<=rule.trend+1e-9

def confirmation(rule, elapsed, mid, spread):
    return elapsed<=rule.end+1/rule.horizon*60+1e-9 and rule.low-1e-9<=mid<=rule.high+1e-9 and spread<=.04+1e-9

# Replaced only with frozen, independently evaluated research candidates.
RULES={}
# Three hourly family winners selected on October 13-November 12 training;
# independently screened November 12-December 12 and December 12-22.
# Consensus retains the prior predeclared final-quarter 15m research lane.
RULES={
    "Dislocation":Rule(3600,.20,.65,.65,.89,-.03),
    "Clock":Rule(3600,.55,.90,.90,.97,0.),
    "Echo":Rule(3600,.55,.90,.90,.97,.03),
    "Consensus":Rule(900,8/15,12/15,.80,.89,.03),
    "Consensus Ultra":Rule(900,4/15,13/15,.80,.94,.02),
}
CONSENSUS_LANES={"Consensus":(3,), "Consensus Scaled":(3,), "Consensus Medium":(0,3), "Consensus High":(0,1,3), "Consensus Ultra":(0,1,2,3)}
def rule_name(name):
    return "Echo" if name=="Echo Revised" else "Consensus" if name in ("Consensus Medium","Consensus High","Consensus Scaled") else name
def allowed_contract(name,start,end):
    rule=RULES.get(rule_name(name))
    return bool(rule and end-start==rule.horizon and (name not in CONSENSUS_LANES or int(start//900)%4 in CONSENSUS_LANES[name]))

def theta_at(t):
    # Existing fee schedule; no promotional rebates.
    return .0695 if t<1798779600 else .117

def active_rule(name,now):
    # Clock failed the latest-seven-day engine replay; keep it shadow-only.
    # Dislocation failed the higher-fee 30-day stress; gate that regime.
    if name=="Clock" or (theta_at(now)>.0695 and name=="Dislocation"):
        return None
    return RULES.get(rule_name(name))

