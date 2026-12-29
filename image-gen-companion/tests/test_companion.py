import base64
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
NAME = "copilot-bridge-image"
PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
KEY = "fixture-not-a-production-credential"
_GATEWAY_CHILD = "--gateway-check-child"


def _deny_gateway_child_process(event, _args):
    # Audit the direct OS entry points as well as subprocess so an installer
    # cannot escape the in-process socket guard by launching another process.
    if event in {
        "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn",
        "os.fork", "os.forkpty", "os.startfile", "os.startfile/2", "pty.spawn",
        "_posixsubprocess.fork_exec", "_winapi.CreateProcess",
    }:
        raise AssertionError(f"unexpected gateway child process: {event}")


def _gateway_media_collector():
    # Newer Hermes loads dotenv through env_loader; older versions and SDKs
    # can import load_dotenv directly. Patch the sources before gateway.run.
    with patch("dotenv.load_dotenv", return_value=False), patch(
        "dotenv.main.load_dotenv", return_value=False
    ), patch("hermes_cli.env_loader.load_hermes_dotenv", return_value=[]):
        if "gateway.run" in sys.modules:
            raise AssertionError("the gateway attachment check requires a cold gateway.run import")
        from gateway.run import _collect_auto_append_media_tags
    return _collect_auto_append_media_tags


class BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        authorized = self.headers.get("Authorization") == f"Bearer {KEY}"
        self.server.calls.append(("GET", self.path, authorized, None))
        if authorized and self.server.sessions_redirect:
            self.reply({}, 302, Location=self.server.sessions_redirect)
        else:
            self.reply({"bridge_version": self.server.bridge_version}, 200 if authorized else 401)

    def do_POST(self):
        authorized = self.headers.get("Authorization") == f"Bearer {KEY}"
        self.server.raw_request = self.rfile.read(int(self.headers['Content-Length']))
        self.server.calls.append(("POST", self.path, authorized, json.loads(self.server.raw_request)))
        if not authorized:
            self.reply({}, 401)
            return
        self.reply(*self.server.image_reply[:2], **self.server.image_reply[2])


class NativeTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(tempfile.TemporaryDirectory(prefix="hermes-copilot-image-"))
        cls.home = Path(directory)
        cls.bridge = TCPServer(("127.0.0.1", 0), BridgeHandler)
        cls.addClassCleanup(cls.bridge.server_close)

        # Guard only this test class, before importing Hermes or dispatching a tool.
        fixture_address = cls.bridge.server_address
        cls.fixture_url = f"http://127.0.0.1:{fixture_address[1]}/v1"

        def fixture_only(connect):
            def guarded(sock, address):
                if sock.family != socket.AF_INET or address != fixture_address:
                    raise AssertionError("socket connection outside the Copilot fixture")
                return connect(sock, address)
            return guarded

        for method in ("connect", "connect_ex"):
            cls.enterClassContext(patch.object(socket.socket, method, fixture_only(getattr(socket.socket, method))))

        thread = threading.Thread(target=cls.bridge.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.bridge.shutdown)
        # Copy the actual model-provider plugin; its probe hits only our authenticated test listener.
        source = Path(os.environ["COPILOT_MODEL_PLUGIN_SOURCE"])
        shutil.copytree(source, cls.home / "plugins" / "copilot-bridge",
                        ignore=shutil.ignore_patterns(".git", "__pycache__"))
        cls.bridge.bridge_version = next(
            line.split('"')[1] for line in (source / "bridge_process.py").read_text().splitlines()
            if line.startswith("BRIDGE_VERSION = "))
        test_tmp = cls.home / "tmp"
        test_tmp.mkdir()
        cls.enterClassContext(patch.dict(os.environ, {
            "HERMES_HOME": directory,
            # Keep gateway import from starting Hermes's detached scratch pruner.
            "TMPDIR": str(test_tmp),
            "HERMES_BUNDLED_PLUGINS": str(cls.home / "empty-bundled-plugins"),
            "HERMES_MANAGED_DIR": str(cls.home / "empty-managed-dir"),
            "HERMES_ENABLE_PROJECT_PLUGINS": "0",
            "COPILOT_BRIDGE_BASE_URL": cls.fixture_url,
            "COPILOT_BRIDGE_API_KEY": "",
        }))
        key_file = cls.home / ".copilot-bridge-key"
        key_file.touch(mode=0o600)
        key_file.write_text(KEY, encoding="ascii")
        companion = cls.home / "plugins" / NAME
        companion.mkdir()
        for filename in ("plugin.yaml", "__init__.py"):
            if (ROOT / filename).is_file():
                shutil.copyfile(ROOT / filename, companion / filename)
        (cls.home / "config.yaml").write_text(
            f"plugins:\n  enabled: [{NAME}]\n  disabled: [basic]\nimage_gen:\n  provider: {NAME}\n",
            encoding="utf-8")

    def setUp(self):
        self.bridge.calls = []
        self.bridge.sessions_redirect = None
        self.bridge.image_reply = ({"data": [{"b64_json": PNG_B64}]}, 200, {})

    def generate(self, **args):
        from tools.image_generation_tool import _handle_image_generate
        return json.loads(_handle_image_generate({"prompt": "Draw a lighthouse", **args}))

    def test_connections_to_another_loopback_port_are_blocked(self):
        # Reserve a different port without listening. Neither API can connect to it.
        with socket.socket() as other, socket.socket() as client:
            other.bind(("127.0.0.1", 0))
            for connect in (client.connect, client.connect_ex):
                with self.subTest(connect=connect.__name__):
                    with self.assertRaisesRegex(AssertionError, "outside the Copilot fixture"):
                        connect(other.getsockname())

    def _run_gateway_check(self, check):
        # A from-import can retain the dotenv mock after its patch ends. Keep the
        # gateway import and the real fixture dispatch in a one-shot interpreter.
        with tempfile.TemporaryDirectory(dir=self.home / "tmp") as sandbox:
            env = {name: os.environ[name] for name in (
                "PATH", "PYTHONPATH", "COPILOT_MODEL_PLUGIN_SOURCE", "SYSTEMROOT",
                "LANG", "LC_ALL", "LC_CTYPE",
            ) if name in os.environ}
            env.update(
                HOME=sandbox, USERPROFILE=sandbox, TMPDIR=sandbox, TMP=sandbox, TEMP=sandbox,
                HERMES_DISABLE_LAZY_INSTALLS="1", PYTHONDONTWRITEBYTECODE="1",
            )
            result = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), _GATEWAY_CHILD, f"NativeTool.{check}", "-v"],
                env=env, capture_output=True, text=True, timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gateway_child_disables_lazy_installs_and_blocks_process_spawns(self):
        self._run_gateway_check("_check_gateway_child_process_policy")

    def _check_gateway_child_process_policy(self):
        for name in ("HERMES_DISABLE_LAZY_INSTALLS", "PYTHONDONTWRITEBYTECODE"):
            with self.subTest(setting=name):
                self.assertEqual(os.environ.get(name), "1")
        with self.subTest(setting="sys.dont_write_bytecode"):
            self.assertTrue(sys.dont_write_bytecode)

        # If the guard is missing, the probe only runs a no-op interpreter.
        command = [sys.executable, "-I", "-S", "-c", "pass"]
        with self.subTest(spawn="subprocess.Popen"):
            with self.assertRaisesRegex(AssertionError, r"unexpected gateway child process: subprocess\.Popen"):
                subprocess.run(command, check=True, timeout=10)
        if hasattr(os, "posix_spawn"):
            with self.subTest(spawn="os.posix_spawn"):
                with self.assertRaisesRegex(AssertionError, r"unexpected gateway child process: os\.posix_spawn"):
                    os.waitpid(os.posix_spawn(command[0], command, os.environ), 0)

    def test_native_tool_caches_png_for_gateway_attachment_in_this_profile(self):
        self._run_gateway_check("_check_gateway_attachment_with_conflicting_dotenv")

    def _check_gateway_attachment_with_conflicting_dotenv(self):
        from dotenv import load_dotenv

        def load_conflicting_dotenv(*args, **kwargs):
            return load_dotenv(stream=io.StringIO(
                "COPILOT_BRIDGE_BASE_URL=http://127.0.0.1:1/v1\n"
                "COPILOT_BRIDGE_API_KEY=conflicting-test-key\n"
            ), override=True)

        with patch("dotenv.load_dotenv", load_conflicting_dotenv), patch(
            "dotenv.main.load_dotenv", load_conflicting_dotenv
        ), patch("hermes_cli.env_loader.load_hermes_dotenv", load_conflicting_dotenv):
            _collect_auto_append_media_tags = _gateway_media_collector()

        self.assertEqual(os.environ["COPILOT_BRIDGE_BASE_URL"], self.fixture_url)
        self.assertEqual(os.environ["COPILOT_BRIDGE_API_KEY"], "")
        result = self.generate()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["provider"], NAME)
        path = Path(result["image"])
        self.assertEqual(path.parent, self.home / "cache" / "generated" / "images")
        self.assertEqual(path.read_bytes(), base64.b64decode(PNG_B64))
        self.assertEqual(self.bridge.calls, [
            ("GET", "/v1/sessions", True, None),
            ("POST", "/v1/images/generations", True, {"prompt": "Draw a lighthouse"}),
        ])
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "img", "function": {"name": "image_generate"}}]},
            {"role": "tool", "tool_call_id": "img", "content": json.dumps(result)},
        ]
        self.assertEqual(_collect_auto_append_media_tags(messages), ([f"MEDIA:{path}"], False))
        self.assertEqual(_collect_auto_append_media_tags(messages, history_media_paths={str(path)}),
                         ([], False))

    def test_posts_literal_utf8_prompt_without_echoing_media_marker(self):
        self._run_gateway_check("_check_utf8_prompt_gateway_attachment")

    def _check_utf8_prompt_gateway_attachment(self):
        _collect_auto_append_media_tags = _gateway_media_collector()
        prompt = "Leuchttürme 🌊 — a sign reading MEDIA: example"
        result = self.generate(prompt=prompt)
        self.assertTrue(result["success"], result)
        self.assertIn(prompt.encode("utf-8"), self.bridge.raw_request)
        self.assertEqual(self.bridge.calls[-1][3], {"prompt": prompt})
        self.assertNotIn("prompt", result)
        self.assertNotIn("MEDIA:", json.dumps(result))

        messages = [
            {"role": "assistant", "tool_calls": [{"id": "img", "function": {"name": "image_generate"}}]},
            {"role": "tool", "tool_call_id": "img", "content": json.dumps(result)},
        ]
        tags, _ = _collect_auto_append_media_tags(messages)
        self.assertEqual(tags, [f"MEDIA:{result['image']}"])

    def test_edit_upscale_and_blank_prompt_never_contact_bridge(self):
        for args in ({"prompt": " "}, {"image_url": "https://example.test/edit.png"},
                     {"reference_image_urls": ["https://example.test/ref.png"]}, {"upscale": True}):
            with self.subTest(args=args):
                self.assertFalse(self.generate(**args)["success"])
        self.assertEqual(self.bridge.calls, [])

    def test_image_request_allows_bridge_deadline_and_response_grace(self):
        import http.client

        open_connection = http.client.HTTPConnection.connect
        socket_timeouts = []

        def connect(connection):
            if self.bridge.calls:
                socket_timeouts.append(connection.timeout)
            return open_connection(connection)

        with patch.object(http.client.HTTPConnection, "connect", connect):
            result = self.generate()
        self.assertTrue(result["success"], result)
        self.assertEqual(socket_timeouts, [610])

    def test_socket_timeout_is_distinct_from_unavailable_without_retry(self):
        import http.client

        # urllib wraps connection/request timeouts in URLError, but response
        # timeouts can surface as bare TimeoutError. Exercise both entry points.
        original_connect = http.client.HTTPConnection.connect
        original_read = http.client.HTTPResponse.read
        attempts = []

        def connect(connection):
            if self.bridge.calls:  # Leave the authenticated bootstrap alone.
                attempts.append("connect")
                raise TimeoutError(KEY)
            return original_connect(connection)

        def read(response, size=None):
            data = original_read(response, size)
            if size is not None and self.bridge.calls[-1][0] == "POST":
                attempts.append("read")
                raise TimeoutError(KEY)
            return data

        for cls, method, replacement in ((http.client.HTTPConnection, "connect", connect),
                                         (http.client.HTTPResponse, "read", read)):
            with self.subTest(method=method):
                self.bridge.calls.clear()
                attempts.clear()
                with patch.object(cls, method, replacement):
                    result = self.generate()
                self.assertEqual(result["error_type"], "bridge_timeout", result)
                self.assertIn("timed out", result["error"])
                self.assertIn("already", result["error"])
                self.assertNotIn(KEY, json.dumps(result))
                self.assertEqual(len(attempts), 1)

    def test_http_failure_does_not_expose_bridge_body(self):
        self.bridge.image_reply = ({"error": KEY}, 404, {})
        result = self.generate()
        self.assertFalse(result["success"])
        self.assertIn("404", result["error"])
        self.assertIn("Update", result["error"])
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual(len([call for call in self.bridge.calls if call[0] == "POST"]), 1)

    def test_http_504_reports_bridge_deadline_without_retry(self):
        self.bridge.image_reply = ({"error": KEY}, 504, {})
        result = self.generate()
        self.assertEqual(result["error_type"], "bridge_http_error", result)
        self.assertIn("HTTP 504", result["error"])
        self.assertIn("deadline", result["error"])
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual([call[0] for call in self.bridge.calls], ["GET", "POST"])

    def test_redirect_is_not_followed(self):
        self.bridge.image_reply = ({}, 307, {"Location": "/redirect-target"})
        result = self.generate()
        self.assertEqual(result["error_type"], "bridge_http_error")
        self.assertEqual([call[1] for call in self.bridge.calls], ["/v1/sessions", "/v1/images/generations"])

    def test_bootstrap_redirect_is_not_followed(self):
        self.bridge.sessions_redirect = "/redirect-target"
        result = self.generate()
        self.assertEqual(result["error_type"], "bridge_unavailable")
        self.assertEqual(self.bridge.calls, [("GET", "/v1/sessions", True, None)])

    def test_legacy_client_bootstrap_is_never_used_as_fallback(self):
        from providers import get_provider_profile
        from tools.image_generation_tool import _get_plugin_provider

        profile_cls = type(get_provider_profile("copilot-bridge"))
        with patch.object(profile_cls, "ensure_image_bridge", None), patch.object(
                profile_cls, "create_client") as legacy, patch.object(
                profile_cls, "resolve_api_key_secret") as resolve:
            self.assertFalse(_get_plugin_provider(NAME).is_available())
            self.assertEqual(self.generate()["error_type"], "not_configured")
            legacy.assert_not_called()
            resolve.assert_not_called()
        self.assertEqual(self.bridge.calls, [])

    def test_multiple_images_are_rejected_without_caching(self):
        cached = sorted(self.home.glob("cache/generated/images/*"))
        self.bridge.image_reply = ({"data": [{"b64_json": PNG_B64}, {"b64_json": PNG_B64}]}, 200, {})
        result = self.generate()
        self.assertFalse(result["success"], result)
        self.assertEqual(result.get("error_type"), "invalid_response", result)
        self.assertIsNone(result.get("image"))
        self.assertEqual(sorted(self.home.glob("cache/generated/images/*")), cached)
        self.assertEqual([call[0] for call in self.bridge.calls], ["GET", "POST"])

    def test_invalid_image_is_not_saved(self):
        cached = list(self.home.glob("cache/generated/images/*"))
        self.bridge.image_reply = ({"data": [{"b64_json": PNG_B64 + "!!!!"}]}, 200, {})
        result = self.generate()
        self.assertEqual(result["error_type"], "invalid_response")
        self.assertEqual(list(self.home.glob("cache/generated/images/*")), cached)

    def assert_rejects_image(self, image):
        cached = list(self.home.glob("cache/generated/images/*"))
        self.bridge.image_reply = ({"data": [{"b64_json": base64.b64encode(image).decode("ascii")}]}, 200, {})
        result = self.generate()
        self.assertEqual(result.get("error_type"), "invalid_response", result)
        self.assertEqual(list(self.home.glob("cache/generated/images/*")), cached)

    def test_non_png_is_not_saved(self):
        self.assert_rejects_image(base64.b64decode("UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA"))

    def test_truncated_png_is_not_saved(self):
        self.assert_rejects_image(base64.b64decode(PNG_B64)[:-1])

    def test_png_with_undecodable_pixels_is_not_saved(self):
        import struct
        import zlib

        png = base64.b64decode(PNG_B64)
        idat = png.index(b"IDAT")
        # Preserve the chunk structure and checksum but replace the pixel stream.
        damaged_payload = b"IDATnot a deflate stream"
        damaged_chunk = (struct.pack(">I", len(damaged_payload) - 4) + damaged_payload
                         + struct.pack(">I", zlib.crc32(damaged_payload)))
        self.assert_rejects_image(png[:idat - 4] + damaged_chunk + png[-12:])

    def test_png_pixel_limit_applies_before_decode(self):
        import io
        import sys
        from PIL import Image
        from tools.image_generation_tool import _get_plugin_provider

        module = sys.modules[type(_get_plugin_provider(NAME)).__module__]
        with io.BytesIO() as data:
            Image.new("RGB", (5, 5)).save(data, "PNG")
            with patch.object(module, "MAX_IMAGE_PIXELS", 24, create=True), patch.object(
                    Image.Image, "load", side_effect=AssertionError("decoded oversized PNG")):
                self.assert_rejects_image(data.getvalue())

    def test_png_byte_limit_applies_before_decode(self):
        import sys
        from tools.image_generation_tool import _get_plugin_provider

        module = sys.modules[type(_get_plugin_provider(NAME)).__module__]
        png = base64.b64decode(PNG_B64)
        with patch.object(module, "MAX_IMAGE_BYTES", len(png) - 1, create=True):
            self.assert_rejects_image(png)

    def test_image_response_byte_limit(self):
        import sys
        from tools.image_generation_tool import _get_plugin_provider

        module = sys.modules[type(_get_plugin_provider(NAME)).__module__]
        with patch.object(module, "MAX_RESPONSE_BYTES", 16):
            self.assert_rejects_image(base64.b64decode(PNG_B64))

    def test_bootstrap_uses_registered_endpoint_after_environment_changes(self):
        from providers import get_provider_profile

        self.assertEqual(get_provider_profile("copilot-bridge").base_url, self.fixture_url)
        with patch.dict(os.environ, {
            "COPILOT_BRIDGE_BASE_URL": "https://unused.invalid/v1",
            "http_proxy": "http://proxy.invalid:9", "no_proxy": "",
        }):
            result = self.generate()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.bridge.calls, [
            ("GET", "/v1/sessions", True, None),
            ("POST", "/v1/images/generations", True, {"prompt": "Draw a lighthouse"}),
        ])

    def test_routed_profile_does_not_use_process_bridge_credentials(self):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from tools.image_generation_tool import _get_plugin_provider

        provider = _get_plugin_provider(NAME)
        self.assertIsNotNone(provider)
        token = set_hermes_home_override(self.home / "another-profile")
        try:
            self.assertFalse(provider.is_available())
            result = provider.generate("Draw a lighthouse")
            self.assertEqual(result["error_type"], "profile_mismatch")
        finally:
            reset_hermes_home_override(token)
        self.assertEqual(self.bridge.calls, [])


if __name__ == "__main__":
    if sys.argv[1:2] == [_GATEWAY_CHILD]:
        del sys.argv[1]
        # Only the isolated interpreter is barred from spawning; discovery and
        # the parent test runner can still start that interpreter.
        sys.addaudithook(_deny_gateway_child_process)
    unittest.main()