"""Causal market context and conservative paper-probability stress scenarios.

All weights are research hypotheses. Exchange trade candles are not the
official settlement index. The current minute uses recorded spot samples,
never fabricated traded volume or future candle closes.
"""
import math, statistics
from .candles import CANDLE_MAX_AGE, validate_candles

HORIZONS=(60,300,900,3600,14400)
WEIGHTS=(.15,.30,.30,.17,.08)

def clamp(x,a,b): return max(a,min(b,x))
def cdf(x): return .5*(1+math.erf(x/math.sqrt(2)))


def _spot_range(history,now,span,spot):
    rows=[(t,p) for t,p in history if now-span<=t<=now]
    if not rows or rows[0][0]>now-span+min(15,span*.2):
        return None
    # Do not pretend gaps are observed prices or highs/lows.
    if max((b[0]-a[0] for a,b in zip(rows,rows[1:])),default=0)>15 or now-rows[-1][0]>8:
        return None
    prices=[p for _,p in rows]+[spot]
    return min(prices),max(prices),prices[0],spot,None


def _candle_range(rows,history,now,span,spot):
    end=int(now//60)*60
    start=end-span
    # Use a complete rolling block of closed one-minute trade candles.
    target=[r for r in rows if start<=r[0]<end]
    if len(target)!=span//60 or any(r[0]!=start+i*60 for i,r in enumerate(target)):
        # The latest refresh may be several minutes old: use the last COMPLETE
        # block and expose its age rather than filling missing volume with zero.
        if not rows:return None
        end=rows[-1][0]+60;start=end-span
        target=[r for r in rows if start<=r[0]<end]
        if len(target)!=span//60 or any(r[0]!=start+i*60 for i,r in enumerate(target)):
            return None
    return min(r[1] for r in target),max(r[2] for r in target),target[0][3],target[-1][4],sum(r[5] for r in target),now-end


def market_context(history, snapshot, now, spot, var, tau, hourly=False):
    rows=[]
    received=(snapshot or {}).get("received")
    if isinstance(received,(int,float)) and math.isfinite(received) and 0<=now-received<=CANDLE_MAX_AGE:
        try:rows=validate_candles(snapshot.get("rows",[]),received)
        except (TypeError,ValueError):rows=[]
        if rows and now-(rows[-1][0]+60)>CANDLE_MAX_AGE:rows=[]
    result={}; votes=[]; weight=0.
    for span,w in zip(HORIZONS,(.08,.17,.30,.30,.15) if hourly else WEIGHTS):
        trade=_candle_range(rows,history,now,span,spot)
        local=_spot_range(history,now,span,spot)
        data=local if local else trade
        if not data:continue
        lo,hi,op,cl,volume=data[:5]
        z=clamp(math.log(cl/op)/math.sqrt(var*span),-3.,3.)
        location=0. if hi==lo else clamp(2*(cl-lo)/(hi-lo)-1,-1.,1.)
        score=.8*z+.2*location
        # Stale completed context has less directional influence.
        age=0. if local else trade[5]
        freshness=1. if local else max(.25,1-age/max(span,300))
        votes.append(w*freshness*score);weight+=w*freshness
        result[str(span)]=dict(open=op,high=hi,low=lo,close=cl,trend_score=score,
            return_pct=100*(cl/op-1),range_location=location,age_seconds=age,
            source="recorded composite spot" if local else "Coinbase completed trade candles",
            traded_btc=None if not trade else trade[4])
    # Compare equal-duration traded volume, using consecutive complete candles.
    relative_volume=None
    if len(rows)>=60 and all(b[0]-a[0]==60 for a,b in zip(rows[-60:-1],rows[-59:])):
        baseline=sum(r[5] for r in rows[-60:-5])/55
        if baseline>0:relative_volume=(sum(r[5] for r in rows[-5:])/5)/baseline
    # Empirical minute returns and asymmetric jumps. Smoothing avoids asserting
    # zero tail risk just because no large event was observed in five hours.
    returns=[math.log(b[4]/a[4]) for a,b in zip(rows,rows[1:]) if b[0]-a[0]==60]
    threshold=max(.0015,3*math.sqrt(var*60))
    up=[r for r in returns if r>=threshold];down=[-r for r in returns if r<=-threshold]
    n=len(returns);minutes=max(0.,tau)/60
    up_rate=(len(up)+.5)/(n+120) if n>=60 else .5/120
    down_rate=(len(down)+.5)/(n+120) if n>=60 else .5/120
    pu=1-math.exp(-minutes*up_rate);pd=1-math.exp(-minutes*down_rate)
    shock_up=max(threshold, statistics.mean(up) if up else threshold)
    shock_down=max(threshold, statistics.mean(down) if down else threshold)
    return dict(timeframes=result,context_score=sum(votes)/weight if weight else 0.,
        context_coverage=weight,completed_candle_count=len(rows),candle_age_seconds=None if not rows else now-(rows[-1][0]+60),
        minute_variance=statistics.mean(r*r/60 for r in returns) if n>=60 else None,
        relative_traded_volume=relative_volume,volume_source="Coinbase BTC-USD completed trades" if relative_volume is not None else None,
        surge_scenario_probability=pu,crash_scenario_probability=pd,shock_up=shock_up,shock_down=shock_down,
        jump_threshold_pct=threshold*100,jump_sample_count=n,tail_policy="smoothed empirical minute shock scenario; not calibrated")


def final_average(history,now,end,spot):
    """Duration-weighted spot proxy for the observed part of the final minute.

    Left-continuous sample-and-hold, no bridging outages >8 seconds or using
    future samples. Returns no estimate unless observed coverage is adequate.
    """
    start=end-60; elapsed=now-start
    if not 0<elapsed<=60:return None,0.
    data=[(t,p) for t,p in history if start-8<=t<=now]+[(now,spot)]
    observed=total=0.
    for (t,p),(n,_) in zip(data,data[1:]):
        a=max(t,start);b=min(n,now)
        if 0<n-t<=8 and b>a:
            observed+=b-a;total+=(b-a)*p
    ratio=observed/elapsed
    if observed<=0 or ratio<.85:return None,ratio
    # Fill only small missing portions with current spot and protect residual
    # uncertainty through the nonzero proxy/basis floor in the model.
    return (total+(elapsed-observed)*spot)/elapsed,ratio


def stress_probability(z,sigma,context):
    """Directional mixture retaining a heavy-tail baseline and jump scenarios."""
    base=.8*cdf(z)+.2*cdf(z/2.5)
    pu=context["surge_scenario_probability"];pd=context["crash_scenario_probability"]
    scale=max(1.,(pu+pd)/.35);pu/=scale;pd/=scale
    up=.8*cdf(z+context["shock_up"]/sigma)+.2*cdf((z+context["shock_up"]/sigma)/2.5)
    down=.8*cdf(z-context["shock_down"]/sigma)+.2*cdf((z-context["shock_down"]/sigma)/2.5)
    return (1-pu-pd)*base+pu*up+pd*down,down,1-up

