import os
import json
import tempfile
import unittest
from horizon.engine import Engine, FORECAST_VERSION
from horizon.evaluate import evaluate


class EvaluationTests(unittest.TestCase):
    def test_empty_ledger_never_claims_profitability(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.sqlite")
            engine = Engine(path)
            engine.db.close()
            result = evaluate(path, FORECAST_VERSION)
        self.assertEqual(result["status"], "insufficient_data")
        self.assertFalse(result.get("profitability_supported", False))

    def test_legacy_forecasts_explain_version_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.sqlite")
            engine = Engine(path)
            engine.db.execute(
                "INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?)",
                ("old-window", 1, 100, .7, .5, .7, 1, "legacy"),
            )
            engine.db.execute(
                "INSERT INTO contracts VALUES(?,?,?)",
                ("old-window", json.dumps({"slug": "old-window", "end": 200}), 1),
            )
            engine.db.commit()
            engine.db.close()
            result = evaluate(path, FORECAST_VERSION)
        self.assertIn("legacy forecasts require replay", result["reason"])
        self.assertEqual(result["inventory"]["legacy_forecast_rows"], 1)

    def test_profitability_requires_positive_block_bootstrap_holdout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "ledger.sqlite")
            engine = Engine(path)
            start = 1_800_000_000
            for i in range(720):
                slug = f"window-{i}"
                end = start + i * 8640
                engine.db.execute(
                    "INSERT INTO contracts VALUES(?,?,?)",
                    (slug, json.dumps({"slug": slug, "end": end}), 1),
                )
                engine.db.execute(
                    "INSERT INTO model_forecasts VALUES(?,?,?,?,?,?,?,?)",
                    (slug, 1, end - 300, FORECAST_VERSION, .9, .5, .9, 1),
                )
                engine.db.execute(
                    "INSERT INTO trades(ts,slug,side,action,qty,gross,fee,pnl,reason) VALUES(?,?,?,?,?,?,?,?,?)",
                    (end, slug, "UP", "SETTLE", 1, 1, 0, 1, "test"),
                )
            engine.db.commit()
            engine.db.close()
            result = evaluate(path, FORECAST_VERSION)
        self.assertEqual(result["status"], "positive_out_of_sample_evidence")
        self.assertGreater(result["holdout_net_pnl_95pct_daily_block_bootstrap"][0], 0)


if __name__ == "__main__":
    unittest.main()

