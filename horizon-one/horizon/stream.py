"""Authenticated MARKET DATA ONLY. No private websocket or order requests.
Official handshake: https://docs.polymarket.us/api-reference/websocket/overview
Full book updates are timestamped on actual receipt; heartbeats never mint quotes.
"""
import json,os,threading,time,uuid
from .live_account import CredentialFormatError,auth_headers as sign_headers
from collections import deque
from .feeds import Book,levels,epoch
PATH="/v1/ws/markets"
URI="wss://api.polymarket.us"+PATH

class MarketCredentialsUnavailable(ValueError):
    """Safe diagnostic for missing or malformed market-only credentials."""

def auth_headers(env=None):
    env=os.environ if env is None else env
    # Dedicated market-data credentials never configure the account or order runner.
    # Accept the existing configuration on older installations, but never mix pairs.
    dedicated=any(name in env for name in ("POLYMARKET_MARKET_KEY_ID","POLYMARKET_MARKET_SECRET_KEY"))
    prefix="POLYMARKET_MARKET" if dedicated else "POLYMARKET_US"
    key=env.get(prefix+"_KEY_ID","");secret=env.get(prefix+"_SECRET_KEY","")
    if not key.strip() or not secret.strip():raise MarketCredentialsUnavailable("Market WebSocket credentials not configured")
    try:
        return {k:v for k,v in sign_headers(key,secret,"GET",PATH).items() if k.startswith("X-PM-")}
    except CredentialFormatError:
        raise MarketCredentialsUnavailable("Market WebSocket credentials malformed") from None

def parse_message(message,contract,received):
    d=message.get("marketData") or message.get("market_data")
    if not isinstance(d,dict):return None
    slug=d.get("marketSlug",d.get("market_slug"))
    if slug!=contract.slug:return None
    state=d.get("state")
    if state!="MARKET_STATE_OPEN":raise ValueError("Market not open on stream")
    ts=d.get("transactTime",d.get("transact_time"))
    if not ts:raise ValueError("Market update lacks transaction timestamp")
    b=Book(levels(d.get("bids",[]),True,True),levels(d.get("offers",[]),False,True),
           received,0.,epoch(ts),source="stream")
    if not b.valid():raise ValueError("Invalid streamed book")
    return b if contract.long_up else b.opposite()

def subscribe_message(slug,wire="documented"):
    request_id="horizon-"+uuid.uuid4().hex
    if wire=="documented":
        return {"subscribe":{"request_id":request_id,"subscription_type":1,"market_slugs":[slug]}}
    return {"subscribe":{"requestId":request_id,"subscriptionType":"SUBSCRIPTION_TYPE_MARKET_DATA","marketSlugs":[slug]}}

def safe_socket_error(ex):
    # Numeric protocol/HTTP status only; exception strings can contain credentials.
    close=getattr(ex,"rcvd",None)
    status=getattr(getattr(ex,"response",None),"status_code",None)
    code=getattr(close,"code",None)
    detail=f" (close {code})" if isinstance(code,int) else f" (HTTP {status})" if isinstance(status,int) else ""
    return type(ex).__name__+detail

def reconnect_needed(now,last_message,last_advance,subscribed,has_book):
    """Socket health and price freshness are separate. A quiet healthy socket
    is restarted only after its original execution quote has expired.
    Execution continues to require the original eight-second book freshness.
    """
    if now-last_message>12:return True
    if not has_book:return now-subscribed>15
    return now-last_advance>12

class MarketStream:
    def __init__(self,wake=None):
        self.lock=threading.Lock();self.wake=wake
        self.contract=None;self.book=None;self.error="Connecting market-data stream";self.last_message=0.
        self.audit_books=deque(maxlen=512);self.rtt_samples=deque(maxlen=120);self.stop_event=threading.Event()
        self.thread=threading.Thread(target=self.run,daemon=True)
        self.thread.start()
    def stop(self):
        self.stop_event.set()
    def set_contract(self,c):
        with self.lock:
            if self.contract!=c:
                self.contract=c;self.book=None;self.last_message=0.;self.error="Subscribing to BTC market";self.audit_books.clear()
    def snapshot(self,c):
        with self.lock:
            if self.contract!=c:return None,"Wrong stream subscription"
            now=time.time()
            if self.book and not self.book.fresh(now):return None,"Market book stale; awaiting new exchange event"
            if not self.book and self.last_message and now-self.last_message>12:return None,"Market-data socket heartbeat stale"
            return self.book,self.error
    def audit_snapshot(self,c):
        with self.lock:return list(self.audit_books) if c is not None and self.contract==c else []
    def latency_snapshot(self):
        with self.lock:return list(self.rtt_samples)
    def run(self):
        wire="documented";backoff=1;previous=None
        while not self.stop_event.is_set():
            with self.lock:c=self.contract
            if not c or time.time()>=c.end:self.stop_event.wait(.2);continue
            if c!=previous:wire="documented";backoff=1;previous=c
            usable=False
            try:
                from websockets.sync.client import connect
                with connect(URI,additional_headers=auth_headers(),open_timeout=6,close_timeout=1,ping_interval=10,ping_timeout=10,max_size=16*1024*1024) as ws:
                    ws.send(json.dumps(subscribe_message(c.slug,wire)))
                    subscribed=last_message=last_advance=time.monotonic();last_exchange=None;last_rtt=0.
                    with self.lock:
                        if self.contract==c and self.book:last_exchange=self.book.exchange_ts
                    with self.lock:
                        if self.contract==c:self.last_message=time.time();self.error="Awaiting market book ("+wire+")"
                    while not self.stop_event.is_set() and time.time()<c.end:
                        with self.lock:
                            if self.contract!=c:break
                            # websockets measures actual automatic ping/pong RTT.
                            rtt=getattr(ws,"latency",0.)
                            if 0<rtt<=3 and rtt!=last_rtt:
                                self.rtt_samples.append((time.time(),rtt));last_rtt=rtt
                        if reconnect_needed(time.monotonic(),last_message,last_advance,subscribed,usable):
                            raise TimeoutError("Inactive market stream")
                        try:raw=ws.recv(timeout=1)
                        except TimeoutError:continue
                        received=time.time();last_message=time.monotonic();msg=json.loads(raw)
                        if not isinstance(msg,dict):raise ValueError("Invalid market frame")
                        if msg.get("error"):raise ValueError("Market subscription rejected")
                        try:b=parse_message(msg,c,received)
                        except (ValueError,KeyError,TypeError):
                            with self.lock:
                                if self.contract==c:
                                    d=msg.get("marketData") or msg.get("market_data") or {}
                                    if isinstance(d,dict) and d.get("state") not in (None,"MARKET_STATE_OPEN"):self.book=None
                                    self.error="Invalid market book";self.last_message=received
                            continue
                        with self.lock:
                            if self.contract!=c:break
                            self.last_message=received
                            if b:
                                if not b.fresh(received):
                                    self.error="Delayed market event"
                                    if self.book and not self.book.fresh(received):self.book=None
                                elif self.book and b.exchange_ts<self.book.exchange_ts:
                                    self.error="Out-of-order market frame"
                                else:
                                    self.book=b;self.error=None
                                    if not self.audit_books or b.exchange_ts>self.audit_books[-1].exchange_ts:self.audit_books.append(b)
                                    if last_exchange is None or b.exchange_ts>last_exchange:
                                        last_exchange=b.exchange_ts;last_advance=time.monotonic()
                                    usable=True;backoff=1
                                    if self.wake:self.wake.set()
            except MarketCredentialsUnavailable as ex:
                # No handshake can succeed with missing/malformed credentials.
                # Avoid rapid reconnect churn; one safe, explicit diagnostic.
                with self.lock:
                    if self.contract==c:self.error=str(ex)
                if self.wake:self.wake.set()
                self.stop_event.wait(30)
            except Exception as ex:
                with self.lock:
                    if self.contract==c:self.error="Market stream "+safe_socket_error(ex)+" ["+wire+"]"
                if self.wake:self.wake.set()
                # The API reference uses numeric snake_case; the SDK has also
                # used camelCase enums. Retry the alternate only on failure.
                if not usable:wire="sdk" if wire=="documented" else "documented"
                status=getattr(getattr(ex,"response",None),"status_code",None)
                self.stop_event.wait(30 if status in (401,403) else backoff);backoff=min(4,backoff*2)



