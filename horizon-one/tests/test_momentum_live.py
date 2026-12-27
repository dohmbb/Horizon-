import unittest
from horizon.momentum_live import buy_order,sell_order,Order
class LivePlannerTests(unittest.TestCase):
    def test_buy_quantity_and_price_cap(self):
        for p,qty in [(.50,20),(.51,19),(.52,19),(.55,18)]:
            i=buy_order([(p,100)],"test","Up",True)
            self.assertEqual(i.qty,qty)
            self.assertLessEqual(i.qty*i.limit,10.000001)
            self.assertTrue(i.yes_side)
        self.assertIsNone(buy_order([(.56,100)],"test","Up",True))
        self.assertIsNone(buy_order([(.55,1)],"test","Up",True))
    def test_sell_only_actual_inventory(self):
        p=dict(slug="test",side="DOWN",long_up=True,qty=18)
        i=sell_order([(.45,3),(.44,6)],p)
        self.assertEqual(i.qty,9);self.assertEqual(i.action,"SELL")
        self.assertFalse(i.yes_side)
        self.assertEqual(i.limit,.44)
    def test_side_orientation(self):
        self.assertTrue(Order("s","DOWN",False,18,.55,"BUY").yes_side)
        self.assertFalse(Order("s","UP",False,18,.55,"BUY").yes_side)
if __name__=="__main__":unittest.main()
