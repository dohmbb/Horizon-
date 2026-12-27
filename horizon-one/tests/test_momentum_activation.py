"""Regression: the production Postgres Row iterates column names."""
import json,time,unittest
from unittest.mock import patch
from horizon.storage import Row
from horizon import momentum_live as m
from horizon.live_control import ControlError

class DB:
    def __init__(self):
        self.state=m.blank()
        self.state.update(heartbeat=time.time(),spot_ready=True)
        self.row=None
        self.committed=False
        self.legacy={"enabled":False,"unresolved":None,"accounts":{}}
    def execute(self,sql,params=()):
        self.row=None
        if "SELECT failures,blocked_until" in sql:self.row=Row(["failures","blocked_until"],[0,0.])
        elif "SELECT payload FROM momentum_forward.live_control" in sql:self.row=Row(["payload"],[json.dumps(self.state)])
        elif "SELECT started FROM momentum_forward.trial" in sql:self.row=Row(["started"],[time.time()-20])
        elif "UPDATE momentum_forward.live_control SET payload" in sql:self.state=json.loads(params[0])
        elif sql=="COMMIT":self.committed=True
        return self
    def fetchone(self):return self.row
    def close(self):pass

class MockControl:
    def __init__(self,db):
        self.db=db;self.env={"LIVE_RUNNER_PASSCODE":"mock-passcode-12345","POLYMARKET_LIVE_TRADING":"1"}
    def connect(self):return self.db
    def lock(self,db):pass
    def configured(self):return True

class ActivationTest(unittest.TestCase):
    def test_postgres_row_arm_and_disarm(self):
        db=DB();c=MockControl(db)
        with patch.object(m,"Control",return_value=c),patch.object(m,"runtime",side_effect=lambda db:db.legacy),patch.object(m,"Venue") as venue:
            venue.return_value.snapshot.return_value=(15.,{},[])
            enabled=m.toggle("mock","mock-passcode-12345",True)
            self.assertTrue(enabled["enabled"])
            self.assertTrue(db.committed)
            self.assertTrue(db.state["enabled"])
            self.assertTrue(venue.return_value.snapshot.called)
            disabled=m.toggle("mock","mock-passcode-12345",False)
            self.assertFalse(disabled["enabled"])
            self.assertFalse(db.state["enabled"])
    def test_bad_password_never_probes_account(self):
        db=DB()
        with patch.object(m,"Control",return_value=MockControl(db)),patch.object(m,"Venue") as venue:
            with self.assertRaises(ControlError) as ctx:m.toggle("mock","incorrect",True)
            self.assertEqual(ctx.exception.status,403)
            self.assertFalse(db.state["enabled"])
            venue.assert_not_called()
    def test_insufficient_cash_does_not_arm(self):
        db=DB()
        with patch.object(m,"Control",return_value=MockControl(db)),patch.object(m,"runtime",return_value=db.legacy),patch.object(m,"Venue") as venue:
            venue.return_value.snapshot.return_value=(5.,{},[])
            with self.assertRaises(ControlError) as ctx:m.toggle("mock","mock-passcode-12345",True)
            self.assertEqual(ctx.exception.status,423)
            self.assertFalse(db.state["enabled"])
    def test_legacy_armed_blocks_momentum(self):
        db=DB();db.legacy["enabled"]=True
        with patch.object(m,"Control",return_value=MockControl(db)),patch.object(m,"runtime",return_value=db.legacy),patch.object(m,"Venue") as venue:
            with self.assertRaises(ControlError) as ctx:m.toggle("mock","mock-passcode-12345",True)
            self.assertEqual(ctx.exception.status,423)
            venue.assert_not_called()

if __name__=="__main__":unittest.main()
