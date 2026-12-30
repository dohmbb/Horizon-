import tempfile,time,unittest
from types import SimpleNamespace
from horizon import underdog as u
class TestUnderdog(unittest.TestCase):
    def book(self,t,qty=100):
        return dict(slug='test',event=t,seen=t,bids=[(.69,qty)],offers=[(.71,qty)])
    def test_complement_and_depth(self):
        b=self.book(100)
        self.assertEqual(u.side_levels(b,'DOWN','buy'),[(.31,100)])
        self.assertEqual(u.side_levels(b,'DOWN','sell'),[(.29,100)])
        self.assertIsNone(u.walk([(.30,1)],10,.31,'buy'))
        self.assertIsNone(u.walk([(.32,100)],10,.31,'buy'))
        q=u.entry_qty(10,.31);f=u.walk([(.31,100)],q,.31,'buy')
        self.assertLessEqual(f['gross']+f['fee'],10)
    def test_verify(self):
        b=self.book(100);c=self.book(101)
        self.assertIsNotNone(u.verify(b,c,'DOWN','buy',.32,20,101))
        self.assertIsNone(u.verify(b,b,'DOWN','buy',.32,20,101))
        self.assertIsNone(u.verify(b,c,'DOWN','buy',.32,20,105))
        self.assertIsNone(u.verify(b,self.book(101,2),'DOWN','buy',.32,20,101))
    def test_signal(self):
        t=120;b=self.book(t);b['bids']=[(.72,100)];b['offers']=[(.73,100)]
        f=dict(minute=t,vol=u.VOL_THRESHOLD*1.1,trend15=-.01)
        self.assertEqual(u.signal(b,f,t),'DOWN')
        f['trend15']=.01;self.assertIsNone(u.signal(b,f,t))
        f['vol']=0;self.assertIsNone(u.signal(b,f,t))
    def test_trailing(self):
        p=dict(side='UP',peak_bid=.25,armed=False,end=1000)
        b=self.book(100);b['bids']=[(.60,100)]
        self.assertIsNone(u.exit_reason(p,b,None,100))
        b['bids']=[(.80,100)];self.assertIsNone(u.exit_reason(p,b,None,101))
        b['bids']=[(.66,100)];self.assertIsNone(u.exit_reason(p,b,None,102))
        b['bids']=[(.65,100)];self.assertEqual(u.exit_reason(p,b,None,103),'15¢ trailing protection')
    def test_durable_winnings(self):
        with tempfile.TemporaryDirectory() as d:
            db=u.Store(None,d+'/db');s=db.load();self.assertEqual(s['cash'],100)
            s['cash']=90;s['position']=dict(slug='t',side='UP',qty=32,cost=10)
            with self.assertRaises(ValueError):u.settle_position(s,dict(slug='x',settlement=1),1)
            u.settle_position(s,dict(slug='t',settlement=1),2);db.save(s);db.close()
            db=u.Store(None,d+'/db');s=db.load();self.assertEqual(s['cash'],122);self.assertEqual(s['realized'],22);self.assertEqual(s['wins'],1);db.close()
    def test_shared_stream_rejects_rest_and_stale(self):
        b=SimpleNamespace(source="stream",exchange_ts=99.9,received=100,bids=[(.69,100)],asks=[(.71,100)],valid=lambda:True)
        self.assertEqual(u.stream_book(b,"test",100.2)["offers"],[(.71,100)])
        with self.assertRaises(ValueError):u.stream_book(b,"test",104)
        b.source="rest"
        with self.assertRaises(ValueError):u.stream_book(b,"test",100.2)
    def test_stale(self):
        with self.assertRaises(ValueError):u.parse_book({'marketData':{'marketSlug':'test','state':'MARKET_STATE_OPEN','transactTime':'1970-01-01T00:00:00Z'}},'test',100)
if __name__=='__main__':unittest.main()
