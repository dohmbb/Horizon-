"""Read-only Coinbase BTC-USD OHLCV observations, captured at receipt time.

Never use an unfinished candle; no network calls in the decision or replay loop.
A missing public candle feed is optional, not a reason to stop existing trading.
"""
import math
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from .feeds import get

CANDLE_REFRESH_SECONDS = 300
CANDLE_MAX_AGE = 420
CANDLE_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"


def validate_candles(rows, received):
    """Coinbase order: time, low, high, open, close, traded BTC volume."""
    by_time = {}
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 6:
            continue
        try:
            t, lo, hi, op, cl, vol = map(float, row)
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(v) for v in (t, lo, hi, op, cl, vol)):
            continue
        if t % 60 or not received-18000 <= t or t+60 > received:
            continue
        if not (0 < lo <= min(op, cl) <= max(op, cl) <= hi and vol >= 0):
            continue
        # Conflicting duplicate timestamps are not trusted.
        value = [int(t), lo, hi, op, cl, vol]
        if t in by_time and by_time[t] != value:
            raise ValueError("Conflicting candle timestamps")
        by_time[t] = value
    return [by_time[t] for t in sorted(by_time)]


def fetch_candles():
    now=time.time()
    end=int(now//60)*60
    iso=lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat()
    query=urlencode(dict(granularity=60,start=iso(end-299*60),end=iso(end)))
    rows, received, _ = get(CANDLE_URL+"?"+query)
    closed=[r for r in validate_candles(rows, received) if end-299*60<=r[0]<end]
    if not closed or received-(closed[-1][0]+60)>180:
        raise ValueError("No recent completed Coinbase candles")
    return {"received":received, "rows":closed, "source":"Coinbase BTC-USD"}

