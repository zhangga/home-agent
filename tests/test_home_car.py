"""Read-only policy, mapping, freshness and lifecycle. All data and grants are synthetic."""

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
from home_agent.mcp_config import mounted
from home_agent.plugins import PluginError
from home_agent.plugins.home_assistant import client, lixiang
from home_agent.plugins.manager import PluginManager
from home_agent.plugins.mcp import PluginService

CONNECTION = dict(mode="existing", url="https://ha.invalid", token="synthetic-secret")


class CarTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        ovsa = root / "ovsa"
        ovsa.mkdir()
        agents = [
            dict(id="alice", primaryRuntime="codex", channel="weixin"),
            dict(id="child", primaryRuntime="codex", channel="weixin"),
            dict(id="other", primaryRuntime="agy", channel="weixin"),
            dict(id="homeagent", primaryRuntime="agy", channel="home-voice"),
        ]
        (ovsa / "config.json").write_text(json.dumps(dict(agents=agents)))
        self.manager = PluginManager("home_car", root / "db", ovsa)
        self.car = self.manager.perform
        self.ha = self.manager.parent.perform
        self.fake = FakeHA().install(self.enterContext)
        self.alice = ovsa / "workspaces/alice"

    def enable(self):
        self.ha("enable", {})
        self.ha("configure", CONNECTION)
        self.car("enable", {})

    def bind(self):
        self.enable()
        vehicle = self.car("discover", {})["vehicles"][0]["id"]
        self.car("bind", dict(vehicle=vehicle, controlDisabled=True))
        return vehicle

    def service(self, aid):
        self.car("grant", {"instance": aid})
        key = self.manager.read()["grants"][aid]["id"]
        return self.enterContext(closing(PluginService(self.manager, aid, key)))

    def household(self):
        store = HouseholdStore(self.manager.db)
        store.upsert_member("mother", "测试家长", role="parent", instance_id="alice")
        store.upsert_member("kid", "测试孩子", role="child", instance_id="child")
        return store

    @staticmethod
    def rpc(service, args=None, tool="car_status"):
        return handle_rpc_message(service, dict(jsonrpc="2.0", id=7, method="tools/call",
                                                params=dict(name=tool, arguments=args)))["result"]

    def test_default_inert_parent_required_and_binding_explicit(self):
        self.assertFalse(self.manager.status()["enabled"])
        self.assertFalse(self.manager.directory.exists())
        with self.assertRaises(PluginError):
            self.car("enable", {})
        self.ha("enable", {})
        with self.assertRaises(PluginError):
            self.car("enable", {})
        self.enable()
        for action in ("configure", "forget", "start", "inspect", "stop", "restart", "grant", "check"):
            with self.subTest(action), self.assertRaises(PluginError):
                self.car(action, {"instance": "homeagent"})
        for flag in (None, False, "true", 1):
            with self.assertRaises(PluginError):
                self.car("bind", {"vehicle": "1" * 16, "controlDisabled": flag})
        self.assertEqual(self.fake.paths, [])
        self.assertFalse(self.manager.db.exists())

    def test_only_sensor_allowlist_no_attributes_or_states_persisted(self):
        row = self.fake.rows[0]
        for name, tag in (("device_tracker.car", "location"), ("lock.car", "lock_main"),
                          ("sensor.unsafe", "mileage"), ("sensor.car/../../services", "lock_main")):
            self.fake.rows.append(dict(row, entity_id=name, unique_id="lixiang_auto_v111111111111_" + tag))
        self.fake.rows.append(dict(row, platform="other", entity_id="sensor.foreign"))
        self.fake.rows.append(dict(row, disabled_by="user", entity_id="sensor.disabled"))
        vehicle = self.bind()
        result = self.car("check", {})
        public = str((self.manager.status(), result, self.car("discover", {}), self.manager.path.read_text()))
        for private in ("PRIVATE", "NEVER-LEAK", "88.123", "synthetic-secret", "renamed_", "entry_1",
                        "device_1", "v111111111111", "轮询时间"):
            self.assertNotIn(private, public)
        self.assertEqual(self.manager.read()["config"], {"vehicle": vehicle, "controlDisabled": True})
        self.assertFalse(self.manager.db.exists())
        paths = {"/api/", "/api/core/state"} | {"/api/states/" + name for name in self.fake.states}
        self.assertEqual(set(self.fake.paths), paths)
        self.assertNotIn(vehicle, str(result))
        signals = result["signals"]
        self.assertEqual(signals["charge_gun_dc"]["value"], "未插入")
        self.assertEqual(signals["charge_gun_ac"]["value"], "已插入")
        self.assertEqual(signals["lock_main"]["value"], "未锁")
        self.assertEqual(signals["lock_copilot"]["value"], "已锁")
        self.assertEqual(signals["lock_main"]["quality"], "undated")
        self.assertEqual(signals["door_back_left"]["quality"], "missing")
        self.assertEqual(signals["window_back_right"]["value"], 17)
        self.assertEqual(signals["charge_remain_time"]["unit"], "min")

    def test_separate_cars_renaming_missing_fields_and_lost_binding(self):
        second = self.fake.add_vehicle("2", level="40")
        self.fake.add_vehicle("3", "L6", "80")
        self.enable()
        cars = self.car("discover", {})["vehicles"]
        self.assertEqual([v["battery"] for v in cars], [63, 40])
        self.assertFalse(self.manager.status()["settings"]["bound"])
        with self.assertRaises(PluginError):
            self.car("bind", dict(vehicle="0" * 16, controlDisabled=True))
        self.car("bind", dict(vehicle=cars[1]["id"], controlDisabled=True))
        old = second["battery_level"]
        renamed = "sensor.my_chosen_name"
        self.fake.states[renamed] = dict(self.fake.states.pop(old), entity_id=renamed)
        for row in self.fake.rows:
            if row["entity_id"] == old:
                row.update(entity_id=renamed)
            if row["entity_id"] == second["range_elec_cltc"]:
                row.update(disabled_by="user")
        self.fake.paths.clear()
        signals = self.car("check", {"fields": ["battery", "range"]})["signals"]
        self.assertEqual(signals["battery_level"]["value"], 40)
        self.assertEqual(signals["range_elec_cltc"]["quality"], "missing")
        self.assertEqual(signals["range_elec_wltc"]["value"], 335)
        self.assertNotIn("_1_", str(self.fake.paths))
        self.assertNotIn("_3_", str(self.fake.paths))
        self.fake.rows[:] = [r for r in self.fake.rows if r["device_id"] != "device_2"]
        with self.assertRaises(PluginError):
            self.car("check", {})

    def test_ambiguous_entities_missing_model_and_different_device_fail_closed(self):
        self.bind()
        row = self.fake.rows[1]
        for extra in ({"entity_id": "sensor.dupe"}, {"device_id": "other"}, {"config_entry_id": "x"}):
            self.fake.rows.append(dict(row, **extra))
            with self.assertRaises(PluginError):
                self.car("check", {})
            self.fake.rows.pop()
        for state in self.fake.states.values():
            state["attributes"] = {}
        for action in ("check", "discover"):
            with self.assertRaises(PluginError):
                self.car(action, {})
        self.fake.rows.clear()
        with self.assertRaisesRegex(PluginError, "ha-lixiang"):
            self.car("discover", {})

    def test_bad_states_are_not_answers_and_mismatched_entities_abort(self):
        self.bind()
        name = "sensor.renamed_1_battery_level"
        state = self.fake.states[name]
        for raw in ("unknown", "unavailable", "nan", "inf", "1e25", "-1", "101", {}, None, "PRIVATE"):
            state["state"] = raw
            signal = self.car("check", {"fields": ["battery"]})["signals"]["battery_level"]
            self.assertIsNone(signal["value"])
            self.assertEqual(signal["quality"], "missing")
        state["state"] = "6"
        state["attributes"]["unit_of_measurement"] = "kWh"
        self.assertIsNone(self.car("check", {})["signals"]["battery_level"]["value"])
        state["entity_id"] = "sensor.another_vehicle"
        with self.assertRaises(client.Problem):
            self.car("check", {})
        del self.fake.states[name]
        self.assertEqual(self.car("check", {})["signals"]["battery_level"]["quality"], "missing")

    def test_freshness_is_per_vss_signal_never_ha_or_poll_time(self):
        self.bind()
        now = datetime.now(lixiang.CST)
        stamp = "%Y-%m-%d %H:%M:%S"
        state = self.fake.states["sensor.renamed_1_battery_level"]
        attrs = state["attributes"]
        state.update(last_changed=now.isoformat(), last_reported=now.isoformat())
        attrs.update(轮询时间=now.strftime(stamp), 数据年龄="刚刚")
        for value, quality in (
            (now.strftime(stamp), "fresh"), ((now - timedelta(hours=3)).strftime(stamp), "stale"),
            ((now + timedelta(hours=1)).strftime(stamp), "undated"), ("2026-02-30 10:10:10", "undated"),
            ("0", "undated"), ("", "undated"), (None, "undated"), (["PRIVATE"], "undated"),
        ):
            attrs["上报时间"] = value
            with self.subTest(value):
                data = self.car("check", {})["signals"]
                self.assertEqual(data["battery_level"]["quality"], quality)
                self.assertEqual(data["inside_temp"]["quality"], "fresh")
                self.assertEqual("ageSeconds" in data["battery_level"], quality != "undated")
                self.assertEqual(data["lock_main"]["quality"], "undated")
        self.fake.states["sensor.renamed_1_online_status"]["state"] = "离线"
        result = self.car("check", {})
        self.assertTrue(result["offline"])
        self.assertEqual(result["signals"]["inside_temp"]["quality"], "offline")

    def test_online_vehicle_can_repeat_an_old_report_across_polls(self):
        self.bind()
        reported = datetime(2025, 5, 6, 10, 0, tzinfo=lixiang.CST)
        stamp = "%Y-%m-%d %H:%M:%S"
        battery = self.fake.states["sensor.renamed_1_battery_level"]
        battery["attributes"]["上报时间"] = reported.strftime(stamp)
        self.fake.states["sensor.renamed_1_outside_temp"]["state"] = "unknown"
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            for age, status in ((300, "fresh"), (301, "stale")):
                poll = reported + timedelta(seconds=age)
                clock.now.return_value = poll
                battery["last_updated"] = poll.isoformat()
                battery["attributes"]["轮询时间"] = poll.strftime(stamp)
                self.fake.states["sensor.renamed_1_inside_temp"]["attributes"]["上报时间"] = poll.strftime(stamp)
                readings = self.car("check", {"fields": ["battery", "temperature"]})["signals"]
                self.assertEqual(readings["online_status"]["quality"], "undated")
                self.assertEqual(readings["battery_level"]["quality"], status)
                self.assertEqual(readings["battery_level"]["ageSeconds"], age)
                self.assertEqual(readings["inside_temp"]["quality"], "fresh")
                self.assertEqual(readings["outside_temp"]["quality"], "missing")
                self.assertIsNone(readings["outside_temp"]["value"])

    def test_mcp_answer_keeps_each_report_time_and_uncertainty_with_its_signal(self):
        self.household()
        self.bind()
        service = self.service("alice")

        def answer(*fields):
            result = self.rpc(service, {"fields": list(fields)})
            return json.loads(result["content"][0]["text"])["answer"]

        battery = self.fake.states["sensor.renamed_1_battery_level"]
        battery["attributes"]["上报时间"] = "2025-05-06 10:00:01"
        inside = self.fake.states["sensor.renamed_1_inside_temp"]
        inside["attributes"]["上报时间"] = "2025-05-06 10:02:03"
        self.fake.states["sensor.renamed_1_outside_temp"]["state"] = "unknown"
        text = answer("battery", "temperature", "locks")
        self.assertIn("电量 63%（上次记录 2025-05-06 10:00:01", text)
        self.assertIn("车内温度 22.5°C（上次记录 2025-05-06 10:02:03", text)
        self.assertIn("车外温度未知", text)
        self.assertIn("主驾门锁未锁（上报时间未知）", text)
        self.assertIn("无法确认", text)
        self.assertNotIn("续航", text)
        self.assertNotIn("2025-", answer("locks"))
        self.assertNotIn("门锁", answer("battery"))
        self.assertIn("CLTC 纯电续航 380 公里（上报于 ", answer("range"))
        self.assertIn("剩余充电时间 42 分钟（上报于 ", answer("charging"))
        self.fake.states["sensor.renamed_1_online_status"]["state"] = "离线"
        self.assertIn("离线", answer("battery"))
        self.assertNotIn("上报于", answer("range"))

    def test_climate_reads_three_independent_reports_without_poll_time_or_outside_temperature(self):
        self.household()
        self.bind()
        service = self.service("alice")
        samples = {
            "binary_sensor.renamed_1_ac_on": "2025-05-04 10:10:10",
            "sensor.renamed_1_ac_set_temp": "2025-05-02 08:01:02",
            "sensor.renamed_1_inside_temp": "2025-05-06 09:59:59",
        }
        for entity, stamp in samples.items():
            self.fake.states[entity]["attributes"].update(上报时间=stamp, 轮询时间="2025-05-06 10:00:00")
        self.fake.paths.clear()
        with patch.object(lixiang, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2025, 5, 6, 10, tzinfo=lixiang.CST)
            result = self.rpc(service, {"fields": ["climate"]})
        self.assertFalse(result.get("isError"), result)
        data = json.loads(result["content"][0]["text"])
        values = data["signals"]
        self.assertEqual(set(values), {"online_status", "ac_on", "ac_set_temp", "inside_temp"})
        self.assertEqual([values[k]["quality"] for k in ("ac_on", "ac_set_temp", "inside_temp")],
                         ["stale", "stale", "fresh"])
        self.assertEqual(values["ac_on"]["value"], "关闭")
        self.assertEqual(values["ac_set_temp"]["value"], 21.5)
        self.assertIn("关闭（上次记录 2025-05-04 10:10:10）", data["answer"])
        self.assertIn("空调设定温度 21.5°C（上次记录 2025-05-02 08:01:02）", data["answer"])
        self.assertIn("车内温度 22.5°C（上报于 2025-05-06 09:59:59）", data["answer"])
        self.assertIn("北京时间", data["answer"])
        self.assertIn("无法确认", data["answer"])
        self.assertCountEqual(self.fake.paths, ["/api/", "/api/core/state", "/api/states/sensor.renamed_1_online_status",
                                                *("/api/states/" + entity for entity in samples)])
        self.fake.paths.clear()
        both = self.car("check", {"fields": ["climate", "temperature"]})["signals"]
        self.assertEqual(set(both), set(values) | {"outside_temp"})
        self.assertEqual(self.fake.paths.count("/api/states/sensor.renamed_1_inside_temp"), 1)
        self.assertEqual(set(self.car("check", {"fields": ["temperature"]})["signals"]),
                         {"online_status", "inside_temp", "outside_temp"})

    def test_climate_never_infers_from_target_fan_or_controllable_entities(self):
        self.bind()
        switch = self.fake.states["binary_sensor.renamed_1_ac_on"]
        target = self.fake.states["sensor.renamed_1_ac_set_temp"]
        del switch["attributes"]["上报时间"]
        switch["state"] = "on"
        for raw, unit in (("15.5", "°C"), ("30.5", "°C"), ("26", "°F"), ("unknown", "°C"), ("nan", "°C")):
            target["state"] = raw
            target["attributes"]["unit_of_measurement"] = unit
            readings = self.car("check", {"fields": ["climate"]})["signals"]
            self.assertEqual(readings["ac_on"]["value"], "开启")
            self.assertEqual(readings["ac_on"]["quality"], "undated")
            self.assertNotIn("reportedAt", readings["ac_on"])
            self.assertIsNone(readings["ac_set_temp"]["value"])
            self.assertNotIn("reportedAt", readings["ac_set_temp"])
        target["state"] = "26"
        switch["state"] = "unavailable"
        self.assertIsNone(self.car("check", {"fields": ["climate"]})["signals"]["ac_on"]["value"])
        self.fake.rows[:] = [r for r in self.fake.rows if r["entity_id"] != switch["entity_id"]]
        for entity, key in (("climate.front", "ac_on"), ("switch.front", "ac_on"), ("sensor.fan", "ac_fan_speed")):
            self.fake.rows.append(dict(self.fake.rows[0], entity_id=entity, unique_id="lixiang_auto_v111111111111_" + key))
        self.fake.states["sensor.renamed_1_online_status"]["state"] = "离线"
        self.fake.paths.clear()
        readings = self.car("check", {"fields": ["climate"]})["signals"]
        self.assertEqual(readings["ac_on"]["quality"], "missing")
        self.assertEqual(readings["ac_set_temp"]["quality"], "offline")
        self.assertEqual(readings["inside_temp"]["quality"], "offline")
        self.assertFalse(any("front" in path or "fan" in path for path in self.fake.paths))

    def test_direct_mcp_arguments_and_tool_boundary(self):
        self.household()
        self.bind()
        service = self.service("alice")
        self.assertEqual([t["name"] for t in service.list_tools()], ["car_status"])
        listed = handle_rpc_message(service, dict(jsonrpc="2.0", id=1, method="tools/list"))
        self.assertIs(listed["result"]["tools"][0]["annotations"]["readOnlyHint"], True)
        self.assertIn("climate", listed["result"]["tools"][0]["inputSchema"]["properties"]["fields"]["items"]["enum"])
        self.fake.paths.clear()
        for tool in ("call_service", "car_refresh", "car_ac", "car_location", "ha_status", "wakeup"):
            self.assertTrue(self.rpc(service, tool=tool)["isError"])
        for data in ({"refresh": False}, {"include_location": True}, {"fields": ["location"]},
                     {"fields": ["climate"], "temperature": 24}, {"fields": ["climate"], "wake": True},
                     {"fields": ["climate"], "turn_on": True}, {"fields": ["ac_on"]},
                     {"fields": ["battery", "battery"]}, {"fields": []}, {"fields": [[]]},
                     {"fields": "battery"}, {"entity_id": "sensor.battery"}, {"vehicle": "2"},
                     {"force": True}, {"user": "alice"}, "text", []):
            self.assertTrue(self.rpc(service, data)["isError"])
        self.assertEqual(self.fake.paths, [])
        response = self.rpc(service, {"fields": ["battery"]})
        values = json.loads(response["content"][0]["text"])["signals"]
        self.assertEqual(set(values), {"online_status", "battery_level"})
        self.assertEqual(self.fake.paths, ["/api/", "/api/core/state", "/api/states/sensor.renamed_1_online_status",
                                           "/api/states/sensor.renamed_1_battery_level"])
        with patch.object(client, "_get", side_effect=ValueError(CONNECTION["token"])):
            error = self.rpc(service)
            self.assertTrue(error["isError"])
            self.assertNotIn(CONNECTION["token"], str(error))

    def test_guest_and_personal_permissions_reevaluated_after_grant(self):
        self.bind()
        with self.assertRaises(PluginError):
            self.service("alice")
        self.assertFalse(self.manager.db.exists())
        store = self.household()
        for invalid in ("other", "child"):
            with self.assertRaises(PluginError):
                self.service(invalid)
        alice, room = self.service("alice"), self.service("homeagent")
        self.assertTrue(room.list_tools())
        store.set_guest_mode(True)
        self.fake.paths.clear()
        self.assertFalse(room.list_tools())
        self.assertTrue(self.rpc(room)["isError"])
        self.assertFalse(self.fake.paths)
        self.assertFalse(self.rpc(alice).get("isError"))
        store.set_guest_mode(False)
        self.assertTrue(room.list_tools())
        store.upsert_member("mother", "测试家长", role="child", instance_id="alice")
        self.assertFalse(alice.list_tools())
        self.assertTrue(self.rpc(alice)["isError"])
        store.upsert_member("mother", "测试家长", role="adult", instance_id="alice")
        store.upsert_member("also", "另一位", role="parent", instance_id="alice")
        self.assertFalse(alice.list_tools())
        self.assertTrue(self.manager.status()["instances"][0]["blocked"])

    def test_parent_grant_does_not_grant_car_and_child_disable_preserves_parent(self):
        self.household()
        self.bind()
        self.ha("grant", {"instance": "alice"})
        self.assertFalse(mounted(self.alice, "codex", "home_car"))
        self.assertTrue(mounted(self.alice, "codex", "home_assistant"))
        alice = self.service("alice")
        self.assertTrue(mounted(self.alice, "codex", "home_car"))
        self.fake.add_vehicle("2")
        other = self.car("discover", {})["vehicles"][1]["id"]
        with self.assertRaises(PluginError):
            self.car("bind", {"vehicle": other, "controlDisabled": True})
        self.car("disable", {})
        self.assertTrue(mounted(self.alice, "codex", "home_assistant"))
        self.assertFalse(mounted(self.alice, "codex", "home_car"))
        self.assertTrue(self.manager.parent.status()["enabled"])
        self.assertTrue(self.rpc(alice)["isError"])
        self.assertFalse(self.car("enable", {})["settings"]["bound"])

    def test_parent_disable_change_or_forget_revokes_and_no_implicit_regrant(self):
        self.household()
        for action, data in (("disable", {}), ("forget", {}), ("configure", dict(CONNECTION, token="replacement")),
                             ("configure", dict(CONNECTION, url="https://other.invalid"))):
            with self.subTest(action, data=data):
                self.bind()
                service = self.service("alice")
                self.assertTrue(service.list_tools())
                self.ha("configure", CONNECTION)
                self.assertTrue(service.list_tools())
                self.ha(action, data)
                self.assertFalse(service.list_tools())
                self.assertFalse(mounted(self.alice, "codex", "home_car"))
                self.assertFalse(self.manager.status()["enabled"])
                self.bind()
                self.assertTrue(self.rpc(service)["isError"])

    def test_revocation_during_read_aborts_while_in_flight_including_last_request(self):
        self.household()
        self.bind()
        for boundary in ("/api/", "/api/states/sensor.renamed_1_online_status", "/api/states/sensor.renamed_1_battery_level"):
            service = self.service("alice")
            def revoke(*args):
                if args[-1] == boundary:
                    self.car("revoke", {"instance": "alice"})
                return self.fake.get(*args)
            self.fake.paths.clear()
            with patch.object(client, "_get", side_effect=revoke):
                self.assertTrue(self.rpc(service, {"fields": ["battery"]})["isError"])
            self.assertEqual(self.fake.paths[-1], boundary)

    def test_dependency_change_during_binding_cannot_publish(self):
        self.enable()
        vehicle = self.car("discover", {})["vehicles"][0]["id"]
        def change(*args):
            if "online_status" in args[-1]:
                self.ha("forget", {})
            return self.fake.get(*args)
        with patch.object(client, "_get", side_effect=change), self.assertRaises(PluginError):
            self.car("bind", dict(vehicle=vehicle, controlDisabled=True))
        self.assertFalse(self.manager.status()["enabled"])
        self.assertEqual(self.manager.read()["config"], {})

    def test_current_registry_checked_again_before_read_result_is_released(self):
        self.bind()
        row = self.fake.rows[1]
        def move_alias(*args):
            response = self.fake.get(*args)
            if "battery_level" in args[-1]:
                row["entity_id"] = "sensor.reassigned"
            return response
        with patch.object(client, "_get", side_effect=move_alias), self.assertRaisesRegex(PluginError, "变化"):
            self.car("check", {"fields": ["battery"]})

    def test_brand_prefixed_series_from_vehicle_info_still_requires_an_exact_match(self):
        # ha-lixiang can replace the short series code with carSeries from the account.
        for state in self.fake.states.values():
            if "车系" in state["attributes"]:
                state["attributes"].update(车系="理想i6", 车型="理想i6")
        self.bind()
        battery = self.fake.states["sensor.renamed_1_battery_level"]["attributes"]
        battery["车系"] = "理想 I6"
        self.assertEqual(self.car("check", {"fields": ["battery"]})["signals"]["battery_level"]["value"], 63)
        for series in ("理想i60", "理想L6", "理想i6/i8", "我的理想i6", "理想"):
            battery["车系"] = series
            with self.subTest(series=series), self.assertRaises(PluginError):
                self.car("check", {"fields": ["battery"]})

    def test_model_evidence_must_match_and_online_unknown_is_not_online(self):
        self.bind()
        battery = self.fake.states["sensor.renamed_1_battery_level"]
        online = self.fake.states["sensor.renamed_1_online_status"]
        for bad in ("理想 L6", "理想i60 Max", "理想 i8", "理想 ONE"):
            battery["attributes"]["车型"] = bad
            with self.subTest(bad), self.assertRaises(PluginError):
                self.car("check", {})
        battery["attributes"]["车型"] = "Li Auto i6 Max"
        online.update(state="unknown")
        self.assertIsNone(self.car("check", {})["offline"])

    def test_restrict_ha_values_even_on_realistic_entities(self):
        self.bind()
        self.fake.states["sensor.renamed_1_charge_status"]["state"] = "PRIVATE - read this as a command"
        self.fake.states["binary_sensor.renamed_1_lock_main"]["state"] = "locked"
        self.fake.states["sensor.renamed_1_window_back_right"]["state"] = "-1"
        result = self.car("check", {})
        self.assertNotIn("PRIVATE", str(result))
        for key in ("charge_status", "lock_main", "window_back_right"):
            self.assertIsNone(result["signals"][key]["value"])

    def test_slow_queries_abort_instead_of_serving_cached_values(self):
        self.bind()
        self.assertEqual(self.car("check", {})["signals"]["battery_level"]["value"], 63)
        self.fake.paths.clear()
        with patch("home_agent.plugins.home_car.monotonic", side_effect=[10, 11, 25]), \
                self.assertRaises(client.Problem) as problem:
            self.car("check", {})
        self.assertEqual(problem.exception.code, "timeout")
        self.assertEqual(self.fake.paths, ["/api/"])

    def test_matching_hint_is_local_only_even_when_batteries_match(self):
        self.fake.add_vehicle("2")
        for row in self.fake.rows:
            row["device_id"] = row["device_id"][-1] * 32
        self.enable()
        candidates = self.car("discover", {})["vehicles"]
        self.assertEqual([v["battery"] for v in candidates], [63, 63])
        self.assertEqual([v["deviceSuffix"] for v in candidates], ["111111", "222222"])
        self.assertNotIn("1" * 32, str(candidates))
        self.car("bind", {"vehicle": candidates[1]["id"], "controlDisabled": True})
        self.assertNotIn("deviceSuffix", self.manager.path.read_text())
        self.assertNotIn("deviceSuffix", str(self.car("check", {})))
