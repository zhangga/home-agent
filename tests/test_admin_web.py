"""Local-only management transport tests. No audio, device, roster or memory access."""

import json
import socket
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from home_agent.admin_web import create_app, phone_app, start_admin
from home_agent.health_watch import CHECKS, HealthWatch
from home_agent.home_store import HouseholdStore
from home_agent.local_timer import LocalTimerManager


ORIGIN = "http://127.0.0.1:8765"
LIVE = "ws://127.0.0.1:8765/api/live"


class AdminWebTests(unittest.TestCase):
    def test_room_health_is_local_only_and_bad_updates_do_not_change_the_recipient(self):
        root = self.dist.parent
        store = HouseholdStore(root / "home.db")
        store.upsert_member("parent", "小舟", role="parent", instance_id="alice")
        (root / "data" / "alice").mkdir(parents=True)
        (root / "config.json").write_text('{"agents":[{"id":"alice","channel":"weixin"}]}')
        api = "/api/health/room"
        self.runtime.health = None
        self.assertEqual(self.client.get(api).status_code, 503)
        self.runtime.health = HealthWatch(store, lambda: dict.fromkeys(CHECKS, True), ovsa_dir=root,
                                          repair=Mock(), enabled=lambda: True)
        self.assertEqual(self.client.get(api).json()["status"], "checking")
        headers = {"Origin": ORIGIN}
        state = self.client.post(api, json={"action": "check"}, headers=headers).json()
        self.assertEqual(state["status"], "healthy")
        self.assertEqual(len(state["checks"]), 6)
        action = {"action": "notifications", "member_id": "parent"}
        self.assertEqual(self.client.post(api, json=action, headers={"Origin": "null"}).status_code, 403)
        self.assertEqual(self.client.post(api, json=action, headers=headers).json()["notices"]["selected"], "parent")
        for bad in ([], {}, dict(action, member_id="alice"), dict(action, member_id=None), dict(action, port=8765)):
            self.assertEqual(self.client.post(api, json=bad, headers=headers).status_code, 400)
        self.assertEqual(self.client.get(api).json()["notices"]["selected"], "parent")
        self.assertFalse((root / "data" / "alice" / "owner-notices").exists())

    def test_timers_share_the_resident_queue_and_keep_alarm_gain_independent(self):
        store = HouseholdStore(self.dist.parent / "home.db")
        manager = LocalTimerManager(store=store, on_ring=lambda timer: None)
        self.addCleanup(manager.close)
        self.runtime.timer_manager.return_value = (manager, True)
        api = "/api/timers"
        client = self.enterContext(TestClient(create_app(self.runtime, store=store), base_url=ORIGIN,
                                              headers={"Origin": ORIGIN}))
        self.assertEqual(client.get(api).json(), {
            "items": [], "guest_mode": False, "enabled": True, "alarm_volume": .85, "alarm_gradual": True,
        })
        manager.handle_utterance("十分钟后提醒我炖汤")
        item, = client.get(api).json()["items"]
        self.assertEqual(item["label"], "炖汤")
        action = {"action": "adjust", "id": item["id"], "seconds": 60}
        updated, = client.post(api, json=action).json()["items"]
        self.assertIn(updated["remaining_s"], (659, 660))
        self.assertIn("11分钟", manager.handle_utterance("倒计时还有多久"))
        create = {"action": "create", "kind": "alarm", "time": "06:30", "label": "起床"}
        self.assertEqual(len(client.post(api, json=create).json()["items"]), 2)
        self.assertIn("起床", manager.handle_utterance("有哪些闹钟"))
        settings = {"action": "settings", "alarm_volume": .42, "alarm_gradual": False}
        changed = client.post(api, json=settings).json()
        self.assertEqual((changed["alarm_volume"], changed["alarm_gradual"]), (.42, False))
        output = HouseholdStore(store.db_path).get_output_settings()
        self.assertEqual((output["alarm_volume"], output["output_volume"]), (.42, .85))
        self.assertEqual(client.post(api, json=create, headers={"Origin": "null"}).status_code, 403)
        self.assertEqual(client.post(api, content="null", headers={"Content-Type": "application/json"}).status_code, 400)
        for bad in ([], {}, dict(settings, output_volume=.2), dict(settings, alarm_volume=True),
                    dict(settings, alarm_gradual=1), dict(settings, alarm_volume=.199),
                    dict(action, seconds=False), dict(action, action="snooze"),
                    dict(create, time="24:30"), dict(create, time="08:05", label="a" * 33)):
            with self.subTest(bad=bad):
                self.assertEqual(client.post(api, json=bad).status_code, 400)
        self.assertEqual(manager.active_count(), 2)
        self.runtime.timer_manager.return_value = (manager, False)
        self.assertEqual(client.post(api, json=create).status_code, 400)
        self.runtime.timer_manager.return_value = (manager, True)
        store.set_guest_mode(True)
        self.assertTrue(client.get(api).json()["guest_mode"])
        self.assertEqual(client.post(api, json=create).status_code, 400)
        self.assertEqual(client.post(api, json={"action": "cancel", "id": item["id"]}).status_code, 200)
        self.assertEqual(client.post(api, json=action).status_code, 400)
        self.assertEqual(manager.active_count(), 1)
        self.assertEqual(self.client.get(api).status_code, 503)

    def test_output_settings_persist_and_whisper_is_independent_of_quiet_hours(self):
        store = HouseholdStore(self.dist.parent / "home.db")
        api = "/api/tts/output"
        with TestClient(create_app(self.runtime, store=store), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
            data = client.get(api).json()
            self.assertEqual(data["output_volume"], 0.85)
            self.assertTrue(data["notice_chime_enabled"])
            self.assertTrue(data["night_whisper_enabled"])
            for h, m, active in [(20, 59, False), (21, 0, True), (0, 0, True), (7, 29, True), (7, 30, False)]:
                settings = store.get_output_settings(now=datetime(2026, 1, 1, h, m))
                self.assertEqual(settings["night_whisper_active"], active)
                self.assertEqual(settings["effective_volume"], 0.4675 if active else 0.85)
            patch_data = {"output_volume": .6, "night_whisper_start": "12:00", "night_whisper_end": "13:00",
                          "night_whisper_scale": .4, "notice_chime_enabled": False}
            self.assertEqual(client.put(api, json=patch_data).status_code, 200)
            with patch("home_agent.home_store.local_now", return_value=datetime(2026, 1, 1, 12, 30).astimezone()):
                restarted = HouseholdStore(store.db_path)
                self.assertEqual(restarted.output_gain(), .24)
                self.assertFalse(restarted.get_state()["in_quiet_hours"])
                self.assertFalse(restarted.get_output_settings()["notice_chime_enabled"])
                self.assertEqual(restarted.update_output_settings({}, step=1)["output_volume"], .7)
                self.assertEqual(client.get(api).json()["effective_volume"], .28)
                self.assertEqual(client.put(api, json={"night_whisper_enabled": False}).json()["effective_volume"], .7)
                self.assertEqual(restarted.output_gain(), .7)

    def test_output_rejects_invalid_and_partial_updates(self):
        store = HouseholdStore(self.dist.parent / "home.db")
        api = "/api/tts/output"
        with TestClient(create_app(self.runtime, store=store), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
            for data in ([], {}, {"output_volume": True}, {"output_volume": .19}, {"output_volume": 1.1},
                         {"output_volume": .555}, {"output_volume": "0.5"}, {"night_whisper_scale": 0},
                         {"night_whisper_enabled": 1}, {"notice_chime_enabled": "false"}, {"guest_mode": True},
                         {"night_whisper_start": "24:00"}, {"output_volume": .7, "night_whisper_start": "07:30"}):
                with self.subTest(data=data):
                    self.assertEqual(client.put(api, json=data).status_code, 400)
                    self.assertEqual(store.get_output_settings()["output_volume"], .85)
            self.assertEqual(client.put(api, json={"output_volume": .5}, headers={"origin": "null"}).status_code, 403)
            self.assertEqual(self.client.get(api).status_code, 503)

    def setUp(self):
        self.runtime = Mock()
        self.runtime.snapshot.return_value = {"mode": "test"}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dist = Path(directory.name) / "dist"
        (self.dist / "assets").mkdir(parents=True)
        self.client = TestClient(create_app(self.runtime, dist=self.dist), base_url=ORIGIN)
        self.addCleanup(self.client.close)

    def test_static_files_and_minimal_health(self):
        self.assertEqual(self.client.get("/").status_code, 503)
        (self.dist / "index.html").write_text("<html>OK</html>")
        (self.dist / "assets" / "test.js").write_text("1")
        private = self.dist.parent / "outside"
        private.write_text("hidden")
        (self.dist / "assets" / "link").symlink_to(private)
        page = self.client.get("/")
        self.assertIn("<html>", page.text)
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertIn("frame-ancestors 'none'", page.headers["content-security-policy"])
        self.assertEqual(self.client.get("/assets/test.js").text, "1")
        for path in ("/assets/%2e%2e/index.html", "/assets/link", "/outside", "/docs", "/openapi.json"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get("/api/health").json(), {"ok": True})
        self.runtime.snapshot.assert_not_called()

    def test_http_rejects_wrong_host_and_origin(self):
        for headers in ({"host": "example.invalid:8765"}, {"origin": "null"}, {"origin": ORIGIN + ".invalid"},
                        {"host": "127.0.0.1:1234", "x-forwarded-host": "127.0.0.1:8765"}):
            self.assertEqual(self.client.get("/api/health", headers=headers).status_code, 403)
        self.assertEqual(self.client.get("/api/health", headers={"origin": ORIGIN}).status_code, 200)

    def test_socket_requires_exact_origin_and_host(self):
        for headers in ({}, {"origin": "null"}, {"origin": "https://example.invalid"},
                        {"origin": ORIGIN, "host": "elsewhere.invalid:8765"},
                        {"origin": "http://127.0.0.1:8766"}):
            with self.subTest(headers=headers), self.assertRaises(WebSocketDisconnect):
                with self.client.websocket_connect(LIVE, headers=headers):
                    self.fail("unexpected handshake")
        self.runtime.snapshot.assert_not_called()
        self.runtime.disconnect.assert_not_called()

    def test_heartbeat_acks_and_client_isolation(self):
        def ack(ws, action):
            ws.send_json({"id": "7", "action": action, "payload": {"consent": True}})
            for _ in range(5):
                response = ws.receive_json()
                if response["type"] == "ack":
                    return response
            self.fail("missing acknowledgement")

        with self.client.websocket_connect(LIVE, headers={"origin": ORIGIN}) as ws:
            self.assertEqual(ws.receive_json(), {"type": "state", "mode": "test"})
            self.assertEqual(ws.receive_json()["type"], "state")
            client_id = self.runtime.snapshot.call_args.args[0]
            self.assertEqual(ack(ws, "confirm"), {"type": "ack", "id": "7", "ok": True})
            self.runtime.command.assert_called_once_with(client_id, "confirm", {"consent": True})
            self.runtime.command.side_effect = ValueError("请先确认")
            self.assertEqual(ack(ws, "wait")["error"], "请先确认")
            self.runtime.command.side_effect = Exception("private")
            self.assertNotIn("private", ack(ws, "wait")["error"])
        self.runtime.disconnect.assert_called_once_with(client_id)
        with self.client.websocket_connect(LIVE, headers={"origin": ORIGIN}) as ws:
            ws.receive_json()
            self.assertNotEqual(self.runtime.snapshot.call_args.args[0], client_id)

    def test_invalid_messages_and_broken_snapshot_release_the_session(self):
        for raw in ("[", "[]", json.dumps({"id": 3}), " " * 8193, b"binary"):
            with self.subTest(payload=type(raw)):
                with self.client.websocket_connect(LIVE, headers={"origin": ORIGIN}) as ws:
                    ws.receive_json()
                    if isinstance(raw, bytes):
                        ws.send_bytes(raw)
                    else:
                        ws.send_text(raw)
                    with self.assertRaises(WebSocketDisconnect):
                        ws.receive_json()
        self.runtime.command.assert_not_called()
        self.assertEqual(self.runtime.disconnect.call_count, 5)
        self.runtime.snapshot.side_effect = RuntimeError("private")
        with self.client.websocket_connect(LIVE, headers={"origin": ORIGIN}) as ws:
            with self.assertRaises(WebSocketDisconnect) as ctx:
                ws.receive_json()
        self.assertEqual(ctx.exception.code, 1011)
        self.assertNotIn("private", str(ctx.exception))
        self.assertEqual(self.runtime.disconnect.call_count, 6)

    def test_disposable_loopback_server_and_stop(self):
        from websockets.sync.client import connect

        server = start_admin(self.runtime, port=0)
        origin = f"http://127.0.0.1:{server.port}"
        try:
            with self.assertRaises(OSError):
                start_admin(self.runtime, port=server.port)
            with connect(f"ws://127.0.0.1:{server.port}/api/live", origin=origin, proxy=None,
                         open_timeout=4, close_timeout=2) as ws:
                self.assertEqual(json.loads(ws.recv(timeout=3))["type"], "state")
        finally:
            server.stop()
        self.runtime.disconnect.assert_called_once()
        with socket.create_server(("127.0.0.1", server.port)):
            pass

    def test_mike_router_tracks_live_switch_and_falls_back_without_touching_weixin(self):
        from home_agent.home_store import HouseholdStore

        root = self.dist.parent
        store = HouseholdStore(root / "household.db")
        config = root / "config.json"
        config.write_text(json.dumps({"agents": [
            {"id": "alice", "port": 3111, "primaryRuntime": "agy", "model": "personal"},
            {"id": "homeagent", "port": 3222, "primaryRuntime": "agy", "model": "agy:saved"},
        ]}), encoding="utf-8")
        self.runtime.wake_status.return_value = {
            "agent": {"instance": "homeagent", "ready": True, "session": {"turns_since_reset": 3}},
        }
        app = create_app(self.runtime, store=store, ovsa_dir=root)
        with (TestClient(app, base_url=ORIGIN) as client,
              patch("home_agent.admin_web.fetch_weather_forecast", return_value=None),
              patch("home_agent.ovsa_status.HTTPConnection") as connection):
            conn = connection.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({
                "router": {"runtime": "codex", "model": "alias", "resolvedModel": "actual", "private": "secret"},
                "connectors": {"home-voice": {"running": True}},
            }).encode()
            wake = client.get("/api/wake").json()["agent"]
            self.assertEqual(wake, {"instance": "homeagent", "ready": True, "session": {"turns_since_reset": 3},
                                    "runtime": "codex", "model": "actual", "runtimeSource": "live"})
            alice, mike = client.get("/api/household").json()["instances"]
            self.assertEqual((alice["runtime"], alice["model"]), ("agy", "personal"))
            self.assertEqual((mike["runtime"], mike["model"], mike["runtimeSource"]), ("codex", "actual", "live"))

            response.read.return_value = b'{"router":{"runtime":"agy","model":"switched"}}'
            switched = client.put("/api/wake", json={"enabled": True}, headers={"Origin": ORIGIN}).json()["agent"]
            self.assertEqual((switched["runtime"], switched["model"], switched["runtimeSource"]),
                             ("agy", "switched", "live"))
            response.read.return_value = b'{"router":{"runtime":"codex"}}'
            self.assertEqual(client.get("/api/wake").json()["agent"]["model"], "")
            response.status = 503
            offline = client.get("/api/wake").json()["agent"]
            self.assertEqual((offline["runtime"], offline["model"], offline["runtimeSource"]),
                             ("agy", "agy:saved", "config"))
            response.status = 200
            response.read.return_value = b'{"router":[]}'
            self.assertEqual(client.get("/api/wake").json()["agent"]["runtimeSource"], "config")
            conn.request.side_effect = TimeoutError
            self.assertEqual(client.get("/api/wake").json()["agent"]["runtimeSource"], "config")
            for call in connection.call_args_list:
                self.assertEqual(call.args, ("127.0.0.1", 3222))
            conn.request.assert_called_with("GET", "/ready")
            self.assertEqual(conn.close.call_count, connection.call_count)

            config.write_text("{", encoding="utf-8")
            unknown = client.get("/api/wake").json()["agent"]
            self.assertEqual((unknown["runtime"], unknown["model"], unknown["runtimeSource"]), ("", "", "unknown"))

    @patch("home_agent.admin_web.FamilyNotes")
    def test_shared_notes_use_family_openviking_only_on_request(self, family_notes):
        from home_agent.home_store import HouseholdStore

        root = self.dist.parent
        app = create_app(self.runtime, store=HouseholdStore(root / "household.db"), ovsa_dir=root)
        client = self.enterContext(TestClient(app, base_url=ORIGIN))
        with patch("home_agent.admin_web.fetch_weather_forecast", return_value=None):
            self.assertNotIn("notes", client.get("/api/household").json())
        family_notes.assert_not_called()
        notes = family_notes.return_value
        first = {"id": "a" * 32, "revision": "e" * 64, "title": "听写", "content": "葡萄"}
        second = {"id": "b" * 32, "revision": "f" * 64, "title": "数学", "content": "葡萄分组"}
        notes.find.side_effect = [[first, second], [second], ValueError("资料类别无效")]
        path = "/api/household/notes"
        page = client.get(path, params={"category": "study", "query": "葡萄", "limit": 1})
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.json(), {"notes": [first], "has_more": True})
        family_notes.assert_called_once_with(ovsa_dir=root)
        notes.find.assert_called_once_with(category="study", query="葡萄", limit=2, offset=0)
        page = client.get(path, params={"category": "", "offset": 1, "limit": 50})
        self.assertEqual(page.json(), {"notes": [second], "has_more": False})
        notes.find.assert_called_with(category=None, query=None, limit=51, offset=1)
        for bad in ({"category": "other"}, {"limit": 0}, {"limit": 51}, {"offset": -1}):
            self.assertEqual(client.get(path, params=bad).status_code, 400)
        target = f"{path}/{first['id']}"
        self.assertEqual(client.delete(target).status_code, 403)
        self.assertEqual(client.get(path, headers={"Origin": "null"}).status_code, 403)
        self.assertEqual(client.delete(target, headers={"Origin": ORIGIN}).status_code, 400)
        notes.delete.assert_not_called()
        notes.delete.return_value = True
        response = client.delete(target, params={"revision": first["revision"]}, headers={"Origin": ORIGIN})
        self.assertEqual(response.json(), {"deleted": True})
        notes.delete.assert_called_once_with(first["id"], revision=first["revision"])

    def test_shared_note_changed_since_confirmation_requires_a_fresh_review(self):
        from family_ov_fixture import FamilyOV

        root = self.dist.parent
        ov = FamilyOV(self, root)
        app = create_app(self.runtime, ovsa_dir=root)
        client = self.enterContext(TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}))
        original = {"category": "dictation", "title": "听写", "content": "苹果"}
        ov.notes.save([original], added_by="小舟", source="weixin")
        path = "/api/household/notes"
        shown = client.get(path).json()["notes"][0]
        target = f"{path}/{shown['id']}"
        change = dict(original, id=shown["id"], revision=shown["revision"], content="橘子")
        ov.notes.save([change], added_by="小舟", source="weixin")

        self.assertEqual(client.delete(target, params={"revision": "invalid"}).status_code, 400)
        stale = client.delete(target, params={"revision": shown["revision"]})
        self.assertEqual(stale.status_code, 409)
        self.assertIn("刷新", stale.json()["error"])
        updated = client.get(path).json()["notes"][0]
        self.assertEqual(updated["content"], "橘子")
        removed = client.delete(target, params={"revision": updated["revision"]})
        self.assertEqual(removed.json(), {"deleted": True})
        self.assertEqual(client.get(path).json()["notes"], [])

    @patch("home_agent.admin_web.FamilyNotes")
    def test_shared_notes_openviking_failure_is_not_an_empty_page(self, family_notes):
        family_notes.side_effect = RuntimeError("private")
        path = "/api/household/notes"
        root = self.dist.parent
        with patch.dict("os.environ", HOME_AGENT_OVSA_DIR=str(root)):
            client = self.enterContext(TestClient(create_app(self.runtime), base_url=ORIGIN))
        target = path + "/" + "a" * 32
        delete = client.delete(target, params={"revision": "e" * 64}, headers={"Origin": ORIGIN})
        for response in (client.get(path), delete):
            self.assertEqual(response.status_code, 503)
            self.assertIn("OpenViking", response.json()["error"])
            self.assertNotIn("private", response.text)
        family_notes.assert_called_with(ovsa_dir=root)

    def test_phone_listener_has_no_notes_routes(self):
        session = Mock()
        session.network.address = "192.168.36.23"
        session.network.allows.return_value = True
        session.closed.is_set.return_value = False
        origin = f"https://{session.network.address}:8766"
        with TestClient(phone_app(session, 8766), base_url=origin, headers={"Origin": origin}) as phone:
            self.assertEqual(phone.get("/api/household/notes").status_code, 404)
            for endpoint in ("intake", "pickups", "medicines"):
                self.assertEqual(phone.post("/api/household/" + endpoint, json={"action": "list"}).status_code, 404)
            self.assertEqual(phone.delete("/api/household/notes/" + "a" * 32).status_code, 404)
            self.assertEqual(phone.get("/api/tts/output").status_code, 404)
            self.assertEqual(phone.put("/api/tts/output", json={"output_volume": .4}).status_code, 404)
            self.assertEqual(phone.get("/api/tts/chime").status_code, 404)
            self.assertEqual(phone.get("/api/timers").status_code, 404)
            self.assertEqual(phone.get("/api/health/room").status_code, 404)
            self.assertEqual(phone.post("/api/health/room", json={"action": "check"}).status_code, 404)
            self.assertEqual(phone.post("/api/timers", json={"action": "cancel", "id": 1}).status_code, 404)

    def test_intake_routes_on_local_admin_hide_codes_by_default(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = HouseholdStore(root / "intake.db")
        app = create_app(self.runtime, dist=self.dist, store=store, ovsa_dir=root)
        client = self.enterContext(TestClient(app, base_url=ORIGIN))
        url = "/api/household"
        def call(path, **data):
            result = client.post(url + "/" + path, json=data, headers={"Origin": ORIGIN})
            self.assertEqual(result.headers.get("cache-control"), "no-store")
            return result
        entries = [dict(kind="pickup", station="西门", code="T-001-6029"),
                   dict(kind="medicine", item_name="示例", location="抽屉", expires_on="2028-04")]
        self.assertEqual(client.post(url + "/intake", json={"action": "list"}).status_code, 403)
        self.assertEqual(call("intake", action="save", entries=entries).status_code, 400)
        self.assertEqual(call("pickups", action="list", include_codes="no").status_code, 400)
        self.assertEqual(call("medicines", action="delete", batch_id=True).status_code, 400)
        self.assertEqual(call("intake", action="save", entries=entries, confirmed=True).status_code, 200)
        snap = client.get(url)
        self.assertNotIn("T-001-6029", snap.text)
        self.assertEqual(snap.json()["pickups"]["count"], 1)
        self.assertEqual(snap.json()["medicine_batches"][0]["expires_on"], "2028-04")
        self.assertNotIn("T-001-6029", call("pickups", action="list").text)
        shown = call("pickups", action="list", station="西门", include_codes=True).json()
        item = shown["groups"][0]["pickups"][0]
        self.assertEqual(item["code"], "T-001-6029")
        self.assertEqual(call("pickups", action="collect", pickup_ids=[item["id"]]).json()["remaining"], 0)
        batch = call("medicines", action="list").json()["batches"][0]
        self.assertTrue(call("medicines", action="delete", batch_id=batch["batch_id"]).json()["deleted"])
        self.assertFalse(client.get(url).json()["medicine_batches"])

    def test_household_api_crud_and_guest_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = HouseholdStore(Path(tmp) / "household.db")
            app = create_app(self.runtime, dist=self.dist, store=store, ovsa_dir=Path(tmp))
            with TestClient(app, base_url=ORIGIN) as client:
                headers = {"Origin": ORIGIN}
                r = client.get("/api/household")
                self.assertEqual(r.status_code, 200)
                self.assertFalse(r.json()["state"]["guest_mode"])

                self.assertEqual(
                    client.post("/api/household/guest-mode", json={"enabled": True}, headers=headers).json()["guest_mode"],
                    True,
                )
                self.runtime.resident.interrupt_for_mode.assert_called_once_with("guest")
                self.assertEqual(
                    client.post("/api/household/items", json={"item_name": "车钥匙", "location": "玄关"}, headers=headers).status_code,
                    200,
                )
                self.assertEqual(
                    client.post("/api/household/lists", json={"list_name": "买菜清单", "items": ["鸡蛋", "牛奶"]}, headers=headers).status_code,
                    200,
                )
                snap = client.get("/api/household").json()
                self.assertEqual(snap["items"][0]["location"], "玄关")
                self.assertEqual(len(snap["lists"]["买菜清单"]), 2)
                self.assertEqual(client.delete("/api/household/items/车钥匙", headers=headers).json(), {"deleted": True})
