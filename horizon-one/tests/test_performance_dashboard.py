"""Gold theme derives solely from recorded net paper results."""
import os
import tempfile
import unittest
from horizon.engine import Engine
from horizon.performance import completed_streak

def row(ts, action, qty, pnl=None, slug="a", side="UP"):
    return dict(ts=ts, action=action, qty=qty, pnl=pnl, slug=slug, side=side)

class PerformanceTests(unittest.TestCase):
    def test_partial_exits_count_one_position_and_losses_break_streak(self):
        rows=[row(10,"BUY",10),row(11,"SELL",4,2),row(12,"SELL",6,1),
              row(13,"BUY",5),row(14,"SELL",5,2),
              row(15,"BUY",5),row(16,"SETTLE",5,1)]
        self.assertEqual(completed_streak(rows[:2],11)["win_streak"],0)
        self.assertEqual(completed_streak(rows,16)["win_streak"],3)
        self.assertTrue(completed_streak(rows,16)["streak_active"])
        self.assertFalse(completed_streak(rows,3617)["streak_active"])
        rows.extend([row(17,"BUY",5),row(18,"SELL",5,-1)])
        self.assertEqual(completed_streak(rows,18)["win_streak"],0)

    def test_interleaved_and_unknown_positions(self):
        rows=[row(1,"SELL",5,10),row(2,"BUY",10),row(3,"BUY",10,slug="b"),
              row(4,"SELL",5,2),row(5,"SETTLE",10,3,slug="b"),row(6,"SELL",5,-3)]
        self.assertEqual(completed_streak(rows[:1],1)["win_streak"],0)
        self.assertEqual(completed_streak(rows[:5],5)["win_streak"],1)
        self.assertEqual(completed_streak(rows,6)["win_streak"],0)

    def test_rolling_net_and_epoch(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"paper.db"))
            now=1800000000.
            s=e.state()
            s.update(last_tick=now,paper_epoch_start=now-1000,paper_hourly_goal=5)
            e.save(s)
            def insert(ts, action, pnl, qty=1):
                e.db.execute("INSERT INTO trades(ts,slug,side,action,qty,pnl) VALUES(?,?,?,?,?,?)",
                             (ts,"a","UP",action,qty,pnl))
            p=e.dashboard()["paper_performance"]
            self.assertEqual(p["hourly_realized"],0)
            self.assertFalse(p["goal_met"])
            self.assertEqual(p["window_seconds"],1000)
            insert(now-1100,"SELL",99)
            for i,pnl in enumerate([3,4,-1]):
                insert(now-100+i*2,"BUY",None)
                insert(now-99+i*2,"SELL",pnl)
            insert(now+1,"SELL",999)
            e.db.commit()
            p=e.dashboard()["paper_performance"]
            self.assertEqual(p["hourly_realized"],6)
            self.assertTrue(p["goal_met"])
            self.assertEqual(p["win_streak"],0)
            s["last_tick"]=now+3700
            e.save(s)
            self.assertEqual(e.dashboard()["paper_performance"]["hourly_realized"],0)
            e.db.close()

