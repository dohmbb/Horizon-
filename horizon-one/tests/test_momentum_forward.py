import unittest
from horizon.momentum_forward import entry_fill,sell_fill,stop_floor,signal,confirm_entry,reassess_entry
class MomentumTest(unittest.TestCase):
    def test_ladder(self):
        for peak,expected in [(0,-1.5),(.99,-1.5),(1,.5),(1.49,.5),(1.5,1),(2,1.5),(2.9,2)]:
            self.assertEqual(stop_floor(peak),expected)
    def test_entry_depth_limit(self):
        self.assertIsNone(entry_fill([(.52,1),(.66,100)]))
        self.assertIsNotNone(entry_fill([(.56,100)]))
        self.assertIsNotNone(entry_fill([(.65,15)]))
        self.assertIsNone(entry_fill([(.6501,100)]))
        q,c,f=entry_fill([(.52,100)])
        self.assertEqual(q,19);self.assertLessEqual(c,10);self.assertGreater(f,0)
        self.assertIsNotNone(entry_fill([(.49,100)]))
        self.assertIsNotNone(entry_fill([(.40,100)]))
        for asks in [[(.07,1000)],[(.399,100)],[(.07,1),(.50,100)],[(.50,100),(.07,1)]]:
            self.assertIsNone(entry_fill(asks))
        q,c,f=entry_fill([(.40,100)])
        self.assertEqual(q,25);self.assertAlmostEqual(c,10.)
        for cents in range(40,66):
            q,c,f=entry_fill([(cents/100,1000)])
            self.assertGreaterEqual(c,9.35-1e-9)
            self.assertLessEqual(c,10.000001)
        self.assertIsNone(entry_fill([(.40,11),(.65,100)])) # inadequate displayed notional
    def test_partial_exit(self):
        net,gross,fee,remaining=sell_fill([(.55,5)],20)
        self.assertEqual(remaining,15);self.assertLess(net,gross)
    def test_no_future_signal(self):
        s=[(i,50000+i) for i in range(79,100)]+[(100.1,49000)]
        d,reason=signal(s,100)
        self.assertIsNone(reason);self.assertEqual(d["side"],"Up")
    def test_rollover_relaxed_consistency_in_both_directions(self):
        # 20-second choppy move: net 10, path 82; valid under 10%, not 50%.
        p=[50000]+[50004 if i%2 else 50000 for i in range(1,20)]+[50010]
        for values,side in [(p,"Up"),([100000-v for v in p],"Down")]:
            d,reason=signal(list(zip(range(80,101),values)),100)
            self.assertIsNone(reason)
            self.assertGreaterEqual(d["efficiency"],.10)
            self.assertLess(d["efficiency"],.50)
            self.assertEqual(d["side"],side)
    def test_noise_filters_still_apply(self):
        p=[50000]+[50020 if i%2 else 50000 for i in range(1,20)]+[50010]
        d,reason=signal(list(zip(range(80,101),p)),100)
        self.assertEqual(reason,"no_momentum")
        self.assertEqual(d["rejected_gate"],"minimum_path_efficiency")
        d,reason=signal([(i,50000+(i-80)*.1) for i in range(80,101)],100)
        self.assertEqual(reason,"no_momentum")
        self.assertEqual(d["rejected_gate"],"minimum_move_bps")
    def test_last_moment_confirmation(self):
        samples=[(98.8,50000),(99.4,50001),(99.9,50002),(100.1,50003),(100.2,50004)]
        self.assertIsNone(confirm_entry(samples,100,100.2,"Up")[1])
        self.assertEqual(confirm_entry(samples,100,100.2,"Down")[1],"momentum_reversed")
        # A final reversal arriving between decision and submission cancels the order.
        samples.append((100.3,49998))
        self.assertEqual(confirm_entry(samples,100,100.3,"Up")[1],"momentum_reversed")
        self.assertIsNone(confirm_entry(samples,100,100.2,"Up")[1]) # no future tick
        self.assertEqual(confirm_entry(samples,100,102.0,"Up")[1],"spot_confirmation_unavailable")
        self.assertEqual(confirm_entry(samples[:3],100,100.05,"Up")[1],"spot_confirmation_unavailable")
    def test_down_confirmation(self):
        samples=[(98.8,50004),(99.4,50003),(99.9,50002),(100.1,50001),(100.2,50000)]
        self.assertIsNone(confirm_entry(samples,100,100.2,"Down")[1])
        self.assertEqual(confirm_entry(samples,100,100.2,"Up")[1],"momentum_reversed")
    def test_reassess_confirmed_reversal_within_deadline(self):
        samples=[(98.8,50000),(99.4,50001),(99.9,50002),(100.1,50003),(100.2,50004),(100.3,49998)]
        self.assertEqual(reassess_entry(samples,100,100.2,"Up")[0],"Up")
        self.assertEqual(reassess_entry(samples,100,100.3,"Up")[0],"Down")
        self.assertIsNone(reassess_entry(samples,100,100.3,"Up")[2])
        self.assertEqual(reassess_entry(samples,100,103.01,"Up")[2],"opening_deadline_expired")
    def test_reassess_disagreement_does_not_flip(self):
        samples=[(98.8,50000),(99.4,50003),(99.9,50005),(100.1,50004)]
        # short up, rollover down: neither side is fully confirmed.
        self.assertEqual(reassess_entry(samples,100,100.1,"Up")[2],"momentum_reversed")
    def test_gap(self):
        self.assertEqual(signal([(79,50000),(99,50100)],100)[1],"spot_gap")
if __name__=="__main__":unittest.main()
