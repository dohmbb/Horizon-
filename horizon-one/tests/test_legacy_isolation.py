import unittest,tempfile,copy
from horizon.app import supervise_legacy
from horizon.market_policy import EngineMarket

class LegacyIsolationTest(unittest.TestCase):
    def test_child_exit_does_not_exit_service_and_retries_are_bounded(self):
        class Child:
            exitcode=1
            def start(self):pass
            def join(self):pass
        class Context:
            def __init__(self):self.calls=[]
            def Process(self,**kwargs):self.calls.append(kwargs);return Child()
        ctx=Context();delays=[]
        supervise_legacy("test",context=ctx,sleep=delays.append)
        self.assertEqual(len(ctx.calls),3)
        self.assertEqual(delays,[15,30])
        self.assertTrue(all(x["daemon"] for x in ctx.calls))
    def test_unknown_legacy_version_does_not_reset_any_state(self):
        with tempfile.TemporaryDirectory() as d:
            e=EngineMarket(d+"/ledger");s=e.state()
            s.update(worker_version="unknown-older-version",cash=876.54,equity=950.,
                     v5_positions={"open":{"qty":9,"cost":5}},awaiting_settlement={"expired":{"qty":3,"cost":2}})
            old=copy.deepcopy(s)
            with self.assertRaises(ValueError):e.migrate(s,1000)
            self.assertEqual(s,old)
            e.db.close()

