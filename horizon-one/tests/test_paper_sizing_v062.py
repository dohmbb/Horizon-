import unittest
from horizon.model import entry_analysis, exit_decision, feature_vector, sweep, PAPER_EXPOSURE_CAP
from horizon.feeds import Book, Contract

class PaperSizing(unittest.TestCase):
    def setUp(self):
        self.book=Book([(.49,10000)],[(.50,10000)],1800000000,.1)
    def candidate(self,p,cash=1000,margin=.035):
        e,d=entry_analysis(dict(p_up=p,margin=margin),self.book,cash,1000)
        return e,d["UP"]
    def test_dynamic_sizing_and_cap(self):
        weak,wd=self.candidate(.57)
        strong,sd=self.candidate(.8)
        self.assertIsNotNone(weak)
        self.assertIsNotNone(strong)
        self.assertGreater(sd["budget"],wd["budget"])
        self.assertEqual(sd["budget"],1000*PAPER_EXPOSURE_CAP)
        n,g,f=sweep(self.book.asks,strong[2])
        self.assertLessEqual(g+f,40)
        self.assertGreater(g+f,35)
    def test_no_forced_entry(self):
        e,d=self.candidate(.55)
        self.assertIsNone(e)
        self.assertEqual(d["reason"],"Insufficient fee-adjusted edge")
    def test_uncertainty_rejects_marginal_signal(self):
        self.assertIsNotNone(self.candidate(.57)[0])
        self.assertIsNone(self.candidate(.57,margin=.06)[0])
    def test_cash_cap(self):
        e,d=self.candidate(.8,cash=7)
        self.assertEqual(d["budget"],7)
        _,g,f=sweep(self.book.asks,e[2])
        self.assertLessEqual(g+f,7)
    def test_no_sale_from_old_haircut_alone(self):
        f=dict(p_up=.54,margin=.035,exit_margin=.055,tau=300)
        p=dict(side="UP",qty=10)
        # Net bid after fees = .473, below both continuation bounds.
        b=Book([(.51,10000)],[(.52,10000)],1800000000,.1)
        # Net .493: old haircut triggered an exit; fair continuation does not.
        self.assertIsNone(exit_decision(f,b,p,1800000000)[0])
    def test_feature_haircut_increases_with_uncertainty(self):
        t=1800000000.
        c=Contract("btc-updown-1h-test",t-100,t+3500,50000,True)
        history=[(t-3*i,50000+i*.1) for i in range(50,0,-1)]
        def feat(disagreement):
            books={"Coinbase":Book([(49999,10)],[(50001,10)],t,.1),
                   "Kraken":Book([(49999+disagreement,10)],[(50001+disagreement,10)],t,.1),
                   "Polymarket US":self.book}
            return feature_vector(history,books,c,t)
        narrow,wide=feat(0),feat(50)
        self.assertAlmostEqual(narrow["margin"],.018+(.025 if narrow["regime"]=="high volatility" else 0))
        self.assertGreater(wide["margin"],narrow["margin"])
        self.assertGreater(wide["exit_advantage"],narrow["exit_advantage"])



