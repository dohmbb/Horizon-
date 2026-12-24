import tempfile,unittest
from horizon.live_events import DecisionInbox
from horizon.live_worker import Runner
from horizon.live_control import Control
from horizon.feeds import Book
from test_live_worker import FakeVenue,SECRET,copies_for
from horizon import luxury as core
from test_live_intents import fixture
from horizon.live_intents import SETTLEMENT_MODELS

def later(frame, delta=.15):
    markets,books,t=frame
    c,b,f=markets[0]
    q=Book(b.bids,b.asks,t+delta,0,t+delta)
    return [(c,q,{**f})],{c.slug:q},t+delta

class InboxTests(unittest.TestCase):
    def test_preserve_first_event_when_newer_book_arrives(self):
        frame=next(fixture("Consensus Ultra","UP"))
        x=DecisionInbox();x.offer(*frame);x.offer(*later(frame))
        got=x.take(frame[2]+.2)
        self.assertEqual(got[0][0][1].exchange_ts,frame[2])
        self.assertEqual(x.diagnostics()["delivered"],1)
    def test_expired_event_never_replayed(self):
        frame=next(fixture("Consensus Ultra","UP"))
        x=DecisionInbox();x.offer(*frame)
        self.assertFalse(any(b.fresh(frame[2]+9) for c,b,f in (x.take(frame[2]+9) or ([],{},0))[0]))
        self.assertEqual(x.diagnostics()["expired"],1)
    def test_pre_activation_event_never_replayed(self):
        frame=next(fixture("Consensus Ultra","UP"))
        x=DecisionInbox();x.offer(*frame)
        self.assertIsNone(x.take(frame[2]+.2,floor=frame[2]+.1))
        self.assertEqual(x.diagnostics()["pre_activation"],1)
    def test_duplicate_and_overflow_counted(self):
        first,second=list(fixture("Consensus Ultra","UP"))
        x=DecisionInbox(capacity=1)
        x.offer(*first);x.offer(*first);x.offer(*second)
        self.assertEqual(x.diagnostics()["preserved"],2)
        self.assertEqual(x.diagnostics()["overflow"],1)
        self.assertEqual(x.diagnostics()["backlog"],1)
    def test_actual_worker_preserves_signal_and_confirmation_during_snapshot(self):
        # All six minute-based strategies, two directions and real worker path.
        for name in SETTLEMENT_MODELS:
            if name=="Ultra Opportunity":continue
            for side in ("UP","DOWN"):
                with self.subTest(name=name,side=side), tempfile.TemporaryDirectory() as d:
                    first,second=list(fixture(name,side));clock=[first[2]]
                    ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
                    class BurstVenue(FakeVenue):
                        hook=None
                        def snapshot(self):
                            if self.hook:
                                hook,self.hook=self.hook,None;hook()
                            return super().snapshot()
                    venue=BurstVenue()
                    runner=Runner(ctrl,venue,clock=lambda:clock[0]);runner.initialize()
                    runner.step([],{},clock[0]);ctrl.select(name,SECRET,True)
                    paper=core.new_account()
                    for frame in (first,second):
                        clock[0]=frame[2]
                        runner.transaction(lambda s,_:s.update(heartbeat=clock[0]))
                        runner.offer(*frame,copies_for(paper,name,frame))
                        def burst():
                            new=later(frame);clock[0]=new[2];runner.offer(*new)
                        venue.hook=burst
                        runner.step(*frame)
                    self.assertEqual(len(venue.orders),1)
                    self.assertEqual(venue.orders[0].side,side)
                    self.assertEqual(runner.inbox.diagnostics()["delivered"],2)


    def test_opportunity_preserves_non_boundary_eligible_quote(self):
        for side in ("UP","DOWN"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as d:
                frame=next(fixture("Ultra Opportunity",side))
                frame[0][0][2]["minute_event"]=frame[2]-10
                clock=[frame[2]]
                ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
                venue=FakeVenue()
                runner=Runner(ctrl,venue,clock=lambda:clock[0]);runner.initialize()
                runner.step([],{},clock[0]);ctrl.select("Ultra Opportunity",SECRET,True)
                paper=core.new_account()
                runner.offer(*frame,copies_for(paper,"Ultra Opportunity",frame));runner.offer(*later(frame))
                clock[0]+=.15
                runner.step(*later(frame))
                self.assertEqual(len(venue.orders),1)
                self.assertEqual(venue.orders[0].side,side)
                self.assertEqual(runner.inbox.diagnostics()["opportunity"]["delivered"],1)
                history=runner.transaction(lambda s,_:s["decision_audit"])
                self.assertEqual(history[-1]["reason"],"Venue confirmed full fill")
                self.assertTrue(all("qty" not in row and "cash" not in row for row in history))
