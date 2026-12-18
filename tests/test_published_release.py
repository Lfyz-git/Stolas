"""Opt-in acceptance test against an actual GitHub Release on a disposable host.

Run once on native x86_64 and once on native aarch64. No mocked downloads,
package installs, builds, health checks, updates or rollback transactions.
"""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
VERSION = os.getenv("STOLAS_PUBLISHED_RELEASE", "")
HAS_TOOLS = (ROOT / "tools/deploy.py").is_file()


@unittest.skipUnless(HAS_TOOLS and VERSION and sys.platform.startswith("linux"),
                     "Set STOLAS_PUBLISHED_RELEASE=v0.6.7 on a disposable native Docker host")
class PublishedReleaseTests(unittest.TestCase):
    def test_published_archive_install_update_and_failed_build_preserve_data(self):
        from tools import install, resources
        self.assertRegex(VERSION, r"^v\d+\.\d+\.\d+$")
        docker = shutil.which("docker")
        self.assertTrue(docker and shutil.which("script"))
        with tempfile.TemporaryDirectory(prefix="stolas-published-") as directory:
            work = Path(directory)
            target = work / "installation"
            binary = work / "bin"
            binary.mkdir()
            env = {**install.clean_env(), "PATH": str(binary) + os.pathsep + os.environ["PATH"],
                   "DOCKER_CONFIG": str(work / "docker-client")}

            def command(args, check=True, **kwargs):
                return subprocess.run(args, env=env, text=True, capture_output=True,
                                      check=check, timeout=900, **kwargs)

            # Fail before changing anything if this is not an empty test namespace.
            for kind, name in (("container", "stolas"), ("image", "stolas:" + VERSION[1:]),
                               ("volume", "stolas_stolas-data")):
                self.assertNotEqual(command([docker, kind, "inspect", name], check=False).returncode, 0,
                                    "Use a disposable Docker host with no existing Stolas resources")
            arch = command([docker, "info", "--format", "{{.Architecture}}"]).stdout.strip()
            self.assertIn(arch, ("x86_64", "aarch64"))
            self.assertEqual(arch, os.environ["STOLAS_RELEASE_ARCH"])
            override = work / "offline.yaml"
            override.write_text("services:\n  stolas:\n    build:\n      network: none\n")
            builds = work / "builds"
            damage = work / "damage"
            # Force the REAL installer builds to execute every RUN offline. The
            # source archive and Dockerfile stay unchanged. Base-image pulls and
            # GitHub downloads remain possible; RUN cannot contact Alpine CDN.
            (binary / "docker").write_text("#!" + sys.executable + "\n" + f'''
import os, pathlib, sys
args = sys.argv[1:]
if 'compose' in args and 'build' in args:
    args[args.index('build') + 1:args.index('build') + 1] = ['--no-cache']
    index = args.index('build')
    if '--progress' in args:
        index = args.index('--progress')
    args[index:index] = ['-f', {str(override)!r}]
    with open({str(builds)!r}, 'a') as log:
        log.write('offline uncached build\\n')
    if pathlib.Path({str(damage)!r}).exists():
        package = next(pathlib.Path('.stolas/build/config/apk/{arch}').glob('libcrypto3-*.apk'))
        package.write_bytes(b'damaged test payload')
os.execv({docker!r}, [{docker!r}] + args)
''')
            (binary / "docker").chmod(0o755)

            def terminal(args, answers, expected=0):
                result = command(["script", "--quiet", "--return", "--command", shlex.join(args), "/dev/null"],
                                 input=answers, check=False)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                return result.stdout

            def latest():
                api = resources.read_env(target)
                return install.request_json("http://127.0.0.1:" + api["STOLAS_PORT"],
                                            "/v1/results/latest", api["STOLAS_API_TOKEN"])

            try:
                # bootstrap fetches the real Release asset and SHA256SUMS over TLS.
                terminal(["sh", str(ROOT / "bootstrap.sh"), "--dir", str(target), "--ref", VERSION,
                          "--configure-only"], "off\napply\n")
                self.assertTrue((target / ".stolas/build/config/apk/BUNDLED").is_file())
                with socket.socket() as listener:
                    listener.bind(("127.0.0.1", 0))
                    port = listener.getsockname()[1]
                config = target / ".env"
                config.write_text(re.sub(r"STOLAS_PORT=\d+", "STOLAS_PORT=" + str(port), config.read_text()))
                # First container installation and subsequent update both use
                # stolas update -> versioned bootstrap -> published asset.
                update = ["sh", str(target / "stolas"), "update", "--version", VERSION]
                terminal(update, "apply\nlater\n")
                sample = {"id": "published-release-retained", "started_epoch": 1, "status": "ok"}
                command([docker, "exec", "stolas", "python3", "-c",
                         "from agent.storage import Store; Store('/data').save(" + repr(sample) + ",100)"])
                before = {name: (target / name).read_bytes() for name in (".env", "config/local.json", "compose.yaml")}
                volume = resources.read_env(target)["STOLAS_DATA_VOLUME"]
                volume_before = command([docker, "volume", "inspect", volume]).stdout
                terminal(update, "apply\nlater\n")
                self.assertEqual(latest(), sample)
                journal = json.loads((target / ".stolas/state/transaction.json").read_text())
                restore_point = target / journal["backup"]
                self.assertTrue((restore_point / "state.json").is_file())
                damage.touch()
                failed = terminal(update, "apply\n", expected=1)
                self.assertIn("SHA-256", failed)
                self.assertEqual(latest(), sample)
                self.assertTrue((restore_point / "state.json").is_file())
                self.assertEqual(json.loads((target / ".stolas/state/transaction.json").read_text())["phase"], "rolled_back")
                for name, content in before.items():
                    self.assertEqual((target / name).read_bytes(), content)
                self.assertEqual(command([docker, "volume", "inspect", volume]).stdout, volume_before)
                self.assertEqual(len(builds.read_text().splitlines()), 3)
            finally:
                # Only resources whose names were proven absent before this test.
                command([docker, "rm", "-f", "stolas"], check=False)
                command([docker, "volume", "rm", "stolas_stolas-data"], check=False)
                command([docker, "image", "rm", "stolas:" + VERSION[1:]], check=False)
