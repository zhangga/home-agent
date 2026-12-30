"""Management is loopback-only, same-origin and secret-free even on errors."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from fastapi.testclient import TestClient

from fixtures.lixiang import FakeHA
from home_agent.admin_web import create_app, phone_app
from home_agent.home_store import HouseholdStore

ORIGIN = "http://127.0.0.1:19436"
API = "/api/plugins/home_assistant/"


class PluginAdminTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = HouseholdStore(root / "household.db")
        self.ovsa = root / "ovsa"
        self.ovsa.mkdir()
        (self.ovsa / "config.json").write_text(json.dumps({"agents": [
            {"id": "alice", "primaryRuntime": "agy", "channel": "weixin", "displayName": "小舟"},
            {"id": "homeagent", "primaryRuntime": "codex", "channel": "home-voice", "displayName": "麦克"},
        ]}))
        app = create_app(Mock(), 19436, store=self.store, ovsa_dir=self.ovsa)
        self.browser = self.enterContext(TestClient(app, base_url=ORIGIN))

    def post(self, action, data=None):
        return self.browser.post(API + action, json=data or {}, headers={"origin": ORIGIN})

    def test_local_actions_only_by_valid_origin_and_no_phone_routes(self):
        self.assertEqual(self.browser.post(API + "enable", json={}).status_code, 403)
        for header in ("origin", "host"):
            bad = {"origin": ORIGIN, header: "https://bad.example"}
            self.assertEqual(self.browser.post(API + "enable", json={}, headers=bad).status_code, 403)
        self.assertEqual(self.post("enable", ["x"]).status_code, 400)
        self.assertEqual(self.post("configure", {"token": "x" * 8200}).status_code, 400)
        before = self.browser.get("/api/plugins").json()[0]
        self.assertFalse(before["enabled"])
        self.assertFalse((self.store.db_path.parent / "plugins").exists())
        session = Mock()
        session.network.address = "192.168.1.20"
        session.network.allows.return_value = True
        session.closed.is_set.return_value = False
        origin = "https://192.168.1.20:8766"
        with TestClient(phone_app(session, 8766), base_url=origin, headers={"origin": origin}) as phone:
            self.assertEqual(phone.get("/api/plugins").status_code, 404)
            self.assertEqual(phone.post(API + "enable", json={}).status_code, 404)
            self.assertEqual(phone.post("/api/plugins/home_car/check", json={}).status_code, 404)
            self.assertEqual(phone.post("/api/plugins/home_car/enable-climate", json={}).status_code, 404)

    def test_car_is_local_only_and_never_implicitly_requested(self):
        fake = FakeHA().install(self.enterContext)
        prefix = "/api/plugins/home_car/"

        def car(action, data=None):
            return self.browser.post(prefix + action, json=data or {}, headers={"origin": ORIGIN})

        self.assertEqual(self.browser.post(prefix + "enable", json={}).status_code, 403)
        self.assertEqual(car("enable").status_code, 400)
        self.post("enable")
        self.post("configure", dict(mode="existing", url="https://ha.invalid", token="any-fake-token"))
        self.assertTrue(car("enable").json()["enabled"])
        self.assertFalse(self.browser.get("/api/plugins").json()[1]["settings"]["bound"])
        self.assertFalse(fake.paths)
        vehicle = car("discover").json()["vehicles"][0]["id"]
        self.assertEqual(car("bind", {"vehicle": vehicle}).status_code, 400)
        self.assertTrue(car("bind", {"vehicle": vehicle, "controlDisabled": True}).json()["settings"]["bound"])
        self.assertEqual(car("check", {"refresh": True}).status_code, 400)
        self.assertEqual(car("call_service").status_code, 400)
        data = car("check", {"fields": ["range"]})
        self.assertEqual(data.headers["cache-control"], "no-store")
        self.assertEqual(data.json()["signals"]["range_elec_wltc"]["value"], 335)
        fake.paths.clear()
        status = self.browser.get("/api/plugins")
        self.assertNotIn("range_elec_wltc", status.text)
        self.assertNotIn("NEVER-LEAK", status.text + data.text)
        self.assertNotIn("any-fake-token", status.text + data.text)
        self.assertFalse(fake.paths)
        self.post("disable")
        self.assertEqual(car("check").status_code, 400)

    @patch("home_agent.plugins.home_assistant.client.HTTPSConnection")
    def test_climate_grant_is_local_only_never_dispatches_and_does_not_echo_credentials(self, transport):
        fake = FakeHA().install(self.enterContext)
        front = fake.add_climate()
        self.store.upsert_member("owner", "车主", role="parent", instance_id="alice")
        prefix = "/api/plugins/home_car/"

        def car(action, **data):
            return self.browser.post(prefix + action, json=data, headers={"origin": ORIGIN})

        self.post("enable")
        self.post("configure", dict(mode="existing", url="https://ha.invalid", token="local-read-secret"))
        car("enable")
        vehicle = car("discover").json()["vehicles"][0]["id"]
        car("bind", vehicle=vehicle, controlDisabled=True)
        self.assertTrue(car("grant", instance="alice").json()["settings"]["readOnly"])
        self.assertTrue(car("grant", instance="homeagent").json()["settings"]["readOnly"])
        args = dict(instances=["alice", "homeagent"], confirm=True, vehicle=vehicle, token="local-write-secret")
        self.assertEqual(self.browser.post(prefix + "enable-climate", json=args).status_code, 403)
        failed = car("enable-climate", **dict(args, confirm=False))
        self.assertEqual(failed.status_code, 400)
        enabled = car("enable-climate", **args)
        self.assertEqual(enabled.json()["settings"]["climateOwners"], ["alice", "homeagent"])
        self.assertIn("/api/states/" + front, fake.paths)
        fake.paths.clear()
        status = self.browser.get("/api/plugins")
        for action in ("car_climate", "confirm_car_climate", "car_command_status", "call_service"):
            self.assertEqual(car(action, action_name="off").status_code, 400)
        partial = car("disable-climate", instance="homeagent")
        self.assertEqual(partial.json()["settings"]["climateOwners"], ["alice"])
        self.assertEqual(partial.json()["settings"]["climateOwner"], "alice")
        disabled = car("disable-climate")
        self.assertTrue(disabled.json()["settings"]["readOnly"])
        self.assertEqual(disabled.json()["settings"]["climateOwners"], [])
        self.assertTrue(disabled.json()["instances"][0]["authorized"])
        self.assertFalse(fake.paths)
        for response in (failed, enabled, status, partial, disabled):
            self.assertNotIn("local-write-secret", response.text)
            self.assertNotIn("local-read-secret", response.text)
            self.assertNotIn(front, response.text)
        transport.assert_not_called()

    @patch("home_agent.plugins.home_assistant.client.check")
    def test_local_workflow_only_contacts_ha_explicitly_and_keeps_errors_private(self, check):
        self.assertEqual(self.post("grant", {"instance": "alice"}).status_code, 400)
        self.assertTrue(self.post("enable").json()["enabled"])
        secret = "fake-token-never-echo"
        data = dict(mode="existing", url="http://127.0.0.1:38123", token=secret)
        saved = self.post("configure", data)
        self.assertTrue(saved.json()["settings"]["hasToken"])
        self.assertEqual(saved.headers["cache-control"], "no-store")
        self.assertNotIn(secret, saved.text)
        self.assertNotIn(secret, self.browser.get("/api/plugins").text)
        grant = self.post("grant", dict(instance="alice", workspace="/tmp/ignored", runtime="codex"))
        self.assertTrue(grant.json()["instances"][0]["mounted"])
        self.assertTrue((self.ovsa / "workspaces/alice/.agents/mcp_config.json").exists())
        self.assertEqual(self.post("configure", dict(mode="existing", url="https://other.example")).status_code, 400)
        check.assert_not_called()
        self.assertEqual(self.post("check").json()["code"], "ready")
        check.assert_called_once_with(data["url"], secret, ANY)
        check.side_effect = RuntimeError(secret)
        failed = self.post("check")
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn(secret, failed.text)
        self.assertFalse(self.post("disable").json()["enabled"])
        self.assertEqual(self.post("call_service").status_code, 400)
        self.assertEqual(self.browser.get("/api/health").json(), {"ok": True})
