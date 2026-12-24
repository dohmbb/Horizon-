"""Read-only REST adapters. No trading credentials or order endpoint exists."""
import json, time, math
from datetime import datetime, timezone
from urllib.request import urlopen, Request
from urllib.error import HTTPError
from urllib.parse import quote
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from concurrent.futures import ThreadPoolExecutor
PM = "https://gateway.polymarket.us/v1"
MARKET_SECONDS = 3600
HORIZONS = {900: "15m", 3600: "1h"}
def epoch(s):
    dt=datetime.fromisoformat(s.replace("Z","+00:00"))
    if dt.tzinfo is None:raise ValueError("Missing timestamp timezone")
    return dt.timestamp()
def get(url,with_headers=False):
    t=time.time()
    with urlopen(Request(url,headers={"User-Agent":"HorizonOne-paper/0.3","Accept":"application/json","Cache-Control":"no-cache, no-store, max-age=0","Pragma":"no-cache"}),timeout=4) as r:
        data=json.load(r);headers=dict(r.headers.items())
    received=time.time()
    return (data,received,received-t,headers) if with_headers else (data,received,received-t)
def money(x):
    if isinstance(x,dict): x=x["value"]
    n=float(x)
    if not math.isfinite(n): raise ValueError("Nonfinite number")
    return n
def levels(rows, descending=False, binary=False):
    out=[]
    for row in rows:
        p,q=(money(row["px"]),money(row["qty"])) if isinstance(row,dict) else (money(row[0]),money(row[1]))
        if p<=0 or q<=0 or (binary and p>=1): continue
        out.append((p,q))
    # Consolidate duplicate price levels before applying simulated participation.
    agg={}
    for p,q in out:agg[p]=agg.get(p,0)+q
    return sorted(agg.items(),reverse=descending)[:20]
@dataclass
class Book:
    bids:list; asks:list; received:float; latency:float; exchange_ts:float|None=None; source:str="test"; cache_age:float|None=None
    def valid(self):
        return bool(self.bids and self.asks and all(math.isfinite(p) and math.isfinite(q) and p>0 and q>0 for rows in (self.bids,self.asks) for p,q in rows) and all(a[0]>=b[0] for a,b in zip(self.bids,self.bids[1:])) and all(a[0]<=b[0] for a,b in zip(self.asks,self.asks[1:])) and self.bids[0][0]<self.asks[0][0])
    @property
    def mid(self): return (self.bids[0][0]+self.asks[0][0])/2
    @property
    def imbalance(self):
        a=sum(q for p,q in self.asks[:5]); b=sum(q for p,q in self.bids[:5])
        return (b-a)/(b+a)
    @property
    def microprice(self):
        b,qb=self.bids[0];a,qa=self.asks[0];return (a*qb+b*qa)/(qb+qa)
    def freshness_issue(self,now,max_age=8):
        if not self.valid():return "invalid or crossed depth"
        if not 0<=now-self.received<=max_age:return "receipt expired"
        if not 0<=self.latency<=3:return "transport latency exceeds 3s"
        if self.cache_age is not None and not 0<=self.cache_age<=2:return "HTTP cache age exceeds 2s"
        if self.exchange_ts is not None and not -2<=now-self.exchange_ts<=max_age:return "exchange event outside freshness limit"
        return None
    def fresh(self, now,max_age=8):
        return self.freshness_issue(now,max_age) is None
    def opposite(self):
        if any(not 0<p<1 for rows in (self.bids,self.asks) for p,q in rows):raise ValueError("Complement requires binary book")
        return Book([(round(1-p,8),q) for p,q in self.asks],[(round(1-p,8),q) for p,q in self.bids],self.received,self.latency,self.exchange_ts,self.source,self.cache_age)
@dataclass(frozen=True)
class Contract:
    slug:str; start:float; end:float; strike:float; long_up:bool
def parse_market(m,now,require_open=True,expected_duration=None):
    a=m["assetPriceTerms"]; start=epoch(a["windowStart"]); end=epoch(a["windowEnd"])
    slug=m["slug"]
    if "BRTI" not in str(a.get("indexSymbol","")).upper(): raise ValueError("Unverified settlement index")
    duration=end-start
    horizon=HORIZONS.get(duration)
    expected_slug=f"btc-updown-{horizon}-"+datetime.fromtimestamp(start,timezone.utc).strftime("%Y-%m-%d-%H%Mz") if horizon else None
    if (a["asset"]["symbol"].lower()!="btc" or horizon is None or start%duration!=0
        or slug not in (expected_slug,"cpc-"+expected_slug) or
        (expected_duration is not None and duration!=expected_duration)):
        raise ValueError("Not a verified BTC up/down contract for requested duration")
    if duration in HORIZONS:
        rule=str(m.get("description","")).lower()
        if a.get("marketType")!="ASSET_PRICE_MARKET_TYPE_UP_DOWN" or not all(x in rule for x in ("settle to up if","greater than or equal to","settle to down","60 brti prices","simple average","rounded to the nearest 2 decimal")):
            raise ValueError("Settlement averaging terms not verified")
    if require_open and (not start<=now<end or not m.get("active") or m.get("closed") or a.get("pendingPriceToBeat") is True): raise ValueError("Contract not open")
    if a.get("priceToBeat") is None:raise ValueError("Official price to beat pending")
    strike=money(a["priceToBeat"])
    if strike<=0: raise ValueError("Missing official price to beat")
    sides=m["marketSides"]; longs=[s for s in sides if s.get("long") is True]; shorts=[s for s in sides if s.get("long") is False]
    if len(longs)!=1 or len(shorts)!=1: raise ValueError("Unverified sides")
    labels=[str(s.get("description","")).strip().lower() for s in (longs[0],shorts[0])]
    if set(labels)=={"up","down"}:
        long_up=labels[0]=="up"
    elif set(labels)=={"yes","no"}:
        # Verified 2026-12-19 public API fixtures: instrument Yes=Up only when
        # explicit product type and market rules identify Up as the affirmative event.
        rule=str(m.get("description","")).lower()
        if a.get("marketType")!="ASSET_PRICE_MARKET_TYPE_UP_DOWN" or not all(x in rule for x in ("settle to up if","greater than or equal to","settle to down","60 brti prices","simple average","rounded to the nearest 2 decimal")):
            raise ValueError("Cannot establish Yes/No orientation from terms")
        long_up=labels[0]=="yes"
    else:raise ValueError("Unverified Up/Down labels")
    return Contract(slug,start,end,strike,long_up)
class DiscoveryUnavailable(ValueError):
    """Only locally authored diagnostics, never arbitrary response bodies."""

_DISCOVERY_REASONS={"Unverified settlement index","Not a verified BTC up/down contract for requested duration","Settlement averaging terms not verified","Contract not open","Official price to beat pending","Missing official price to beat","Unverified sides","Cannot establish Yes/No orientation from terms","Unverified Up/Down labels"}

def discovery_reason(ex):
    if isinstance(ex,HTTPError):return "HTTP "+str(ex.code)
    if isinstance(ex,ValueError) and str(ex) in _DISCOVERY_REASONS:return str(ex)
    return type(ex).__name__

def discovery_interval(now,duration,has_contract=False):
    # Exchange may publish the official price to beat a few seconds after rollover.
    return 15 if has_contract or now%duration>=60 else 2

def discover(now,duration=MARKET_SECONDS):
    if duration not in HORIZONS:raise ValueError("Unsupported contract duration")
    start=datetime.fromtimestamp(math.floor(now/duration)*duration,timezone.utc)
    slug="btc-updown-"+HORIZONS[duration]+"-"+start.strftime("%Y-%m-%d-%H%Mz")
    errors=[]
    def verify(m):
        return parse_market(m,now,expected_duration=duration)
    def retrieve(s):
        d,_,_=get(PM+"/market/slug/"+quote(s,safe=""))
        return verify(d["market"])
    def attempt(label,fn):
        try:return fn()
        except Exception as ex:errors.append(label+": "+discovery_reason(ex))
    found=attempt("canonical",lambda:retrieve("cpc-"+slug))
    if found:return found
    # A verified identity with a pending official strike should be retried,
    # not substituted with a guessed contract or strike.
    if errors[-1].endswith("Official price to beat pending"):
        raise DiscoveryUnavailable(errors[-1])
    found=attempt("alternate",lambda:retrieve(slug))
    if found:return found
    def event():
        d,_,_=get(PM+"/events/slug/"+quote(slug,safe=""));e=d.get("event",d)
        for m in e.get("markets",[]):
            if m.get("slug") not in (slug,"cpc-"+slug):continue
            found=attempt("event metadata",lambda:verify(m))
            if found:return found
        raise DiscoveryUnavailable("No verified market in event")
    found=attempt("event",event)
    if found:return found
    # Official filtered listing is an independent discovery route; only exact
    # current-window candidates with full verified settlement metadata qualify.
    for offset in (0,100):
        try:
            d,_,_=get(PM+f"/markets?active=true&closed=false&categories=crypto&limit=100&offset={offset}")
            rows=d.get("markets",[])
            for m in rows:
                if m.get("slug") not in (slug,"cpc-"+slug):continue
                found=attempt("listing metadata",lambda:verify(m))
                if found:return found
                # Listings can omit details; retry the specific listed identity.
                found=attempt("listed detail",lambda:retrieve(m["slug"]))
                if found:return found
            if len(rows)<100:break
        except Exception as ex:
            errors.append("listing: "+discovery_reason(ex));break
    raise DiscoveryUnavailable(HORIZONS[duration]+" contract not verified; "+"; ".join(dict.fromkeys(errors)))
def http_age(headers,received):
    """Reject snapshots without a verifiable HTTP age; never retimestamp exchange data."""
    h={k.lower():v for k,v in headers.items()}
    if "date" not in h:raise ValueError("Missing HTTP response date")
    age=float(h.get("age","0"))
    clock_age=received-parsedate_to_datetime(h["date"]).timestamp()
    if not math.isfinite(age) or age<0 or not math.isfinite(clock_age) or clock_age< -2:
        raise ValueError("Invalid HTTP response age")
    return max(age,clock_age,0.)

def pm_book(contract):
    # The public gateway caches the unqualified book URL for up to 30 seconds.
    # Use a shared two-second request bucket to request a current snapshot
    # without changing contract identity or making extra retries. The normal
    # HTTP cache, exchange timestamp, latency and rate-limit checks still apply.
    bucket=int(time.time())//2*2
    d,t,l,h=get(PM+"/markets/"+quote(contract.slug)+"/book?_ts="+str(bucket),with_headers=True)
    m=d["marketData"]
    if m["marketSlug"]!=contract.slug or m["state"]!="MARKET_STATE_OPEN": raise ValueError("Wrong or closed market")
    # Cache age is separate from last exchange transaction. A CDN hit is not a new book.
    age=http_age(h,t)
    if not m.get("transactTime"):raise ValueError("Missing exchange book timestamp")
    b=Book(levels(m["bids"],True,True),levels(m["offers"],False,True),t,l,epoch(m["transactTime"]),"rest",age)
    if not b.valid(): raise ValueError("Invalid market book")
    return b if contract.long_up else b.opposite()
def validate_settlement(contract,now,d,raw,metadata):
    if now<contract.end:raise ValueError("Not expired")
    m=raw["marketData"];stats=m.get("stats") or {}; meta=metadata["market"]
    final=parse_market(meta,now,require_open=False)
    if final!=contract or meta.get("status")!="MARKET_STATUS_RESOLVED" or meta.get("closed") is not True:
        raise ValueError("Resolved contract identity not verified")
    v=money(stats["settlementPx"])
    if v not in (0,1) or m["marketSlug"]!=contract.slug or m["state"] not in ("MARKET_STATE_CLOSED","MARKET_STATE_EXPIRED") or stats.get("settlementPreliminaryFlag") is True:
        raise ValueError("Settlement not confirmed final")
    if d is not None:
        if d["slug"]!=contract.slug or money(d["settlement"])!=v:
            raise ValueError("No verified binary settlement")
    else:
        # Endpoint unavailable: require the official final book's explicit
        # settlement timestamp and resolved metadata independently agreeing.
        if not contract.end<=epoch(stats["settlementSetTime"])<=now:
            raise ValueError("Missing verified final book settlement time")
    # Asset settlement price is the official underlying BRTI average, not $0/$1.
    a=meta["assetPriceTerms"]
    result=int(money(a["settlementPrice"])>=contract.strike)
    confirmed=int(v if contract.long_up else 1-v)
    if confirmed!=result:raise ValueError("Binary payout and official BRTI final price conflict")
    return confirmed
class SettlementUnavailable(Exception):
    """A safe, endpoint-specific diagnostic; never infer payout from HTTP failure."""
    def __init__(self,message,status=None):
        super().__init__(message);self.status=status

def settlement(contract,now):
    if now<contract.end:raise ValueError("Not expired")
    # Parallel read-only checks; one slow/unavailable endpoint cannot delay the others.
    slug=quote(contract.slug)
    urls={"settlement":PM+"/markets/"+slug+"/settlement",
          "closed book":PM+"/markets/"+slug+"/book",
          "metadata":PM+"/market/slug/"+slug}
    def fetch(item):
        name,url=item
        try:return get(url)[0]
        except HTTPError as ex:raise SettlementUnavailable(f"{name}: HTTP {ex.code}",ex.code) from None
        except Exception as ex:raise SettlementUnavailable(f"{name}: {type(ex).__name__}") from None
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures={name:pool.submit(fetch,(name,url)) for name,url in urls.items()}
        results={};missing=None
        for name,f in futures.items():
            try:results[name]=f.result()
            except SettlementUnavailable as ex:
                if name=="settlement" and ex.status in (404,410):
                    results[name]=None;missing=ex
                else:raise
    try:return validate_settlement(contract,now,results["settlement"],results["closed book"],results["metadata"])
    except (ValueError,KeyError,TypeError,OverflowError) as ex:
        if missing:raise missing from None
        raise SettlementUnavailable("Official settlement not yet verified") from None

def coinbase():
    d,t,l,h=get("https://api.exchange.coinbase.com/products/BTC-USD/book?level=2",with_headers=True)
    return Book(levels(d["bids"],True),levels(d["asks"]),t,l,source="rest",cache_age=http_age(h,t))
def kraken():
    d,t,l,h=get("https://api.kraken.com/0/public/Depth?pair=XBTUSD&count=20",with_headers=True)
    if d["error"]: raise ValueError(str(d["error"]))
    d=next(iter(d["result"].values()))
    return Book(levels(d["bids"],True),levels(d["asks"]),t,l,source="rest",cache_age=http_age(h,t))
def bitstamp():
    d,t,l,h=get("https://www.bitstamp.net/api/v2/order_book/btcusd/",with_headers=True)
    return Book(levels(d["bids"],True),levels(d["asks"]),t,l,float(d["microtimestamp"])/1e6,"rest",http_age(h,t))
def collect(contract=None,stream=None):
    f={"Coinbase":coinbase,"Kraken":kraken,"Bitstamp":bitstamp}
    if contract and stream is None: f["Polymarket US"]=lambda:pm_book(contract)
    books={}; errors={}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures={k:ex.submit(v) for k,v in f.items()}
        for k,v in futures.items():
            try: books[k]=v.result()
            except Exception as e: errors[k]=str(e)
    if contract and stream is not None:
        b,error=stream.snapshot(contract)
        if b and b.fresh(time.time()):books["Polymarket US"]=b
        else:
            # Cached public REST is diagnostic only; never substitute it for streaming execution.
            if b:books["Polymarket US"]=b
            errors["Polymarket US"]=error or "No fresh streamed book"
    return books,errors

def reference_history(start,end):
    """Public US reference-price chart (research only, NOT raw BRTI samples).
    Response may include aligned future/in-progress buckets; filter before use.
    Caller must record arrival time and validate semantics against resolved markets.
    """
    end=int(end);start=int(start)
    if not 0<end-start<=3600:raise ValueError("Reference history interval must be 1..3600 seconds")
    cutoff=time.time()
    if end>int(cutoff):raise ValueError("Do not request in-progress candles as completed data")
    d,receipt,latency=get(PM+f"/asset-prices/history?assets=crypto:btc&from={start}&to={end}&bucket=ASSET_PRICE_BUCKET_1S")
    return parse_reference_history(d,start,end),receipt,latency

def parse_reference_history(d,start,end):
    s=[v for v in d["series"] if v["asset"]["symbol"]=="btc" and v["asset"]["assetClass"]=="ASSET_CLASS_CRYPTO"]
    if len(s)!=1 or s[0]["currency"]!="USD" or s[0]["bucket"]!="ASSET_PRICE_BUCKET_1S":
        raise ValueError("Wrong reference series")
    rows={}
    for r in s[0]["candles"]:
        t=int(r["timestamp"])
        if not start<=t<end:continue
        if t in rows:raise ValueError("Duplicate reference candle")
        n=int(r["tickCount"]); price=money(r["close"])
        if price<=0 or n<0:raise ValueError("Invalid reference candle")
        rows[t]={"timestamp":t,"close":price,"tickCount":n}
    return [rows[t] for t in sorted(rows)]



