"""Nonblocking, read-only recovery for the paper engine. Never refresh old timestamps."""
import threading,time
from urllib.error import HTTPError
from email.utils import parsedate_to_datetime
from .feeds import pm_book,coinbase,kraken,bitstamp
from .stream import safe_socket_error

SPOTS={"Coinbase":coinbase,"Kraken":kraken,"Bitstamp":bitstamp}

def usable(book,now,market=False):
    return bool(book and book.fresh(now) and
                (book.source!="rest" or book.cache_age is not None) and
                (not market or book.exchange_ts is not None))

def select_book(primary,fallback,now,market=False,min_exchange_ts=None):
    candidates=[b for b in (primary,fallback) if usable(b,now,market) and
                (min_exchange_ts is None or b.exchange_ts is not None and b.exchange_ts>=min_exchange_ts)]
    if not candidates:return None
    if market:
        # Switching transport must never return an older exchange observation.
        return max(candidates,key=lambda b:(b.exchange_ts,b.source=="stream",b.received))
    return candidates[0]  # prefer validated stream data for spot

# Exact locally authored validation messages only; third-party responses and
# arbitrary exception text can contain sensitive information.
SAFE_BOOK_ERRORS={"Wrong or closed market","Missing exchange book timestamp","Invalid market book","Missing HTTP response date","Invalid HTTP response age","Complement requires binary book"}
def recovery_error(ex):
    if isinstance(ex,ValueError) and str(ex) in SAFE_BOOK_ERRORS:return str(ex)
    return safe_socket_error(ex)

class FeedRecovery:
    """One bounded independent polling thread per venue; never blocks the ledger loop."""
    def __init__(self,stream,spots,wake=None,start=True,clock=time.time,market_only=False):
        self.stream=stream;self.spots=spots;self.wake=wake;self.clock=clock
        self.lock=threading.Lock();self.contract=None;self.books={};self.errors={}
        self.market_changed=threading.Event();self.stop_event=threading.Event()
        self.last_pm_ts=None;self.threads=[]
        if start:
            self.threads=[threading.Thread(target=self.run,args=(venue,),daemon=True) for venue in (("Polymarket US",) if market_only else (*SPOTS,"Polymarket US"))]
            for t in self.threads:t.start()

    def stop(self):
        self.stop_event.set();self.market_changed.set()

    def set_contract(self,c):
        with self.lock:
            if self.contract!=c:
                self.contract=c;self.books.pop("Polymarket US",None)
                self.errors.pop("Polymarket US",None);self.last_pm_ts=None
                self.market_changed.set()

    def primary(self,venue,c):
        if venue=="Polymarket US":
            return self.stream.snapshot(c) if c else (None,"No verified contract")
        books,errors=self.spots.snapshot()
        return books.get(venue),errors.get(venue)

    def record(self,venue,c,book,error=None):
        with self.lock:
            if venue=="Polymarket US" and c!=self.contract:return
            if error:
                self.errors[venue]=error
                # Retain an independently valid snapshot until its original expiry.
            else:
                old=self.books.get(venue)
                if venue=="Polymarket US" and old and old.exchange_ts>book.exchange_ts:
                    self.errors[venue]="REST recovery: regressed exchange timestamp"
                else:self.books[venue]=book;self.errors.pop(venue,None)
        if self.wake:self.wake.set()

    def primary_needs_recovery(self,book,now,market):
        if not usable(book,now,market):return True
        if now-book.received>=(2 if market else 4):return True
        if book.exchange_ts is not None and now-book.exchange_ts>=(2 if market else 4):return True
        with self.lock:
            floor=self.last_pm_ts if market else None
        # A fresh-but-regressed stream book is unusable for execution.
        # Do not allow it to suppress the only independent recovery path.
        return floor is not None and book.exchange_ts<floor

    def retry_delay(self,ex,now,backoff):
        if isinstance(ex,HTTPError) and ex.code==429:
            raw=(ex.headers or {}).get("Retry-After")
            try:delay=float(raw)
            except (TypeError,ValueError):
                try:delay=parsedate_to_datetime(raw).timestamp()-now
                except (TypeError,ValueError,OverflowError):delay=10.
            return max(5.,delay)
        return backoff

    def run(self,venue):
        market=venue=="Polymarket US";backoff=1.;stale_delay=.5
        while not self.stop_event.is_set():
            with self.lock:c=self.contract
            if market and (not c or not c.start<=self.clock()<c.end):
                self.market_changed.wait(.25);self.market_changed.clear();continue
            try:
                primary,_=self.primary(venue,c)
                now=self.clock()
                if not self.primary_needs_recovery(primary,now,market):
                    # Market recovery is warm even when the stream is healthy, so a
                    # validated independent snapshot is available before a disconnect.
                    if not market:self.stop_event.wait(1.);continue
                    with self.lock: cached=self.books.get(venue)
                    if usable(cached,now,True) and now-cached.received<2:
                        self.market_changed.wait(.5);self.market_changed.clear();continue
                book=pm_book(c) if market else SPOTS[venue]()
                now=self.clock()
                if not usable(book,now,market):
                    issue=book.freshness_issue(now) if book else "missing book"
                    if not issue:issue="missing verified snapshot timestamp"
                    self.record(venue,c,None,"REST recovery: "+issue)
                    self.pause(market,stale_delay if market else backoff);stale_delay=min(1.5,stale_delay*1.5);backoff=min(4.,backoff*2);continue
                if market and not c.start<=now<c.end:continue
                self.record(venue,c,book)
                backoff=1.;stale_delay=.5;self.pause(market,1. if market else 2.)
            except Exception as ex:
                self.record(venue,c,None,"REST recovery "+recovery_error(ex))
                self.pause(market,self.retry_delay(ex,self.clock(),backoff));backoff=min(4.,backoff*2)

    def pause(self,market,delay):
        if market:
            self.market_changed.wait(delay);self.market_changed.clear()
        else:self.stop_event.wait(delay)

    def snapshot(self,c):
        primary,errors=self.spots.snapshot()
        if c:
            b,err=self.stream.snapshot(c)
            if b:primary["Polymarket US"]=b
            if err:errors["Polymarket US"]=err
        now=self.clock();out={};details={}
        with self.lock:
            for venue in (*SPOTS,"Polymarket US"):
                market=venue=="Polymarket US"
                if market and (c is None or c!=self.contract or not c.start<=now<c.end):continue
                b=select_book(primary.get(venue),self.books.get(venue),now,market,
                              self.last_pm_ts if market else None)
                if b:
                    out[venue]=b
                    if market:self.last_pm_ts=b.exchange_ts
                    if b.source=="rest":details[venue]="REST recovery active; "+(errors.get(venue) or "stream reconnecting")
                else:
                    details[venue]=(errors.get(venue) or "No fresh stream book") + (
                        "; "+self.errors[venue] if venue in self.errors else "; awaiting verified REST snapshot")
        return out,details



