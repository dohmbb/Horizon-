import json,random,tempfile,unittest
from horizon import luxury as core, luxury_retention as retention
from horizon.feeds import Book
from horizon.model import sweep_details

class RetentionTest(unittest.TestCase):
    def test_event_filter_and_legacy(self):
        p={'features':{'minute_event':60},'book':{'asks':[[.4,50]]},'spot_books':{'spot':{}}}
        rows=[('a',60,p),('a',61,p)]
        minute=retention.retain(rows)
        self.assertEqual(len(minute),1)
        self.assertNotIn('spot_books',minute[0][2])
        self.assertEqual(retention.retain(rows,True)[1][2]['_retention_kind'],'decision')
        self.assertIn('spot_books',retention.retain(rows,trade=True)[1][2])
        old=[(slug,ts,json.dumps(payload)) for slug,ts,payload in rows]+[('a',62,'invalid')]
        self.assertEqual(retention.classify_legacy(old,{('a',61)}),([('minute','a',60),('trade','a',61),('decision','a',62)],[]))
        self.assertEqual(retention.classify_legacy(old,set())[1],[('a',61)])
    def test_state_and_closed_ledger_preserved(self):
        with tempfile.TemporaryDirectory() as path:
            store=core.Store(path+'/state',None)
            s=store.load()
            p={'features':{'minute_event':60,'minute':1,'mid':.5,'spread':.01}}
            store.save(s,retention.retain([('a',60,p),('a',61,p)]),[('closed',{'realized':2})])
            self.assertEqual(store.db.execute('SELECT count(*) FROM luxury_observation_v1').fetchone()[0],1)
            self.assertEqual(store.db.execute('SELECT count(*) FROM luxury_closed_v1').fetchone()[0],1)
            self.assertEqual(store.load(),s)
            store.close()
    def test_decision_signatures_ignore_quote_only_updates(self):
        s=core.init();a=s['engines']['Dislocation']
        before=retention.decision_signature(s)
        a.update(samples=5,reason='quote',equity=999)
        self.assertEqual(before,retention.decision_signature(s))
        a['pending']={'legs':[]}
        self.assertNotEqual(before,retention.decision_signature(s))
    def test_depth_optimization_exact_reference(self):
        rng=random.Random(22)
        for i in range(2200):
            asks=sorted((rng.randint(1,99)/100,rng.randint(0,400)) for _ in range(rng.randint(1,8)))
            book=Book([],asks,100,0,100)
            budget=rng.random()*100;limit=rng.randint(1,99)/100;participation=rng.choice([.1,.25,.5,1]);cap=rng.choice([None,50,500])
            now=rng.choice([1798000000,1800000000])
            q=int(budget/max(.01,limit))
            if cap is not None:q=min(q,cap)
            expected=(0,0.,0.)
            for k in range(q,0,-1):
                n,g,fee,_=sweep_details(asks,k,core.theta_at(now),participation=participation,limit=limit,side='BUY')
                if n and core.MIN_COST<=g+fee<=budget+1e-9:
                    expected=(n,g,fee);break
            self.assertEqual(core.quote_buy(book,budget,limit,now,cap,participation=participation),expected)
