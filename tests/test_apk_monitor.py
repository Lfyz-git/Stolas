"""Offline monitor contracts: no live network and no GitHub mutations."""
import copy
import hashlib
import io
import json
from pathlib import Path
import tarfile
import unittest
from unittest.mock import Mock, patch
import urllib.error

HAS_TOOLS = (Path(__file__).resolve().parents[1] / "tools/monitor_apk.py").exists()
if HAS_TOOLS:
    from tools import lock_apk, monitor_apk as monitor


def archive(records):
    data = "\n\n".join("\n".join(k + ":" + v for k, v in r.items()) for r in records).encode()
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        member = tarfile.TarInfo("APKINDEX")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return output.getvalue()


@unittest.skipUnless(HAS_TOOLS, "Maintainer tools are outside the production image")
class ApkMonitorTests(unittest.TestCase):
    def setUp(self):
        self.payload = b"synthetic APK"
        self.release = dict(version="v0.6.6", sha="a" * 40, main_sha="b" * 40)
        self.lock = dict(base="alpine:3.23", roots=["app"], architectures={})
        self.indexes = {}
        for arch in lock_apk.ARCHITECTURES:
            self.lock["architectures"][arch] = [self.package(arch, "app", "1-r0")]
            self.indexes[arch] = archive([dict(P="app", V="1-r0")])
        self.http = patch.object(lock_apk.urllib.request, "urlopen", side_effect=self.response).start()
        self.addCleanup(patch.stopall)
        self.sleep = patch.object(lock_apk.time, "sleep").start()

    def package(self, arch, name, version):
        return dict(name=name, version=version, sha256=hashlib.sha256(self.payload).hexdigest(),
                    url=f"https://dl-cdn.alpinelinux.org/alpine/v3.23/main/{arch}/{name}-{version}.apk")

    def response(self, url, **kwargs):
        arch = url.rsplit("/", 2)[1]
        return io.BytesIO(self.indexes[arch] if url.endswith("APKINDEX.tar.gz") else self.payload)

    def inspect(self, current=None):
        return monitor.inspect(self.release, self.lock, current or self.lock)

    def test_no_updates_is_read_only_and_never_notifies(self):
        original = copy.deepcopy(self.lock)
        report = self.inspect()
        self.assertEqual(report["status"], "up_to_date")
        self.assertEqual(self.lock, original)
        api = Mock()
        self.assertEqual(monitor.notify(api, report), "none")
        api.call.assert_not_called(); api.pages.assert_not_called()
        self.assertEqual(self.http.call_count, 4)  # Two indices + two unique pins.

    def test_new_apk_is_reported_against_release_even_when_main_updated(self):
        current = copy.deepcopy(self.lock)
        for arch in lock_apk.ARCHITECTURES:
            self.indexes[arch] = archive([dict(P="app", V="2-r0")])
            current["architectures"][arch] = [self.package(arch, "app", "2-r0")]
        report = self.inspect(current)
        self.assertEqual(report["status"], "updates_available")
        self.assertEqual(len(report["updates"]), 2)
        self.assertEqual(len(report["unreleased"]), 2)
        self.assertTrue(all(r["old"] == "1-r0" and r["new"] == "2-r0" for r in report["updates"]))

    def test_dependency_closure_adds_provider_and_removes_obsolete_dependency(self):
        for arch in lock_apk.ARCHITECTURES:
            self.lock["architectures"][arch].append(self.package(arch, "old-lib", "1-r0"))
            self.indexes[arch] = archive([dict(P="app", V="1-r0", D="so:libnew.so.1=1"),
                dict(P="new-lib", V="1-r0", p="so:libnew.so.1=1"), dict(P="old-lib", V="1-r0")])
        report = self.inspect()
        self.assertEqual(report["status"], "updates_available")
        self.assertEqual({(r["package"], r["old"], r["new"]) for r in report["updates"]},
                         {("new-lib", None, "1-r0"), ("old-lib", "1-r0", None)})

    def test_architectures_are_resolved_independently(self):
        self.indexes["aarch64"] = archive([dict(P="app", V="2-r0")])
        report = self.inspect()
        self.assertEqual(report["updates"], [dict(architecture="aarch64", package="app", old="1-r0", new="2-r0")])

    def test_confirmed_404_is_distinct_from_updates_and_transient_404_recovers(self):
        url = self.lock["architectures"]["x86_64"][0]["url"]
        remaining = 2
        def response(address, **kwargs):
            nonlocal remaining
            if address == url and remaining:
                remaining -= 1
                raise urllib.error.HTTPError(url, 404, "fixture", {}, None)
            return self.response(address, **kwargs)
        self.http.side_effect = response
        report = self.inspect()
        self.assertEqual(report["status"], "pinned_package_unavailable")
        self.assertEqual({r["reason"] for r in report["unavailable"]}, {"http_404"})
        self.assertEqual({r["source"] for r in report["unavailable"]}, {"release", "main"})
        remaining = 1
        self.assertEqual(self.inspect()["status"], "up_to_date")

    def test_network_and_malformed_index_fail_without_update_notifications(self):
        for response in (urllib.error.URLError(TimeoutError("private detail")), io.BytesIO(b"not an index")):
            with self.subTest(response=type(response).__name__):
                self.http.side_effect = None
                if isinstance(response, Exception):
                    self.http.side_effect = response
                else:
                    self.http.return_value = response
                report = self.inspect()
                self.assertEqual(report["status"], "check_failed")
                self.assertNotIn("private detail", json.dumps(report))
                api = Mock()
                self.assertEqual(monitor.notify(api, report), "none")
                api.call.assert_not_called()
        self.http.side_effect = [TimeoutError(), io.BytesIO(self.payload)]
        self.assertEqual(monitor.pinned_status(self.lock["architectures"]["x86_64"][0]), None)

    def test_hash_mismatch_is_not_silently_accepted(self):
        self.lock["architectures"]["aarch64"][0]["sha256"] = "0" * 64
        report = self.inspect()
        self.assertEqual(report["status"], "pinned_package_unavailable")
        self.assertEqual({r["reason"] for r in report["unavailable"]}, {"sha256_mismatch"})

    def test_notification_lifecycle_is_idempotent_and_recovers_partial_update(self):
        self.indexes["aarch64"] = archive([dict(P="app", V="2-r0")])
        report = self.inspect()
        api = Mock()
        api.pages.return_value = []
        self.assertEqual(monitor.notify(api, report), "created")
        payload = api.call.call_args.args[1]
        self.assertIn("@Lfyz-git", payload["body"])
        self.assertEqual(payload["assignees"], ["Lfyz-git"])
        issue = dict(number=7, body=payload["body"], user=dict(login="github-actions[bot]"))
        api.reset_mock(); api.pages.return_value = [issue]
        report["release"]["main_sha"] = "c" * 40  # Code-only main changes do not spam.
        self.assertEqual(monitor.notify(api, report), "unchanged")
        api.call.assert_not_called()
        report["updates"][0]["new"] = "3-r0"
        api.pages.side_effect = [[issue], []]
        self.assertEqual(monitor.notify(api, report), "updated")
        self.assertEqual([c.args[0] for c in api.call.call_args_list], ["/issues/7/comments", "/issues/7"])
        comment = dict(body=api.call.call_args_list[0].args[1]["body"], user=dict(login="github-actions[bot]"))
        api.reset_mock(); api.pages.side_effect = [[issue], [comment]]
        self.assertEqual(monitor.notify(api, report), "updated")
        api.call.assert_called_once()  # Retry after PATCH failed: no duplicate comment.
        self.assertEqual(api.call.call_args.kwargs["method"], "PATCH")

    def test_latest_publication_resolves_tag_and_reads_release_and_main_snapshots(self):
        api = Mock()
        api.pages.return_value = [dict(tag_name="v0.6.5", published_at="2026-10-01", draft=False),
                                 dict(tag_name="v0.6.6", published_at="2026-11-01", draft=False),
                                 dict(tag_name="v0.7.0", published_at="2026-12-01", draft=True)]
        api.call.side_effect = [dict(object=dict(type="tag", sha="d" * 40)),
                               dict(object=dict(type="commit", sha="a" * 40)),
                               dict(default_branch="main"), dict(sha="b" * 40)]
        api.lock.side_effect = [self.lock, copy.deepcopy(self.lock)]
        release, published, current = monitor.baselines(api)
        self.assertEqual(release, self.release)
        self.assertEqual([c.args[0] for c in api.lock.call_args_list], ["a" * 40, "b" * 40])
        self.assertEqual(api.call.call_args_list[0].args[0], "/git/ref/tags/v0.6.6")
        self.assertEqual(published, current)

    def test_github_key_stays_on_api_host_and_posts_are_not_retried(self):
        api = monitor.GitHub("Lfyz-git/Stolas", "synthetic-api-secret")
        for method, status in (("GET", 302), ("POST", 503)):
            with self.subTest(method=method), patch.object(monitor.urllib.request, "build_opener") as build:
                opened = build.return_value.open
                opened.side_effect = urllib.error.HTTPError("https://api.github.com", status, "private response", {}, None)
                with self.assertRaises(ValueError) as error:
                    api.call("/issues", method=method)
                opened.assert_called_once()
                self.assertNotIn("synthetic-api-secret", str(error.exception))
                self.assertNotIn("private response", str(error.exception))
                request = opened.call_args.args[0]
                self.assertEqual(request.full_url, "https://api.github.com/repos/Lfyz-git/Stolas/issues")
                self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-api-secret")
                self.assertIs(build.call_args.args[0], monitor.NoRedirect)
                self.assertIsNone(monitor.NoRedirect().redirect_request(
                    request, None, 302, "redirect", {}, "https://example.test"))
