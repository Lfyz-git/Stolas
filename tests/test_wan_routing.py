import copy
import io
import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent import events, probes
from agent.config import DEFAULT, load, fresh_config
from pathlib import Path
import socket

PUBLIC = socket.inet_ntoa(bytes([8, 8, 8, 8]))
OTHER = socket.inet_ntoa(bytes([1, 1, 1, 1]))
from agent.runner import Runner
from agent.storage import Store


class WanRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(DEFAULT)
        self.cfg.update(min_interval=0, retry_delay=0)
        self.cfg["route"].update(expected_public_cidrs=[PUBLIC + "/32"], min_confirmations=2)
        self.cfg["route"]["public_ip_urls"] = self.cfg["route"]["public_ip_urls"][:3]
        self.route = subprocess.CompletedProcess([], 0, '[{"dev":"eth0","gateway":"192.168.1.1"}]', "")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(self.tmp.name)
        self.log = io.StringIO()
        original = events.logger.handlers[:], events.logger.level, events.logger.propagate
        def restore():
            events.logger.handlers[:], level, events.logger.propagate = original
            events.logger.setLevel(level)
        self.addCleanup(restore)
        events.configure("fixture", self.log)

    def guard(self, values):
        with patch.object(probes.subprocess, "run", return_value=self.route), patch.object(probes, "probe_public_ip", side_effect=values):
            return probes._guard(self.cfg, "203.0.113.50")

    def cycle(self, check, low=False):
        metric = {"mbps": 1 if low else 900, "tcp_retransmits": 0, "measured_seconds": 10}
        with patch.object(probes, "resolve", side_effect=lambda host, timeout: "203.0.113.51" if host == DEFAULT["server_groups"]["primary"]["servers"][0]["host"] else "203.0.113.52"), patch.object(probes, "guard", side_effect=check if isinstance(check, Exception) else None, return_value=check), patch.object(probes, "measure", return_value=metric) as measure:
            result = Runner(self.cfg, self.store).run()
        return result, measure

    def test_default_order_and_saved_settings(self):
        for cfg in (DEFAULT, fresh_config()):
            self.assertEqual(cfg["route"]["public_ip_urls"][:2],
                             ["https://checkmyip.com/raw", "https://yandex.ru/internet/api/v0/ip"])
        route = self.cfg["route"]
        route.update(public_ip_urls=["https://a.example.test", "https://b.example.test"],
                     source_timeout=4, verification_timeout=11)
        path = Path(self.tmp.name) / "settings.json"
        path.write_text(json.dumps(self.cfg))
        self.assertEqual(load(path)["route"], route)

    def test_non_public_is_not_an_observation(self):
        check = self.guard(["127.0.0.1", PUBLIC, PUBLIC])
        self.assertTrue(check["verified"])
        self.assertNotIn("warning", check)
        self.assertEqual(check["sources"][0]["status"], "error")
        self.assertEqual(check["sources"][0]["reason"], "invalid_public_ipv4")
        with self.assertRaisesRegex(probes.ProbeError, "route_verification_unavailable"):
            self.guard(["127.0.0.1"] * 3)
        with self.assertRaisesRegex(probes.ProbeError, "route_public_ip_mismatch"):
            self.guard(["127.0.0.1", OTHER, "10.0.0.1"])

    def test_vpn_then_two_allowed_sources_continue_without_false_verification(self):
        data = self.guard([OTHER, PUBLIC, PUBLIC])
        self.assertEqual(data["verification_status"], "mixed")
        self.assertFalse(data["verified"])
        self.assertFalse(data["egress_verified"])
        self.assertTrue(data["allow_measurement"])
        result, measure = self.cycle(data)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(measure.call_count, 2)
        self.assertEqual(self.store.latest(), result)
        self.assertEqual(result["warnings"], ["mixed_routing"])
        self.assertEqual(len(result["attempts"][0]["route_checks"][0]["sources"]), 3)
        records = [json.loads(line) for line in self.log.getvalue().splitlines()]
        warnings = [r for r in records if r["event"] == "wan_check_warning"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["level"], "WARNING")
        self.assertEqual(warnings[0]["test_id"], result["id"])
        self.assertEqual(warnings[0]["reason"], "mixed_routing")

    def test_no_allowed_ip_or_lte_cannot_start_measurement(self):
        for values in ([OTHER] * 3, [OTHER, "203.0.113.1", "203.0.113.2"]):
            with self.assertRaises(probes.ProbeError) as error:
                self.guard(values)
            self.assertFalse(error.exception.details["egress_verified"])
            result, measure = self.cycle(error.exception)
            self.assertEqual(result["status"], "route_blocked")
            measure.assert_not_called()

    def test_unavailable_sources_and_insufficient_confirmations_fail_closed(self):
        for values in ([probes.ProbeError("timeout")] * 3, [PUBLIC, probes.ProbeError("timeout"), probes.ProbeError("dns_error")]):
            with self.assertRaisesRegex(probes.ProbeError, "route_verification_unavailable"):
                self.guard(values)

    def test_explicit_local_route_mismatch_overrides_mixed_https_evidence(self):
        self.cfg["route"]["gateway"] = "192.168.1.2"
        with patch.object(probes.subprocess, "run", return_value=self.route), patch.object(probes, "probe_public_ip") as source, self.assertRaisesRegex(probes.ProbeError, "route_gateway_mismatch"):
            probes._guard(self.cfg, "203.0.113.50")
        source.assert_not_called()

    def test_mixed_routing_never_claims_confirmed_wan_degradation(self):
        data = self.guard([OTHER, PUBLIC, PUBLIC])
        result, _ = self.cycle(data, low=True)
        self.assertEqual(result["status"], "low_confirmed")
        self.assertFalse(result["wan_alert"])
