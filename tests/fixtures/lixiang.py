"""Synthetic HA responses for the offline Python and admin browser suites."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from home_agent.plugins.home_assistant import client


class FakeHA:
    def __init__(self):
        self.rows = []
        self.states = {}
        self.paths = []
        self.add_vehicle("1")

    def install(self, enter_context):
        enter_context(patch.object(client, "_get", side_effect=self.get))
        enter_context(patch.object(client, "_registry", return_value=self.rows))
        return self

    def add_vehicle(self, suffix, series="I6", level="63"):
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        mapping = {}
        signals = {
            "online_status": ("在线", ""), "battery_level": (level, "%"), "range_elec_cltc": ("380", "km"),
            "range_elec_wltc": ("335", "km"), "inside_temp": ("22.5", "°C"), "outside_temp": ("9", "°C"),
            "charge_status": ("充电中", ""), "charge_remain_time": ("42", "min"),
            "charge_gun_ac": ("on", ""), "charge_gun_dc": ("off", ""),
            "ac_on": ("off", ""), "ac_set_temp": ("21.5", "°C"),
            "lock_main": ("on", ""), "lock_copilot": ("off", ""), "door_copilot": ("on", ""),
            "window_back_right": ("17", "%"),
        }
        for key, (state, unit) in signals.items():
            domain = "binary_sensor" if state in ("on", "off") else "sensor"
            name = domain + ".renamed_" + suffix + "_" + key
            self.rows.append(dict(platform="lixiang_auto", entity_id=name, config_entry_id="entry_" + suffix,
                                  device_id="device_" + suffix, unique_id=f"lixiang_auto_v{suffix * 12}_{key}"))
            attrs = {"VIN": "NEVER-LEAK", "latitude": 88.123, "friendly_name": "PRIVATE"}
            if domain == "sensor":
                attrs.update(车系=series, 车型="理想" + series, unit_of_measurement=unit)
            if (domain == "sensor" and key != "online_status") or key == "ac_on":
                attrs["上报时间"] = now
            self.states[name] = dict(entity_id=name, state=state, attributes=attrs, last_updated=now)
            mapping[key] = name
        return mapping

    def add_climate(self, suffix="1"):
        """Synthetic front entity. Its optimistic temperature must never be used for readback."""
        entity = "climate.renamed_" + suffix + "_front"
        self.rows.append(dict(platform="lixiang_auto", entity_id=entity, config_entry_id="entry_" + suffix,
                              device_id="device_" + suffix, unique_id=f"lixiang_auto_v{suffix * 12}_climate_front"))
        self.states[entity] = dict(entity_id=entity, state="off",
                                   attributes={"home_agent_front_ac": "v1", "temperature": 26})
        return entity

    def get(self, _base, _token, path):
        self.paths.append(path)
        if path == "/api/":
            return {"message": "API running."}
        if path == "/api/core/state":
            return {"state": "RUNNING"}
        if not path.startswith("/api/states/"):
            raise AssertionError("Unexpected endpoint")
        return self.states.get(path.removeprefix("/api/states/"))
