import unittest, tempfile, os
from horizon.v6_engine import EngineV6
from horizon.chart_history import realized_pnl_history, REALIZED_CHART_RESET

class RealizedChartTest(unittest.TestCase):
    def test_chart_only_reset_and_complete_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineV6(os.path.join(d,"ledger"))
            t=REALIZED_CHART_RESET
            def trade(ts,action,pnl):
                e.db.execute("INSERT INTO trades(ts,slug,side,action,qty,gross,fee,pnl,reason) VALUES(?,?,?,?,?,?,?,?,?)",
                             (ts,"hour","UP",action,1,.5,.01,pnl,"test"))
            trade(t-1,"SELL",100)
            trade(t,"SELL",5)
            trade(t+1,"BUY",None)
            e.db.execute("INSERT INTO equity VALUES(?,?)",(t+2,700))
            self.assertEqual(realized_pnl_history(e.db,e.state()),[[t,0.]])
            trade(t+3,"SELL",2)
            trade(t+4,"SETTLE",-3)
            trade(t+4,"SELL",.5)
            trade(t+5,"BUY",None)
            self.assertEqual(realized_pnl_history(e.db,e.state()),[[t,0.],[t+3,2.],[t+4,-.5]])
            self.assertEqual(e.dashboard()["realized_pnl_history"],[[t,0.],[t+3,2.],[t+4,-.5]])
            self.assertEqual(e.state()["cash"],1000)
            self.assertEqual(e.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0],7)
            self.assertEqual(realized_pnl_history(e.db,{"paper_epoch_start":t+5}),[[t+5,0.]])
            e.db.close()

