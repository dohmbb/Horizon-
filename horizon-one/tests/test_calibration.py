import unittest
from horizon.calibration import calibrate_probability


class CalibrationTests(unittest.TestCase):
    def observations(self, count=500):
        rows = []
        for i in range(count):
            low_raw = i % 2 == 0
            pair = i // 2
            outcome = int(pair % 5 == 0) if low_raw else int(pair % 5 != 0)
            rows.append((.2 if low_raw else .8, .4 if low_raw else .6, outcome,
                         1_700_000_000 + i * 86400))
        return rows

    def test_requires_minimum_chronological_evidence(self):
        probability, diagnostics = calibrate_probability(.8, .6, self.observations(299))
        self.assertIsNone(probability)
        self.assertFalse(diagnostics["active"])

    def test_uses_calibration_only_when_holdout_beats_model_and_market(self):
        probability, diagnostics = calibrate_probability(.8, .6, self.observations())
        self.assertTrue(diagnostics["active"])
        self.assertLess(diagnostics["calibrated_brier"], diagnostics["baseline_brier"])
        self.assertLess(diagnostics["calibrated_brier"], diagnostics["market_brier"])
        self.assertLess(probability, .8)


if __name__ == "__main__":
    unittest.main()

