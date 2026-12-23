import tempfile,unittest,threading
from horizon.live_control import Control,ControlError
class ControlTests(unittest.TestCase):
    def test_saved_owner_selection_never_arms_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p=d+"/db";env={"LIVE_RUNNER_PASSCODE":"test-owner-secret-long"}
            c=Control(p,env=env);self.assertEqual(c.read()["selected"],"Consensus Scaled")
            with self.assertRaises(ControlError):c.select("Echo Original",env["LIVE_RUNNER_PASSCODE"])
            with self.assertRaises(ControlError):c.select("Consensus","wrong")
            r=c.select("Consensus Medium",env["LIVE_RUNNER_PASSCODE"]);self.assertFalse(r["enabled"])
            self.assertEqual(Control(p,env=env).read()["selected"],"Consensus Medium")
            self.assertFalse(Control(p,env=env).read()["execution_available"])
    def test_global_auth_cooldown_and_no_secret_config(self):
        with tempfile.TemporaryDirectory() as d:
            p=d+"/db";env={"LIVE_RUNNER_PASSCODE":"test-owner-secret-long"}
            for _ in range(5):
                with self.assertRaises(ControlError) as x:Control(p,env=env,clock=lambda:100).select("Consensus","wrong")
                self.assertEqual(x.exception.status,403)
            with self.assertRaises(ControlError) as x:Control(p,env=env,clock=lambda:101).select("Consensus",env["LIVE_RUNNER_PASSCODE"])
            self.assertEqual(x.exception.status,429)
            r=Control(p,env=env,clock=lambda:401).select("Consensus",env["LIVE_RUNNER_PASSCODE"])
            self.assertEqual(r["selected"],"Consensus")
            with self.assertRaises(ControlError) as x:Control(p,env={}).select("Consensus","x")
            self.assertEqual(x.exception.status,423)

