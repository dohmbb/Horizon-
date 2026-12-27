import unittest
from horizon.momentum_live import buy_order,sell_order,Order
class LivePlannerTests(unittest.TestCase):
    def test_buy_quantity_and_price_cap(self):
        for p,qty in [(.40,25),(.49,20),(.50,20),(.51,19),(.52,19),(.55,18),(.56,17),(.65,15)]:
            i=buy_order([(p,100)],"test","Up",True)
            self.assertEqual(i.qty,qty)
            self.assertLessEqual(i.qty*i.limit,10.000001)
            self.assertTrue(i.yes_side)
        self.assertIsNone(buy_order([(.66,100)],"test","Up",True))
        self.assertIsNotNone(buy_order([(.65,15)],"test","Up",True))
        self.assertEqual(buy_order([(.6499,100)],"test","Up",True).limit,.65)
        self.assertIsNone(buy_order([(.55,1)],"test","Up",True))
    def test_paper_live_entry_parity(self):
        from horizon.momentum_forward import entry_fill
        for asks in [[(.35,100)],[(.49,1),(.61,25)],[(.65,15)],[(.66,100)],[(.52,1)]]:
            paper=entry_fill(asks);live=buy_order(asks,"test","Down",True)
            self.assertEqual(paper is None,live is None)
            if live:self.assertEqual(paper[0],live.qty);self.assertLessEqual(live.limit,.65)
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
