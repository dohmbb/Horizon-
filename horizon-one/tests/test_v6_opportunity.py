import tempfile,os,unittest,json
from horizon.v6_opportunity import groups,contextual,learn,pooled_swings,swing_keys
from horizon.v6_engine import EngineV6
from test_v6 import forced,inp,T
from horizon.feeds import Contract

class Opportunity(unittest.TestCase):
    def test_equal_contract_weight(self):
        f=dict(market=.5,tau=1800,experts={'diffusion':.6})
        a=groups([('one',f,1)]*100+[('two',f,0)])
        self.assertAlmostEqual(contextual(f,a)[0],.5)
        self.assertGreater(contextual(f,groups([('one',f,1),('two',f,1)]))[0],.5)
    def test_never_learn_unreceived_outcome(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,'db'))
            f=forced('UP');f['market']=.5
            for slug,ts,arrival,y in [('prior',T-7200,T-3600,1),('future',T-60,T+100,0)]:
                e.db.execute('INSERT INTO v5_predictions VALUES(?,?,?,?,?,?,?,?,?,?)',(slug,int(ts//60),ts,3600,.8,.5,.6,json.dumps(f),y,arrival))
            table,summary=learn(e.db,T);self.assertEqual(summary['windows'],1);self.assertGreater(contextual(f,table)[0],.5);e.db.close()
    def test_pool_positive_and_negative_history(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,'db'))
            for i in range(6):
                for side,pnl in [('UP',.5),('DOWN',-.8)]:
                    ts=T-10000+i*1000
                    e.db.execute('INSERT INTO v5_shadow VALUES(?,?,?,?,?,?,?,?,?,?)',(str(i),int(ts//60),side,60,ts,'3600/'+side+'/momentum/4','closed',json.dumps(dict(requested=10,qty=10,cost=4.5)),pnl,ts+60))
            r=pooled_swings(e.db,T);self.assertGreater(r['3600/UP/momentum/4/60']['conservative_edge'],0);self.assertLess(r['3600/DOWN/momentum/4/60']['conservative_edge'],0);self.assertLess(r['3600/both/momentum/coarse2/60']['conservative_edge'],0);e.db.close()
    def test_no_forced_order_from_goal(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,'db'));c=Contract('hour',T-1200,T+2400,50000,True)
            f=forced('UP');f.update(p_up=.49,market=.49)
            with patch.object(e,'features_for',return_value=f):e.step_multi(T,inp(T,c))
            self.assertFalse(e.state()['v5_pending']);self.assertEqual(e.dashboard()['v5_activity']['hourly_entry_target'],1);e.db.close()

