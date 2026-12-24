import tempfile,unittest,time,threading
from horizon.live_worker import Runner
from horizon.live_control import Control,ControlError
from horizon.live_execution import terminal
from test_live_intents import fixture

SECRET="unit-test-only-owner"
class FakeVenue:
    def __init__(self,mode="full"):
        self.mode=mode;self.orders=[];self.positions={};self.cash=1000.
    def snapshot(self):return self.cash,dict(self.positions),[]
    def submit(self,i):
        self.orders.append(i)
        if self.mode=="timeout":raise TimeoutError()
        return {"id":"fake-id"}
    def order(self,oid):
        i=self.orders[-1];q=i.qty if self.mode=="full" else i.qty//2 if self.mode=="partial" else 0
        p=i.limit
        self.positions={i.market_slug:q*(1 if i.yes_side else -1)} if q else {}
        return {"id":oid,"marketSlug":i.market_slug,"state":"ORDER_STATE_FILLED" if q==i.qty else "ORDER_STATE_CANCELED","cumQuantity":q,"avgPx":{"value":p if i.yes_side else 1-p},"commissionNotionalTotalCollected":{"value":.01 if q else 0}}

class RunnerTests(unittest.TestCase):
    def exercise(self,name,side,mode="full"):
        with tempfile.TemporaryDirectory() as d:
            clock=[0.]
            ctrl=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            venue=FakeVenue(mode);r=Runner(ctrl,venue,clock=lambda:clock[0]);r.initialize()
            samples=list(fixture(name,side));clock[0]=samples[0][2]
            r.step(*samples[0]);self.assertTrue(ctrl.read()["execution_available"]);self.assertFalse(ctrl.read()["enabled"])
            self.assertFalse(venue.orders)
            ctrl.select(name,SECRET,True)
            for sample in samples:
                clock[0]=sample[2];r.transaction(lambda s,_:s.update(heartbeat=clock[0]));r.step(*sample)
            self.assertEqual(len(venue.orders),1)
            i=venue.orders[0];self.assertEqual(i.side,side);self.assertEqual(i.strategy,name);self.assertLessEqual(i.qty*i.limit,100.)
            state=r.transaction(lambda s,_:s)
            if mode=="timeout":
                self.assertTrue(state["unresolved"]);self.assertFalse(ctrl.read()["enabled"])
                second=Runner(ctrl,venue,clock=lambda:clock[0]);second.initialize();second.step(*samples[-1])
                self.assertEqual(len(venue.orders),1);self.assertTrue(ctrl.read()["unresolved"])
                with self.assertRaises(ControlError):ctrl.select(name,SECRET,True)
                return
            self.assertIsNone(state["unresolved"])
            expected=i.qty if mode=="full" else i.qty//2 if mode=="partial" else 0
            self.assertEqual(sum(p["qty"] for p in state["accounts"][name]["positions"]),expected)
            ctrl.select("Consensus Scaled" if name!="Consensus Scaled" else "Dislocation",SECRET,False)
            self.assertFalse(ctrl.read()["enabled"])
            self.assertEqual(len(venue.orders),1)
    def test_each_model_both_directions(self):
        from horizon.live_intents import SELECTABLE
        for name in SELECTABLE:
            for side in ("UP","DOWN"):
                with self.subTest(name=name,side=side):self.exercise(name,side)
    def test_partial_zero_and_ambiguous(self):
        for mode in ("partial","zero","timeout"):
            with self.subTest(mode=mode):self.exercise("Consensus Scaled","UP",mode)
    def test_interlock(self):
        with tempfile.TemporaryDirectory() as d:
            c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET})
            r=Runner(c,FakeVenue());r.initialize();r.step([],{},0)
            with self.assertRaises(ControlError):c.select("Dislocation",SECRET,True)
            self.assertFalse(c.read()["execution_available"])


class WorkerRecoveryTests(unittest.TestCase):
    def test_startup_retry_and_off_ticks_reuse_connection(self):
        with tempfile.TemporaryDirectory() as d:
            env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"}
            class FlakyControl(Control):
                calls=0
                def connect(self):
                    self.calls+=1
                    if self.calls==1:raise OSError("temporary startup fault")
                    return super().connect()
            c=FlakyControl(d+"/db",env=env);r=Runner(c,FakeVenue())
            try:
                r.start()
                observer=Control(d+"/db",env=env)
                until=time.monotonic()+5
                while time.monotonic()<until and not observer.read()["execution_available"]:time.sleep(.05)
                self.assertTrue(observer.read()["execution_available"])
                self.assertFalse(observer.read()["enabled"])
                for _ in range(80):r.offer([],{},time.time());time.sleep(.005)
                self.assertEqual(c.calls,2)
                self.assertFalse(r.venue.orders)
            finally:r.shutdown()
    def test_stale_armed_worker_disarms_before_evaluating_entries(self):
        with tempfile.TemporaryDirectory() as d:
            clock=[100.]
            c=Control(d+"/db",env={"LIVE_RUNNER_PASSCODE":SECRET,"POLYMARKET_LIVE_TRADING":"1"},clock=lambda:clock[0])
            r=Runner(c,FakeVenue(),clock=lambda:clock[0]);r.initialize();r.step([],{},100)
            c.select("Dislocation",SECRET,True)
            clock[0]=116.;r.step([],{},116)
            self.assertFalse(c.read()["enabled"]);self.assertFalse(r.venue.orders)

