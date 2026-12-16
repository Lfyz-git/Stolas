import tempfile
import unittest

from .baseline import Baselines, BaselinePolicy, evaluate_direction
from .storage import Store


class BaselineTests(unittest.TestCase):
    def test_reference_never_falls_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            p = BaselinePolicy(window_days=3, calibration_days=1, min_samples=4)
            store = Store(directory)
            b = Baselines(store, p)
            t = 10 * 86400
            key = "azazel/yandex/download"
            for i in range(4):
                self.assertIsNone(b.observe(key, f"a{i}", 900, True, t + i * 3600))
            self.assertEqual(b.observe(key, "a4", 900, True, t + 86400), 900)
            for i in range(5):
                b.observe(key, f"b{i}", 100, True, t + 5 * 86400 + i * 3600)
            b = Baselines(Store(directory), p)
            self.assertEqual(b.get(key), 900)
            self.assertEqual(b.observe(key, "invalid", 10000, False, t + 6 * 86400), 900)
            for i in range(8):
                b.observe(key, f"c{i}", 950, True, t + 7 * 86400 + i * 3600)
            self.assertEqual(b.get(key), 950)
            b.reset(key)
            self.assertIsNone(b.get(key))

    def test_nominal_pass_overrides_bad_endpoint(self):
        samples = [
            {"operator": "yandex", "mbps": 870, "eligible": True, "historical_mbps": 920},
            {"operator": "selectel", "mbps": 244, "eligible": True, "historical_mbps": 270},
            {"operator": "mts", "mbps": 190, "eligible": True, "historical_mbps": 850},
        ]
        r = evaluate_direction(samples, 1000)
        self.assertEqual(r["channel_status"], "normal")
        self.assertEqual(r["degraded_operators"], ["mts"])
        samples[0]["mbps"] = 150
        self.assertEqual(evaluate_direction(samples, 1000)["channel_status"], "channel_degraded")
        samples[2]["eligible"] = False
        self.assertEqual(evaluate_direction(samples, 1000)["channel_status"], "capacity_unverified")

    def test_low_capacity_providers_do_not_confirm_line_capacity(self):
        s = [{"operator": x, "mbps": 100, "eligible": True, "historical_mbps": 250}
             for x in ("a", "b")]
        self.assertEqual(evaluate_direction(s, 1000)["channel_status"], "capacity_unverified")
