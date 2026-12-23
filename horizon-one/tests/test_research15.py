import unittest,tempfile,time,pathlib
from horizon.research15 import candidate,simulated_fill,initial,enter,resolve,Store,MODELS
from horizon.feeds import Book,Contract
class TestPaperResearch(unittest.TestCase):
 def test_rule(self):
  rows={5:(.76,.26),7:(.82,.20),8:(.82,.20)}
  self.assertEqual(candidate(rows,8),(0,.82))
  self.assertIsNone(candidate({7:rows[7],8:rows[8]},8))
  self.assertIsNone(candidate({**rows,8:(.83,.19)},8))
  self.assertIsNone(candidate(rows,13))
  self.assertEqual(candidate({i:(b,a) for i,(a,b) in rows.items()},8),(1,.82))
 def test_real_depth_and_cap(self):
  now=time.time();book=Book([(.80,100)],[(.82,20),(.83,1000)],now,0)
  f=simulated_fill(book,0,.82,1000,50)
  self.assertEqual(f['qty'],10)
  self.assertLess(f['cost'],100)
  self.assertIsNone(simulated_fill(book,0,.81,1000,50))
  c=Contract('btc-test',0,900,100,True);s=initial()
  enter(s,c,0,.82,book,480)
  for v in s['models'].values():self.assertEqual(v['position']['qty'],10)
  enter(s,c,0,.82,book,481)
  resolve(s,c,1,1200);resolve(s,c,1,1201)
  for v in s['models'].values():
   self.assertEqual(v['wins'],1);self.assertEqual(len(v['trades']),1);self.assertAlmostEqual(v['cash'],1000+v['realized'])
 def test_persistence(self):
  with tempfile.TemporaryDirectory() as d:
   st=Store(str(pathlib.Path(d)/'h'),None);s=st.load();s['models']['depth25']['cash']=960;st.save(s);st.close()
   st=Store(str(pathlib.Path(d)/'h'),None);self.assertEqual(st.load()['models']['depth25']['cash'],960);st.close()
if __name__=='__main__':unittest.main()

