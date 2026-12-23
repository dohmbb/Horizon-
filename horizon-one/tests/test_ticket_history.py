import tempfile,os,unittest
from horizon.engine import Engine,VERSION,encode
class TicketHistory(unittest.TestCase):
    def test_recorded_prices_only_and_bounded_window(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"paper.db"))
            s=e.state()
            t=1800000000.
            s["last_tick"]=t
            e.save(s)
            for ts,spot in [(t-3601,99),(t-3599,100),(t-4,None),(t-2,102),(t,103),(t+1,104)]:
                e.db.execute("INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",(ts,"test",encode({"spot":spot})))
            e.db.commit()
            result=e.dashboard()
            self.assertEqual(result["spot_history"],[[t-3599,100],[t-2,102],[t,103]])
            self.assertEqual(result["version"],VERSION)
            self.assertEqual(result["dashboard_ui"],"portfolio-9.0-v5")
            self.assertEqual(result["cash"],1000)
            e.db.close()


    def test_verified_equity_is_separate_from_risk_and_raw_history(self):
        from horizon.feeds import Contract
        with tempfile.TemporaryDirectory() as d:
            path=os.path.join(d,"paper.db")
            e=Engine(path)
            t=1800000000.
            c=Contract("down",t-100,t+120,50000.,True)
            s=e.state()
            s.update(cash=957.52,position=dict(slug=c.slug,side="DOWN",qty=16,cost=11.20,opened=t-20))
            e.mark_equity(s,15.5)
            e.record_display_equity(s,t)
            self.assertAlmostEqual(s["equity"],973.02)
            # Stale and pending settlement cannot contribute a fake cash-only mark.
            e.mark_equity(s)
            self.assertEqual(s["equity"],957.52)
            self.assertTrue(s["mark_stale"])
            e.db.execute("INSERT INTO equity VALUES(?,?)",(t+5,s["equity"]))
            e.record_display_equity(s,t+5)
            e.save(s)
            e.db.commit()
            self.assertEqual(e.dashboard()["verified_equity_history"],[[t,973.02]])
            self.assertEqual(e.dashboard()["equity_history"],[[t+5,957.52]])
            # A zero executable liquidation remains a valid actual mark.
            e.mark_equity(s,0)
            e.record_display_equity(s,t+60)
            s["awaiting_settlement"]={c.slug:s["position"]}
            s["position"]=None
            e.mark_equity(s)
            e.record_display_equity(s,t+120)
            e.save(s)
            e.db.commit()
            e.db.close()
            e=Engine(path)
            self.assertEqual(e.dashboard()["verified_equity_history"],[[t,973.02],[t+60,957.52]])
            e.record_settlement(c,0,t+180)
            self.assertAlmostEqual(e.state()["cash"],973.52)
            self.assertAlmostEqual(e.dashboard()["verified_equity_history"][-1][1],973.52)
            self.assertEqual(e.dashboard()["trades"][0]["action"],"SETTLE")
            self.assertAlmostEqual(e.dashboard()["trades"][0]["pnl"],4.8)
            e.db.close()

    def test_restores_reconciled_legacy_history_without_fake_liquidation(self):
        from horizon.feeds import Contract
        from dataclasses import asdict
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"paper.db"))
            t=1800000000.
            c=Contract("legacy",t-1,t+120,50000.,True)
            e.db.execute("INSERT INTO contracts VALUES(?,?,?)",(c.slug,encode(asdict(c)),0))
            e.trade(t+60,c,"DOWN","BUY",20,11.0,.2,None,"entry")
            e.trade(t+180,c,"DOWN","SETTLE",20,20.,0.,8.8,"Official settlement")
            old=[[t-60,900],[t,1000],[t+61,999.5],[t+62,988.8],
                 [t+121,988.8],[t+180,1008.8],[t+220,1008.8]]
            e.db.executemany("INSERT INTO equity VALUES(?,?)",old)
            s=e.state()
            s.update(cash=1008.8,equity=1008.8,paper_epoch_start=t,last_tick=t+240)
            e.save(s)
            e.record_display_equity(s,t+240)
            e.db.commit()
            result=e.dashboard()
            self.assertEqual(result["recovered_equity_history"],[[t,1000],[t+61,999.5],[t+180,1008.8],[t+220,1008.8]])
            self.assertEqual(result["verified_equity_history"],[[t+240,1008.8]])
            self.assertEqual(e.db.execute("SELECT count(*) FROM equity").fetchone()[0],len(old))
            self.assertEqual(e.db.execute("SELECT count(*) FROM trades").fetchone()[0],2)
            self.assertEqual(e.state(),s)
            # A ledger with an unexplained outstanding position is not backfilled.
            s["position"]={"slug":"untracked","side":"UP","qty":1,"cost":.5}
            e.save(s);e.db.commit()
            self.assertEqual(e.dashboard()["recovered_equity_history"],[])
            e.db.close()

    def test_all_time_complete_marks_no_seven_day_cutoff(self):
        with tempfile.TemporaryDirectory() as d:
            e=Engine(os.path.join(d,"paper.db"))
            t=1800000000.
            s=e.state()
            s.update(paper_epoch_start=t,last_tick=t+10082*60)
            e.save(s)
            e.db.executemany("INSERT INTO equity_display VALUES(?,?,?)",
                             [(int(t//60)+i,t+i*60,1000+i*.01) for i in range(-1,10083)])
            e.db.commit()
            rows=e.dashboard()["verified_equity_history"]
            self.assertEqual(len(rows),10083)
            self.assertEqual(rows[0],[t,1000])
            self.assertEqual(rows[-1][0],s["last_tick"])
            e.db.close()


