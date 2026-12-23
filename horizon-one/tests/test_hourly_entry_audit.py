import os,tempfile,unittest
from unittest.mock import patch
from horizon.engine import Engine
from horizon.feeds import Book,Contract
from horizon.model import affordable_buy,entry_analysis
from test_multihorizon_v0611 import T,books

class HourlyEntryAudit(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.e=Engine(os.path.join(self.tmp.name,'db'),market_duration=3600)
        self.c=Contract('hour',T-100,T+3500,50000,True)
    def tearDown(self):
        self.e.db.close();self.tmp.cleanup()
    def features(self,side,p):
        raw=p if side=='UP' else 1-p
        return dict(p_up=raw,raw=raw,market=.40 if side=='UP' else .60,margin=.018,spot=50000,contract_seconds=3600,tau=3400,regime='normal')
    def tick(self,t,side='UP',p=.56,stale=False):
        b=books(t,50000,.39,.41)
        if side=='DOWN':b['Polymarket US']=b['Polymarket US'].opposite()
        if stale:b['Polymarket US'].exchange_ts=t-20
        with patch('horizon.engine.feature_vector',return_value=self.features(side,p)):
            self.e.step(t,self.c,b)
    def test_confirmed_entry_fills_when_edge_softens_but_still_qualifies(self):
        for side in ('UP','DOWN'):
            # Different windows/ledgers: no interaction between directions.
            if side=='DOWN':
                self.e.db.close();self.e=Engine(os.path.join(self.tmp.name,'down'),market_duration=3600)
            for offset in (0,3,6,9):self.tick(T+offset,side)
            self.assertEqual(self.e.state()['pending']['side'],side)
            self.tick(T+12,side,p=.50)
            self.assertEqual(self.e.state()['position']['side'],side)
            self.assertEqual(self.e.dashboard()['order_outcomes'],{'INTENT':1,'PARTIAL':1})
    def test_stale_observation_never_fills_and_breaks_confirmation(self):
        for offset in (0,3,6,9):self.tick(T+offset)
        self.assertIsNotNone(self.e.state()['pending'])
        self.tick(T+12,stale=True)
        self.assertIsNone(self.e.state()['position'])
        self.tick(T+15)
        self.assertIsNone(self.e.state()['position'])
        # Wait for a new sustained signal, then execute again on a later book.
        for offset in (18,21,24,27,30):self.tick(T+offset)
        self.assertIsNotNone(self.e.state()['position'])
    def test_one_contract_at_exact_rounded_cost_not_discarded(self):
        b=Book([(.39,100)],[(.40,100)],T,.1,T)
        e,d=entry_analysis(self.features('UP',.80),b,.42,1000)
        self.assertEqual(e[2],1)
        self.assertEqual(d['UP']['budget'],.42)
    def test_smaller_fill_respects_original_and_current_all_in_limit(self):
        # At the old limit both levels fit. Under the new limit, the
        # expensive level must not cancel the executable cheaper prefix.
        n,g,f,legs=affordable_buy([(.40,40),(.48,40)],20,20.,.51,.01,limit=.45)
        self.assertEqual(n,10)
        self.assertAlmostEqual(g+f,4.17)
        self.assertTrue(all(leg['price']<=.45 for leg in legs))
        self.assertEqual(affordable_buy([(.46,40)],10,10.,.60,.01,limit=.45)[0],0)
    def test_reversal_and_entry_confirmation_run_concurrently(self):
        state=self.e.state()
        state['exit_memory']={'UP':dict(side='UP',ts=T-60,probability=.65,raw=.65,market=.65,net_sale=.70)}
        for offset in range(0,28,3):
            f=self.features('DOWN',.70)
            b=books(T+offset,50000,.39,.41)['Polymarket US'].opposite()
            candidate,reason=self.e.coherent_entry(state,T+offset,self.c,f,b)
            if offset<25:self.assertIsNone(candidate)
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate[1],'DOWN')
        self.assertGreaterEqual(f['entry_confirmation_seconds'],25)

