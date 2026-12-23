import unittest
from horizon.model import entry_analysis,exit_analysis,sweep

from horizon.feeds import Book

class HoldPolicy(unittest.TestCase):
    t=1800000000.
    def book(self,bid,ask):
        return Book([(bid,10000)],[(ask,10000)],self.t,.1)
    def position(self,age=180,side="UP"):
        return dict(side=side,qty=100,cost=45.,opened=self.t-age,
                    entry_probability=.65,entry_market_probability=.45)
    def decision(self,p,bid,ask,market=None,age=180,side="UP",tau=900):
        return exit_analysis(dict(p_up=p,market=market if market is not None else (bid+ask)/2,
                                  exit_advantage=.015,tau=tau),
                             self.book(bid,ask),self.position(age,side),self.t)
    def test_research_entry_accepts_modest_real_edge_not_forced(self):
        b=self.book(.49,.50)
        self.assertIsNotNone(entry_analysis(dict(p_up=.55,margin=.018),b,1000,1000)[0])
        self.assertIsNone(entry_analysis(dict(p_up=.53,margin=.018),b,1000,1000)[0])
        self.assertIsNone(entry_analysis(dict(p_up=.55,margin=.043),b,1000,1000)[0])
    def test_hold_small_profit_and_temporary_loss(self):
        self.assertIsNone(self.decision(.60,.48,.49)[0])
        self.assertIsNone(self.decision(.62,.38,.39)[0])
    def test_hold_meaningful_profit_if_continuation_better(self):
        self.assertIsNone(self.decision(.85,.70,.71)[0])
    def test_take_meaningful_liquidation_advantage(self):
        n,reason,threshold,d=self.decision(.60,.72,.73)
        self.assertEqual(n,100)
        self.assertGreater(d["net_liquidation"],threshold)
        self.assertIn("material",reason)
    def test_short_hold_not_forced_if_very_large_edge(self):
        self.assertIsNone(self.decision(.60,.64,.65,age=30)[0])
        self.assertEqual(self.decision(.60,.76,.77,age=30)[0],100)
    def test_corroborated_reversal_but_no_red_only_stop(self):
        n,reason,threshold,d=self.decision(.30,.32,.33,market=.325,age=30)
        self.assertEqual(n,100)
        self.assertTrue(d["thesis_invalidated"])
        self.assertIn("deterioration",reason)
        self.assertIsNone(self.decision(.60,.32,.33,market=.325,age=30)[0])
        self.assertEqual(self.decision(.30,.20,.21,market=.205,age=30)[0],100)
    def test_symmetry_down(self):
        self.assertIsNone(self.decision(.15,.29,.30,side="DOWN")[0])
        self.assertEqual(self.decision(.40,.27,.28,side="DOWN")[0],100)
    def test_final_minute_fallback_can_exit(self):
        self.assertIsNone(self.decision(.95,.88,.89,tau=30)[0])
        # Deliberately divergent executable book and last-confidence model.
        self.assertEqual(self.decision(.50,.88,.89,tau=30)[0],100)

if __name__=="__main__": unittest.main()

class EngineHoldRegression(unittest.TestCase):
    def test_hold_then_revalidated_profitable_sale(self):
        import tempfile,os
        from unittest.mock import patch
        from horizon.engine import Engine
        from horizon.feeds import Contract
        t=1800000000.
        c=Contract("btc-updown-1h-test",t-100,t+3500,50000.,True)
        def books(ts,bid,ask):
            return {"Coinbase":Book([(50020,5)],[(50022,5)],ts,.1),
                    "Kraken":Book([(50021,5)],[(50023,5)],ts,.1),
                    "Polymarket US":Book([(bid,1000)],[(ask,1000)],ts,.1,ts,"stream")}
        def feat(p,mid):
            return dict(p_up=p,margin=.018,exit_advantage=.015,spot=50021.,
                        disagreement=.00002,raw=p,market=mid,regime="normal",tau=3500)
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"paper.db"))
            with patch("horizon.engine.feature_vector",return_value=feat(.70,.395)):
                e.step(t,c,books(t,.39,.40))
                e.step(t+3,c,books(t+3,.39,.40))
            self.assertIsNotNone(e.state()["position"])
            with patch("horizon.engine.feature_vector",return_value=feat(.65,.455)):
                e.step(t+36,c,books(t+36,.45,.46))
            self.assertIsNone(e.state()["pending"])
            with patch("horizon.engine.feature_vector",return_value=feat(.62,.745)):
                e.step(t+180,c,books(t+180,.74,.75))
                self.assertEqual(e.state()["pending"]["action"],"SELL")
                e.step(t+183,c,books(t+183,.74,.75))
            self.assertIsNone(e.state()["position"])
            self.assertGreater(e.state()["cash"],1000)
            self.assertEqual(e.dashboard()["order_outcomes"],{"INTENT":2,"FILLED":2})
            e.db.close()



class FinalMinuteSettlementGuard(unittest.TestCase):
    t=1800000000.
    def evaluate(self,side="UP",p=.98,market=.885,bid=.78,ask=.99,tau=12,peak=.98):
        position=dict(side=side,qty=100,cost=45,opened=self.t-200,peak_net=peak,
                      entry_probability=.65,entry_market_probability=.45)
        if side=="DOWN":
            p,market,bid,ask=1-p,1-market,round(1-ask,8),round(1-bid,8)
        book=Book([(bid,10000)],[(ask,10000)],self.t,.1)
        return exit_analysis(dict(p_up=p,market=market,tau=tau,contract_seconds=900,exit_advantage=.015),book,position,self.t)

    def test_trailing_override_cannot_sell_high_confidence_final_minute(self):
        for side in ("UP","DOWN"):
            n,reason,required,d=self.evaluate(side)
            self.assertIsNone(n)
            self.assertTrue(d["trailing_triggered"])
            self.assertFalse(d["profit_trailing"])
            self.assertTrue(d["late_settlement_guard"])
            self.assertGreater(d["hold_expected_value"],d["net_exit_value"])
            self.assertIn("settlement advantage",reason)

    def test_eight_dollar_max_profit_far_smaller_cashout(self):
        # Synthetic eight-contract scenario: at 64c bid, fee-adjusted sale
        # profit is about $1.30, while a correct official outcome pays $8.
        b=Book([(.64,10000)],[(.98,10000)],self.t,.1)
        pos=dict(side="UP",qty=8,cost=3.70,opened=self.t-150,peak_net=.98,
                 entry_probability=.65,entry_market_probability=.45)
        n,why,_,d=exit_analysis(dict(p_up=.94,market=.81,tau=5,exit_advantage=.015),b,pos,self.t)
        self.assertIsNone(n)
        self.assertTrue(d["trailing_triggered"])
        self.assertTrue(d["late_settlement_guard"])
        self.assertAlmostEqual(d["net_exit_value"]-pos["cost"],1.29,places=1)
        self.assertEqual(d["maximum_settlement_payout"],8)

    def test_real_liquidation_advantage_still_exits(self):
        n,reason,_,d=self.evaluate(p=.82,market=.96,bid=.95,ask=.97,tau=10)
        self.assertEqual(n,100)
        self.assertFalse(d["late_settlement_guard"])

    def test_trailing_remains_available_if_market_no_longer_confirms(self):
        n,reason,_,d=self.evaluate(p=.95,market=.69,bid=.66,ask=.72,tau=10)
        self.assertEqual(n,100)
        self.assertTrue(d["profit_trailing"])
        self.assertFalse(d["late_settlement_guard"])

    def test_outside_final_minute_existing_peak_protection_remains(self):
        n,reason,_,d=self.evaluate(tau=181)
        self.assertEqual(n,100)
        self.assertTrue(d["profit_trailing"])


    def test_observed_eight_contract_late_sale_is_protected_when_forecasts_confirm(self):
        # Actual ledger: cost 4.88 + .13, gross sale 6.72 less .07.
        # Market ask, probability and prior peak are illustrative because the
        # public ledger does not expose the historical decision features.
        pos=dict(side="UP",qty=8,cost=5.01,opened=self.t-299,peak_net=.98,
                 entry_probability=.75,entry_market_probability=.62)
        b=Book([(.84,10000)],[(.96,10000)],self.t,.1)
        n,why,_,d=exit_analysis(dict(p_up=.96,market=.90,tau=149.365,
                                     contract_seconds=900,exit_advantage=.015),b,pos,self.t)
        self.assertIsNone(n)
        self.assertTrue(d["trailing_triggered"])
        self.assertTrue(d["late_settlement_guard"])
        self.assertAlmostEqual(d["net_exit_value"]-pos["cost"],1.64,places=2)
        self.assertAlmostEqual(8-pos["cost"],2.99,places=2)

    def test_pending_exit_is_revalidated_and_settlement_preserved(self):
        from unittest.mock import patch
        import tempfile,os
        from horizon.engine import Engine,VERSION
        from horizon.feeds import Contract
        t=self.t
        c=Contract("15m-test",t-751,t+149,50000.,True)
        with tempfile.TemporaryDirectory() as root:
            e=Engine(os.path.join(root,"test.db"))
            s=e.state()
            s.update(cash=994.99,position=dict(slug=c.slug,side="UP",qty=8,cost=5.01,
                opened=t-299,peak_net=.98,entry_probability=.75,entry_market_probability=.62),
                pending=dict(version=VERSION,action="SELL",slug=c.slug,side="UP",qty=8,
                    ts=t-1,book_ts=t-1,exchange_ts=t-1,limit=.70))
            e.save(s);e.db.commit()
            books={"Coinbase":Book([(50020,5)],[(50022,5)],t,.1),
                   "Kraken":Book([(50021,5)],[(50023,5)],t,.1),
                   "Polymarket US":Book([(.84,10000)],[(.96,10000)],t,.1,t,"stream")}
            f=dict(p_up=.96,raw=.96,market=.90,margin=.018,tau=149,spot=50021.,
                   contract_seconds=900,regime="normal",exit_advantage=.015,disagreement=.00002)
            with patch("horizon.engine.feature_vector",return_value=f):
                e.step(t,c,books)
            self.assertIsNone(e.state()["pending"])
            self.assertIsNotNone(e.state()["position"])
            self.assertEqual(e.dashboard()["order_outcomes"],{"CANCEL":1})
            e.record_settlement(c,1,c.end+1)
            self.assertIsNone(e.state()["position"])
            self.assertAlmostEqual(e.state()["cash"],1002.99,places=2)
            self.assertEqual(e.dashboard()["trades"][0]["action"],"SETTLE")
            e.db.close()

