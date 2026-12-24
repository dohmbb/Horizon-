import tempfile,unittest,threading
from horizon.live_control import Control,ControlError
class ControlTests(unittest.TestCase):
    def test_saved_owner_selection_never_arms_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p=d+"/db";env={"LIVE_RUNNER_PASSCODE":"test-owner-secret-long"}
            c=Control(p,env=env);self.assertEqual(c.read()["selected"],"Consensus Scaled")
            with self.assertRaises(ControlError):c.select("Echo Original",env["LIVE_RUNNER_PASSCODE"])
            with self.assertRaises(ControlError):c.select("Dislocation","wrong")
            r=c.select("Echo Revised",env["LIVE_RUNNER_PASSCODE"]);self.assertFalse(r["enabled"])
            self.assertEqual(Control(p,env=env).read()["selected"],"Echo Revised")
            self.assertFalse(Control(p,env=env).read()["execution_available"])
    def test_global_auth_cooldown_and_no_secret_config(self):
        with tempfile.TemporaryDirectory() as d:
            p=d+"/db";env={"LIVE_RUNNER_PASSCODE":"test-owner-secret-long"}
            for _ in range(5):
                with self.assertRaises(ControlError) as x:Control(p,env=env,clock=lambda:100).select("Dislocation","wrong")
                self.assertEqual(x.exception.status,403)
            with self.assertRaises(ControlError) as x:Control(p,env=env,clock=lambda:101).select("Dislocation",env["LIVE_RUNNER_PASSCODE"])
            self.assertEqual(x.exception.status,429)
            r=Control(p,env=env,clock=lambda:401).select("Dislocation",env["LIVE_RUNNER_PASSCODE"])
            self.assertEqual(r["selected"],"Dislocation")
            with self.assertRaises(ControlError) as x:Control(p,env={}).select("Dislocation","x")
            self.assertEqual(x.exception.status,423)


    def test_retired_selection_disarms_without_discarding_account(self):
        from horizon.live_control import TABLE, runtime, save_runtime
        with tempfile.TemporaryDirectory() as d:
            env={"LIVE_RUNNER_PASSCODE":"test-owner-secret-long","POLYMARKET_LIVE_TRADING":"1"}
            c=Control(d+"/db",env=env)
            db=c.connect();c.lock(db)
            state=runtime(db);state.update(enabled=True,ready=True,selected="Consensus",accounts={"Consensus":{"pending":{"x":1},"positions":[{"id":"old"}]}})
            save_runtime(db,state);db.execute(f"UPDATE {TABLE} SET selected='Consensus' WHERE id=1");db.execute("COMMIT");db.close()
            self.assertFalse(c.read()["enabled"])
            with self.assertRaises(ControlError):c.select("Consensus",env["LIVE_RUNNER_PASSCODE"],True)
            db=c.connect();c.lock(db);state=runtime(db);self.assertFalse(state["enabled"]);self.assertEqual(state["accounts"]["Consensus"]["positions"],[{"id":"old"}]);self.assertIsNone(state["accounts"]["Consensus"]["pending"]);db.execute("COMMIT");db.close()
            self.assertEqual(c.read()["selected"],"Consensus Scaled")
