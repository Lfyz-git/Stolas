import contextlib
import copy
import io
import json
import http.cookiejar
import os
from pathlib import Path
import tempfile
import subprocess
import time
import unittest
from unittest.mock import patch
import urllib.request
import urllib.error
import uuid

ROOT = Path(__file__).resolve().parents[1]
HAS_TOOLS = (ROOT / "tools/integrate.py").exists()
if HAS_TOOLS:
    from tools import integrate, install


@unittest.skipUnless(HAS_TOOLS, "Integration wizard is not shipped in Core image")
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "n8n").mkdir()
        self.options = dict(mode="api", endpoint="http://127.0.0.1:8080", url="https://n8n.example.test", key="private-api-key", chat_id="123", hours=3, timezone="Etc/UTC")
        self.api = dict(STOLAS_API_TOKEN="a" * 40, STOLAS_LISTEN="127.0.0.1", STOLAS_PORT="8080")
        self.data = integrate.workflow(ROOT, self.options)
        self.output = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.output)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)


    def test_ambiguous_previous_post_never_repeats(self):
        path = self.root / "n8n/install-state.json"
        path.write_text(json.dumps(dict(url=self.options["url"], pending="workflow", credentials=[])))
        with patch.object(integrate, "request_json") as request:
            with self.assertRaisesRegex(ValueError, "мог создать"):
                integrate.connect_n8n(self.root, self.options, self.api, self.data)
        request.assert_not_called()

    def test_paginated_projects_scope_credentials_and_workflow_to_selection(self):
        credentials = [
            dict(id="foreign", name="Other project secret name", type="telegramApi", shared=[dict(projectId="empty")]),
            dict(id="telegram", name="Telegram", type="telegramApi", shared=[dict(projectId="chosen")]),
            dict(id="header", name="Stolas", type="httpHeaderAuth", shared=[dict(project=dict(id="chosen"))]),
        ]
        responses = [
            dict(data=[]),
            dict(data=[dict(id="empty", name="Empty")], nextCursor="page/2"),
            dict(data=[dict(id="chosen", name="Chosen")]),
            dict(data=credentials), dict(id="workflow"), {"nodes": []},
        ]
        with patch.object(integrate, "request_json", side_effect=responses) as request, patch("builtins.input", side_effect=["2", "1", "select", "1", "connect"]):
            self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, self.data))
        self.assertEqual([c.args[1] for c in request.call_args_list], [
            "/workflows?limit=1", "/projects?limit=100", "/projects?limit=100&cursor=page%2F2", "/credentials?limit=100", "/workflows", "/workflows/workflow"])
        payload = request.call_args_list[-2].args[3]
        self.assertEqual(payload["projectId"], "chosen")
        self.assertNotIn("active", payload)  # Public API creates inactive workflows.
        refs = {n["name"]: n["credentials"] for n in payload["nodes"] if "credentials" in n}
        self.assertEqual(refs["Telegram alert"]["telegramApi"]["id"], "telegram")
        for name in ("Run Stolas", "Read summary"):
            self.assertEqual(refs[name]["httpHeaderAuth"]["id"], "header")
        self.assertNotIn("Other project secret name", self.output.getvalue())
        state = json.loads((self.root / "n8n/install-state.json").read_text())
        self.assertEqual(state["workflow_id"], "workflow")
        self.assertNotIn("pending", state)
        for path in (self.root / "n8n").iterdir():
            self.assertNotIn(self.options["key"], path.read_text())

    def test_empty_project_remains_selectable_without_borrowing_credentials(self):
        responses = [dict(data=[]), dict(data=[dict(id="empty", name="Empty")]),
                     dict(data=[dict(id="foreign", name="Foreign Telegram", type="telegramApi", shared=[dict(projectId="other")])])]
        with patch.object(integrate, "request_json", side_effect=responses) as request, patch("builtins.input") as prompt:
            self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, self.data))
        prompt.assert_not_called()
        self.assertEqual(request.call_count, 3)
        self.assertIn("Telegram credential не найден", self.output.getvalue())
        self.assertNotIn("Foreign Telegram", self.output.getvalue())
        self.assertFalse((self.root / "n8n/install-state.json").exists())
        exported = json.loads((self.root / "n8n/local.json").read_text())
        self.assertFalse(exported["active"])
        self.assertFalse(any("credentials" in n for n in exported["nodes"]))

    def test_community_personal_creation_readback_and_repeat(self):
        saved = {}
        calls = []
        def request(base, path, key, body=None, n8n=False):
            calls.append((path, copy.deepcopy(body)))
            self.assertTrue(n8n)
            if path == "/workflows?limit=1":
                return {"data": []}
            if path == "/projects?limit=100":
                raise install.ServiceRequestError("HTTP 403: feat:projectRole:admin; project:list", status=403, license_required=True)
            if path == "/credentials?limit=100":
                return {"data": [{"id": "bot", "type": "telegramApi", "name": "Chosen bot"}]}
            if path == "/credentials":
                self.assertNotIn("projectId", body)
                self.assertEqual(body["data"], {"name": "Authorization", "value": "Bearer " + self.api["STOLAS_API_TOKEN"]})
                return {"id": "own-header"}
            if path == "/workflows":
                self.assertNotIn("projectId", body)
                self.assertNotIn("active", body)
                saved.update(copy.deepcopy(body), id="created", active=False)
                return saved
            if path == "/workflows/created":
                return saved
            self.fail("Unexpected Public API path")
        with patch.object(integrate, "request_json", side_effect=request), patch("builtins.input", side_effect=["personal", "1", "create", "connect"]):
            self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, self.data))
        self.assertIn("feat:projectRole:admin", self.output.getvalue())
        self.assertIn("Три назначения", self.output.getvalue())
        self.assertIn("готовность не подтверждена", self.output.getvalue())
        saved["name"] = "Operator's custom name"
        with patch.object(integrate, "request_json", side_effect=request), patch("builtins.input") as prompt:
            self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, self.data))
            changed = copy.deepcopy(self.data)
            changed["name"] = "New settings"
            self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, changed))
        prompt.assert_not_called()
        self.assertEqual(sum(path == "/workflows" for path, body in calls), 1)
        self.assertEqual(sum(path == "/credentials" for path, body in calls), 1)
        self.assertEqual(saved["name"], "Operator's custom name")
        state = json.loads((self.root / "n8n/install-state.json").read_text())
        for name in ("Run Stolas", "Read summary", "Telegram alert"):
            wrong = copy.deepcopy(saved)
            next(n for n in wrong["nodes"] if n["name"] == name)["credentials"] = {}
            with patch.object(integrate, "request_json", return_value=wrong):
                self.assertFalse(integrate.check_assignments(self.options, state))
        for path in (self.root / "n8n").iterdir():
            self.assertNotIn(self.options["key"], path.read_text())
            self.assertNotIn(self.api["STOLAS_API_TOKEN"], path.read_text())

    def test_projects_capability_fallback_and_auth_denial(self):
        for status in (401, 403):
            with self.subTest(status=status), patch.object(integrate, "request_json", side_effect=install.ServiceRequestError("HTTP " + str(status), status=status)) as request, patch("builtins.input") as prompt:
                self.assertIsNone(integrate.projects_or_import(self.options))
            prompt.assert_not_called()
            self.assertEqual(request.call_count, 1)
        for result in ({"data": []}, install.ServiceRequestError("HTTP 403", status=403), install.ServiceRequestError("HTTP 404", status=404)):
            with self.subTest(result=type(result).__name__), patch.object(integrate, "request_json", side_effect=[{"data": []}, result]), patch("builtins.input", return_value="personal"):
                self.assertEqual(integrate.projects_or_import(self.options), [])
        with patch.object(integrate, "request_json", side_effect=[{"data": []}, install.ServiceRequestError("HTTP 403", status=403)]), patch("builtins.input", return_value="export"):
            self.assertIsNone(integrate.projects_or_import(self.options))

    def test_missing_credentials_and_incomplete_posts_never_report_ready(self):
        for listing in ({"data": []}, install.ServiceRequestError("HTTP 403", status=403)):
            with patch.object(integrate, "request_json", side_effect=[listing]), patch("builtins.input") as prompt:
                self.assertFalse(integrate.connect_n8n(self.root, self.options, self.api, self.data, projects=[]))
            prompt.assert_not_called()
        telegram = {"data": [{"id": "bot", "type": "telegramApi", "name": "Bot"}]}
        for result in ({}, install.ServiceRequestError("timeout")):
            with self.subTest(result=type(result).__name__), patch.object(integrate, "request_json", side_effect=[telegram, result]), patch("builtins.input", side_effect=["1", "create", "connect"]):
                with self.assertRaises(RuntimeError):
                    integrate.connect_n8n(self.root, self.options, self.api, self.data, projects=[])
            path = self.root / "n8n/install-state.json"
            self.assertEqual(json.loads(path.read_text())["pending"], "httpHeaderAuth")
            with patch.object(integrate, "request_json") as request, self.assertRaisesRegex(ValueError, "мог создать"):
                integrate.connect_n8n(self.root, self.options, self.api, self.data, projects=[])
            request.assert_not_called()
            path.unlink()
        with patch.object(integrate, "request_json", side_effect=[telegram, {"id": "header"}, install.ServiceRequestError("timeout")]), patch("builtins.input", side_effect=["1", "create", "connect"]):
            with self.assertRaises(RuntimeError):
                integrate.connect_n8n(self.root, self.options, self.api, self.data, projects=[])
        state = json.loads((self.root / "n8n/install-state.json").read_text())
        self.assertEqual(state["pending"], "workflow")
        self.assertEqual(state["credentials"][0]["id"], "header")

    def test_credential_pagination_and_cycle_fail_closed(self):
        pages = [{"data": [{"id": "bot", "name": "Bot", "type": "telegramApi", "data": {"secret": "do-not-retain"}}], "nextCursor": "next/page"}, {"data": [{"id": "header", "type": "httpHeaderAuth"}]}]
        with patch.object(integrate, "request_json", side_effect=pages) as request:
            items = integrate.list_credentials(self.options)
        self.assertEqual({c["id"] for c in items}, {"bot", "header"})
        self.assertNotIn("do-not-retain", json.dumps(items))
        self.assertEqual(request.call_args.args[1], "/credentials?limit=100&cursor=next%2Fpage")
        for method in (integrate.list_projects, integrate.list_credentials):
            with patch.object(integrate, "request_json", return_value={"data": [], "nextCursor": "loop"}), self.assertRaises(ValueError):
                method(self.options)

    def test_named_secret_free_export_and_terminal_only_header(self):
        self.installed_core()
        (self.root / "config").mkdir()
        (self.root / "config/local.json").write_text(json.dumps({"node": "Узел-52"}))
        data = integrate.workflow(self.root, {**self.options, "hours": 6})
        self.assertEqual(data["name"], "Stolas — Узел-52 — 6h monitoring")
        data["active"] = True
        data["nodes"][0]["credentials"] = {"httpHeaderAuth": {"id": "foreign"}}
        self.assertTrue(integrate.connect_n8n(self.root, {**self.options, "mode": "export"}, self.api, data))
        exported = json.loads((self.root / "n8n/local.json").read_text())
        self.assertFalse(exported["active"])
        self.assertFalse(any("credentials" in n for n in exported["nodes"]))
        self.assertNotIn(self.api["STOLAS_API_TOKEN"], json.dumps(exported))
        for name in ("Run Stolas", "Read summary", "Telegram alert"):
            self.assertIn(name, self.output.getvalue())
        with patch.object(integrate, "read_api") as read, patch.object(integrate.sys.stdout, "isatty", return_value=False):
            self.assertEqual(integrate.show_credential(self.root), 2)
        read.assert_not_called()
        with patch.dict(os.environ, {"CI": "true"}), patch.object(integrate.sys.stdout, "isatty", return_value=True), patch.object(integrate.sys.stdin, "isatty", return_value=True):
            self.assertEqual(integrate.show_credential(self.root, self.api), 2)
        self.assertNotIn(self.api["STOLAS_API_TOKEN"], self.output.getvalue())
        with patch.dict(os.environ, {"CI": ""}), patch.object(integrate.sys.stdout, "isatty", return_value=True), patch.object(integrate.sys.stdin, "isatty", return_value=True):
            self.assertEqual(integrate.show_credential(self.root, self.api), 0)
        self.assertIn("Type=Header Auth\nCredential=Stolas API — Узел-52\nName=Authorization\nValue=Bearer " + self.api["STOLAS_API_TOKEN"], self.output.getvalue())

    def test_binding_selects_endpoint_once_and_preserves_saved_proxy(self):
        facts = self.installed_core()
        for previous, endpoint in (({}, "http://192.0.2.8:8080"),
                                   ({"endpoint": "https://stolas.example.test"}, "https://stolas.example.test")):
            with self.subTest(previous=previous), patch("builtins.input", side_effect=["remote", "1", "192.0.2.8:8080"]) as prompt, patch.object(integrate.environment, "port_state", return_value="free"):
                api = dict(self.api)
                options = integrate.collect_topology(api, facts, self.root, previous)
            self.assertEqual(prompt.call_count, 3)
            self.assertEqual(options["endpoint"], endpoint)
            self.assertEqual(api["STOLAS_LISTEN"], "192.0.2.8")

    def installed_core(self):
        (self.root / ".env").write_text("".join(k + "=" + v + "\n" for k, v in self.api.items()))
        (self.root / "n8n/stolas.json").write_bytes((ROOT / "n8n/stolas.json").read_bytes())
        return {"docker": {"available": True}, "n8n": [], "addresses": [], "stolas": [], "timezone": "Etc/UTC"}

    def test_separate_export_wizard_never_asks_api_key_or_restarts_core(self):
        facts = self.installed_core()
        facts["timezone"] = "Europe/Moscow"
        (self.root / "n8n/settings.json").write_text(json.dumps({"timezone": "Europe/Berlin"}))
        original = (self.root / ".env").read_bytes()
        with patch.dict(os.environ, {"TZ": "Etc/UTC"}), patch.object(integrate.environment, "discover", return_value=facts), patch.object(integrate.environment, "port_state", return_value="free"), patch.object(integrate, "docker_command", return_value=["docker", "compose"]), patch.object(integrate, "request_json", return_value={"status": "ready"}), patch.object(integrate, "run") as run, patch("builtins.input", side_effect=["native", "123", "", "", "trusted", "apply"]) as prompt, patch("getpass.getpass") as secret:
            self.assertEqual(integrate.integrate(self.root, "export"), 0)
        secret.assert_not_called(); run.assert_not_called()
        self.assertEqual((self.root / ".env").read_bytes(), original)
        self.assertFalse(any("Часовой пояс" in c.args[0] for c in prompt.call_args_list))
        exported = json.loads((self.root / "n8n/local.json").read_text(encoding="utf-8"))
        self.assertEqual(exported["settings"]["timezone"], "Europe/Moscow")
        for node in exported["nodes"]:
            if node["name"] in ("Settings", "Summary settings"):
                self.assertIn('"timezone": "Europe/Moscow"', node["parameters"]["jsCode"])

    def test_failed_network_change_restores_core_and_keeps_manual_export(self):
        facts = self.installed_core()
        original = (self.root / ".env").read_bytes()
        def topology(api, *args):
            api["STOLAS_LISTEN"] = "172.18.0.1"
            return dict(topology="docker", docker_id="abc", endpoint="http://172.18.0.1:8080")
        with patch.object(integrate.environment, "discover", return_value=facts), patch.object(integrate, "collect_topology", side_effect=topology), patch.object(integrate, "validate_discovered_endpoint"), patch.object(integrate, "docker_command", return_value=["docker", "compose"]), patch.object(integrate, "check_connection", side_effect=RuntimeError("exception-private-secret")), patch.object(integrate, "run") as run, patch("builtins.input", side_effect=["123", "", "", "trusted", "apply"]):
            self.assertEqual(integrate.integrate(self.root, "export"), 2)
        self.assertEqual((self.root / ".env").read_bytes(), original)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all("up" in call.args[0] for call in run.call_args_list))
        self.assertTrue((self.root / "n8n/local.json").exists())
        self.assertNotIn("exception-private-secret", self.output.getvalue())

    def test_wildcard_requires_separate_confirmation_and_a_client_endpoint(self):
        facts = self.installed_core()
        facts["networks"] = {}
        def collect(answers):
            with patch("builtins.input", side_effect=answers), patch.object(integrate.environment, "port_state", return_value="free"):
                return integrate.collect_topology(self.api, facts, self.root)
        with self.assertRaises(install.Cancel):
            collect(["remote", "1", "0.0.0.0:8080", "cancel"])
        options = collect(["remote", "1", "0.0.0.0:8080", "allow_bind", "https://stolas.example.test"])
        self.assertEqual(self.api["STOLAS_BIND_CONFIRMED"], "1")
        self.assertEqual(self.api["STOLAS_LISTEN"], "0.0.0.0")
        self.assertEqual(options["endpoint"], "https://stolas.example.test")
        cfg = copy.deepcopy(install.DEFAULT)
        cfg["route"]["mode"] = "off"
        install.validate_plan(dict(api=self.api, config=cfg))
        self.api.pop("STOLAS_BIND_CONFIRMED")
        with self.assertRaises(ValueError):
            install.validate_plan(dict(api=self.api, config=cfg))



@unittest.skipUnless(HAS_TOOLS and os.getenv("STOLAS_N8N_INTEGRATION") == "1", "Opt-in isolated pinned n8n API integration")
class RealN8nTests(unittest.TestCase):
    def test_project_api_denial_and_personal_import_with_real_n8n(self):
        name = "stolas-n8n-test-" + uuid.uuid4().hex[:12]
        image = "docker.n8n.io/n8nio/n8n:2.42.6@sha256:526daa38b68e923cc00c5280d18b4da5d489f115a73bdbf3b8e452b184197a9a"
        def docker(*args):
            return subprocess.run(["docker", *args], capture_output=True, text=True, check=True, timeout=120).stdout.strip()
        docker("run", "-d", "--name", name, "-p", "127.0.0.1::5678",
               "-e", "TZ=Etc/UTC", "-e", "GENERIC_TIMEZONE=Etc/UTC",
               "-e", "N8N_ENCRYPTION_KEY=isolated-fixture-only-never-deployed",
               "-e", "N8N_DIAGNOSTICS_ENABLED=false", "-e", "N8N_VERSION_NOTIFICATIONS_ENABLED=false",
               "-e", "N8N_PERSONALIZATION_ENABLED=false", "-e", "N8N_SECURE_COOKIE=false", image)
        self.addCleanup(docker, "rm", "-fv", name)
        port = docker("port", name, "5678/tcp").rsplit(":", 1)[1]
        base = "http://127.0.0.1:" + port
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        def rest(path, body=None):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", "browser-id": "stolas-ci"})
            with opener.open(req, timeout=10) as response:
                value = json.load(response)
                return value.get("data", value)
        deadline = time.monotonic() + 100
        while True:
            try:
                # Liveness is available before migrations and routes are ready.
                with opener.open(base + "/healthz/readiness", timeout=2):
                    break
            except OSError as error:
                if isinstance(error, urllib.error.HTTPError):
                    error.close()
                if time.monotonic() >= deadline:
                    self.fail("isolated n8n failed to start")
                time.sleep(.5)
        # This is fixture setup in a disposable instance, never the user's n8n.
        rest("/rest/owner/setup", {"email": "ci@example.test", "firstName": "Stolas", "lastName": "CI", "password": "FixtureOnlyN8n123!"})
        key = rest("/rest/api-keys", {"label": "Stolas integration test", "scopes": ["project:list", "credential:list", "credential:create", "workflow:create", "workflow:read", "workflow:list"], "expiresAt": None})["rawApiKey"]
        # Different from the disposable n8n container's UTC default: the host
        # zone already verified by the wizard must survive the actual API import.
        options = dict(mode="api", endpoint="http://127.0.0.1:8080", url=base, key=key, chat_id="123", hours=3, timezone="Europe/Moscow")
        for kind, values in (("telegramApi", {"accessToken": "123:fixture-not-a-real-bot", "baseUrl": "https://api.telegram.org"}), ("httpHeaderAuth", {"name": "Authorization", "value": "Bearer " + "a" * 40})):
            integrate.request_json(base + "/api/v1", "/credentials", key, {"name": "Existing " + kind, "type": kind, "data": values}, n8n=True)
        before = integrate.list_credentials(options)
        request = urllib.request.Request(base + "/api/v1/projects?limit=100",
                                         headers={"X-N8N-API-KEY": key})
        with self.assertRaises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(denied.exception.code, 403)
        with denied.exception as response:
            message = json.load(response)["message"]
        self.assertIn("license", message.lower())
        project_id = before[0]["projects"][0]["id"]
        workflows_before = integrate.request_json(base + "/api/v1", "/workflows", key, n8n=True)["data"]
        with tempfile.TemporaryDirectory() as directory, patch("getpass.getpass", return_value=key):
            root = Path(directory)
            (root / "n8n").mkdir()
            (root / "n8n/stolas.json").write_bytes((ROOT / "n8n/stolas.json").read_bytes())
            (root / ".env").write_text("STOLAS_LISTEN=127.0.0.1\nSTOLAS_PORT=8080\nSTOLAS_API_TOKEN=" + "a" * 40 + "\n")
            (root / "n8n/settings.json").write_text(json.dumps({"timezone": "Europe/Moscow", "chat_id": "456"}))
            originals = {path: path.read_bytes() for path in (root / ".env", root / "n8n/settings.json")}
            facts = dict(docker={"available": True}, stolas=[], n8n=[], addresses=[], timezone="Europe/Moscow")
            # A changed bind must not be applied when the project preflight fails.
            answers = ["remote", "1", "192.0.2.8:8080", "123", "", "", base, "trusted", "apply", "export"]
            with contextlib.redirect_stdout(io.StringIO()) as output, patch.object(integrate.environment, "discover", return_value=facts), patch.object(integrate.environment, "port_state", return_value="free"), patch.object(integrate, "run") as run, patch.object(integrate, "check_connection") as health, patch("builtins.input", side_effect=answers):
                self.assertEqual(integrate.integrate(root, "api"), 2)
            run.assert_not_called(); health.assert_not_called()
            self.assertIn("project:list", output.getvalue())
            self.assertIn("Импорт:", output.getvalue())
            self.assertNotIn(key, output.getvalue())
            self.assertEqual({p: p.read_bytes() for p in originals}, originals)
            self.assertFalse((root / "n8n/install-state.json").exists())
            self.assertEqual(integrate.request_json(base + "/api/v1", "/workflows", key, n8n=True)["data"], workflows_before)
            exported = json.loads((root / "n8n/local.json").read_text())
            self.assertFalse(exported["active"])
            self.assertNotIn(key, json.dumps(exported))
            # Exercise the real wizard's Public API Personal path and readback.
            with contextlib.redirect_stdout(io.StringIO()) as output, patch("builtins.input", side_effect=["personal", "1", "select", "1", "connect"]):
                self.assertFalse(integrate.connect_n8n(root, options, {"STOLAS_API_TOKEN": "a" * 40}, exported))
            self.assertIn("Три назначения", output.getvalue())
            state = json.loads((root / "n8n/install-state.json").read_text())
            workflow = integrate.request_json(base + "/api/v1", "/workflows/" + state["workflow_id"], key, n8n=True)
            with contextlib.redirect_stdout(io.StringIO()), patch("builtins.input") as prompt:
                self.assertFalse(integrate.connect_n8n(root, options, {"STOLAS_API_TOKEN": "a" * 40}, exported))
            prompt.assert_not_called()
            self.assertEqual(len(integrate.request_json(base + "/api/v1", "/workflows", key, n8n=True)["data"]), len(workflows_before) + 1)
        self.assertFalse(workflow["active"])
        self.assertEqual(workflow["settings"]["timezone"], "Europe/Moscow")
        self.assertTrue(any(r["projectId"] == project_id for r in workflow["shared"]))
        self.assertEqual({c["id"] for c in before}, {c["id"] for c in integrate.list_credentials(options)})
        for node in (n for n in workflow["nodes"] if n["name"] in ("Telegram alert", "Run Stolas", "Read summary")):
            self.assertTrue(node["credentials"])
