import unittest
from horizon.momentum_forward import entry_fill,sell_fill,stop_floor,signal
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
    def test_partial_exit(self):
        net,gross,fee,remaining=sell_fill([(.55,5)],20)
        self.assertEqual(remaining,15);self.assertLess(net,gross)
    def test_no_future_signal(self):
        s=[(i,50000+i) for i in range(79,100)]+[(100.1,49000)]
        d,reason=signal(s,100)
        self.assertIsNone(reason);self.assertEqual(d["side"],"Up")
    def test_gap(self):
        self.assertEqual(signal([(79,50000),(99,50100)],100)[1],"spot_gap")
if __name__=="__main__":unittest.main()
