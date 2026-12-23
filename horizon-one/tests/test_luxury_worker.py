import json, unittest, tempfile, sqlite3, time, threading
from unittest.mock import Mock,patch
from horizon import luxury as core

class LuxuryWorkerTest(unittest.TestCase):
    def setUp(self):self.saved=core.snapshot()
    def tearDown(self):core.publish(self.saved)
    def test_second_instance_reads_shared_ledger_without_writing(self):
        with tempfile.TemporaryDirectory() as d:
            path=d+"/ledger";a=core.Store(path,None);s=a.load();s["engines"]["Consensus Ultra"]["cash"]=1123.;a.save(s)
            with self.assertRaises(core.WriterBusy) as raised:core.Store(path,None)
            self.assertEqual(raised.exception.ledger["engines"]["Consensus Ultra"]["cash"],1123.)
            a.close()
            b=core.Store(path,None);self.assertEqual(b.load()["engines"]["Consensus Ultra"]["cash"],1123.);b.close()
    def test_four_replicas_contend_one_writer(self):
        with tempfile.TemporaryDirectory() as d:
            path=d+"/ledger";seed=core.Store(path,None);seed.save(seed.load());seed.close()
            start=threading.Barrier(4);finish=threading.Barrier(4);results=[]
            def replica():
                start.wait()
                st=None
                try:
                    st=core.Store(path,None)
                    state=st.load();state["engines"]["Consensus Ultra"]["cash"]+=10;st.save(state)
                    results.append("writer")
                except core.WriterBusy:results.append("reader")
                except Exception as ex:results.append(type(ex).__name__)
                finally:
                    finish.wait()
                    if st:st.close()
            threads=[threading.Thread(target=replica) for _ in range(4)]
            for t in threads:t.start()
            for t in threads:t.join(12)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(sorted(results),["reader","reader","reader","writer"])
            st=core.Store(path,None);self.assertEqual(st.load()["engines"]["Consensus Ultra"]["cash"],1010.);st.close()
    def test_expired_writer_cannot_overwrite_new_owner_even_after_wake(self):
        with tempfile.TemporaryDirectory() as d:
            path=d+"/ledger";a=core.Store(path,None);s=a.load();s["engines"]["Consensus Ultra"]["cash"]=1200.;a.save(s)
            a.db.execute("UPDATE luxury_writer_lease_v1 SET expires=0")
            b=core.Store(path,None);current=b.load();current["engines"]["Consensus Ultra"]["cash"]=1300.;b.save(current,closed=[("winner",{"net":100})])
            s["engines"]["Consensus Ultra"]["cash"]=900.
            with self.assertRaises(OSError):a.save(s,closed=[("stale",{"net":-300})])
            a.close() # cannot delete successor's lease
            with self.assertRaises(core.WriterBusy):core.Store(path,None)
            self.assertEqual(b.load()["engines"]["Consensus Ultra"]["cash"],1300.)
            self.assertEqual(b.db.execute("SELECT event_id FROM luxury_closed_v1").fetchall(),[("winner",)])
            b.close()
    def test_legacy_write_conflict_forces_reload_without_lost_trade(self):
        with tempfile.TemporaryDirectory() as d:
            a=core.Store(d+"/ledger",None);s=a.load();a.save(s)
            s["engines"]["Consensus Ultra"]["cash"]=1234.
            a.db.execute("UPDATE luxury_state_v1 SET payload=? WHERE id=1",(json.dumps(s),))
            with self.assertRaises(OSError):a.save(core.init(),closed=[("duplicate",{})])
            self.assertEqual(a.db.execute("SELECT count(*) FROM luxury_closed_v1").fetchone()[0],0)
            self.assertEqual(a.recover()["engines"]["Consensus Ultra"]["cash"],1234.)
            a.close()
    def test_expired_lease_without_successor_must_also_reload(self):
        with tempfile.TemporaryDirectory() as d:
            a=core.Store(d+"/ledger",None);s=a.load();a.save(s)
            a.db.execute("UPDATE luxury_writer_lease_v1 SET expires=0")
            with self.assertRaises(OSError):a.save(s)
            a.recover();a.save(a.load());a.close()
    def test_pg_transaction_lock_denied_rolls_back(self):
        a=object.__new__(core.Store);a.pg=True;a.db=Mock()
        a.db.execute.return_value.fetchone.return_value=(False,)
        self.assertFalse(a.begin())
        self.assertEqual([c.args[0] for c in a.db.execute.call_args_list],["BEGIN",core.TX_LOCK_SQL,"ROLLBACK"])
    def test_shared_dashboard_reads_fresh_ledger_without_claiming_lease(self):
        s=core.init();s["last_tick"]=100;s["status"]="Receiving verified market data";s["worker_role"]="leader"
        db=Mock();db.execute.return_value.fetchone.return_value=(json.dumps(s),)
        with patch.object(core,"Postgres",return_value=db),patch.object(core,"_SHARED_CACHE",None),patch.object(core,"_SHARED_READ_AT",0):
            core.worker_status("Standby","standby",core.init())
            out=core.dashboard_snapshot("pg",clock=lambda:101)
            self.assertEqual(out["last_tick"],100);self.assertEqual(out["worker_role"],"standby")
            self.assertEqual(out["ledger_status"],"Receiving verified market data")
            self.assertTrue(all(c.args[0].startswith(("SELECT","SET")) for c in db.execute.call_args_list))
            db.close.assert_called_once()
    def test_stale_recovery_requires_old_heartbeat_and_idle_lock_owner(self):
        db=Mock();db.execute.return_value.fetchone.return_value=(True,)
        ledger=core.init();ledger["last_tick"]=100.
        self.assertFalse(core.reclaim_stale_writer(db,ledger,now=219.))
        self.assertFalse(core.reclaim_stale_writer(db,None,now=999.))
        db.execute.assert_not_called()
        self.assertTrue(core.reclaim_stale_writer(db,ledger,now=221.))
        sql,args=db.execute.call_args.args
        for guard in ("l.objid=902","l.objsubid=2","l.granted","a.usename=current_user","a.state='idle'","a.xact_start IS NULL","a.state_change","luxury_state_v1","clock_timestamp()"):
            self.assertIn(guard,sql)
        self.assertEqual(args,(120,120))
    def test_reclaim_permission_denied_fails_closed(self):
        db=Mock();db.execute.side_effect=PermissionError("no terminate")
        self.assertFalse(core.reclaim_stale_writer(db,{"last_tick":100.},now=250.))
    def test_worker_waits_for_lock_then_runs_once(self):
        ledger=core.init();ledger["last_tick"]=123.;ledger["engines"]["Consensus Ultra"]["cash"]=1277.
        store=Mock();observed=[]
        with patch.object(core,"Store",side_effect=[core.WriterBusy(ledger),core.WriterBusy(ledger),store]),patch.object(core,"run") as run:
            core.worker("x","pg",sleep=lambda secs:observed.append((secs,core.snapshot())))
        self.assertEqual([x[0] for x in observed],[1.,2.])
        self.assertTrue(all(x[1]["worker_role"]=="standby" for x in observed))
        self.assertTrue(all(x[1]["engines"]["Consensus Ultra"]["cash"]==1277. for x in observed))
        self.assertTrue(all(x[1]["last_tick"]==123. for x in observed))
        run.assert_called_once_with(store);store.close.assert_called_once()
    def test_transient_startup_retry_and_no_runtime_socket_restart(self):
        store=Mock();sleep=Mock()
        with patch.object(core,"Store",side_effect=[OSError("connection"),store]) as make,patch.object(core,"run",side_effect=RuntimeError("test")) as run:
            core.worker("x","pg",sleep=sleep)
        self.assertEqual(make.call_count,2);run.assert_called_once_with(store)
        sleep.assert_called_once_with(1.);store.close.assert_called_once()
        self.assertEqual(core.snapshot()["worker_role"],"paused")
        self.assertEqual(core.snapshot()["worker_error"]["type"],"RuntimeError")
        self.assertNotIn("test",core.snapshot()["status"])
    def test_runtime_connection_loss_reloads_before_new_feed_run(self):
        store=Mock()
        with patch.object(core,"Store",return_value=store),patch.object(core,"run",side_effect=[OSError("lost lease"),None]) as run:
            core.worker("x","pg",sleep=Mock())
        self.assertEqual(run.call_count,2);store.recover.assert_called_once();store.close.assert_called_once()
    def test_stop_signals_all_feed_types(self):
        from horizon.stream import MarketStream
        from horizon.spot_stream import SpotStreams
        from horizon.recovery import FeedRecovery
        for cls in (MarketStream,SpotStreams):
            with patch("threading.Thread") as th:
                feed=cls();feed.stop();self.assertTrue(feed.stop_event.is_set())
        r=FeedRecovery(None,None,start=False)
        r.stop();self.assertTrue(r.stop_event.is_set());self.assertTrue(r.market_changed.is_set())
    def test_invalid_schema_does_not_retry(self):
        with patch.object(core,"Store",side_effect=ValueError("invalid schema")) as make,patch.object(core,"run") as run:
            core.worker("x","pg",sleep=Mock())
        make.assert_called_once();run.assert_not_called();self.assertEqual(core.snapshot()["worker_role"],"paused")

    def test_recover_reads_committed_state_not_ambiguous_memory(self):
        with tempfile.TemporaryDirectory() as d:
            st=core.Store(d+"/ledger",None);s=st.load()
            s["engines"]["Consensus Ultra"]["cash"]=1130.;st.save(s)
            s["engines"]["Consensus Ultra"]["cash"]=700.
            restored=st.recover(sleep=lambda _:None)
            self.assertEqual(restored["engines"]["Consensus Ultra"]["cash"],1130.)
            st.save(restored);st.close()

    def test_recover_only_transient_runtime_errors(self):
        self.assertTrue(core.runtime_db_retryable(sqlite3.OperationalError("database is locked")))
        self.assertFalse(core.runtime_db_retryable(sqlite3.OperationalError("no such table")))

    def test_recent_minutes_uses_only_prior_first_events(self):
        from horizon.feeds import Contract
        with tempfile.TemporaryDirectory() as d:
            st=core.Store(d+"/ledger",None);c=Contract("short",0,900,100,True)
            def obs(ts,minute,first,mid):
                return (c.slug,ts,dict(features=dict(minute=minute,minute_event=first,mid=mid,spread=.02)))
            st.save(st.load(),[obs(120,2,120,.78),obs(121,2,120,.90),obs(180,3,180,.8),obs(240,4,240,.95)])
            self.assertEqual(st.recent_minutes(c,245),{2:dict(mid=.78,event=120.,spread=.02),3:dict(mid=.8,event=180.,spread=.02)})
            st.close()

