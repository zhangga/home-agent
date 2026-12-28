"""Exercise the phone boundary against temporary servers, never the household service."""

import http.client
import json
import socket
import ssl
import tempfile
import time
import unittest
from ipaddress import IPv4Network
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from home_agent.admin_web import create_app, phone_app, start_admin
from home_agent.phone_access import COOKIE, PAIR_SECONDS, SESSION_SECONDS, TAB_TIMEOUT, Pairing, PhoneAccess
from home_agent.wifi_tls import WifiNetwork, ensure_certificate

MAC = "http://127.0.0.1:8765"
WIFI = WifiNetwork("fixture", "192.168.36.23", IPv4Network("192.168.36.0/24"))
PHONE = f"https://{WIFI.address}:8766"
TAB = "a" * 32
LIVE = "/api/phone/live"
PAIR = "/api/phone/pair"


class PhoneTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Mock()
        self.runtime.snapshot.return_value = {"mode": "voice"}
        self.clock = Mock(return_value=100.)
        self.session = Pairing(self.runtime, WIFI, "fingerprint", clock=self.clock)
        self.app = phone_app(self.session, 8766)
        self.client = self.phone()

    def phone(self, peer="192.168.36.42"):
        return self.enterContext(TestClient(self.app, base_url=PHONE, client=(peer, 8000),
                                             headers={"Origin": PHONE}))

    def test_mac_routes_never_available_over_wifi(self):
        for path in ("/api/phone", "/api/health"):
            self.assertEqual(self.client.get(path).status_code, 404)
        for path in ("/api/phone/start", "/api/phone/stop"):
            self.assertEqual(self.client.post(path, json={}).status_code, 404)
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect("/api/live"):
                self.fail("Wi-Fi listener must never route the unauthenticated local socket")
        self.runtime.snapshot.assert_not_called()

    def test_mac_cannot_open_from_foreign_page(self):
        wifi = Mock(side_effect=RuntimeError("未连接 Wi-Fi"))
        phones = PhoneAccess(self.runtime, None, discover=wifi)
        local = self.enterContext(TestClient(create_app(self.runtime, phones=phones), base_url=MAC))
        for headers in ({}, {"origin": PHONE}, {"origin": "null"}, {"origin": MAC, "host": "elsewhere"}):
            self.assertEqual(local.post("/api/phone/start", json={}, headers=headers).status_code, 403)
        self.assertEqual(local.post("/api/phone/start", content="{}", headers={"origin": MAC}).status_code, 403)
        wifi.assert_not_called()
        self.assertEqual(local.post("/api/phone/start", json={}, headers={"origin": MAC}).status_code, 200)
        wifi.assert_called_once()

    def test_subnet_host_and_origin_checked_before_pairing(self):
        data = {"code": self.session.code}
        for headers in ({"origin": "null"}, {"origin": MAC}, {"host": "different.invalid"}):
            self.assertEqual(self.client.post(PAIR, json=data, headers=headers).status_code, 403)
        foreign = self.phone(peer="192.168.37.42")
        self.assertEqual(foreign.post(PAIR, json=data, headers={"x-forwarded-for": WIFI.address}).status_code, 403)
        self.assertEqual(self.client.post(PAIR, json={"code": "a" * 9000}).status_code, 400)
        self.assertEqual(self.session.attempts, 0)

    def test_cookie_required_for_read_write_and_logout(self):
        command = {"action": "pause", "payload": {}}
        body = {"command": command, "tab": TAB}
        for path in (LIVE, "/api/phone/logout"):
            self.assertEqual(self.client.post(path, json=body).status_code, 401)
        self.runtime.command.assert_not_called()
        self.runtime.snapshot.assert_not_called()
        pin, token = self.session.code, self.session.token
        paired = self.client.post(PAIR, json={"code": token})
        self.assertEqual(paired.status_code, 204)
        for attr in (COOKIE, "Secure", "HttpOnly", "SameSite=strict", "Path=/"):
            self.assertIn(attr, paired.headers["set-cookie"])
        self.assertNotIn("code", self.session.status())
        self.assertNotIn("token", self.session.status())
        guest = self.phone()
        for code in (pin, token):
            self.assertEqual(guest.post(PAIR, json={"code": code}).status_code, 401)
        self.assertEqual(guest.post(LIVE, json=body).status_code, 401)
        self.assertEqual(self.client.post(LIVE, json=body, headers={"origin": MAC}).status_code, 403)
        self.runtime.command.assert_not_called()
        result = self.client.post(LIVE, json=body)
        self.assertTrue(result.json()["ack"]["ok"])
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.runtime.command.assert_called_once_with("phone-" + TAB, "pause", {})
        self.client.post(LIVE, json={"tab": "b"*32})
        self.assertEqual(self.runtime.snapshot.call_args.args[0], "phone-" + "b"*32)
        self.assertEqual(self.client.post("/api/phone/logout", json={"tab": TAB}).status_code, 204)
        self.assertEqual(self.runtime.disconnect.call_count, 2)
        self.assertEqual(self.client.post(LIVE, json=body).status_code, 403)

    def test_wrong_codes_close_invitation_and_clear_secrets(self):
        code = self.session.code
        for value in ("wrong", "混合", [], {}, None):
            self.assertIsNone(self.session.pair(value))
        self.assertIsNone(self.session.pair(code))
        self.assertTrue(self.session.closed.is_set())
        self.assertEqual(self.session.status()["status"], "off")
        self.assertIsNone(self.session.code)
        self.assertIsNone(self.session.token)

    def test_no_redeeming_expired_invitation(self):
        code = self.session.code
        self.clock.return_value += PAIR_SECONDS
        self.assertIsNone(self.session.pair(code))
        self.assertEqual(self.session.status()["status"], "off")

    def test_lease_loss_releases_only_stale_tab_then_grant_expires(self):
        self.assertEqual(self.client.post(PAIR, json={"code": self.session.code}).status_code, 204)
        self.client.post(LIVE, json={"tab": TAB})
        self.clock.return_value += TAB_TIMEOUT - 1
        self.client.post(LIVE, json={"tab": "b" * 32})
        self.runtime.disconnect.assert_not_called()
        self.clock.return_value += 1
        self.session.expire()
        self.runtime.disconnect.assert_called_once_with("phone-" + TAB)
        self.clock.return_value += SESSION_SECONDS
        self.assertEqual(self.client.post(LIVE, json={"tab": TAB}).status_code, 401)
        self.assertIsNone(self.session.cookie)
        self.assertEqual(self.runtime.disconnect.call_count, 2)

    def test_real_tls_loopback_close_and_reissue(self):
        network = WifiNetwork("fixture", "127.0.0.1", IPv4Network("127.0.0.0/8"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cert = ensure_certificate(network.address, root)
        self.enterContext(patch("home_agent.phone_access.ensure_certificate", return_value=cert))
        self.enterContext(patch("home_agent.phone_access.NETWORK_CHECK_SECONDS", .5))
        server = start_admin(self.runtime, 0, discover=lambda: network, phone_port=0)
        self.addCleanup(server.stop)
        self.assertEqual(server.phones.indicator, "off")
        invitation = server.phones.start()
        port = server.phones.server.port
        origin = invitation["url"].rstrip("/")
        self.assertEqual(origin, f"https://127.0.0.1:{port}")
        ctx = ssl.create_default_context(cafile=str(cert.certfile))
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=ctx, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", PAIR, body=json.dumps({"code": invitation["code"]}),
                     headers={"Origin": origin, "Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 204)
        response.read()
        cookie = server.phones.session.cookie
        self.assertTrue(cookie)
        server.phones.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)
        server.phones.start()
        with server.phones.session.authorized(cookie, TAB) as tab:
            self.assertIsNone(tab)
        server.phones.discover = Mock(side_effect=RuntimeError("Wi-Fi 已断开"))
        for _ in range(40):
            if server.phones.indicator == "off":
                break
            time.sleep(.05)
        self.assertEqual(server.phones.indicator, "off")
