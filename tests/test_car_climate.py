"""Only synthetic HA responses. Even the transport for the one allowed write is a mock."""

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from fixtures.lixiang import FakeHA
from home_agent.home_mcp import handle_rpc_message
from home_agent.home_store import HouseholdStore
from home_agent.plugins import PluginError, car_climate
from home_agent.plugins.home_assistant import client, front_ac, lixiang
from home_agent.plugins.manager import PluginManager
from home_agent.plugins.mcp import PluginService

READ = dict(mode="existing", url="https://ha.invalid", token="synthetic-reader")
WRITE = "synthetic-writer"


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
        self.confirm = Mock(return_value=True)
        self.owner, self.other, self.room = (self.grant(a) for a in ("alice", "bob", "homeagent"))
        self.permission = dict(instance="alice", vehicle=self.vehicle, token=WRITE, confirm=True)
        self.switch = self.fake.states["binary_sensor.renamed_1_ac_on"]
        self.target = self.fake.states["sensor.renamed_1_ac_set_temp"]
        self.target["state"] = "21"
        self.battery = self.fake.states["sensor.renamed_1_battery_level"]
        self.online = self.fake.states["sensor.renamed_1_online_status"]
        self.fake.paths.clear()

    def grant(self, aid):
        self.car("grant", dict(instance=aid))
        grant = self.manager.read()["grants"][aid]
        return self.enterContext(closing(PluginService(self.manager, aid, grant["id"], confirm_climate=self.confirm)))

    def enable(self, **args):
        return self.car("enable-climate", {**self.permission, **args})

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

    def test_existing_grants_are_read_only_until_local_owner_opt_in(self):
        for service in (self.owner, self.other, self.room):
            self.assertEqual(self.names(service), ["car_status"])
            self.assertNotIn("car_climate", service.instructions)
            self.rpc({"action": "on"}, service=service, denied=True)
            self.rpc({}, "car_command_status", service, denied=True)
        self.assertFalse(self.fake.paths)
        for change in ({"confirm": 1}, {"confirm": False}, {"token": ""}, {"token": READ["token"]},
                       {"instance": "homeagent"}, {"vehicle": "0" * 16}, {"instance": "unknown"}, {"force": True}):
            with self.subTest(change), self.assertRaises(PluginError):
                self.enable(**change)
        result = self.enable()
        self.assertFalse(result["settings"]["readOnly"])
        self.assertNotIn(WRITE, str(result))
        self.assertEqual(self.names(self.owner), ["car_status", "car_climate", "car_command_status"])
        self.assertIn("car_climate", self.owner.instructions)
        self.assertIs(self.owner.list_tools()[1]["annotations"]["readOnlyHint"], False)
        for service in (self.room, self.other):
            self.assertEqual(self.names(service), ["car_status"])
            self.rpc({"action": "on"}, service=service, denied=True)
        self.rpc(self.permission, "enable-climate", denied=True)
        with self.assertRaises(PluginError):
            self.enable(instance="bob")
        self.car("disable-climate", {})
        self.assertEqual(self.names(self.owner), ["car_status"])
        self.assertNotIn("car_climate", self.owner.instructions)
        self.assertNotIn(WRITE, self.manager.path.read_text())
        self.post.request.assert_not_called()
        self.confirm.assert_not_called()

    def test_on_off_and_adjust_are_each_one_typed_front_command(self):
        result = self.rpc_after_enable({"action": "on", "temperature": 22})
        self.assert_command("on", 22)
        self.confirm.assert_called_once()
        self.assertIn("开启", self.confirm.call_args.args[0])
        self.assertIn("22°C", self.confirm.call_args.args[0])
        self.assertEqual(result["status"], "submitted")
        self.assertIn("未确认", result["answer"])
        self.assertNotIn("已开启", result["answer"])
        self.assertNotIn("22", str(self.fake.states[self.entity]))

    def rpc_after_enable(self, args):
        self.enable()
        return self.rpc(args)

    def test_plain_on_uses_sensor_never_optimistic_or_default(self):
        self.rpc_after_enable({"action": "on"})
        self.assert_command("on", 21)
        self.assertIn("21°C", self.confirm.call_args.args[0])

    def test_consent_cannot_come_from_model_or_missing_client(self):
        self.enable()
        self.rpc({"action": "on", "confirm": True}, denied=True)
        self.confirm.assert_not_called()
        with patch.object(self.owner, "confirm_climate", None):
            self.rpc({"action": "on"}, denied=True)
        for decision in (False, None, 1, "yes"):
            self.confirm.return_value = decision
            self.assertEqual(self.rpc({"action": "on"})["status"], "cancelled")
        self.assertFalse((self.manager.directory / "climate-commands.json").exists())
        self.post.request.assert_not_called()

    def test_recheck_permissions_and_exact_plan_after_confirmation(self):
        self.enable()

        def change_target(message):
            self.assertIn("21°C", message)
            self.target["state"] = "25"
            return True

        self.confirm.side_effect = change_target
        self.rpc({"action": "on"}, denied=True)
        self.confirm.side_effect = lambda _: self.car("disable-climate", {}) and True
        self.rpc({"action": "on", "temperature": 22}, denied=True)
        self.post.request.assert_not_called()
        self.assertFalse((self.manager.directory / "climate-commands.json").exists())

    def test_off_allows_low_battery_and_never_sets_temperature(self):
        self.switch["state"] = "on"
        self.battery["state"] = "3"
        self.rpc_after_enable({"action": "off"})
        self.assert_command("off")

    def test_temperature_only_requires_on_and_never_stages_a_preset(self):
        self.enable()
        self.rpc({"action": "set_temperature", "temperature": 22}, denied=True)
        self.switch["state"] = "on"
        self.assertEqual(self.rpc({"action": "set_temperature", "temperature": 21})["status"], "unchanged")
        self.assertEqual(self.rpc({"action": "on"})["status"], "unchanged")
        self.post.request.assert_not_called()
        self.confirm.assert_not_called()
        self.rpc({"action": "set_temperature", "temperature": 16})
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
        self.car("revoke", {"instance": "alice"})
        new = self.grant("alice")
        self.assertEqual(self.names(new), ["car_status"])
        self.assertEqual(self.names(self.owner), [])
        self.assertNotIn(WRITE, self.manager.path.read_text())
        self.enable()
        self.ha("disable", {})
        self.assertEqual(self.names(new), [])
        self.assertNotIn(WRITE, self.manager.path.read_text())

    def test_guest_changed_channel_role_or_reassigned_owner_cannot_control(self):
        self.enable()
        self.store.set_guest_mode(True)
        self.rpc({"action": "on"}, denied=True)
        self.assertFalse(any(i.get("climateEligible") for i in self.manager.status()["instances"]))
        self.store.set_guest_mode(False)
        self.agents[0]["channel"] = "unknown"
        self.manifest.write_text(json.dumps(dict(agents=self.agents)))
        self.rpc({"action": "on"}, denied=True)
        self.agents[0]["channel"] = "weixin"
        self.manifest.write_text(json.dumps(dict(agents=self.agents)))
        self.store.upsert_member("a", "孩子", role="child", instance_id="alice")
        self.rpc({"action": "on"}, denied=True)
        self.store.upsert_member("a", "车主", role="adult", instance_id=None)
        self.store.upsert_member("c", "另一人", role="parent", instance_id="alice")
        self.rpc({"action": "on"}, denied=True)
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
        for _ in range(6):
            self.assertEqual(self.rpc({"action": "on"})["status"], "rejected")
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
            result = self.rpc({"action": "on"})
            self.assertEqual(result["status"], "unknown")
        again = self.grant("alice")
        self.rpc({"action": "on"}, service=again, denied=True)
        self.assert_command("on", 21)
        path = self.manager.directory / "climate-commands.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())[0]["status"], "unknown")

    def test_timeout_is_unknown_never_replayed_in_another_process(self):
        self.enable()
        self.post.getresponse.side_effect = TimeoutError(WRITE)
        result = self.rpc({"action": "on", "temperature": 22})
        self.assertEqual(result["status"], "unknown")
        self.assertIn("不要重发", result["answer"])
        again = self.grant("alice")
        self.rpc({"action": "on", "temperature": 22}, service=again, denied=True)
        self.assert_command("on", 22)
        self.assertNotIn(WRITE, (self.manager.directory / "climate-commands.json").read_text())

    def test_confirmation_needs_both_new_independent_reports(self):
        self.enable()
        before = datetime.now(lixiang.CST).replace(microsecond=0)
        stamp = before.strftime("%Y-%m-%d %H:%M:%S")
        for s in (self.switch, self.target):
            s["attributes"]["上报时间"] = stamp
        response = self.rpc({"action": "on", "temperature": 22})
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
            self.assertEqual(self.rpc(query, "car_command_status")["status"], "confirmed")
            self.switch["state"] = "off"
            self.switch["attributes"]["上报时间"] = (before + timedelta(seconds=50)).strftime("%Y-%m-%d %H:%M:%S")
            old = self.rpc(query, "car_command_status")
            self.assertEqual(old["status"], "confirmed")
            self.assertIn("此前", old["answer"])
            self.assertIn("空调开关 关闭", old["answer"])
        self.post.request.assert_called_once()

    def test_late_matching_state_never_confirms_an_expired_command(self):
        result = self.rpc_after_enable({"action": "on"})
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

    def test_overnight_stale_switch_and_battery_allow_explicit_temp_on_only(self):
        self.enable()
        now = datetime.now(lixiang.CST).replace(microsecond=0)
        self.switch["attributes"]["上报时间"] = (now - timedelta(hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        self.battery["attributes"]["上报时间"] = (now - timedelta(hours=6, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        self.target["attributes"]["上报时间"] = (now - timedelta(days=2, hours=12)).strftime("%Y-%m-%d %H:%M:%S")
        # Omitted temperature still refuses an old target temperature.
        self.rpc({"action": "on"}, denied=True)
        # Low battery still blocks even when battery report is within 7 days.
        with patch.dict(self.battery, state="14"):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        # Undated or over-limit reports remain blocked.
        with patch.dict(self.switch["attributes"], 上报时间=""):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        with patch.dict(self.switch["attributes"], 上报时间=(now - timedelta(days=31)).strftime("%Y-%m-%d %H:%M:%S")):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        with patch.dict(self.battery["attributes"], 上报时间=(now - timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")):
            self.rpc({"action": "on", "temperature": 20}, denied=True)
        self.post.request.assert_not_called()
        result = self.rpc({"action": "on", "temperature": 20})
        self.assertEqual(result["status"], "submitted")
        self.assert_command("on", 20)
        prompt = self.confirm.call_args.args[0]
        self.assertIn("上次记录", prompt)
        self.assertIn("开关 关闭", prompt)
        self.assertIn("电量 63%", prompt)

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
            res = self.rpc({"action": "set_temperature", "temperature": 20})
            self.assertEqual(res["status"], "submitted")
            self.post.reset_mock()
            (self.manager.directory / "climate-commands.json").unlink()
        # Adjusting temperature while ac_on and battery are >5 min old succeeds and confirms on target update alone.
        res = self.rpc({"action": "set_temperature", "temperature": 21})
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
            off = self.rpc({"action": "off"})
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
        self.assertEqual(self.rpc({"action": "off"})["status"], "submitted")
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
