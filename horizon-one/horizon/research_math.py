"""Auditable research primitives, not a trained or validated trading strategy."""
from math import erf,sqrt,isfinite,log
from .model import sweep,fee,API_THETA

def sampled_average_variance(future_seconds, total_samples=60, variance_rate=1.0):
    """Conditional variance of total arithmetic mean with observed samples fixed.
    Brownian increments with constant variance rate, arbitrary observation grid.
    Times are seconds after the information cutoff; no future samples are received.
    """
    t=sorted(future_seconds);n=len(t)
    if total_samples<=0 or n>total_samples or variance_rate<0 or any(not isfinite(x) or x<0 for x in t):
        raise ValueError("Invalid observation grid")
    return variance_rate*sum((2*(n-i)-1)*x for i,x in enumerate(t))/(total_samples**2)

def conditional_average(current, observed_values, future_seconds, variance_rate, drift_per_second=0.):
    """Mean and variance of a 60-sample average under a local arithmetic model.
    observed_values must be real authoritative, timestamp-validated samples.
    Does not infer missing samples or claim that Brownian is exact."""
    if len(observed_values)+len(future_seconds)!=60:raise ValueError("Exactly 60 observations must be accounted for")
    if any(not isfinite(x) or x<=0 for x in [current,*observed_values]):raise ValueError("Invalid index sample")
    expected=(sum(observed_values)+sum(current+drift_per_second*x for x in future_seconds))/60
    return expected,sampled_average_variance(future_seconds,60,variance_rate)

def settlement_probability(strike,mean,variance):
    """Continuous approximation, nearest-cent cutoff for Up; exact tie rules at zero variance
    require venue's verified rounding policy, so zero variance is rejected."""
    if not all(isfinite(x) for x in (strike,mean,variance)) or variance<=0:raise ValueError("Positive modeled variance required")
    return .5*(1+erf((mean-(strike-.005))/sqrt(2*variance)))

def order_flow_imbalance(prev_bid,prev_ask,bid,ask):
    """Best bid/ask event imbalance after Cont/Kukanov/Stoikov.
    Input is (price, quantity) for consecutive validated book events."""
    pb,pq=prev_bid;pa,aq=prev_ask;b,qb=bid;a,qa=ask
    return (qb if b>=pb else 0)-(pq if b<=pb else 0)-(qa if a<=pa else 0)+(aq if a>=pa else 0)

def score(p,y):
    if not 0<=p<=1 or y not in (0,1):raise ValueError("Invalid probability/outcome")
    clipped=min(.999999,max(.000001,p))
    return dict(brier=(p-y)**2,logloss=-(y*log(clipped)+(1-y)*log(1-clipped)))

def parity_bound(strikes,probabilities,target):
    """Monotone bounds from matched threshold prices (probabilities, not fills).
    Requires same index, sample grid, settlement time and comparable comparators;
    caller must validate metadata. Not an arbitrage signal."""
    if len(strikes)!=len(probabilities):raise ValueError("Length mismatch")
    if not all(0<=p<=1 for p in probabilities):raise ValueError("Invalid probability")
    # P(X>=K) is non-increasing as K increases. Quotes may be nonmonotone; disclose inconsistency.
    lower=max([p for k,p in zip(strikes,probabilities) if k>=target]+[0.])
    upper=min([p for k,p in zip(strikes,probabilities) if k<=target]+[1.])
    return dict(lower=lower,upper=upper,consistent=lower<=upper)

def round_trip_scenario(entry_levels,exit_levels,qty,rebate_fraction=.70,theta=API_THETA,participation=.25):
    """Hypothetical round trip evaluation, only on distinct, later captured exit book.
    Rebates NOT treated as cash. A hypothetical receipt is separate from full-fee P&L.
    No strategy execution; no assumed exit fill where depth insufficient."""
    if not 0<=rebate_fraction<=1:raise ValueError("Invalid rebate")
    n,g,f=sweep(entry_levels,qty,theta,participation)
    m,v,h=sweep(exit_levels,n,theta,participation)
    if n!=qty or m!=n or n==0:return dict(complete=False,entry_filled=n,exit_filled=m)
    pnl=v-g-f-h; rebate=(f+h)*rebate_fraction
    return dict(complete=True,qty=n,gross_price_change=v-g,full_fees=f+h,
                full_fee_pnl=pnl,uncredited_hypothetical_rebate=rebate,
                rebate_scenario_pnl=pnl+rebate)

