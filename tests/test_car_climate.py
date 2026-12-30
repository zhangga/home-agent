"""Only synthetic HA responses. Even the transport for the one allowed write is a mock."""

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fixtures.lixiang import FakeHA
from home_agent.home_mcp import handle_rpc_message
from home_agent.home_store import HouseholdStore
from home_agent.plugins import PluginError, car_climate
from home_agent.plugins.home_assistant import client, front_ac, lixiang
from home_agent.plugins.manager import PluginManager
from home_agent.plugins.mcp import PluginService

READ = dict(mode="existing", url="https://ha.invalid", token="synthetic-reader")
WRITE = "synthetic-writer"
CLIMATE_TOOLS = ["car_status", "car_climate", "confirm_car_climate", "car_command_status"]


class ClimateTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        ovsa = root / "ovsa"
        ovsa.mkdir()
        self.manifest = ovsa / "config.json"
        self.agents = [dict(id=i, channel="weixin" if i != "homeagent" else "home-voice",
                            primaryRuntime="codex") for i in ("alice", "bob", "homeagent")]
        self.manifest.write_text(json.dumps(dict(agents=self.agents)))
        self.store = HouseholdStore(root / "household.db")
        self.store.upsert_member("a", "车主", role="adult", instance_id="alice")
        self.store.upsert_member("b", "家长", role="parent", instance_id="bob")
        self.manager = PluginManager("home_car", root / "household.db", ovsa)
        self.car = self.manager.perform
        self.ha = self.manager.parent.perform
        self.fake = FakeHA().install(self.enterContext)
        self.entity = self.fake.add_climate()
        self.post = self.enterContext(patch.object(client, "HTTPSConnection")).return_value
        self.response = self.post.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps({
            "service_response": {self.entity: {"submitted": True}},
            "changed_states": [{"private": "NEVER-LEAK"}],
        }).encode()
        self.ha("enable", {})
        self.ha("configure", READ)
        self.car("enable", {})
        self.vehicle = self.car("discover", {})["vehicles"][0]["id"]
        self.car("bind", dict(vehicle=self.vehicle, controlDisabled=True))
        self.owner, self.other, self.room = (self.grant(a) for a in ("alice", "bob", "homeagent"))
        self.permission = dict(instances=["alice", "homeagent"], vehicle=self.vehicle, token=WRITE, confirm=True)
        self.switch = self.fake.states["binary_sensor.renamed_1_ac_on"]
        self.target = self.fake.states["sensor.renamed_1_ac_set_temp"]
        self.target["state"] = "21"
        self.battery = self.fake.states["sensor.renamed_1_battery_level"]
        self.online = self.fake.states["sensor.renamed_1_online_status"]
        self.fake.paths.clear()

    def grant(self, aid):
        self.car("grant", dict(instance=aid))
        grant = self.manager.read()["grants"][aid]
        return self.enterContext(closing(PluginService(self.manager, aid, grant["id"])))

    def enable(self, **args):
        payload = {**self.permission, **args}
        if "instance" in args and "instances" not in args:
            payload.pop("instances", None)
        return self.car("enable-climate", payload)

    @staticmethod
    def names(service):
        return [t["name"] for t in service.list_tools()]

    def rpc(self, arguments, name="car_climate", service=None, *, denied=False):
        request = dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name=name, arguments=arguments))
        result = handle_rpc_message(service or self.owner, request)["result"]
        self.assertEqual(bool(result.get("isError")), denied, result)
        text = result["content"][0]["text"]
        for secret in (READ["token"], WRITE, self.vehicle, self.entity, "NEVER-LEAK", "entry_1", "device_1"):
            self.assertNotIn(secret, text)
        return text if denied else json.loads(text)

    def execute_two_step(self, arguments, service=None, *, decision="confirm", delay=3.0):
        """Run car_climate (propose) -> advance clock -> confirm_car_climate."""
        svc = service or self.owner
        proposal = self.rpc(arguments, "car_climate", svc)
        if proposal["status"] != "needs_confirmation":
            return proposal, None
        cid = proposal["confirmation_id"]
        if decision == "cancel":
            return proposal, self.rpc({"confirmation_id": cid, "decision": "cancel"}, "confirm_car_climate", svc)
        with patch.object(car_climate, "MIN_CONFIRM_DELAY", 0 if delay >= car_climate.MIN_CONFIRM_DELAY else car_climate.MIN_CONFIRM_DELAY):
            return proposal, self.rpc({"confirmation_id": cid, "decision": decision}, "confirm_car_climate", svc)

    def assert_command(self, action, temperature=None):
        self.post.request.assert_called_once()
        args, kwargs = self.post.request.call_args
        self.assertEqual(args[:2], ("POST", "/api/services/lixiang_auto/home_agent_front_ac?return_response"))
        body = json.loads(kwargs.get("body") or args[2])
        expected = dict(entity_id=self.entity, vehicle=self.vehicle, action=action)
        if temperature is not None:
            expected["temperature"] = temperature
        self.assertEqual(body, expected)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + WRITE)
        self.post.close.assert_called_once()

    def test_existing_grants_are_read_only_until_local_opt_in_for_room_and_owner(self):
        for service in (self.owner, self.other, self.room):
            self.assertEqual(self.names(service), ["car_status"])
            self.assertNotIn("car_climate", service.instructions)
            self.rpc({"action": "on"}, service=service, denied=True)
            self.rpc({"confirmation_id": "a" * 16, "decision": "confirm"}, "confirm_car_climate", service, denied=True)
            self.rpc({}, "car_command_status", service, denied=True)
        self.assertFalse(self.fake.paths)
        for change in ({"confirm": 1}, {"confirm": False}, {"token": ""}, {"token": READ["token"]},
                       {"instances": []}, {"instances": ["alice", "alice"]},
                       {"instance": "alice", "instances": ["homeagent"]},
                       {"vehicle": "0" * 16}, {"instance": "unknown"}, {"force": True}):
            with self.subTest(change), self.assertRaises(PluginError):
                self.enable(**change)
        result = self.enable()
        self.assertFalse(result["settings"]["readOnly"])
        self.assertEqual(result["settings"]["climateOwners"], ["alice", "homeagent"])
        self.assertNotIn(WRITE, str(result))
        for service in (self.owner, self.room):
            self.assertEqual(self.names(service), CLIMATE_TOOLS)
            self.assertIn("confirm_car_climate", service.instructions)
            self.assertIs(service.list_tools()[1]["annotations"]["readOnlyHint"], True)
            self.assertIs(service.list_tools()[2]["annotations"]["readOnlyHint"], False)
        self.assertEqual(self.names(self.other), ["car_status"])
        self.rpc({"action": "on"}, service=self.other, denied=True)
        self.rpc(self.permission, "enable-climate", denied=True)
        with self.assertRaises(PluginError):
            self.enable(instance="bob")
        # Partial revoke: remove alice only, room keeps control.
        partial = self.car("disable-climate", {"instance": "alice"})
        self.assertEqual(partial["settings"]["climateOwners"], ["homeagent"])
        self.assertEqual(partial["settings"]["climateOwner"], "homeagent")
        self.assertEqual(self.names(self.owner), ["car_status"])
        self.assertEqual(self.names(self.room), CLIMATE_TOOLS)
        # Full revoke clears token and restores read-only.
        self.car("disable-climate", {})
        self.assertEqual(self.names(self.room), ["car_status"])
        self.assertNotIn("car_climate", self.room.instructions)
        self.assertNotIn(WRITE, self.manager.path.read_text())
        self.post.request.assert_not_called()

    def test_two_step_on_off_and_adjust_work_for_both_room_and_weixin(self):
        self.enable()
        proposal, result = self.execute_two_step({"action": "on", "temperature": 22}, service=self.room)
        self.assertEqual(proposal["status"], "needs_confirmation")
        self.assertIn("打开", proposal["answer"])
        self.assertIn("22°C", proposal["answer"])
        self.assertIn("next_step", proposal)
        self.assert_command("on", 22)
        self.assertEqual(result["status"], "submitted")
        self.assertIn("未确认", result["answer"])
        self.assertNotIn("已开启", result["answer"])
        self.assertNotIn("22", str(self.fake.states[self.entity]))
        # Confirmation token is single-use and cannot be replayed.
        self.rpc({"confirmation_id": proposal["confirmation_id"], "decision": "confirm"},
                 "confirm_car_climate", self.room, denied=True)

    def test_plain_on_uses_sensor_never_optimistic_or_default(self):
        self.enable()
        proposal, _ = self.execute_two_step({"action": "on"})
        self.assert_command("on", 21)
        self.assertIn("21°C", proposal["answer"])

    def test_same_turn_premature_confirm_cancel_cross_session_and_expiry(self):
        self.enable()
        self.rpc({"action": "on", "confirm": True}, denied=True)
        # Immediate confirm (< MIN_CONFIRM_DELAY) is rejected AND invalidates the draft.
        draft = self.rpc({"action": "on", "temperature": 22})
        self.assertEqual(draft["status"], "needs_confirmation")
        self.rpc({"confirmation_id": draft["confirmation_id"], "decision": "confirm"},
                 "confirm_car_climate", denied=True)
        with patch.object(car_climate, "MIN_CONFIRM_DELAY", 0):
            self.rpc({"confirmation_id": draft["confirmation_id"], "decision": "confirm"},
                     "confirm_car_climate", denied=True)
        # Cross-instance confirm is rejected (room cannot confirm alice's draft).
        draft2 = self.rpc({"action": "on", "temperature": 22}, service=self.owner)
        with patch.object(car_climate, "MIN_CONFIRM_DELAY", 0):
            self.rpc({"confirmation_id": draft2["confirmation_id"], "decision": "confirm"},
                     "confirm_car_climate", service=self.room, denied=True)
        # Immediate cancel succeeds without waiting and cleans up draft.
        cancelled = self.rpc({"confirmation_id": draft2["confirmation_id"], "decision": "cancel"},
                             "confirm_car_climate", service=self.owner)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse((self.manager.directory / "climate-pending.json").exists())
        # Expired draft cannot be confirmed.
        base_now = car_climate.time()
        with patch.object(car_climate, "time", return_value=base_now):
            draft3 = self.rpc({"action": "on", "temperature": 23}, service=self.room)
        with patch.object(car_climate, "time", return_value=base_now + car_climate.CONFIRM_TTL + 5):
            self.rpc({"confirmation_id": draft3["confirmation_id"], "decision": "confirm"},
                     "confirm_car_climate", service=self.room, denied=True)
        self.assertFalse((self.manager.directory / "climate-commands.json").exists())
        self.post.request.assert_not_called()

    def test_recheck_permissions_and_exact_plan_after_confirmation(self):
        self.enable()
        draft = self.rpc({"action": "on"})
        self.assertIn("21°C", draft["answer"])
        self.target["state"] = "25"
        with patch.object(car_climate, "MIN_CONFIRM_DELAY", 0):
            self.rpc({"confirmation_id": draft["confirmation_id"], "decision": "confirm"},
                     "confirm_car_climate", denied=True)
        self.target["state"] = "21"
        draft2 = self.rpc({"action": "on", "temperature": 22})
        self.car("disable-climate", {})
        with patch.object(car_climate, "MIN_CONFIRM_DELAY", 0):
            self.rpc({"confirmation_id": draft2["confirmation_id"], "decision": "confirm"},
                     "confirm_car_climate", denied=True)
        self.post.request.assert_not_called()
        self.assertFalse((self.manager.directory / "climate-commands.json").exists())

    def test_off_allows_low_battery_and_never_sets_temperature(self):
        self.switch["state"] = "on"
        self.battery["state"] = "3"
        self.enable()
        self.execute_two_step({"action": "off"})
        self.assert_command("off")

    def test_temperature_only_requires_on_and_never_stages_a_preset(self):
        self.enable()
        self.rpc({"action": "set_temperature", "temperature": 22}, denied=True)
        self.switch["state"] = "on"
        self.assertEqual(self.rpc({"action": "set_temperature", "temperature": 21})["status"], "unchanged")
        self.assertEqual(self.rpc({"action": "on"})["status"], "unchanged")
        self.post.request.assert_not_called()
        self.execute_two_step({"action": "set_temperature", "temperature": 16})
        self.assert_command("set_temperature", 16)

    def test_rejects_all_other_tools_parameters_and_types_before_read(self):
        self.enable()
        self.fake.paths.clear()
        for arg in ({}, {"action": "off", "temperature": 20}, {"action": "set_temperature"},
                    {"action": "turn_on"}, {"action": ["on"]}, {"action": "on", "force": True},
                    {"action": "on", "wake": False}, {"action": "on", "entity_id": self.entity},
                    {"action": "on", "service": "climate.turn_on"}, {"action": "on", "mode": "heat"}):
            self.rpc(arg, denied=True)
        for value in (True, None, "22", 22.0, 21.5, 15, 31, {}, []):
            self.rpc({"action": "on", "temperature": value}, denied=True)
        for bad_confirm in ({}, {"confirmation_id": "bad", "decision": "confirm"},
                            {"confirmation_id": "a" * 16, "decision": "yes"},
                            {"confirmation_id": "a" * 16, "decision": "confirm", "extra": 1}):
            self.rpc(bad_confirm, "confirm_car_climate", denied=True)
        for name in ("call_service", "car_wake", "climate.turn_off", "car_control", "car_refresh"):
            self.rpc({}, name, denied=True)
        self.assertFalse(self.fake.paths)
        self.post.request.assert_not_called()

    def test_untrusted_mapping_or_unready_bridge_never_arms(self):
        front = self.fake.rows[-1]
        for change in (dict(disabled_by="user"), dict(platform="other"), dict(device_id="device_2"),
                       dict(config_entry_id="other"), dict(entity_id="switch.fake"),
                       dict(unique_id="lixiang_auto_v111111111111_fridge")):
            with self.subTest(change), patch.dict(front, change), self.assertRaises(PluginError):
                self.enable()
        self.fake.rows.append(dict(front, entity_id="climate.other"))
        with self.assertRaises(PluginError):
            self.enable()
        self.fake.rows.pop()
        self.fake.states[self.entity]["attributes"].clear()
        with self.assertRaises(PluginError):
            self.enable()
        self.post.request.assert_not_called()

    def test_missing_stale_and_low_battery_fail_closed(self):
        self.enable()
        for state, value in ((self.switch, "unknown"), (self.online, "离线"), (self.online, "unknown"),
                             (self.battery, "14"), (self.battery, "unavailable")):
            with self.subTest(value), patch.dict(state, state=value):
                self.rpc({"action": "on", "temperature": 23}, denied=True)
        for state in (self.battery, self.switch, self.target):
            with patch.dict(state["attributes"], 上报时间="2000-01-01 00:00:00"):
                self.rpc({"action": "on"}, denied=True)
        self.post.request.assert_not_called()

    def test_old_sessions_do_not_regain_control_after_revoke(self):
        self.enable()
        # Revoking alice keeps homeagent's climate control intact; alice loses both read and control.
        self.car("revoke", {"instance": "alice"})
        self.assertEqual(self.names(self.room), CLIMATE_TOOLS)
        self.assertEqual(self.names(self.owner), [])
        new = self.grant("alice")
        self.assertEqual(self.names(new), ["car_status"])
        # Revoking the last climate-authorized instance erases the control token.
        self.car("revoke", {"instance": "homeagent"})
        self.assertNotIn(WRITE, self.manager.path.read_text())
        self.room = self.grant("homeagent")
        self.enable()
        self.ha("disable", {})
        self.assertEqual(self.names(new), [])
        self.assertEqual(self.names(self.room), [])
        self.assertNotIn(WRITE, self.manager.path.read_text())

    def test_guest_changed_channel_role_or_reassigned_owner_cannot_control(self):
        self.enable()
        self.store.set_guest_mode(True)
        self.rpc({"action": "on"}, service=self.owner, denied=True)
        self.rpc({"action": "on"}, service=self.room, denied=True)
        self.assertFalse(any(i.get("climateEligible") for i in self.manager.status()["instances"]))
        self.assertFalse(any(i.get("climateAuthorized") for i in self.manager.status()["instances"]))
        self.store.set_guest_mode(False)
        self.agents[0]["channel"] = "unknown"
        self.manifest.write_text(json.dumps(dict(agents=self.agents)))
        self.rpc({"action": "on"}, service=self.owner, denied=True)
        # Room voice assistant remains unaffected by alice's channel change.
        self.assertEqual(self.rpc({"action": "on", "temperature": 22}, service=self.room)["status"],
                         "needs_confirmation")
        self.agents[0]["channel"] = "weixin"
        self.manifest.write_text(json.dumps(dict(agents=self.agents)))
        self.store.upsert_member("a", "孩子", role="child", instance_id="alice")
        self.rpc({"action": "on"}, service=self.owner, denied=True)
        self.store.upsert_member("a", "车主", role="adult", instance_id=None)
        self.store.upsert_member("c", "另一人", role="parent", instance_id="alice")
        self.rpc({"action": "on"}, service=self.owner, denied=True)
        self.post.request.assert_not_called()

    def test_preflight_rechecks_authorization_after_resolving_entity(self):
        self.enable()
        original = front_ac.resolve

        def revoke(*args):
            target = original(*args)
            self.car("disable-climate", {})
            return target

        with patch.object(front_ac, "resolve", side_effect=revoke):
            self.rpc({"action": "on"}, denied=True)
        self.post.request.assert_not_called()
        self.assertEqual(self.names(self.owner), ["car_status"])

    def test_bad_control_config_never_writes_or_prevents_revoking(self):
        self.enable()
        state = self.manager.read()
        for invalid in (dict(token=READ["token"]), dict(generation="broken"), dict(vehicle="a" * 16)):
            with patch.dict(state["config"]["climate"], invalid):
                self.manager._save(state)
                self.assertEqual(self.names(self.owner), ["car_status"])
                self.rpc({"action": "on"}, denied=True)
        state["config"]["climate"] = ["malformed"]
        self.manager._save(state)
        self.car("revoke", {"instance": "alice"})
        self.assertNotIn("climate", self.manager.read()["config"])
        self.post.request.assert_not_called()

    def test_no_concurrent_requests_rate_limit_survives_new_grant(self):
        self.enable()
        with self.manager._edit(".climate.lock"):
            self.rpc({"action": "on"}, denied=True)
        self.post.request.assert_not_called()
        self.response.status = 403
        for idx in range(6):
            svc = self.room if idx % 2 else self.owner
            _, result = self.execute_two_step({"action": "on"}, service=svc)
            self.assertEqual(result["status"], "rejected")
        self.car("disable-climate", {})
        self.enable()
        self.rpc({"action": "on"}, denied=True)
        self.assertEqual(self.post.request.call_count, 6)
        self.rpc({}, "car_command_status", denied=True)

    def test_transport_accepts_only_the_exact_service_acknowledgment_and_never_retries(self):
        for status, body, expected in (
            (401, b"", "rejected"), (403, b"", "rejected"), (302, b"", "unknown"),
            (503, b"", "unknown"), (200, b"{", "unknown"), (200, b"x" * 65537, "unknown"),
            (200, json.dumps({"service_response": {self.entity: {"submitted": 1}}}).encode(), "unknown"),
            (200, b'{"service_response":{"climate.other":{"submitted":true}}}', "unknown"),
        ):
            with self.subTest(status):
                self.post.reset_mock()
                self.response.status = status
                self.response.read.return_value = body
                result = front_ac.submit(READ["url"], WRITE, self.vehicle, self.entity, "on", 23, lambda: None)
                self.assertEqual(result, expected)
                self.assert_command("on", 23)

    def test_corrupt_or_future_ledger_blocks_new_commands(self):
        self.enable()
        path = self.manager.directory / "climate-commands.json"
        for contents in ("[", '[{"issued": 1e999}]', '[{"issued": 0}]', '[{"issued":NaN}]'):
            path.write_text(contents)
            self.rpc({"action": "on"}, denied=True)
        self.post.request.assert_not_called()

    def test_crash_after_dispatch_keeps_uncertainty_so_another_instance_cannot_retry(self):
        self.enable()
        write = car_climate.atomic_write

        def interrupted(path, text):
            if self.post.request.called:
                raise OSError("lost receipt")
            write(path, text)

        with patch.object(car_climate, "atomic_write", side_effect=interrupted):
            _, result = self.execute_two_step({"action": "on"})
            self.assertEqual(result["status"], "unknown")
        self.rpc({"action": "on"}, service=self.room, denied=True)
        self.assert_command("on", 21)
        path = self.manager.directory / "climate-commands.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())[0]["status"], "unknown")

    def test_timeout_is_unknown_never_replayed_in_another_process(self):
        self.enable()
        self.post.getresponse.side_effect = TimeoutError(WRITE)
        _, result = self.execute_two_step({"action": "on", "temperature": 22})
        self.assertEqual(result["status"], "unknown")
        self.assertIn("不要重发", result["answer"])
        self.rpc({"action": "on", "temperature": 22}, service=self.room, denied=True)
        self.assert_command("on", 22)
        self.assertNotIn(WRITE, (self.manager.directory / "climate-commands.json").read_text())

    def test_confirmation_needs_both_new_independent_reports(self):
        self.enable()
        before = datetime.now(lixiang.CST).replace(microsecond=0)
        stamp = before.strftime("%Y-%m-%d %H:%M:%S")
        for s in (self.switch, self.target):
            s["attributes"]["上报时间"] = stamp
        _, response = self.execute_two_step({"action": "on", "temperature": 22})
        query = dict(command_id=response["command_id"])
        self.fake.states[self.entity].update(state="cool", attributes={"temperature": 22})
        self.switch["state"] = "on"
        self.target["state"] = "22"
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = before + timedelta(seconds=60)
            self.assertNotEqual(self.rpc(query, "car_command_status")["status"], "confirmed")
            self.target["attributes"]["上报时间"] = (before + timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
            part = self.rpc(query, "car_command_status")
            self.assertEqual(part["status"], "partial")
            self.assertIn("开关未确认", part["answer"])
            self.switch["attributes"]["上报时间"] = (before + timedelta(seconds=40)).strftime("%Y-%m-%d %H:%M:%S")
            # Both owner and room can query status of the active generation's command.
            self.assertEqual(self.rpc(query, "car_command_status", service=self.room)["status"], "confirmed")
            self.switch["state"] = "off"
            self.switch["attributes"]["上报时间"] = (before + timedelta(seconds=50)).strftime("%Y-%m-%d %H:%M:%S")
            old = self.rpc(query, "car_command_status")
            self.assertEqual(old["status"], "confirmed")
            self.assertIn("此前", old["answer"])
            self.assertIn("空调开关 关闭", old["answer"])
        self.post.request.assert_called_once()

    def test_late_matching_state_never_confirms_an_expired_command(self):
        self.enable()
        _, result = self.execute_two_step({"action": "on"})
        self.switch["state"] = "on"
        now = datetime.now(lixiang.CST)
        later = now + timedelta(seconds=310)
        self.switch["attributes"]["上报时间"] = later.strftime("%Y-%m-%d %H:%M:%S")
        with patch.object(lixiang, "datetime", wraps=datetime) as clock, patch.object(car_climate, "time") as time:
            clock.now.return_value = later
            time.return_value = later.timestamp()
            self.assertEqual(self.rpc({}, "car_command_status")["status"], "unconfirmed")
            time.return_value += 310
            self.rpc({"command_id": result["command_id"]}, "car_command_status", denied=True)
        self.assert_command("on", 21)

    def test_overnight_stale_switch_target_and_battery_allow_plain_and_explicit_on(self):
        self.enable()
        now = datetime.now(lixiang.CST).replace(microsecond=0)
        self.switch["attributes"]["上报时间"] = (now - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        self.battery["attributes"]["上报时间"] = (now - timedelta(hours=6, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        self.target["attributes"]["上报时间"] = (now - timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        # Omitted temperature still refuses undated, non-integer, or >30-day target temperature.
        with patch.dict(self.target["attributes"], 上报时间=""):
            self.rpc({"action": "on"}, denied=True)
        with patch.dict(self.target["attributes"], 上报时间=(now - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")):
            self.rpc({"action": "on"}, denied=True)
        with patch.dict(self.target, state="21.5"):
            self.rpc({"action": "on"}, denied=True)
        # Low battery still blocks even when battery report is within 7 days.
        with patch.dict(self.battery, state="14"):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        # Undated or over-limit switch/battery reports remain blocked.
        with patch.dict(self.switch["attributes"], 上报时间=""):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        with patch.dict(self.switch["attributes"], 上报时间=(now - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        with patch.dict(self.battery["attributes"], 上报时间=(now - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        self.post.request.assert_not_called()
        # Omitted temperature uses the car's current valid set temp (even when stale within 30 days)
        # and confirms on switch-on alone without requiring ac_set_temp to change.
        proposal, result = self.execute_two_step({"action": "on"})
        self.assertEqual(result["status"], "submitted")
        self.assert_command("on", 21)
        prompt = proposal["answer"]
        self.assertIn("当前设定温度 21°C", prompt)
        self.assertIn("上次记录", prompt)
        self.assertIn("开关 关闭", prompt)
        self.assertIn("电量 63%", prompt)
        self.switch["state"] = "on"
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(seconds=60)
            self.switch["attributes"]["上报时间"] = (now + timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")
            confirmed = self.rpc({"command_id": result["command_id"]}, "car_command_status")
            self.assertEqual(confirmed["status"], "confirmed")

    def test_running_over_five_minutes_supports_adjust_confirm_and_off(self):
        self.enable()
        now = datetime.now(lixiang.CST).replace(microsecond=0)
        six_min_ago = (now - timedelta(minutes=6)).strftime("%Y-%m-%d %H:%M:%S")
        self.switch["state"] = "on"
        self.switch["attributes"]["上报时间"] = six_min_ago
        self.battery["attributes"]["上报时间"] = six_min_ago
        self.target["state"] = "20"
        self.target["attributes"]["上报时间"] = six_min_ago
        # Same target reported during this run is unchanged even after 5 minutes.
        self.assertEqual(self.rpc({"action": "set_temperature", "temperature": 20})["status"], "unchanged")
        self.post.request.assert_not_called()
        # A target older than switch-on is not treated as unchanged for this run.
        with patch.dict(self.target["attributes"], 上报时间=(now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")):
            _, res = self.execute_two_step({"action": "set_temperature", "temperature": 20})
            self.assertEqual(res["status"], "submitted")
            self.post.reset_mock()
            (self.manager.directory / "climate-commands.json").unlink()
        # Adjusting temperature while ac_on and battery are >5 min old succeeds and confirms on target update alone.
        _, res = self.execute_two_step({"action": "set_temperature", "temperature": 21})
        self.assertEqual(res["status"], "submitted")
        self.assert_command("set_temperature", 21)
        self.target["state"] = "21"
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(seconds=60)
            self.target["attributes"]["上报时间"] = (now + timedelta(seconds=20)).strftime("%Y-%m-%d %H:%M:%S")
            # If the switch flipped to off meanwhile, confirmation must fail even with a fresh matching target.
            with patch.dict(self.switch, state="off"):
                partial = self.rpc({"command_id": res["command_id"]}, "car_command_status")
                self.assertEqual(partial["status"], "partial")
                self.assertIn("开关未确认", partial["answer"])
            confirmed = self.rpc({"command_id": res["command_id"]}, "car_command_status")
            self.assertEqual(confirmed["status"], "confirmed")
            # Turning off after >5 min run works even with low/stale battery, and confirms despite target reverting.
            self.post.reset_mock()
            self.battery["state"] = "5"
            _, off = self.execute_two_step({"action": "off"})
            self.assertEqual(off["status"], "submitted")
            self.assert_command("off")
            self.switch["state"] = "off"
            self.switch["attributes"]["上报时间"] = (now + timedelta(seconds=90)).strftime("%Y-%m-%d %H:%M:%S")
            self.target["state"] = "19"
            self.target["attributes"]["上报时间"] = (now + timedelta(seconds=93)).strftime("%Y-%m-%d %H:%M:%S")
            clock.now.return_value = now + timedelta(seconds=120)
            off_status = self.rpc({"command_id": off["command_id"]}, "car_command_status")
            self.assertEqual(off_status["status"], "confirmed")

    def test_excessively_old_running_or_off_switch_fails_closed(self):
        self.enable()
        now = datetime.now(lixiang.CST).replace(microsecond=0)
        self.switch["state"] = "on"
        self.switch["attributes"]["上报时间"] = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        self.rpc({"action": "set_temperature", "temperature": 22}, denied=True)
        self.rpc({"action": "on", "temperature": 22}, denied=True)
        # Still within 24 hours, so turning off is allowed.
        _, off = self.execute_two_step({"action": "off"})
        self.assertEqual(off["status"], "submitted")
        (self.manager.directory / "climate-commands.json").unlink()
        self.post.reset_mock()
        # Over 24 hours running blocks even off.
        self.switch["attributes"]["上报时间"] = (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S")
        self.rpc({"action": "off"}, denied=True)
        # Over 30 days off blocks even off (no false unchanged).
        self.switch["state"] = "off"
        self.switch["attributes"]["上报时间"] = (now - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")
        self.rpc({"action": "off"}, denied=True)
        self.post.request.assert_not_called()

    def test_off_is_not_blocked_by_unconfirmed_on_or_adjust_but_duplicate_off_is_blocked(self):
        self.enable()
        now = datetime.now(lixiang.CST).replace(microsecond=0)
        self.switch["attributes"]["上报时间"] = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        self.target["state"] = "19"
        self.target["attributes"]["上报时间"] = (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        # Turn on with explicit 20°C; vehicle reports ac_on=on but target remains 19°C (partial).
        _, on_res = self.execute_two_step({"action": "on", "temperature": 20})
        self.assertEqual(on_res["status"], "submitted")
        self.switch["state"] = "on"
        self.switch["attributes"]["上报时间"] = (now + timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(seconds=30)
            self.assertEqual(self.rpc({"command_id": on_res["command_id"]}, "car_command_status")["status"], "partial")
            # Duplicate on / adjust remain blocked while the previous command is unconfirmed.
            self.rpc({"action": "set_temperature", "temperature": 21}, denied=True)
            # Turning off is allowed immediately once HA sees ac_on == on.
            self.post.reset_mock()
            _, off_res = self.execute_two_step({"action": "off"})
            self.assertEqual(off_res["status"], "submitted")
            self.assert_command("off")
            # A second duplicate off while the first off is still unconfirmed remains blocked.
            self.rpc({"action": "off"}, denied=True)

    def test_dispatcher_announces_room_and_pushes_owner_notice_on_confirm_and_timeout(self):
        from home_agent.home_delivery import HouseholdDispatcher

        (self.manager.ovsa / "data" / "alice").mkdir(parents=True)
        announced = []
        dispatcher = HouseholdDispatcher(
            self.store, ovsa_dir=self.manager.ovsa, on_room_announce=announced.append, weather_fetcher=None,
        )
        # Before any climate command exists, dispatcher does not touch HA at all.
        self.fake.paths.clear()
        self.assertEqual(dispatcher.tick()["car_climate_notified"], 0)
        self.assertFalse(self.fake.paths)

        self.enable()
        before = datetime.now(lixiang.CST).replace(microsecond=0)
        for s in (self.switch, self.target):
            s["attributes"]["上报时间"] = (before - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        _, on_res = self.execute_two_step({"action": "on"})
        self.assertEqual(on_res["status"], "submitted")
        # Still pending -> zero notifications.
        dispatcher._car_next_check = 0.0
        self.assertEqual(dispatcher.tick()["car_climate_notified"], 0)
        self.assertEqual(announced, [])
        # Vehicle confirms switch on -> announces to room AND writes owner-notice for alice (never shared relays).
        self.switch["state"] = "on"
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = before + timedelta(seconds=60)
            self.switch["attributes"]["上报时间"] = (before + timedelta(seconds=10)).strftime("%Y-%m-%d %H:%M:%S")
            dispatcher._car_next_check = 0.0
            self.assertEqual(dispatcher.tick()["car_climate_notified"], 1)
        self.assertEqual(len(announced), 1)
        self.assertIn("已确认开启", announced[0])
        notice = self.manager.ovsa / "data/alice/owner-notices" / f"car-climate-{on_res['command_id']}.json"
        self.assertTrue(notice.is_file())
        payload = json.loads(notice.read_text())
        self.assertEqual(payload["kind"], "car_climate")
        self.assertIn("已确认开启", payload["text"])
        for secret in (READ["token"], WRITE, self.vehicle, self.entity):
            self.assertNotIn(secret, payload["text"])
        # Shared relays table stays empty (owner-notices only).
        self.assertEqual(self.store.list_recent_relays(), [])
        # Subsequent ticks are strictly idle: no duplicate notice and no HA GETs.
        self.fake.paths.clear()
        dispatcher._car_next_check = 0.0
        self.assertEqual(dispatcher.tick()["car_climate_notified"], 0)
        self.assertFalse(self.fake.paths)
        self.assertEqual(len(announced), 1)

        # Partial on + explicit temp -> after 5-min timeout reports switch-on + unconfirmed temp.
        self.switch["state"] = "off"
        self.switch["attributes"]["上报时间"] = (before - timedelta(seconds=5)).strftime("%Y-%m-%d %H:%M:%S")
        self.target["state"] = "19"
        self.target["attributes"]["上报时间"] = (before - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        _, on2 = self.execute_two_step({"action": "on", "temperature": 22})
        self.switch["state"] = "on"
        self.switch["attributes"]["上报时间"] = (before + timedelta(seconds=15)).strftime("%Y-%m-%d %H:%M:%S")
        later = before + timedelta(seconds=360)
        with patch.object(lixiang, "datetime", wraps=datetime) as clock, patch.object(car_climate, "time", return_value=later.timestamp()):
            clock.now.return_value = later
            dispatcher._car_next_check = 0.0
            self.assertEqual(dispatcher.tick()["car_climate_notified"], 1)
        self.assertEqual(len(announced), 2)
        self.assertIn("已开启", announced[1])
        self.assertIn("未确认变更为 22°C", announced[1])
        notice2 = self.manager.ovsa / "data/alice/owner-notices" / f"car-climate-{on2['command_id']}.json"
        self.assertTrue(notice2.is_file())
        self.assertIn("未确认变更为 22°C", json.loads(notice2.read_text())["text"])
