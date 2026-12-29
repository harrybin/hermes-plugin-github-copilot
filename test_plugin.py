"""Tests for the Hermes plugin: bridge download/install/start (real Node + Copilot) and provider registration (stubbed Hermes).

Tests that start the bridge need Node.js 20.19+ (20.x) or 22.12+, network access to GitHub and a signed-in Copilot CLI.
Set COPILOT_BRIDGE_SOURCE=<bridge checkout> to install from a local bridge instead of the pinned release.
"""

import http.server
import importlib.util
import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NEEDS_BRIDGE = not os.environ.get("CI")  # CI has no Copilot login


def load(name, file="bridge_process.py"):
    return load_from(name, ROOT / file)


def load_from(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Isolated(unittest.TestCase):
    """Each test gets its own runtime directory and port, and leaves the environment as it found it."""

    def setUp(self):
        self._env = dict(os.environ)
        self.tmp = Path(tempfile.mkdtemp())
        os.environ["COPILOT_BRIDGE_RUNTIME_DIR"] = str(self.tmp / "runtime")
        os.environ["HERMES_HOME"] = str(self.tmp / "home")
        for k in ("COPILOT_BRIDGE_BASE_URL", "COPILOT_BRIDGE_API_KEY", "COPILOT_BRIDGE_PORT"):
            os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        time.sleep(1)  # let a stopped bridge release its files before cleanup
        shutil.rmtree(self.tmp, ignore_errors=True)


@unittest.skipUnless(NEEDS_BRIDGE, "needs Node.js and a signed-in Copilot CLI")
class Bridge(Isolated):
    def test_downloads_pinned_release_installs_and_serves(self):
        os.environ.pop("COPILOT_BRIDGE_SOURCE", None)  # the real download of the pinned tag
        os.environ["COPILOT_BRIDGE_PORT"] = "18781"
        bp = load("bp_download")
        self.assertFalse(bp.is_healthy())
        try:
            url = bp.ensure_running()
            self.assertEqual(url, "http://127.0.0.1:18781/v1")
            runtime = bp.runtime_dir()
            self.assertEqual(runtime.name, f"v{bp.BRIDGE_VERSION}-{bp.BRIDGE_COMMIT[:12]}")
            self.assertTrue((runtime / "node_modules" / "@microsoft" / "copilot-sdk").is_dir())
            self.assertEqual(bp.ensure_running(), url, "second call reuses the running bridge")
            models = bp.list_models()
            self.assertIn("auto", models)
            self.assertIn("fusion", models)
            self.assertIn("fusion-900k", models, "Hermes shows `-900k` as a Large context switch")
            self.assertNotIn("fusion-1m", models)
            self.assert_loopback_only(18781)
            self.assertFalse((ROOT / "node_modules").exists(), "nothing is installed into the plugin directory")
        finally:
            bp.stop()
        self.assertFalse(bp.is_healthy())

    def test_snapshots_share_one_install_and_prune_old_versions(self):
        # Hermes may import the plugin from per-process copies of its directory.
        source = os.environ.get("COPILOT_BRIDGE_SOURCE")
        if not source:
            self.skipTest("set COPILOT_BRIDGE_SOURCE to a bridge checkout (avoids a second download)")
        os.environ["COPILOT_BRIDGE_PORT"] = "18782"
        old = self.tmp / "runtime" / "v0.0.1"  # a bridge from an older plugin version
        old.mkdir(parents=True)
        for snap in ("snap1", "snap2"):
            (self.tmp / snap).mkdir()
            shutil.copy2(ROOT / "bridge_process.py", self.tmp / snap / "bridge_process.py")
        bp1 = load_from("bp_snap1", self.tmp / "snap1" / "bridge_process.py")
        try:
            bp1.ensure_running()
            runtime = bp1.runtime_dir()
            self.assertTrue(runtime.name.startswith("local-"))
            self.assertTrue(old.exists(), "old runtimes are retained rather than guessed/deleted")
            self.assertIn("auto", bp1.list_models())
        finally:
            bp1.stop()
        bp2 = load_from("bp_snap2", self.tmp / "snap2" / "bridge_process.py")
        started = time.monotonic()
        self.assertEqual(bp2.runtime_dir(), runtime, "a fresh snapshot reuses the installed bridge")
        self.assertLess(time.monotonic() - started, 5, "reuse must not reinstall")
        self.assertEqual(sorted(p.name for p in (self.tmp / "runtime").iterdir()), sorted([runtime.name, old.name]), "no staging leftovers")

    def assert_loopback_only(self, port):
        # The machine's own non-loopback address (no packet is sent for a UDP connect).
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("192.0.2.1", 9))
                lan = s.getsockname()[0]
            except OSError:
                lan = None
        if not lan or lan.startswith("127."):
            return
        with self.assertRaises(OSError, msg=f"bridge must not accept connections on {lan}"):
            socket.create_connection((lan, port), timeout=2).close()


class Process(Isolated):
    def test_bound_bootstrap_probes_only_the_supplied_endpoint_without_proxy(self):
        bp = load("bp_bound_bootstrap")
        key = "fixture-only-key-not-for-production"
        calls = []

        class BridgeHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"bridge_version": bp.BRIDGE_VERSION}).encode())

            def log_message(self, *_):
                pass

        # BaseHTTPRequestHandler serves HTTP without HTTPServer's reverse lookup at bind time.
        with mock.patch.object(socket, "gethostbyaddr", side_effect=AssertionError("unexpected reverse lookup")), \
                socketserver.TCPServer(("127.0.0.1", 0), BridgeHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/v1"
                with mock.patch.dict(os.environ, {
                    "COPILOT_BRIDGE_BASE_URL": "https://unused.invalid/v1",
                    "COPILOT_BRIDGE_API_KEY": "unused-fixture-credential-never-sent",
                    "http_proxy": "http://unused.invalid:1",
                    "no_proxy": "",
                }), mock.patch.object(bp, "base_url", side_effect=AssertionError("ambient URL read")), \
                        mock.patch.object(bp, "api_key", side_effect=AssertionError("ambient key read")):
                    self.assertEqual(bp.ensure_image_bridge(url, api_key=key), url)
                self.assertEqual(calls, [("/v1/sessions", f"Bearer {key}")])
            finally:
                server.shutdown()
                thread.join()

    def test_bound_bootstrap_starts_managed_bridge_on_supplied_port(self):
        bp = load("bp_bound_start")
        key = "fixture-only-key-not-for-production"
        # Exercise the actual child-process startup and authenticated retry, with no npm or Copilot.
        fixture = '''\
import http.server, json, os, socketserver
from unittest import mock

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        authorized = self.headers.get("Authorization") == "Bearer " + os.environ["BRIDGE_API_KEY"]
        self.send_response(200 if authorized and self.path == "/v1/sessions" else 401)
        self.end_headers()
        self.wfile.write(json.dumps({"bridge_version": VERSION}).encode())

# A numeric loopback fixture must not consult the host's reverse resolver.
with mock.patch("socket.gethostbyaddr", side_effect=AssertionError("unexpected reverse lookup")):
    socketserver.TCPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
'''
        (self.tmp / "server.mjs").write_text(f"VERSION = {bp.BRIDGE_VERSION!r}\n" + fixture, encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            bind_port = sock.getsockname()[1]
        endpoint = f"http://127.0.0.1:{bind_port}/v1"
        with mock.patch.object(bp, "_which", return_value=sys.executable), \
                mock.patch.object(bp, "runtime_dir", return_value=self.tmp), \
                mock.patch.dict(os.environ, {"COPILOT_BRIDGE_BASE_URL": "https://unused.invalid/v1",
                                             "COPILOT_BRIDGE_PORT": "1",
                                             "COPILOT_BRIDGE_API_KEY": "unused-fixture-credential-never-sent"}):
            try:
                self.assertEqual(bp.ensure_image_bridge(endpoint, api_key=key, managed_port=bind_port, wait=8),
                                 endpoint)
                self.assertIsNotNone(bp._proc)
                self.assertIsNone(bp._proc.poll())
            finally:
                bp.stop()
                if bp._log_handle is not None:
                    bp._log_handle.close()

    def test_recognizes_microsoft_sdk_install(self):
        os.environ["COPILOT_BRIDGE_SOURCE"] = str(self.tmp)
        bp = load("bp_microsoft_sdk")
        (self.tmp / "server.mjs").touch()
        (self.tmp / "package.json").write_text("{}", encoding="utf-8")
        (self.tmp / "package-lock.json").write_text("{}", encoding="utf-8")
        sdk = self.tmp / "node_modules" / "@microsoft" / "copilot-sdk"
        sdk.mkdir(parents=True)
        self.assertFalse(bp._has_deps(self.tmp))
        (sdk / "package.json").write_text("{}", encoding="utf-8")
        self.assertTrue(bp._has_deps(self.tmp))

    def test_port_used_by_a_server_rejecting_our_key_is_reported(self):
        class Reject(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.end_headers()

            def log_message(self, *a):
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), Reject) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            os.environ["COPILOT_BRIDGE_PORT"] = str(srv.server_address[1])
            try:
                bp = load("bp_foreign")
                self.assertEqual(bp._probe(), "foreign")
                with self.assertRaisesRegex(RuntimeError, "COPILOT_BRIDGE_PORT"):
                    bp.ensure_running(wait=2)
            finally:
                srv.shutdown()
                thread.join()

    def test_unmanaged_url_is_never_spawned(self):
        os.environ["COPILOT_BRIDGE_BASE_URL"] = "http://127.0.0.1:1/v1"
        bp = load("bp_unmanaged")
        with self.assertRaises(RuntimeError):
            bp.ensure_running(wait=1)

    def test_installed_bridge_start_retains_other_versions(self):
        os.environ["COPILOT_BRIDGE_SOURCE"] = str(self.tmp)
        for name in ("server.mjs", "package.json", "package-lock.json"):
            (self.tmp / name).write_text("{}" if name != "server.mjs" else "", encoding="utf-8")
        bp = load("bp_prune")
        base = self.tmp / "runtime"
        target = base / bp._runtime_key()
        (target / "node_modules" / "@microsoft" / "copilot-sdk").mkdir(parents=True)
        for name in bp.BRIDGE_FILES:
            shutil.copy2(self.tmp / name, target / name)
        (target / "node_modules" / "@microsoft" / "copilot-sdk" / "package.json").write_text("{}")
        (base / "v0.0.1").mkdir()
        (base / "v0.0.1" / "server.mjs").write_text("")
        stale = base / ".staging-old-v0.0.0-1"
        stale.mkdir()
        fresh = base / ".staging-abc"
        fresh.mkdir()
        self.assertEqual(bp.runtime_dir(), target)
        self.assertEqual(sorted(p.name for p in base.iterdir()), sorted([target.name, "v0.0.1", fresh.name, stale.name]))

    def _fake_bridge(self, version=None):
        import subprocess
        if version is None:
            version = load("bp_fake_version").BRIDGE_VERSION
        body = json.dumps({"bridge_version": version}).encode()
        code = ("import http.server,socketserver,sys\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                f"    def do_GET(self):\n        self.send_response(200); self.end_headers(); self.wfile.write({body!r})\n"
                "    def log_message(self,*a): pass\n"
                "socketserver.TCPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            free = s.getsockname()[1]
        os.environ["COPILOT_BRIDGE_PORT"] = str(free)
        proc = subprocess.Popen([sys.executable, "-c", code, str(free)])
        self.addCleanup(proc.wait, timeout=5)  # unittest runs cleanups in reverse order
        self.addCleanup(proc.kill)
        bp = load("bp_restart")
        expected_state = "ok" if version == bp.BRIDGE_VERSION else "foreign"
        for _ in range(50):
            if bp._probe() == expected_state:
                break
            time.sleep(0.1)
        self.assertEqual(bp._probe(), expected_state)
        return bp, proc

    def test_load_has_no_gateway_restart_hook(self):
        bp, proc = self._fake_bridge()
        os.environ["_HERMES_GATEWAY"] = "1"
        self.assertFalse(hasattr(bp, "restart_with_gateway"))
        self.assertFalse(hasattr(bp, "stop_running_bridge"))
        self.assertIsNone(proc.poll())
        self.assertEqual(bp._probe(), "ok")

    def test_other_bridge_version_is_rejected_without_stopping_it(self):
        bp, proc = self._fake_bridge(version="0.0.1")
        self.assertEqual(bp.running_version(), "0.0.1")
        self.assertEqual(bp._probe(), "foreign")
        self.assertIsNone(proc.poll())

    def test_non_gateway_process_never_stops_bridge(self):
        bp, proc = self._fake_bridge()
        os.environ.pop("_HERMES_GATEWAY", None)
        self.assertFalse(hasattr(bp, "restart_with_gateway"))
        self.assertIsNone(proc.poll())

    def test_unmanaged_bridge_has_no_stop_hook(self):
        bp, proc = self._fake_bridge()
        os.environ["_HERMES_GATEWAY"] = "1"
        os.environ["COPILOT_BRIDGE_BASE_URL"] = bp.base_url()
        self.assertFalse(hasattr(bp, "stop_running_bridge"))
        self.assertIsNone(proc.poll())

    def test_pinned_bridge_file_urls_and_hashes(self):
        bp = load("bp_url")
        for name, expected in bp.BRIDGE_FILE_SHA256.items():
            self.assertEqual(bp.bridge_url(name),
                             f"https://raw.githubusercontent.com/{bp.BRIDGE_REPO}/{bp.BRIDGE_COMMIT}/{name}")
            self.assertRegex(expected, r"^[0-9a-f]{64}$")
        self.assertEqual(bp.DEFAULT_PORT, 8788)

    def test_children_get_no_console_window(self):
        bp = load("bp_hidden")
        kw = bp._hidden(detach=True)
        if sys.platform == "win32":
            import subprocess
            self.assertTrue(kw["creationflags"] & subprocess.CREATE_NO_WINDOW)
            self.assertEqual(kw["startupinfo"].wShowWindow, 0)
            self.assertTrue(bp._hidden()["creationflags"] & subprocess.CREATE_NO_WINDOW)
        else:
            self.assertTrue(kw["start_new_session"])


class SpawnEnvironment(unittest.TestCase):
    """The bridge and npm must not come from, or inherit, Hermes' packaged tool directories."""

    @unittest.skipUnless(sys.platform == "win32", "packaged Hermes (WindowsApps) is Windows-only")
    def test_clean_path_drops_hermes_packaged_tool_dirs(self):
        bp = load("bp_env")
        parts = [
            r"C:\Program Files\WindowsApps\NousResearchInc.HermesAgent_2026.1_arm64__x\app\resources\agent-payload\tools\gh-2.97.0-win32-arm64\bin",
            r"C:\Program Files\nodejs",
            r"C:\Users\me\bin",
            r"C:\Users\me\AppData\Local\Temp\hermes-provider-plugins-x\app\resources\agent-payload",
        ]
        cleaned = bp._clean_path(os.pathsep.join(parts)).split(os.pathsep)
        self.assertEqual(cleaned, [r"C:\Program Files\nodejs", r"C:\Users\me\bin"])

    def test_child_env_drops_copilot_cli_path(self):
        bp = load("bp_child_env")
        with mock.patch.dict(os.environ, {"COPILOT_CLI_PATH": "C:/elsewhere/copilot.exe"}):
            env = bp._child_env(PORT="1")
        self.assertNotIn("COPILOT_CLI_PATH", env)
        self.assertEqual(env["PORT"], "1")

    def test_child_env_does_not_leak_provider_tokens(self):
        bp = load("bp_child_env_tokens")
        with mock.patch.dict(os.environ, {
            "OPENAI_API_KEY": "secret-openai",
            "COPILOT_GITHUB_TOKEN": "secret-copilot",
            "GH_TOKEN": "secret-github",
            "GITHUB_TOKEN": "secret-github-2",
        }):
            env = bp._child_env(PORT="1")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("COPILOT_GITHUB_TOKEN", env)
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_weak_api_key_override_is_rejected(self):
        bp = load("bp_weak_key")
        with mock.patch.dict(os.environ, {"COPILOT_BRIDGE_API_KEY": "short"}):
            with self.assertRaisesRegex(RuntimeError, "32"):
                bp.api_key()

    def test_root_and_named_profile_pass_same_absolute_usage_file_to_bridge(self):
        bp = load("bp_usage_env")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            root = Path(tmp) / "Custom Hermes Home"
            os.environ.pop("COPILOT_BRIDGE_USAGE_FILE", None)
            for home in (root, root / "profiles" / "work"):
                with self.subTest(home=home):
                    os.environ["HERMES_HOME"] = str(home)
                    expected = root / "logs" / "copilot-bridge-usage.jsonl"
                    self.assertEqual(Path(bp._child_env()["COPILOT_BRIDGE_USAGE_FILE"]), expected)

    def test_child_and_reader_agree_on_usage_override(self):
        bp = load("bp_usage_override")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            root = Path(tmp) / "Custom Hermes Home"
            os.environ["HERMES_HOME"] = str(root / "profiles" / "work")
            for override, expected in (
                (str(root / "explicit.jsonl"), root / "explicit.jsonl"),
                ("logs/custom usage.jsonl", root / "logs" / "custom usage.jsonl"),
            ):
                with self.subTest(override=override):
                    os.environ["COPILOT_BRIDGE_USAGE_FILE"] = override
                    self.assertEqual(bp.usage_path(), expected)
                    self.assertEqual(bp._child_env()["COPILOT_BRIDGE_USAGE_FILE"], str(expected))

    def test_native_data_roots_without_home_override(self):
        bp = load("bp_native_usage")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            home = Path(tmp) / "User Home"
            local = home / "AppData" / "Local"
            os.environ.pop("HERMES_HOME", None)
            os.environ.pop("COPILOT_BRIDGE_USAGE_FILE", None)
            os.environ["LOCALAPPDATA"] = str(local)
            os.environ["HERMES_DATA_DIR_SUFFIX"] = "-preview"
            for platform, expected in (("win32", local / "hermes-preview"),
                                       ("linux", home / ".hermes-preview"),
                                       ("darwin", home / ".hermes-preview")):
                with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform), \
                        mock.patch.object(Path, "home", return_value=home):
                    self.assertEqual(bp.usage_path(), expected / "logs" / "copilot-bridge-usage.jsonl")

    def test_clean_path_keeps_unrelated_dirs(self):
        bp = load("bp_clean")
        value = os.pathsep.join([str(Path("/opt/python3")), str(Path("/usr/local/bin"))])
        self.assertEqual(bp._clean_path(value), value)

    def test_which_skips_hermes_packaged_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            packaged = Path(tmp) / "WindowsApps" / "NousResearchInc.HermesAgent_1" / "agent-payload" / "node"
            user = Path(tmp) / "nodejs"
            exe = "npm.cmd" if sys.platform == "win32" else "npm"
            for d in (packaged, user):
                d.mkdir(parents=True)
                (d / exe).write_text("")
                (d / exe).chmod(0o755)
            old = os.environ["PATH"]
            os.environ["PATH"] = os.pathsep.join([str(packaged), str(user)])
            try:
                bp = load("bp_which")
                self.assertEqual(Path(bp._which("npm")).parent, user)
                self.assertNotIn("agent-payload", bp._child_env()["PATH"])
                os.environ["PATH"] = str(packaged)
                self.assertEqual(Path(bp._which("npm")).parent, packaged, "packaged node is the last resort")
            finally:
                os.environ["PATH"] = old


class UsageDashboard(unittest.TestCase):
    def setUp(self):
            import json
            from datetime import datetime, timedelta, timezone

            self.tmp = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
            self.usage_file = self.tmp / "copilot-bridge-usage.jsonl"
            self._env = mock.patch.dict(os.environ, {
                "COPILOT_BRIDGE_USAGE_FILE": str(self.usage_file),
                "HERMES_HOME": str(self.tmp / "home"),
            })
            self._env.start()
            self.addCleanup(self._env.stop)

            class Router:
                def get(self, _path):
                    return lambda function: function

            fastapi = types.ModuleType("fastapi")
            fastapi.APIRouter = Router
            old_fastapi = sys.modules.get("fastapi")
            sys.modules["fastapi"] = fastapi
            try:
                self.api = load_from("copilot_bridge_dashboard_api", ROOT / "dashboard" / "plugin_api.py")
            finally:
                if old_fastapi is None:
                    sys.modules.pop("fastapi", None)
                else:
                    sys.modules["fastapi"] = old_fastapi

            now = datetime.now(timezone.utc)
            def event(event_type, ago=0, **fields):
                return {"type": event_type, "ts": (now - timedelta(days=ago)).isoformat(), **fields}

            entries = [
                event("request", model="model-a", ai_units=0.1, prompt_tokens=100, completion_tokens=20,
                      cached_tokens=50, duration_ms=100, content_filter=False),
                event("request", model="model-b", ai_units=0.6, prompt_tokens=300, completion_tokens=60,
                      cached_tokens=150, duration_ms=200, content_filter=True),
                event("request", ago=5, model="model-a", ai_units=0.4, prompt_tokens=200, completion_tokens=30,
                      cached_tokens=100, duration_ms=400, content_filter=False),
                event("request", ago=8, model="old-model", ai_units=0.7, prompt_tokens=500, completion_tokens=50,
                      cached_tokens=0, duration_ms=900, content_filter=False),
                event("error", model="model-a", status=400, code="context_length_exceeded", message="context too long"),
                event("session_break", reason="history diverged"),
                event("compaction", kind="turn"),
            ]
            self.usage_file.write_text(
                "\n".join(json.dumps(item) for item in entries) + '\n{"broken":\n{"type":"request"',
                encoding="utf-8",
            )
            self.api._EVENTS_CACHE = None

    def test_summary_aggregates_models_days_percentiles_and_ignores_bad_lines(self):
            summary = self.api.build_summary("7d")
            totals = summary["totals"]
            self.assertEqual(totals["requests"], 3)
            self.assertEqual(totals["errors"], 1)
            self.assertAlmostEqual(totals["ai_units"], 1.1)
            self.assertAlmostEqual(totals["usd"], 0.011)
            self.assertEqual(totals["prompt_tokens"], 600)
            self.assertEqual(totals["completion_tokens"], 110)
            self.assertEqual(totals["cached_tokens"], 300)
            self.assertAlmostEqual(totals["cache_hit_ratio"], 0.5)
            self.assertEqual((totals["p50_ms"], totals["p95_ms"]), (200, 400))
            self.assertEqual(totals["session_breaks"], 1)
            self.assertEqual(totals["compactions"], 1)
            self.assertEqual(totals["content_filters"], 1)
            self.assertEqual(summary["by_model"][0]["model"], "model-b")
            self.assertEqual(summary["by_model"][0]["requests"], 1)
            self.assertEqual(len(summary["by_day"]), 7)
            self.assertEqual(sum(day["requests"] for day in summary["by_day"]), 3)
            self.assertEqual(sum(day["requests"] == 0 for day in summary["by_day"]), 5)
            self.assertEqual(summary["break_reasons"], [{"reason": "history diverged", "count": 1}])
            self.assertEqual(summary["errors"], [{"code": "context_length_exceeded", "count": 1}])

    def test_summary_filters_today_and_all_ranges(self):
            self.assertEqual(self.api.build_summary("today")["totals"]["requests"], 2)
            self.assertEqual(self.api.build_summary("all")["totals"]["requests"], 4)

    def test_profile_dashboard_reads_shared_log_and_its_legacy_history(self):
            import asyncio
            root = self.tmp / "home"
            profile = root / "profiles" / "work"
            os.environ["HERMES_HOME"] = str(profile)
            del os.environ["COPILOT_BRIDGE_USAGE_FILE"]
            shared = root / "logs" / self.usage_file.name
            legacy = profile / "logs" / self.usage_file.name
            legacy.parent.mkdir(parents=True)
            shutil.copyfile(self.usage_file, legacy)
            self.assertEqual(self.api.build_summary("all")["totals"]["requests"], 4)
            shared.parent.mkdir()
            shutil.copyfile(self.usage_file, shared)
            with mock.patch.object(self.api._bridge_process(), "_request", side_effect=OSError):
                status = asyncio.run(self.api.status())
            self.assertEqual(Path(status["usage_file"]), shared)
            self.assertTrue(status["usage_file_exists"])
            self.assertEqual(status["usage_file_bytes"], shared.stat().st_size + legacy.stat().st_size)
            self.assertEqual(self.api.build_summary("all")["totals"]["requests"], 8)
            os.environ["COPILOT_BRIDGE_USAGE_FILE"] = str(self.usage_file)
            self.assertEqual(self.api.build_summary("all")["totals"]["requests"], 4)

    def test_latest_model_is_scoped_to_chat_and_updates_when_fusion_reroutes(self):
        import json

        def request(session, ts, actual, **extra):
            return dict(type="request", session_key=f"hermes:{session}", ts=f"2026-12-18T{ts}Z",
                        model="fusion-high", actual_model=actual, **extra)

        old = request("chat-a", "11:00:00", "claude-haiku-5.5")
        other = request("chat-b", "11:10:00", "claude-opus-5.5")
        self.usage_file.write_text("\n".join(map(json.dumps, [old, other])) + "\n", encoding="utf-8")
        self.assertEqual(self.api.latest_model("chat-a")["actual_model"], "claude-haiku-5.5")
        self.assertEqual(self.api.latest_model("chat-b")["actual_model"], "claude-opus-5.5")
        self.assertIsNone(self.api.latest_model("missing"))

        new = request("chat-a", "11:05:00", "gpt-6.2-sol")
        with self.usage_file.open("a", encoding="utf-8") as stream:
            for row in (new, old, request("chat-a", "11:06:00", None),
                        {**request("chat-a", "11:07:00", "ignored"), "type": "error"}):
                stream.write(json.dumps(row) + "\n")
        self.assertEqual(self.api.latest_model("chat-a"), {
            "model": "fusion-high", "actual_model": "gpt-6.2-sol", "ts": new["ts"],
        })

    def test_latest_model_follows_compression_lineage_of_focused_chat(self):
        import json

        def request(session, ts, actual):
            return dict(type="request", session_key=f"hermes:{session}", ts=f"2026-12-18T{ts}Z",
                        model="fusion-high", actual_model=actual)

        rows = [request("root", "10:00:00", "claude-haiku-5.5"), request("tip", "10:30:00", "gpt-6.2-sol"),
                request("unrelated", "11:00:00", "claude-opus-5.5")]
        self.usage_file.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
        lineages = {"root": ("root", "tip"), "tip": ("root", "tip")}
        original = self.api._session_lineage
        self.api._session_lineage = lambda session_id: lineages.get(session_id, (session_id,))
        try:
            # Desktop may hold the lineage root or the rotated tip; both name one conversation.
            self.assertEqual(self.api.latest_model("root")["actual_model"], "gpt-6.2-sol")
            self.assertEqual(self.api.latest_model("tip")["actual_model"], "gpt-6.2-sol")
            self.assertEqual(self.api.latest_model("unrelated")["actual_model"], "claude-opus-5.5")
        finally:
            self.api._session_lineage = original

    def test_session_lineage_falls_back_to_exact_id_outside_hermes(self):
        self.assertEqual(self.api._session_lineage("chat-x"), ("chat-x",))

    def test_dashboard_manifest_and_desktop_entry_exist(self):
            import json

            manifest = json.loads((ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest, {"name": "copilot-bridge", "api": "plugin_api.py"})
            desktop = ROOT / "desktop" / "plugin.js"
            self.assertTrue(desktop.is_file())
            self.assertIn("id: 'copilot-bridge'", desktop.read_text(encoding="utf-8"))


class Registration(Isolated):
    def test_image_hook_keeps_registered_managed_port(self):
        registered = []
        providers = types.ModuleType("providers")
        providers.register_provider = registered.append
        base = types.ModuleType("providers.base")
        base.ProviderProfile = type("ProviderProfile", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        os.environ["COPILOT_BRIDGE_PORT"] = "20012"
        with mock.patch.dict(sys.modules, {"providers": providers, "providers.base": base}):
            plugin = load("copilot_bridge_image_hook", "__init__.py")
        (profile,) = registered
        endpoint = "http://127.0.0.1:20012/v1"
        self.assertEqual(profile.base_url, endpoint)
        with mock.patch.dict(os.environ, {"COPILOT_BRIDGE_PORT": "20013",
                                         "COPILOT_BRIDGE_BASE_URL": "https://unused.invalid/v1"}), \
                mock.patch.object(plugin._bp, "ensure_image_bridge") as start:
            profile.ensure_image_bridge(endpoint, api_key="fixture-key")
            start.assert_called_once_with(endpoint, api_key="fixture-key", managed_port=20012)
            with self.assertRaises(ValueError):
                profile.ensure_image_bridge("http://127.0.0.1:20013/v1", api_key="fixture-key")
            self.assertEqual(start.call_count, 1)

    def test_registers_provider_profile(self):
        registered = []
        providers = types.ModuleType("providers")
        providers.register_provider = registered.append
        base = types.ModuleType("providers.base")

        class ProviderProfile:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        base.ProviderProfile = ProviderProfile
        sys.modules.update({"providers": providers, "providers.base": base})
        os.environ["COPILOT_BRIDGE_BASE_URL"] = "http://127.0.0.1:1/v1"  # keep the import from installing
        try:
            load("copilot_bridge_plugin", "__init__.py")
        finally:
            for m in ("providers", "providers.base"):
                sys.modules.pop(m, None)
        (p,) = registered
        self.assertEqual(p.name, "copilot-bridge")
        self.assertTrue(p.strict_client, "provider startup failures must not fall through")
        self.assertFalse(getattr(p, "aliases", ()), "no legacy copilot-proxy alias")
        self.assertEqual(p.build_extra_body(session_id="abc", model="x"), {"session_key": "hermes:abc"})
        self.assertEqual(p.build_extra_body(), {})
        self.assertTrue(p.base_url.endswith("/v1"))
        self.assertIn("auto", p.fallback_models)
        # Fallback list (served when Hermes' cached live catalog is invalid) must keep the Large
        # context switch: every long-context sibling needs its base model listed too.
        fb = list(p.fallback_models)
        longs = [m for m in fb if m.endswith("-900k")]
        self.assertIn("fusion-900k", longs)
        self.assertTrue(longs)
        for m in longs:
            self.assertIn(m[:-len("-900k")], fb, f"{m} has no base model, so Hermes shows no toggle")
        self.assertEqual(len(fb), len(set(fb)), "no duplicate fallback ids")
        key, _source = p.resolve_api_key_secret()
        self.assertGreaterEqual(len(key), 32, "the plugin supplies a strong per-profile key")
        key_path = Path(os.environ["HERMES_HOME"]) / ".copilot-bridge-key"
        self.assertEqual(key_path.read_text(encoding="ascii"), key)
        if os.name != "nt":
            self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
        # Hermes' model pickers list only providers with a pool credential: seed the plugin's key.
        (row,) = p.seed_pool_credentials(suppressed_sources=frozenset(), explicitly_configured=False)
        self.assertEqual(row["access_token"], key)
        self.assertEqual(row["base_url"], p.base_url)
        self.assertTrue(row["source"].startswith("manual:"), "desktop pickers list only explicit (manual:) pool entries")
        suppress, _hints = p.remove_credential_source(row["source"])
        self.assertIn(row["source"], suppress, "`hermes auth remove` suppresses the seeded entry")
        self.assertIsNone(p.remove_credential_source("manual:other"), "other entries use Hermes' generic removal")
        self.assertEqual(p.seed_pool_credentials(suppressed_sources=frozenset(suppress),
                                                 explicitly_configured=True), [], "`hermes auth remove` sticks")
        os.environ["COPILOT_BRIDGE_API_KEY"] = "custom-key-with-at-least-32-characters"
        self.assertEqual(p.seed_pool_credentials(suppressed_sources=frozenset(), explicitly_configured=False)[0]["access_token"],
                         "custom-key-with-at-least-32-characters")

    def test_cost_is_priced_from_the_aiu_the_bridge_reports(self):
        from decimal import Decimal
        registered = []
        providers = types.ModuleType("providers")
        providers.register_provider = registered.append
        base = types.ModuleType("providers.base")

        class ProviderProfile:
            def __init__(self, **kw):
                self.__dict__.update(kw)

        base.ProviderProfile = ProviderProfile
        agent = types.ModuleType("agent")
        pricing = types.ModuleType("agent.usage_pricing")
        pricing.CostResult = lambda **kw: types.SimpleNamespace(**kw)
        pricing.format_cost_label = lambda amount: f"~${amount}"
        sys.modules.update({"providers": providers, "providers.base": base, "agent": agent, "agent.usage_pricing": pricing})
        os.environ["COPILOT_BRIDGE_BASE_URL"] = "http://127.0.0.1:1/v1"
        try:
            load("copilot_bridge_cost", "__init__.py")
            (p,) = registered
            usage = lambda raw: types.SimpleNamespace(raw_usage=raw)
            cost = p.get_usage_cost("fusion", usage({"ai_units": 0.1633}))
            self.assertEqual(cost.amount_usd, Decimal("0.001633"), "1 AIU = $0.01")
            self.assertEqual(cost.status, "actual", "AIU usage is priced at the user's stated billed rate")
            self.assertIsNone(p.get_usage_cost("fusion", usage({})), "an older bridge reports no AI units")
            self.assertIsNone(p.get_usage_cost("fusion", usage(None)))
            self.assertIsNone(p.get_usage_cost("fusion", usage({"ai_units": "x"})))
            self.assertEqual(p.get_usage_cost("fusion", usage({"ai_units": 0})).amount_usd, 0)
        finally:
            for m in ("providers", "providers.base", "agent", "agent.usage_pricing"):
                sys.modules.pop(m, None)

    def test_picker_prices_come_from_the_bridge(self):
        providers = types.ModuleType("providers")
        providers.register_provider = lambda p: None
        base = types.ModuleType("providers.base")
        base.ProviderProfile = type("ProviderProfile", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        hermes_cli = types.ModuleType("hermes_cli")
        mp = types.ModuleType("hermes_cli.models_pricing")
        cache, keys = {}, {}
        mp._PRICING_FETCHERS = {}
        mp._cached_catalog = cache.get
        mp._cache_catalog = lambda k, v, ttl_seconds=None: cache.setdefault(k, v)
        mp._remember_provider_cache_key = lambda prov, k: keys.update({prov: k})
        hermes_cli.models_pricing = mp
        mods = {"providers": providers, "providers.base": base, "hermes_cli": hermes_cli, "hermes_cli.models_pricing": mp}
        sys.modules.update(mods)
        os.environ["COPILOT_BRIDGE_BASE_URL"] = "http://127.0.0.1:1/v1"
        try:
            plugin = load("copilot_bridge_prices", "__init__.py")
            fetch = mp._PRICING_FETCHERS["copilot-bridge"]
            calls = []
            plugin._bp.ensure_running = lambda: calls.append("run")
            plugin._bp.list_pricing = lambda: {"claude-haiku-5.5": {"prompt": "1e-7", "completion": "5e-7"}}
            self.assertEqual(fetch()["claude-haiku-5.5"]["prompt"], "1e-7")
            self.assertEqual(keys["copilot-bridge"], "copilot-bridge:http://127.0.0.1:1/v1", "cached-only picker reads find it")
            self.assertEqual(fetch(), cache[keys["copilot-bridge"]])
            self.assertEqual(calls, ["run"], "second call is served from the cache")
            cache.clear()
            plugin._bp.list_pricing = lambda: None
            self.assertEqual(fetch(), {}, "an unreachable bridge means no prices, not an error")
        finally:
            for m in mods:
                sys.modules.pop(m, None)

    def test_install_asks_nothing(self):
        # `hermes plugins install` asks to npm-install a package.json at the plugin root.
        self.assertFalse((ROOT / "package.json").exists())
        self.assertFalse((ROOT / "requirements.txt").exists())

    def test_versions_and_docs_agree(self):
        import re
        bp = load("bp_versions")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"`{bp.BRIDGE_COMMIT}` of bridge **v{bp.BRIDGE_VERSION}**", readme)
        self.assertIn(f"`v{bp.BRIDGE_VERSION}-{bp.BRIDGE_COMMIT[:12]}`", readme)
        version = re.search(r"^version:\s*(\S+)", (ROOT / "plugin.yaml").read_text(), re.M).group(1)
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        self.assertIn(f"Model plugin **{version}** pins bridge **v{bp.BRIDGE_VERSION}**", readme)
        companion_readme = (ROOT / "image-gen-companion" / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"model plugin **{version}** pins bridge **v{bp.BRIDGE_VERSION}**", companion_readme)


if __name__ == "__main__":
    unittest.main()
