"""Disposable loopback HA endpoints. No Home Assistant, Docker or real credentials required."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from home_agent.plugins import PluginError
from home_agent.plugins.home_assistant import client
from home_agent.plugins.manager import PluginManager

TOKEN = "example.token.signature"


class FakeHA(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get("Authorization")))
        status, data = self.server.responses[self.path]
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/redirected")
        self.end_headers()
        self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manager = PluginManager("home_assistant", base / "household.db", base / "ovsa")
        self.perform = self.manager.perform
        self.enterContext(patch("home_agent.plugins.home_assistant.managed.ManagedHA._docker",
                                side_effect=AssertionError("an external instance must never touch Docker")))
        self.perform("enable", {})

    def test_origins_reject_credentials_tracking_and_insecure_remote(self):
        for value in ("http://192.168.1.80:8123", "http://homeassistant.local:8123",
                      "http://[::1]:8123", "https://my-ha.example", "http://localhost:8123"):
            self.assertEqual(client.origin(value + "/"), value)
        for value in ("http://user:pass@localhost", "https://example.com/path", "https://evil.example\\@localhost",
                      "http://example.com", "http://8.8.8.8:8123", "https://example.com?token=bad",
                      "https://example.com#x", "http://localhost:0", "http://localhost:65536", "file:///tmp/x",
                      "http://127.0.0.1:8123\r\nX-Header: Y", "http://127.0.0.1%2F:8123", [], None):
            with self.subTest(value=value), self.assertRaises(PluginError):
                client.origin(value)
        for token in ("a\r\nAuthorization:b", "a b", "Bearer secret", "x" * 4097, [], None):
            with self.assertRaises(PluginError):
                client.token_value(token)

    def test_token_is_bound_to_one_origin_and_forgetting_is_explicit(self):
        target = dict(mode="existing", url="https://ha.example")
        self.assertEqual(self.perform("check", {})["code"], "unconfigured")
        self.perform("configure", dict(**target, token=TOKEN))
        self.assertTrue(self.perform("configure", target)["settings"]["hasToken"])
        changed = self.perform("configure", dict(mode="existing", url="https://other.example"))
        self.assertFalse(changed["settings"]["hasToken"])
        self.assertNotIn(TOKEN, self.manager.path.read_text())
        self.assertEqual(self.perform("check", {})["code"], "no_token")
        self.perform("configure", dict(**target, token=TOKEN))
        self.perform("disable", {})
        with self.assertRaises(PluginError):
            self.perform("discover", {})
        self.assertTrue(self.perform("enable", {})["settings"]["hasToken"])
        self.assertFalse(self.perform("forget", {})["settings"]["hasToken"])
        for action in ("inspect", "start", "restart", "stop"):
            with self.assertRaises(PluginError):
                self.perform(action, {"confirm": True})

    def start_http(self):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), FakeHA))
        server.calls = []
        server.responses = {
            "/api/": (200, {"message": "API running."}),
            "/api/core/state": (200, {"state": "RUNNING", "recorder_state": {"migration_in_progress": False}}),
            "/api/config": (200, {"state": "RUNNING", "latitude": "PRIVATE"}),
        }
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)
        self.perform("configure", dict(mode="existing", url=f"http://127.0.0.1:{server.server_port}", token=TOKEN))
        self.assertEqual(server.calls, [])
        return server

    def test_http_bearer_readiness_fallback_and_no_redirect_or_error_echo(self):
        server = self.start_http()
        self.assertEqual(self.perform("check", {})["code"], "ready")
        self.assertEqual(server.calls, [("/api/", "Bearer " + TOKEN), ("/api/core/state", "Bearer " + TOKEN)])
        for status, payload, expected in (
            (200, {"state": "STARTING"}, "starting"),
            (200, {"state": "RUNNING", "recorder_state": {"migration_in_progress": True}}, "migrating"),
            (200, {}, "invalid"), (200, b"[1]", "invalid"), (200, b"{" + b" " * 262144, "invalid"),
            (401, {"token": TOKEN}, "unauthorized"), (403, {}, "forbidden"), (502, {}, "offline"),
            (302, {}, "invalid"), (404, {}, "ready"),
        ):
            with self.subTest(code=expected):
                server.calls.clear()
                server.responses["/api/core/state"] = (status, payload)
                result = self.perform("check", {})
                self.assertEqual(result["code"], expected)
                self.assertNotIn(TOKEN, str(result))
                self.assertNotIn("PRIVATE", str(result))
                paths = ["/api/", "/api/core/state"] + (["/api/config"] if status == 404 else [])
                self.assertEqual([x[0] for x in server.calls], paths)
        server.responses["/api/"] = (401, {"token": TOKEN})
        server.calls.clear()
        self.assertEqual(self.perform("discover", {})["code"], "unauthorized")
        self.assertEqual(len(server.calls), 1)

    def test_only_individual_sensor_reads_allow_not_found(self):
        server = self.start_http()
        config = self.manager.read()["config"]

        def get(entity):
            return client.sensor_state(config["url"], TOKEN, entity, lambda: None)

        for invalid in ("sensor.", "sensor.a/../services", "device_tracker.where", "switch.power",
                        "/api/states", "sensor.x?all", "sensor.a%2fb", "lock.car", "sensor.a\r\n"):
            with self.subTest(invalid), self.assertRaises(PluginError):
                get(invalid)
        self.assertEqual(server.calls, [])
        for error, code in ((401, "unauthorized"), (403, "forbidden"), (302, "invalid"), (500, "offline")):
            server.responses["/api/states/sensor.test"] = (error, {"secret": TOKEN})
            with self.assertRaises(client.Problem) as caught:
                get("sensor.test")
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn(TOKEN, str(caught.exception))
        server.responses["/api/states/sensor.test"] = (404, {})
        self.assertIsNone(get("sensor.test"))
        self.assertEqual(server.calls, [("/api/states/sensor.test", "Bearer " + TOKEN)] * 5)

    def test_timeout_offline_and_settings_change_between_checks(self):
        self.perform("configure", dict(mode="existing", url="https://ha.example", token=TOKEN))
        for exc, code in ((TimeoutError, "timeout"), (ConnectionRefusedError, "offline")):
            with patch("home_agent.plugins.home_assistant.client.HTTPSConnection.request", side_effect=exc):
                self.assertEqual(self.perform("check", {})["code"], code)
        with patch.object(client, "check", side_effect=lambda *args: self.perform("disable", {})), \
                patch.object(client, "discover") as discover, self.assertRaises(PluginError):
            self.perform("discover", {})
        discover.assert_not_called()

    def test_websocket_real_handshake_restricts_request_and_redacts_registry(self):
        from websockets.sync.server import serve

        requests = []

        def handler(ws):
            requests.append(ws.request.path)
            ws.send('{"type":"auth_required"}')
            requests.append(json.loads(ws.recv(timeout=3)))
            ws.send('{"type":"auth_ok"}')
            requests.append(json.loads(ws.recv(timeout=3)))
            rows = [
                dict(entity_id="sensor.private_vin", platform="sample", device_id="private-device"),
                dict(entity_id="binary_sensor.garage", platform="sample", device_id="private-device"),
                dict(entity_id="light.office", platform="light", disabled_by="user"),
                dict(entity_id="sensor.other", platform="other", name="PRIVATE"),
            ]
            ws.send(json.dumps(dict(id=1, type="result", success=True, result=rows)))

        with serve(handler, "127.0.0.1", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.socket.getsockname()[1]}"
                self.perform("configure", dict(mode="existing", url=url, token=TOKEN))
                with patch.object(client, "check"), patch.dict(os.environ, {"WS_PROXY": "http://127.0.0.1:1"}):
                    result = self.perform("discover", {})
            finally:
                server.shutdown()
                thread.join(2)
        self.assertEqual(requests, ["/api/websocket", {"type": "auth", "access_token": TOKEN},
                                    {"id": 1, "type": "config/entity_registry/list"}])
        self.assertEqual(result["inventory"], dict(devices=1, entities=3, disabled=1, automations=0,
                         domains={"sensor": 2, "binary_sensor": 1}, platforms={"sample": 2, "other": 1}))
        self.assertNotIn("private", str(result).lower())
        self.assertNotIn("private", self.manager.path.read_text().lower())
        self.assertNotIn(TOKEN, str(result))

    def test_websocket_invalid_or_incomplete_results_are_not_reported_as_zero(self):
        self.perform("configure", dict(mode="existing", url="https://ha.example", token=TOKEN))
        with patch.object(client, "check"), patch.object(client, "_registry", return_value=[{"secret": TOKEN}]):
            result = self.perform("discover", {})
        self.assertEqual(result["code"], "registry")
        self.assertNotIn(TOKEN, str(result))
