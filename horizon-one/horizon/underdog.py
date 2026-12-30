"""Independent $100 paper-only BTC 15m strategy. Public GETs only.
Minute-aligned signal, fresh two-book replay, no hypothetical settlement.
"""
import copy,datetime,json,math,os,sqlite3,threading,time,urllib.request
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN
from pathlib import Path

VERSION="underdog-paper-v1.2"
INITIAL=100.0
STAKE=10.0
THETA=.11
VOL_THRESHOLD=.0012183141475209126 # training 75th percentile, 15-minute RMS of minute returns
MAX_SLIP=.01
MAX_AGE=3.0
LOCK_ID=670019182563
BASE="https://gateway.polymarket.us"
MUTEX=threading.Lock()
MARKET_STREAM=None
DIAG={"evaluated_minutes":0,"evaluated_quotes":0,"eligible_signals":0,"book_errors":0,"entry_book_errors":0,"depth_skips":0,"low_vol_skips":0,"price_skips":0,"last_signal":None,"last_error":None}
VIEW={"version":VERSION,"status":"Initializing paper ledger","cash":None,"last_tick":None}
def now_iso(t):return datetime.datetime.fromtimestamp(t,datetime.timezone.utc).isoformat()
def slug_for(s):return datetime.datetime.fromtimestamp(s,datetime.timezone.utc).strftime("cpc-btc-updown-15m-%Y-%m-%d-%H%Mz")
def get(path):
    if not path.startswith("/v1/"):raise ValueError("Public API path required")
    req=urllib.request.Request(BASE+path,headers={"Accept":"application/json","Cache-Control":"no-cache","User-Agent":"Horizon-underdog-paper/1"})
    with urllib.request.urlopen(req,timeout=4) as response:return json.load(response)
def ts(value):
    if not isinstance(value,str):raise ValueError("missing exchange timestamp")
    return datetime.datetime.fromisoformat(value.replace("Z","+00:00")).timestamp()
def parse_book(raw,slug,seen):
    m=raw["marketData"]
    if m.get("marketSlug")!=slug or m.get("state")!="MARKET_STATE_OPEN":raise ValueError("market is not open")
    event=ts(m.get("transactTime"))
    if not -0.25<=seen-event<=MAX_AGE:raise ValueError("stale exchange book")
    def levels(key,reverse):
        out=[]
        for row in m.get(key,[]):
            p=float(row["px"]["value"]);q=float(row["qty"])
            if math.isfinite(p) and math.isfinite(q) and 0<p<1 and q>0:out.append((round(p,4),q))
        return sorted(out,reverse=reverse)
    bids=levels("bids",True);offers=levels("offers",False)
    if not bids or not offers or bids[0][0]>=offers[0][0]:raise ValueError("missing or crossed book")
    return {"slug":slug,"event":event,"seen":seen,"bids":bids,"offers":offers}
def register_market_stream(stream):
    """Borrow the existing read-only DUO market stream, never create another socket."""
    global MARKET_STREAM
    MARKET_STREAM=stream
def stream_book(book,slug,now):
    if book is None or book.source!="stream" or book.exchange_ts is None:
        raise ValueError("No timestamped streamed book")
    if not -0.25<=now-book.exchange_ts<=MAX_AGE or not 0<=now-book.received<=MAX_AGE:
        raise ValueError("Streamed book stale")
    if not book.valid():raise ValueError("Invalid streamed book")
    # Shared MarketStream already normalizes both outcomes to UP.
    return {"slug":slug,"event":book.exchange_ts,"seen":book.received,"bids":list(book.bids),"offers":list(book.asks),"source":"stream"}
def fetch_book(slug):
    stream=MARKET_STREAM
    if stream is None:raise ValueError("Awaiting shared market stream")
    with stream.lock:c=stream.contract
    if not c or c.slug!=slug:raise ValueError("Awaiting matching streamed contract")
    b,error=stream.snapshot(c)
    return stream_book(b,slug,time.time())
def confirm_book(first,timeout=1.5):
    # Wait on genuinely later exchange updates; do not manufacture a new receipt.
    deadline=time.monotonic()+timeout
    time.sleep(.15)
    while time.monotonic()<deadline:
        try:
            b=fetch_book(first["slug"])
            if b["event"]>first["event"] and b["seen"]>first["seen"] and b["seen"]>=first["seen"]+.10:return b
        except ValueError:pass
        time.sleep(.05)
    raise ValueError("No later streamed book within confirmation interval")
def side_levels(b,side,action):
    # US exchange exposes the single YES book: NO ask=1-YES bid, NO bid=1-YES ask.
    if side=="UP":return b["offers"] if action=="buy" else b["bids"]
    return [(round(1-p,4),q) for p,q in (b["bids"] if action=="buy" else b["offers"])]
def fee(q,p):
    return float((Decimal(str(q))*Decimal(str(THETA))*Decimal(str(p))*(1-Decimal(str(p)))).quantize(Decimal(".01"),rounding=ROUND_HALF_EVEN))
def floor_qty(x):return math.floor((x+1e-9)*100)/100
def walk(levels,qty,limit,action):
    """Full-size marketable-limit simulation; never invent quantity or an unobserved price."""
    remain=qty;fills=[]
    for p,available in levels:
        if (action=="buy" and p>limit+1e-8) or (action=="sell" and p<limit-1e-8):break
        # 5% displayed-depth reserve, conservatively round to tradable hundredths.
        n=min(remain,floor_qty(available*.95))
        if n>0:
            fills.append((p,n));remain=round(remain-n,8)
        if remain<=1e-7:break
    if remain>1e-7:return None
    gross=sum(p*n for p,n in fills)
    fees=max(sum(fee(n,p) for p,n in fills),float(Decimal(str(sum(n*THETA*p*(1-p) for p,n in fills))).quantize(Decimal(".01"),rounding=ROUND_HALF_EVEN)))
    return {"qty":qty,"gross":round(gross,6),"fee":round(fees,2),"vwap":round(gross/qty,6),"levels":fills}
def entry_qty(budget,limit):
    # Size at worst permitted price; entry fees included and rounded conservatively.
    return floor_qty((budget-.03)/(limit*(1+THETA*(1-limit))))
def features(minute):
    start=minute-61*60
    r=get(f"/v1/asset-prices/history?assets=crypto:btc&from={start}&to={minute-60}&bucket=ASSET_PRICE_BUCKET_1M")
    cs={int(c["timestamp"]):c for c in r["series"][0]["candles"] if int(c["timestamp"])<minute}
    points=[]
    for t in range(start,minute,60):
        c=cs.get(t)
        if not c or int(c.get("tickCount",0))<=0:raise ValueError("BTC reference history gap")
        p=float(c["close"])
        if not math.isfinite(p) or p<=0:raise ValueError("invalid BTC reference price")
        points.append(math.log(p))
    returns=[b-a for a,b in zip(points,points[1:])]
    return {"minute":minute,"spot":float(cs[minute-60]["close"]),"vol":math.sqrt(sum(x*x for x in returns[-15:])/15),
            "trend3":points[-1]-points[-4],"trend15":points[-1]-points[-16],"trend60":points[-1]-points[-61]}
def initial():
    return {"version":VERSION,"cash":INITIAL,"realized":0.,"fees":0.,"wins":0,"losses":0,"closed":0,"position":None,"last_entry_window":None,
            "ledger":[],"equity_history":[{"at":time.time(),"equity":INITIAL}],"high_water":INITIAL}
class PersistenceError(RuntimeError):pass
class Store:
    """Separate durable state, and a unique Postgres session lock across rolling deploys."""
    def __init__(self,pg,path):
        self.pg=bool(pg)
        if pg:
            import psycopg
            self.conn=psycopg.connect(pg,autocommit=True,connect_timeout=5)
            self.conn.execute("SET statement_timeout TO 5000")
            self.conn.execute("CREATE TABLE IF NOT EXISTS horizon_underdog_v1 (id integer PRIMARY KEY, state jsonb NOT NULL)")
        else:
            Path(path).parent.mkdir(parents=True,exist_ok=True)
            self.conn=sqlite3.connect(path,timeout=5,isolation_level=None)
            self.conn.execute("CREATE TABLE IF NOT EXISTS horizon_underdog_v1 (id INTEGER PRIMARY KEY, state TEXT NOT NULL)")
    def leader(self):
        return bool(self.conn.execute("SELECT pg_try_advisory_lock(%s)",(LOCK_ID,)).fetchone()[0]) if self.pg else True
    def load(self):
        row=self.conn.execute("SELECT state FROM horizon_underdog_v1 WHERE id=1").fetchone()
        if not row:
            s=initial();self.save(s);return s
        return row[0] if isinstance(row[0],dict) else json.loads(row[0])
    def save(self,s):
        try:
            payload=json.dumps(s,allow_nan=False,separators=(",",":"))
            if self.pg:self.conn.execute("INSERT INTO horizon_underdog_v1 VALUES(1,%s::jsonb) ON CONFLICT(id) DO UPDATE SET state=EXCLUDED.state",(payload,))
            else:self.conn.execute("INSERT INTO horizon_underdog_v1 VALUES(1,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",(payload,))
        except Exception as e:raise PersistenceError("durable write failed") from e
    def close(self):self.conn.close()
def close_position(s,payout,exit_fee,reason,now,audit):
    p=s["position"];net=round(payout-p["cost"],6)
    s["cash"]=round(s["cash"]+payout,6);s["realized"]=round(s["realized"]+net,6);s["fees"]=round(s["fees"]+exit_fee,6)
    s["closed"]+=1;s["wins"]+=int(net>0);s["losses"]+=int(net<=0)
    trade={**p,"closed_at":now,"net":net,"payout":payout,"exit_fee":exit_fee,"reason":reason,"exit_audit":audit}
    s["ledger"]=(s["ledger"]+[trade])[-300:]
    s["equity_history"]=(s["equity_history"]+[{"at":now,"equity":s["cash"]}])[-301:]
    s["high_water"]=max(s["high_water"],s["cash"]);s["position"]=None
    return trade
def settle_position(s,response,now):
    p=s["position"]
    if response.get("slug")!=p["slug"] or response.get("settlement") not in (0,1) or isinstance(response.get("settlement"),bool):raise ValueError("official settlement unavailable")
    up=int(response["settlement"]);wins=(p["side"]=="UP")==bool(up)
    return close_position(s,p["qty"] if wins else 0.,0.,"Official settlement",now,{"settlement":up,"source":"Polymarket US public settlement"})
def audit(first,second,side,action,limit,fill):
    return {"signal_event":first["event"],"fill_event":second["event"],"signal_seen":first["seen"],"fill_seen":second["seen"],
            "signal_best":side_levels(first,side,action)[0][0],"limit":limit,
            "slippage":round((fill["vwap"]-side_levels(first,side,action)[0][0])*(1 if action=="buy" else -1),6),
            "vwap":fill["vwap"],"levels":fill["levels"],"qty":fill["qty"],"fee":fill["fee"],"source":"two observed US streamed L2 books; paper only"}
def verify(first,second,side,action,limit,qty,now):
    if first["slug"]!=second["slug"] or second["seen"]<=first["seen"] or second["event"]<=first["event"] or not -0.25<=now-second["event"]<=MAX_AGE or not -0.25<=now-first["event"]<=MAX_AGE or not 0<=now-second["seen"]<=1:return None
    # Both quotes must support the full order within the same price cap.
    if not walk(side_levels(first,side,action),qty,limit,action):return None
    return walk(side_levels(second,side,action),qty,limit,action)
def signal(b,f,now):
    if f is None or f["minute"]!=int(now//60)*60 or f["vol"]<VOL_THRESHOLD:return None
    if f["trend15"]==0:return None
    side="UP" if f["trend15"]>0 else "DOWN"
    ask=side_levels(b,side,"buy")[0][0]
    return side if .15<=ask<=.30 else None
def exit_reason(p,b,f,now):
    bid=side_levels(b,p["side"],"sell")[0][0]
    p["peak_bid"]=max(p["peak_bid"],bid)
    if bid>=.70:p["armed"]=True
    if p.get("exit_requested"):return p["exit_requested"]
    if bid>=.98:return "98¢ ceiling"
    if now>=p["end"]-60:return "Minute 14 deadline"
    if p["armed"]:
        if bid<=p["peak_bid"]-.15+1e-9:return "15¢ trailing protection"
        if f and f["minute"]==int(now//60)*60 and f["trend3"]*(1 if p["side"]=="UP" else -1)<0 and bid<=p["peak_bid"]-.04+1e-9:return "BTC direction reversal + 4¢ giveback"
    return None
def publish(s,status,b=None,f=None,now=None):
    now=time.time() if now is None else now;p=s.get("position")
    mark=None
    if p and b and b["slug"]==p["slug"]:
        # An executable mark is full current size; no mark when depth insufficient.
        l=side_levels(b,p["side"],"sell");v=walk(l,p["qty"],max(.01,l[0][0]-MAX_SLIP),"sell")
        if v:mark=round(v["gross"]-v["fee"],6)
    equity=s["cash"]+(mark if mark is not None else 0) if not p or mark is not None else None
    v={**copy.deepcopy(s),"status":status,"last_tick":now,"paper_only":True,"initial":INITIAL,"stake":STAKE,
       "equity":equity,"position_mark":mark,"vol_threshold":VOL_THRESHOLD,"market":None,"reference":f,"diagnostics":copy.deepcopy(DIAG),"version":VERSION}
    if b:v["market"]={"slug":b["slug"],"event":b["event"],"source":b.get("source"),"up_ask":side_levels(b,"UP","buy")[0][0],"down_ask":side_levels(b,"DOWN","buy")[0][0],"up_bid":side_levels(b,"UP","sell")[0][0],"down_bid":side_levels(b,"DOWN","sell")[0][0]}
    with MUTEX:VIEW.clear();VIEW.update(v)
def snapshot():
    with MUTEX:return copy.deepcopy(VIEW)
def worker(path,pg=None):
    if pg is None and os.getenv("NODE_ENV")=="production":return
    while True:
        store=None
        try:
            store=Store(pg,path+".underdog.sqlite")
            while not store.leader():time.sleep(3)
            s=store.load();run(store,s)
        except Exception as e:
            with MUTEX:VIEW.update(status="Recovering independent paper worker: "+type(e).__name__,last_tick=time.time())
            print("Underdog worker recovery:",type(e).__name__,flush=True)
            time.sleep(5)
        finally:
            if store:
                try:store.close()
                except Exception:pass
def run(store,s):
    f=None;feat_min=None;last_feat_try=0.;evaluated=None;last_quote=None;last_settle=0.
    while True:
        start_loop=time.monotonic();now=time.time();ws=int(now//900)*900;slug=slug_for(ws);p=s["position"];b=None
        try:
            if p and now>=p["end"]:
                if now-last_settle>=5:
                    last_settle=now
                    try:settle_position(s,get("/v1/markets/"+p["slug"]+"/settlement"),time.time());store.save(s)
                    except PersistenceError:raise
                    except Exception:pass
                publish(s,"Waiting for official settlement" if s["position"] else "Official settlement recorded",f=f);time.sleep(1);continue
            # Only request books inside eligible entry interval, or for an existing position;
            # otherwise poll at lower rate to reduce shared-service load.
            minute=int(now//60)*60;elapsed=now-ws;entry_window=60<=elapsed<300
            if feat_min!=minute and now-last_feat_try>=3:
                last_feat_try=now
                try:f=features(minute);feat_min=minute
                except Exception as ex:f=None;DIAG["last_error"]="Reference history: "+type(ex).__name__
            if not p and (not entry_window or s["last_entry_window"]==ws or s["cash"]<STAKE):
                msg="Window closed to new entries" if not entry_window else "One entry per window" if s["last_entry_window"]==ws else "Cash below fixed $10 order; paper runner paused"
                try:b=fetch_book(slug)
                except ValueError as ex:DIAG["last_error"]=str(ex);DIAG["book_errors"]+=1
                else:DIAG["last_error"]=None
                publish(s,msg,b=b,f=f);time.sleep(2);continue
            b=fetch_book(p["slug"] if p else slug);now=time.time();DIAG["last_error"]=None
            if p:
                old=(p["peak_bid"],p["armed"],p.get("exit_requested"))
                reason=exit_reason(p,b,f,now)
                if reason:
                    p["exit_requested"]=reason
                    if old!=(p["peak_bid"],p["armed"],p.get("exit_requested")):store.save(s)
                    limit=max(.01,round(side_levels(b,p["side"],"sell")[0][0]-MAX_SLIP,4))
                    second=confirm_book(b);fill=verify(b,second,p["side"],"sell",limit,p["qty"],time.time())
                    if fill and time.time()<p["end"]:
                        close_position(s,round(fill["gross"]-fill["fee"],6),fill["fee"],reason,time.time(),audit(b,second,p["side"],"sell",limit,fill));store.save(s);publish(s,"Verified-depth paper exit",second,f);continue
                    publish(s,"Exit pending: fresh full-size depth not verified",second,f)
                else:
                    if old!=(p["peak_bid"],p["armed"],p.get("exit_requested")):store.save(s)
                    publish(s,"Holding · trailing armed" if p["armed"] else "Holding · watching BTC trend",b,f)
            else:
                current_min=int(now//60)*60
                # Reference features remain minute-aligned, but scan each new
                # executable exchange observation for a qualifying transient quote.
                if f is None or f["minute"]!=current_min:
                    publish(s,"Waiting for current completed BTC candles",b,f);time.sleep(.25);continue
                quote=(b["slug"], b["event"],current_min)
                if quote==last_quote:
                    time.sleep(.20);continue
                last_quote=quote
                if evaluated!=current_min:
                    evaluated=current_min
                    DIAG["evaluated_minutes"]+=1
                DIAG["evaluated_quotes"]+=1
                side=signal(b,f,now)
                DIAG["last_signal"]={"at":now,"side":side,"vol":f["vol"],"trend15":f["trend15"],"up_ask":side_levels(b,"UP","buy")[0][0],"down_ask":side_levels(b,"DOWN","buy")[0][0]}
                if not side:
                    low_vol=f["vol"]<VOL_THRESHOLD
                    DIAG["low_vol_skips" if low_vol else "price_skips"]+=1
                    msg="Volatility below entry threshold" if low_vol else "Trend-aligned contract outside 15–30¢"
                    publish(s,msg,b,f)
                elif not 60<=now-ws<300:publish(s,"Entry interval expired",b,f)
                else:
                    DIAG["eligible_signals"]+=1
                    signal_ask=side_levels(b,side,"buy")[0][0];limit=min(.31,round(signal_ask+MAX_SLIP,4));qty=entry_qty(STAKE,limit)
                    # Do not consume the whole minute if the first attempt cannot fill.
                    try:second=confirm_book(b)
                    except ValueError:
                        DIAG["depth_skips"]+=1
                        publish(s,"Entry skipped: no fresh confirming quote; scanning again",b,f);continue
                    now=time.time()
                    fill=verify(b,second,side,"buy",limit,qty,now)
                    # Recheck causal signal on same minute; permit at most 1c adverse quote, not unlimited chasing.
                    if fill and 60<=now-ws<300 and int(now//60)*60==current_min and fill["gross"]+fill["fee"]<=STAKE+1e-8 and s["cash"]>=STAKE:
                        cost=round(fill["gross"]+fill["fee"],6)
                        s["cash"]=round(s["cash"]-cost,6);s["fees"]=round(s["fees"]+fill["fee"],6);s["last_entry_window"]=ws
                        s["position"]={"slug":slug,"side":side,"qty":fill["qty"],"cost":cost,"entry_fee":fill["fee"],"entry_price":fill["vwap"],"opened_at":now,"end":ws+900,"peak_bid":side_levels(second,side,"sell")[0][0],"armed":False,"exit_requested":None,"signal":f,"entry_audit":audit(b,second,side,"buy",limit,fill)}
                        store.save(s);publish(s,"Verified-depth paper entry",second,f)
                    else:
                        DIAG["depth_skips"]+=1;publish(s,"Entry skipped: full-size depth or price no longer valid",second,f)
        except PersistenceError:raise
        except Exception as e:
            DIAG["book_errors"]+=1;DIAG["entry_book_errors"]+=int(60<=time.time()-ws<300);DIAG["last_error"]=str(e) if isinstance(e,ValueError) else type(e).__name__
            publish(s,"Waiting for verified stream: "+DIAG["last_error"],f=f)
        time.sleep(max(.15,.30-(time.monotonic()-start_loop)))
