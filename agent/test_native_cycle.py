import tempfile
import os
import socket
import subprocess
import time
import unittest
from unittest.mock import patch

from .baseline import Baselines, BaselinePolicy, evaluate_direction
from .config import DEFAULT_MEASUREMENT, fresh_config, load
from .native_probe import execute
from .probes import ProbeError
from .runner import Runner
from .storage import Store

IP = {"yandex": "192.0.2.1", "selectel": "192.0.2.2", "iperf3": "192.0.2.3"}


class NativeCycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.cfg = fresh_config()
        self.cfg["min_interval"] = 0
        self.cfg["retry_delay"] = 0
        self.cfg["reserve_every"] = 100
        self.cfg["measurement"]["baseline"] = dict(vars(BaselinePolicy(calibration_days=1, min_samples=2)))
        self.cfg["server_groups"]["primary"]["servers"][0]["ports"] = [5201]
        self.cfg["route"]["mode"] = "required"
        self.speeds = {"yandex": 900, "selectel": 300, "iperf3": 850}
        self.calls = []

    def prepared(self, cfg, provider, direction, timeout, server, port):
        self.calls.append(("prepare", provider, direction))
        return {"provider": provider, "direction": direction, "addresses": {provider: IP[provider]}}

    def measure(self, cfg, provider, direction, plan, timeout, server, port):
        self.calls.append(("execute", provider, direction))
        speed = self.speeds[provider]
        if isinstance(speed, Exception):
            raise speed
        return {"mbps": speed, "remote_ips": [IP[provider]], "bytes": 100000,
                "measured_seconds": 1, "duration_seconds": 1}

    def verify(self, cfg, address, timeout):
        self.calls.append(("guard", address))
        return {"verified": True}

    def cycle(self, guard=None):
        with patch("agent.native_probe.prepare", side_effect=self.prepared),              patch("agent.native_probe.execute", side_effect=self.measure),              patch("agent.probes.guard", side_effect=guard or self.verify):
            return Runner(self.cfg, self.store).run()

    def calibrate(self, references):
        b = Baselines(self.store, BaselinePolicy(calibration_days=1, min_samples=2))
        import time
        now = time.time()
        for direction in ("download", "upload"):
            for provider, operator, server, speed in references:
                if direction == "upload" and provider == "selectel":
                    continue
                series = f"{self.cfg['node']}/{provider}/{operator}/{server}/{direction}"
                b.observe(series, "a", speed, True, now-2*86400)
                b.observe(series, "b", speed, True, now-86400)

    def test_primary_normal_selectel_is_not_false_alert(self):
        r = self.cycle()
        self.assertEqual(r["schema_version"], 2)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["primary"]["download"]["mbps"], 900)
        self.assertEqual(r["directions"]["download"]["measurements"][1]["mbps"], 300)
        self.assertEqual([c for c in self.calls if c[0] == "execute"],
                         [("execute", "yandex", "download"), ("execute", "yandex", "upload"),
                          ("execute", "selectel", "download")])
        for i, call in enumerate(self.calls):
            if call[0] == "execute":
                self.assertEqual(self.calls[i-1], ("guard", IP[call[1]]))
                self.assertEqual(self.calls[i+1], ("guard", IP[call[1]]))
        self.assertEqual(self.store.latest()["id"], r["id"])
        self.assertEqual(self.store.daily_summary()["download_avg_mbps"], 900)

    def test_independent_calibrated_low_and_route_verified(self):
        self.calibrate([("yandex", "yandex", "yandex", 900),
                        ("selectel", "selectel", "selectel", 300),
                        ("iperf3", "hostkey", "hostkey-msk", 850)])
        self.speeds.update(yandex=200, selectel=90, iperf3=170)
        r = self.cycle()
        self.assertEqual(r["status"], "low_confirmed")
        self.assertTrue(r["wan_alert"])
        self.assertEqual(r["directions"]["upload"]["channel_status"], "channel_degraded")
        self.assertEqual(r["directions"]["download"]["channel_status"], "channel_degraded")

    def test_mixed_route_excluded_and_not_alerted(self):
        self.speeds.update(yandex=100, selectel=100, iperf3=100)
        r = self.cycle(lambda *_: {"verified": False, "warning": "mixed_routing"})
        self.assertEqual(r["status"], "capacity_unverified")
        self.assertFalse(r["wan_alert"])
        self.assertTrue(all(not s["baseline_eligible"] for s in r["attempts"]))

    def test_guard_blocks_pre_payload_and_preserves_no_baseline(self):
        def fail(*args):
            raise ProbeError("route_public_ip_mismatch")
        r = self.cycle(fail)
        self.assertEqual(r["status"], "route_blocked")
        self.assertFalse(any(c[0] == "execute" for c in self.calls))
        self.assertIsNone(r["directions"]["download"]["selected"])
        self.assertFalse(r["attempts"][0]["baseline_eligible"])

    def test_fallback_when_primary_fails(self):
        self.speeds["yandex"] = ProbeError("measurement_failed")
        self.speeds["selectel"] = 300
        r = self.cycle()
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["primary"]["upload"]["provider"], "iperf3")
        self.assertEqual(r["primary"]["download"]["mbps"], 850)

    def test_partial_cycle_keeps_independent_daily_count(self):
        original = self.measure
        def partial(cfg, provider, direction, plan, timeout, server, port):
            if direction == "upload":
                raise ProbeError("measurement_failed")
            return original(cfg, provider, direction, plan, timeout, server, port)
        self.measure = partial
        r = self.cycle()
        self.assertEqual(r["status"], "unavailable")
        self.assertIsNone(r["primary"])
        self.assertEqual(r["directions"]["download"]["selected"]["mbps"], 900)
        daily = self.store.daily_summary()
        self.assertEqual(daily["download_measured_count"], 1)
        self.assertEqual(daily["upload_measured_count"], 0)
        self.assertEqual(daily["measured_count"], 0)

    def test_same_address_does_not_confirm_independent_network(self):
        rows = [{"operator": x, "eligible": True, "historical_mbps": 900,
                 "mbps": 100, "addresses": ["192.0.2.1"]} for x in ("one", "two")]
        self.assertEqual(evaluate_direction(rows, 1000)["channel_status"], "capacity_unverified")

    def test_example_matches_fresh_config(self):
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "config/example.json"
        self.assertEqual(load(path), fresh_config())


class NativeAdapterTests(unittest.TestCase):
    def test_server_confirmed_slow_partial_request(self):
        cfg = fresh_config()
        plan = {"addresses": {"cdn": "192.0.2.1"}}
        value = {"provider": "yandex", "direction": "upload", "status": "ok",
                 "duration_seconds": 15, "bytes": 3000000, "mbps": 1.6,
                 "accounting": "server_received_bytes",
                 "streams": [{"bytes": 3000000, "http_status": 0, "stats_events": 300,
                              "completed_requests": 0, "remote_ips": ["192.0.2.1"]}]}
        with patch("agent.native_probe._invoke", return_value=(0, value)):
            self.assertEqual(execute(cfg, "yandex", "upload", plan, 25)["mbps"], 1.6)
            value["streams"][0]["remote_ips"] = ["192.0.2.2"]
            with self.assertRaises(ProbeError):
                execute(cfg, "yandex", "upload", plan, 25)

    def test_invalid_native_output_fails_closed(self):
        cfg = fresh_config()
        with patch("agent.native_probe._invoke", return_value=(0, {"status": "ok"})):
            with self.assertRaises(ProbeError):
                execute(cfg, "yandex", "download", {"addresses": {}}, 25)


@unittest.skipUnless(os.getenv("STOLAS_NATIVE_REAL") == "1", "Requires built image and local iperf3")
class NativeContainerTests(unittest.TestCase):
    def test_real_loopback_cycle(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen(["iperf3", "-s", "-4", "-B", "127.0.0.1", "-p", str(port)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                self.fail("Local iperf3 server did not listen")
            time.sleep(0.1)
            cfg = fresh_config()
            cfg.update(seconds=1, process_timeout=15, parallel=2, min_interval=0,
                       retry_delay=0, reserve_every=1)
            cfg["route"]["mode"] = "off"
            cfg["measurement"].update(yandex=False, selectel=False,
                nominal_mbps={"download": 1, "upload": 1}, reserve_operators={"local": "test"})
            for group in cfg["server_groups"].values():
                group["servers"] = []
            cfg["server_groups"]["primary"]["servers"] = [
                {"id": "local", "host": "127.0.0.1", "ports": [port],
                 "min_download_mbps": 0, "min_upload_mbps": 0}]
            with tempfile.TemporaryDirectory() as directory:
                store = Store(directory)
                r = Runner(cfg, store).run()
                self.assertEqual(r["status"], "ok", r)
                self.assertEqual(r["schema_version"], 2)
                self.assertFalse(r["wan_alert"])
                for direction in ("download", "upload"):
                    self.assertGreater(r["directions"][direction]["selected"]["mbps"], 0)
                self.assertEqual(store.latest()["id"], r["id"])
        finally:
            server.terminate()
            server.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
