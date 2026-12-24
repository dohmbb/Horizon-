"""Bounded strategy-relevant event preservation for the worker (no venue I/O)."""
import threading
from collections import deque

class DecisionInbox:
    def __init__(self, capacity=32):
        self.lock=threading.Lock()
        self.capacity=capacity
        self.latest=None
        self.queue=deque()
        self.opportunity_queue=deque()
        self.copy_queue=deque()
        self.copy_seen={}
        self.seen={}
        self.stats=dict(preserved=0,delivered=0,expired=0,overflow=0,pre_activation=0)
        self.opportunity_stats=dict(preserved=0,delivered=0,expired=0,overflow=0,pre_activation=0)

    def offer(self, markets, books, at, paper_entries=()):
        # Market frame objects are created by the producer and never mutated.
        frame=(tuple(markets),dict(books),at)
        with self.lock:
            self.latest=frame
            self.copy_seen={k:t for k,t in self.copy_seen.items() if at-t<120}
            for entry in paper_entries:
                key=(entry.strategy,entry.order_id)
                if key in self.copy_seen:continue
                self.copy_seen[key]=at
                if len(self.copy_queue)>=self.capacity:self.copy_queue.popleft()
                self.copy_queue.append((frame,entry))
            self.seen={k:t for k,t in self.seen.items() if at-t<120}
            for opportunity,queue,stats in ((False,self.queue,self.stats),(True,self.opportunity_queue,self.opportunity_stats)):
                keys=[]
                for c,b,f in markets:
                    if f.get("reused_event") or b.exchange_ts is None or not b.fresh(at) or not c.start<=at<c.end:continue
                    if opportunity:
                        d=f.get("ultra_opportunity") or {}
                        # Preserve quotes with an actual shared-strategy research candidate,
                        # even if not the first observation in a minute.
                        if c.end-c.start!=900 or d.get("event")!=b.exchange_ts or not any(q.get("supplemental_hypothesis") for q in d.get("sides",{}).values()):continue
                    elif f.get("minute_event")!=b.exchange_ts:continue
                    key=(c.slug,f.get("minute"),b.exchange_ts)
                    seen_key=(opportunity,*key)
                    if seen_key not in self.seen:
                        self.seen[seen_key]=at
                        keys.append(key)
                if not keys:continue
                if len(queue)>=self.capacity:
                    _,lost=queue.popleft()
                    stats["overflow"]+=len(lost)
                queue.append((frame,frozenset(keys)))
                stats["preserved"]+=len(keys)

    def take(self, now, floor=0, opportunity=False):
        """Prefer oldest still-executable event; never manufacture freshness."""
        with self.lock:
            queue=self.opportunity_queue if opportunity else self.queue
            stats=self.opportunity_stats if opportunity else self.stats
            while queue:
                frame, keys=queue.popleft()
                markets,books,at=frame
                if at<floor:
                    stats["pre_activation"]+=len(keys)
                    continue
                good=[(c,b,f) for c,b,f in markets if c.start<=now<c.end and b.fresh(now)]
                alive={(c.slug,f.get("minute"),b.exchange_ts) for c,b,f in good}&keys
                stats["expired"]+=len(keys-alive)
                if not alive:continue
                stats["delivered"]+=len(alive)
                return (good,{c.slug:b for c,b,f in good},at)
            if self.latest is not None and self.latest[2]>=floor:
                return self.latest
            return None

    def has_copy(self,now,floor,strategy):
        with self.lock:
            return any(entry.strategy==strategy and at>=floor and entry.decision_at>=floor and
                       entry.market_slug in books and books[entry.market_slug].fresh(now) and now<entry.model_position["contract"]["end"]
                       for (_,books,at),entry in self.copy_queue)

    def take_copy(self,now,floor,strategy):
        with self.lock:
            while self.copy_queue:
                frame,entry=self.copy_queue.popleft()
                markets,books,at=frame
                b=books.get(entry.market_slug)
                if entry.strategy!=strategy or at<floor or entry.decision_at<floor or not b or not b.fresh(now) or now>=entry.model_position["contract"]["end"]:continue
                return frame,entry
            return None

    def diagnostics(self):
        with self.lock:return {**self.stats,"backlog":len(self.queue),"opportunity":{**self.opportunity_stats,"backlog":len(self.opportunity_queue)}}

