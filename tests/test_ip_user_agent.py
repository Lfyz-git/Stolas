"""Local TLS witnesses exercise bounded workers and the isolated guard process.

The localhost PEM fixtures are public test-only credentials, never server secrets.
"""
import copy
import io
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from agent import __version__, probes
from agent.config import DEFAULT
from agent.runner import Runner
from agent.probe_worker import ProbeSession
from agent.storage import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures"
# Synthetic HTTP responses only. No requests are sent to these IPs.
PUBLIC = socket.inet_ntoa(bytes([8, 8, 8, 8]))
OTHER = socket.inet_ntoa(bytes([1, 1, 1, 1]))
QUOTED = ('"' + PUBLIC + '"').encode()
USER_AGENT = "Stolas/" + __version__


class UserAgentTests(unittest.TestCase):
    def test_non_public_witness(self):
        for value in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.0.1",
                      "0.0.0.0", "192.0.2.1", "198.51.100.1", "203.0.113.1",
                      *(socket.inet_ntoa(bytes(parts)) for parts in (
                          (169, 254, 1, 1), (100, 64, 0, 1), (224, 0, 0, 1),
                          (240, 0, 0, 1), (192, 0, 0, 8), (255, 255, 255, 255)))):
            with self.subTest(value=value), patch.object(probes.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value = io.BytesIO(
                    ('"' + value + '"').encode())
                with self.assertRaisesRegex(probes.ProbeError, "invalid_public_ipv4"):
                    probes._read_public_ip("https://example.test/ip", 1)

    def test_strict_response_formats(self):
        for body, valid in [(PUBLIC.encode() + b'\n', True), (QUOTED, True),
                            (b'{"ip":"203.0.113.4"}', False), (b'"::1"', False),
                            (b'"203.0.113.4" trailing', False), (b'null', False),
                            (b'<html>203.0.113.4</html>', False), (b'123', False),
                            (b'"203.0.113.4"' + b' ' * 200, False)]:
            with self.subTest(body=body), patch.object(probes.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.read.return_value = body
                if valid:
                    self.assertIn(probes._read_public_ip("https://example.test", 1), (PUBLIC,))
                else:
                    with self.assertRaisesRegex(probes.ProbeError, "invalid_ipv4"):
                        probes._read_public_ip("https://example.test", 1)


    def test_request_carries_version_without_relaxing_transport(self):
        for body in (PUBLIC.encode(), QUOTED):
            with patch.object(probes.urllib.request, "build_opener") as build:
                build.return_value.open.return_value.__enter__.return_value = io.BytesIO(body)
                self.assertEqual(probes._read_public_ip("https://example.test/ip", 3), PUBLIC)
            handlers = build.call_args.args
            self.assertIsInstance(handlers[0], urllib.request.ProxyHandler)
            self.assertEqual(handlers[0].proxies, {})
            self.assertIsInstance(handlers[1], probes.NoRedirect)
            request = build.return_value.open.call_args.args[0]
            self.assertIsInstance(request, urllib.request.Request)
            self.assertEqual(request.full_url, "https://example.test/ip")
            self.assertEqual(request.get_header("User-agent"), USER_AGENT)
            self.assertEqual(build.return_value.open.call_args.kwargs["timeout"], 3)

class LocalHttpsProbeTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        requests = self.requests
        self.responses = []
        responses = self.responses

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("User-Agent")))
                # Reproduce a witness that stalls for urllib's default identity.
                if self.headers.get("User-Agent") != USER_AGENT or self.path == "/slow":
                    time.sleep(3.5)
                self.send_response(200)
                body = QUOTED
                if self.path == "/transition" and responses:
                    body = responses.pop(0)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (OSError, ssl.SSLError):
                    pass  # Expected when a bounded probe times out.

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(FIXTURES / "localhost-test-cert.pem", FIXTURES / "localhost-test-key.pem")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(lambda: thread.join(timeout=3))
        self.addCleanup(self.server.shutdown)
        environment = patch.dict(os.environ, {"SSL_CERT_FILE": str(FIXTURES / "localhost-test-cert.pem"),
                                               "HTTPS_PROXY": "http://127.0.0.1:1", "https_proxy": "http://127.0.0.1:1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.base = "https://127.0.0.1:" + str(self.server.server_port)

    def child_environment(self, startup_delay=0, stalled_dns=False, stalled_host=False):
        import sys
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        starts = directory / "starts"
        script = "import time, pathlib, socket\n"
        script += "with pathlib.Path(" + repr(str(starts)) + ").open('a') as log: log.write('started\\n')\n"
        script += "time.sleep(" + repr(startup_delay) + ")\n"
        if stalled_dns:
            script += "real_resolve = socket.getaddrinfo\ndef resolve(host, *args, **kwargs):\n"
            script += "    if host == 'stalled.example.test': time.sleep(30)\n"
            script += "    return real_resolve(host, *args, **kwargs)\nsocket.getaddrinfo = resolve\n"
        if stalled_host:
            script += "real_host = socket.gethostbyname\ndef host_lookup(host):\n"
            script += "    if host == 'stalled.example.test': time.sleep(30)\n"
            script += "    return real_host(host)\nsocket.gethostbyname = host_lookup\n"
        (directory / "sitecustomize.py").write_text(script)
        environment = patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join([str(directory), *sys.path])})
        environment.start()
        self.addCleanup(environment.stop)
        return starts

    def route_config(self, paths):
        cfg = copy.deepcopy(DEFAULT)
        cfg["route"].update(public_ip_urls=[self.base + path for path in paths],
                             expected_public_cidrs=[PUBLIC + "/32"], source_timeout=3)
        return cfg

    @unittest.skipUnless(shutil.which("ip"), "Real route lookup requires iproute2")
    def test_guard_slow_interpreter_startup_keeps_fast_three_second_witness(self):
        starts = self.child_environment(startup_delay=3.6)
        result = probes.guard(self.route_config(["/json"]), "127.0.0.1")
        self.assertTrue(result["verified"])
        self.assertEqual(starts.read_text().splitlines(), ["started"])
        self.assertEqual(self.requests, [("/json", USER_AGENT)])

    @unittest.skipUnless(shutil.which("ip") and shutil.which("iperf3"), "Real measurement requires iproute2 and iperf3")
    def test_complete_local_iperf_measurement_with_required_guard_and_timeout_fallback(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        server = subprocess.Popen(["iperf3", "-s", "-B", "127.0.0.1", "-p", str(port)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: server.wait(timeout=5))
        self.addCleanup(server.terminate)
        for attempt in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                if server.poll() is not None:
                    self.fail("Local iperf3 server exited")
                time.sleep(0.02)
        else:
            self.fail("Local iperf3 server did not start")
        cfg = self.route_config(["/slow", "/json"])
        cfg.update(seconds=1, parallel=1, min_interval=0, retry_delay=0, reserve_every=100)
        cfg["route"]["source_timeout"] = 1
        template = cfg["server_groups"]["primary"]["servers"][0]
        cfg["server_groups"]["primary"]["servers"] = [dict(template, id="local-iperf-test", host="127.0.0.1",
                                                           ports=[port], min_download_mbps=0, min_upload_mbps=0)]
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            result = Runner(cfg, store).run()
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual(store.latest()["id"], result["id"])
        sample = result["primary"]
        self.assertTrue(sample["valid"])
        self.assertGreater(sample["download"]["mbps"], 0)
        self.assertGreater(sample["upload"]["mbps"], 0)
        for direction in ("download", "upload"):
            self.assertIsNotNone(sample[direction]["tcp_retransmits"])
        self.assertEqual(len(sample["route_checks"]), 4)
        for check in sample["route_checks"]:
            self.assertTrue(check["verified"])
            self.assertEqual(check["sources"][0]["reason"], "timeout")
            self.assertEqual(check["sources"][1]["ip"], PUBLIC)

    @unittest.skipUnless(shutil.which("ip"), "Real route lookup requires iproute2")
    def test_session_stalled_witness_retires_worker_after_successful_fallback(self):
        starts = self.child_environment(stalled_dns=True)
        cfg = self.route_config(["/json"])
        cfg["route"].update(public_ip_urls=["https://stalled.example.test/ip", self.base + "/json"], source_timeout=.25)
        with ProbeSession() as session:
            for _ in range(2):
                started = time.monotonic()
                result = probes.guard(cfg, "127.0.0.1", timeout=2)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertTrue(result["verified"])
                self.assertEqual(result["sources"][0]["reason"], "timeout")
                self.assertIsNone(session.process)
            self.assertEqual(session.timings["probe_process_starts"], 2)
        self.assertEqual(len(starts.read_text().splitlines()), 2)

    def test_session_dns_timeout_preserves_classification_and_next_resolution(self):
        self.child_environment(stalled_host=True)
        with ProbeSession() as session:
            # Start the worker first so this specifically exercises an in-flight
            # resolver timeout, rather than a legitimate startup-budget expiry.
            self.assertEqual(probes.resolve("127.0.0.1", timeout=5), "127.0.0.1")
            started = time.monotonic()
            with self.assertRaisesRegex(probes.ProbeError, "dns_error"):
                probes.resolve("stalled.example.test", timeout=.5)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertIsNone(session.process)
            self.assertEqual(probes.resolve("127.0.0.1", timeout=5), "127.0.0.1")
            self.assertEqual(session.timings["probe_process_starts"], 2)

    @unittest.skipUnless(shutil.which("ip"), "Real route lookup requires iproute2")
    def test_session_hard_deadline_includes_startup_and_worker_is_reaped(self):
        self.child_environment(startup_delay=30)
        with ProbeSession() as session:
            started = time.monotonic()
            with self.assertRaisesRegex(probes.ProbeError, "route_verification_unavailable") as error:
                probes.guard(self.route_config(["/json"]), "127.0.0.1", timeout=.5)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertFalse(error.exception.details["allow_measurement"])
            self.assertIsNone(session.process)
            self.assertGreaterEqual(session.timings["probe_startup_seconds"], .4)

    @unittest.skipUnless(shutil.which("ip"), "Real route lookup requires iproute2")
    def test_wan_changes_at_each_phase_boundary_block_measurement(self):
        # Each fresh HTTPS observation can change while a worker is reused.
        # Exercise download post-check, upload pre-check and upload post-check.
        for changed_check in (1, 2, 3):
            with self.subTest(changed_check=changed_check):
                self.requests.clear()
                self.responses[:] = [QUOTED] * changed_check + [OTHER.encode()]
                cfg = self.route_config(["/transition"])
                cfg.update(min_interval=0, retry_delay=0)
                cfg["server_groups"]["primary"]["servers"][0]["host"] = "127.0.0.1"
                cfg["server_groups"]["additional"]["servers"] = []
                cfg["server_groups"]["emergency"]["servers"] = []
                measurement = {"mbps": 1000, "measured_seconds": 10, "tcp_retransmits": 0}
                with tempfile.TemporaryDirectory() as directory, patch.object(probes, "measure", return_value=measurement) as measure:
                    result = Runner(cfg, Store(directory)).run()
                self.assertEqual(result["status"], "route_blocked")
                self.assertEqual(len(result["attempts"][0]["route_checks"]), changed_check + 1)
                self.assertEqual(measure.call_count, 1 if changed_check < 3 else 2)
                self.assertEqual(len(self.requests), changed_check + 1)
                self.assertEqual(result["timings"]["probe_process_starts"], 1)
