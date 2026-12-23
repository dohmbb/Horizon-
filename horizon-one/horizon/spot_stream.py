"""Independent public BTC/USD L2 streams. No order or account APIs.
Books are invalidated on reconnect, malformed deltas, or failed checksums.
Heartbeats never refresh market observations.
"""
import heapq,json,threading,time,zlib
from decimal import Decimal
from .feeds import Book,epoch
from .stream import safe_socket_error

SUBSCRIPTIONS={
 "Coinbase":("wss://ws-feed.exchange.coinbase.com",{"type":"subscribe","product_ids":["BTC-USD"],"channels":["level2_batch","heartbeat"]}),
 "Kraken":("wss://ws.kraken.com/v2",{"method":"subscribe","params":{"channel":"book","symbol":["BTC/USD"],"depth":25,"snapshot":True}}),
 "Bitstamp":("wss://ws.bitstamp.net",{"event":"bts:subscribe","data":{"channel":"order_book_btcusd"}}),
}

def number(x):
    d=Decimal(str(x))
    if not d.is_finite():raise ValueError("Nonfinite price or quantity")
    return d

def change(side,p,q):
    p,q=number(p),number(q)
    if p<=0 or q<0:raise ValueError("Invalid level")
    if q==0:side.pop(p,None)
    else:side[p]=q

def top(side,reverse,n):
    return (heapq.nlargest if reverse else heapq.nsmallest)(n,side)

def checksum(bids,asks):
    def fmt(d):return format(d,"f").replace(".","").lstrip("0")
    return zlib.crc32("".join(fmt(p)+fmt(side[p]) for side,rev in ((asks,False),(bids,True)) for p in top(side,rev,10)).encode())&0xffffffff

class Decoder:
    def __init__(self,venue):
        self.venue=venue;self.bids={};self.asks={};self.synced=False;self.ts=None
    def output(self,received,ts):
        if ts is None:return None
        if self.ts is not None and ts<self.ts:raise ValueError("Regressed spot exchange timestamp")
        self.ts=ts
        b=Book([(float(p),float(self.bids[p])) for p in top(self.bids,True,20)],
               [(float(p),float(self.asks[p])) for p in top(self.asks,False,20)],received,max(0,received-ts),ts,"stream")
        if not b.valid():raise ValueError("Invalid or crossed spot book")
        if not b.fresh(received):raise ValueError("Delayed spot event")
        return b
    def parse(self,m,received):
        if self.venue=="Coinbase":
            typ=m.get("type")
            if typ=="error":raise ValueError("Coinbase subscription rejected")
            if typ not in ("snapshot","l2update") or m.get("product_id")!="BTC-USD":return None
            if typ=="snapshot":
                self.bids={};self.asks={}
                for k,side in (("bids",self.bids),("asks",self.asks)):
                    for p,q in m[k]:change(side,p,q)
                self.synced=True
                # Coinbase snapshot has no exchange timestamp; wait for a dated delta.
                return None
            if not self.synced:raise ValueError("Delta before snapshot")
            for side,p,q in m["changes"]:
                if side not in ("buy","sell"):raise ValueError("Unknown side")
                change(self.bids if side=="buy" else self.asks,p,q)
            return self.output(received,epoch(m["time"]))
        if self.venue=="Kraken":
            if m.get("success") is False:raise ValueError("Kraken subscription rejected")
            if m.get("channel")!="book":return None
            typ=m.get("type")
            if typ not in ("snapshot","update"):return None
            final=None
            for d in m["data"]:
                if d.get("symbol")!="BTC/USD":continue
                if typ=="snapshot":self.bids={};self.asks={};self.synced=True
                if not self.synced:raise ValueError("Delta before snapshot")
                for key,side,rev in (("bids",self.bids,True),("asks",self.asks,False)):
                    for row in d.get(key,[]):change(side,row["price"],row["qty"])
                    keep=set(top(side,rev,25))
                    for p in list(side):
                        if p not in keep:del side[p]
                if checksum(self.bids,self.asks)!=int(d["checksum"]):raise ValueError("Kraken checksum mismatch")
                final=self.output(received,epoch(d["timestamp"]) if d.get("timestamp") else None)
            return final
        event=m.get("event")
        if event in ("bts:error","bts:request_reconnect"):raise ValueError("Bitstamp reconnect requested")
        if event!="data" or m.get("channel")!="order_book_btcusd":return None
        d=m["data"];self.bids={};self.asks={}
        for key,side in (("bids",self.bids),("asks",self.asks)):
            for p,q in d[key]:change(side,p,q)
        self.synced=True
        return self.output(received,int(d["microtimestamp"])/1e6)

class SpotStreams:
    def __init__(self,wake=None):
        self.lock=threading.Lock();self.books={};self.errors={k:"Connecting public stream" for k in SUBSCRIPTIONS};self.wake=wake;self.stop_event=threading.Event()
        self.threads=[threading.Thread(target=self.run,args=(k,),daemon=True) for k in SUBSCRIPTIONS]
        for t in self.threads:t.start()
    def stop(self):
        self.stop_event.set()
    def snapshot(self):
        with self.lock:
            return dict(self.books),dict(self.errors)
    def publish(self,k,b):
        with self.lock:
            self.books[k]=b;self.errors.pop(k,None)
        if self.wake:self.wake.set()
    def invalidate(self,k,error):
        with self.lock:self.books.pop(k,None);self.errors[k]=error
        if self.wake:self.wake.set()
    def run(self,k):
        from websockets.sync.client import connect
        uri,sub=SUBSCRIPTIONS[k];backoff=1
        while not self.stop_event.is_set():
            self.invalidate(k,"Awaiting fresh snapshot")
            try:
                decoder=Decoder(k)
                with connect(uri,open_timeout=6,close_timeout=1,ping_interval=5,ping_timeout=5,max_size=16*1024*1024,max_queue=32,compression=None) as ws:
                    ws.send(json.dumps(sub));last=time.monotonic();last_book=last
                    while not self.stop_event.is_set():
                        try:raw=ws.recv(timeout=2)
                        except TimeoutError:
                            if time.monotonic()-last>12 or time.monotonic()-last_book>12:raise TimeoutError("No fresh public book")
                            continue
                        received=time.time();last=time.monotonic()
                        b=decoder.parse(json.loads(raw,parse_float=Decimal),received)
                        if b:self.publish(k,b);last_book=last;backoff=1
                        elif last-last_book>12:raise TimeoutError("No fresh public book")
            except Exception as ex:
                self.invalidate(k,"Public stream "+safe_socket_error(ex))
                self.stop_event.wait(backoff);backoff=min(4,backoff*2)



