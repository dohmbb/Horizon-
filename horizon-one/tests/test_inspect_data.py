import json
import os
import sqlite3
import tempfile
import unittest
from horizon.engine import Engine
from horizon.inspect_data import inspect_data
from horizon.db_identity import fingerprint


class InspectDataTests(unittest.TestCase):
    def test_inventory_is_read_only_and_reports_missing_replay_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.sqlite")
            engine = Engine(path)
            engine.db.execute(
                "INSERT INTO contracts VALUES(?,?,NULL)",
                ("hour-1", json.dumps({"slug": "hour-1", "start": 10, "end": 20,
                                       "strike": 100, "long_up": True})),
            )
            engine.db.execute(
                "INSERT INTO ticks(ts,slug,data) VALUES(?,?,?)",
                (11, "hour-1", json.dumps({
                    "version": "0.5.0",
                    "spot": 100.0,
                    "books": {
                        "Polymarket US": {"bids": [[.4, 10]], "asks": [[.5, 10]]},
                        "Coinbase": {"bids": [[99, 10]], "asks": [[101, 10]]},
                        "Kraken": {"bids": [[99, 10]], "asks": [[101, 10]]},
                    },
                })),
            )
            engine.db.commit()
            before = engine.db.execute("SELECT count(*) FROM contracts").fetchone()[0]
            engine.db.close()

            result = inspect_data(path)

            self.assertTrue(result["read_only"])
            self.assertEqual(result["row_counts"]["ticks"], 1)
            self.assertEqual(result["tick_snapshot_coverage"]["with_spot_composite"], 1)
            self.assertEqual(result["tick_snapshot_coverage"]["with_polymarket_snapshot"], 1)
            self.assertEqual(result["contracts"]["unsettled"], 1)
            self.assertEqual(result["forecast_versions"], [])
            check = sqlite3.connect(path)
            after = check.execute("SELECT count(*) FROM contracts").fetchone()[0]
            check.close()
        self.assertEqual(before, after)

    def test_fingerprint_does_not_expose_database_url(self):
        url = "postgresql://alice:secret-password@example.invalid:5432/horizon"
        identity = fingerprint(url)
        self.assertNotIn("alice", identity)
        self.assertNotIn("secret-password", identity)
        self.assertEqual(len(identity), 12)


if __name__ == "__main__":
    unittest.main()

