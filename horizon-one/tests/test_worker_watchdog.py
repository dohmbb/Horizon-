import unittest
from horizon.app import WorkerWatchdog,wait_for_tick,worker_health
from horizon.engine import WORKER_VERSION

class WatchdogTest(unittest.TestCase):
    def test_progress_prevents_restart_and_stall_requests_restart(self):
        now=[100.]
        exits=[]
        w=WorkerWatchdog(timeout=20,clock=lambda:now[0],terminate=exits.append,start=False)
        now[0]=115.
        self.assertTrue(w.check())
        w.progress()
        now[0]=134.
        self.assertTrue(w.check())
        now[0]=135.
        self.assertFalse(w.check())
        self.assertEqual(exits,[1])


class LongPollTest(unittest.TestCase):
    class Stub:
        tick=100
        def state(self):return {"last_tick":self.tick}
    def test_returns_on_next_committed_tick(self):
        store=self.Stub()
        clock=[0.]
        def sleep(seconds):
            clock[0]+=seconds
            if clock[0]>=1.5:store.tick=101
        wait_for_tick(store,100,clock=lambda:clock[0],sleep=sleep)
        self.assertEqual(clock[0],1.5)
    def test_exits_on_timeout_without_faking_tick(self):
        store=self.Stub()
        clock=[0.]
        def sleep(seconds):clock[0]+=seconds
        wait_for_tick(store,100,timeout=2,clock=lambda:clock[0],sleep=sleep)
        self.assertEqual(clock[0],2)
        self.assertEqual(store.tick,100)
    def test_health_discloses_stale_and_old_worker(self):
        self.assertEqual(worker_health({"last_tick":100,"worker_version":WORKER_VERSION},103)["status"],"ok")
        self.assertEqual(worker_health({"last_tick":100,"worker_version":WORKER_VERSION},113)["status"],"degraded")
        self.assertEqual(worker_health({"last_tick":100,"worker_version":"old"},103)["status"],"degraded")

