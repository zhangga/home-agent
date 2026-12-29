"""Read-only ha-lixiang v1.8.14 entity mapping. No user-provided HA paths or services."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .. import PluginError
from . import client

CST = timezone(timedelta(hours=8))
FRESH_SECONDS = 300
_ROUTE = re.compile(r"lixiang_auto_(v[0-9a-f]{12})_([a-z0-9_]+)")
_MODEL = re.compile(r"(?<![a-z0-9])(?:[il]\d+|mega|one)(?!\d)", re.I)
_CHARGING = ("充电中", "充电完成", "已停止", "充电告警", "电池加热", "电池保温", "预约充电", "未充电")


@dataclass(frozen=True)
class Signal:
    label: str
    group: str
    unit: str = ""
    bounds: tuple[int, int] | None = None
    binary: tuple[str, str] | None = None  # off, on
    choices: tuple[str, ...] = ()

    @property
    def domain(self) -> str:
        return "binary_sensor" if self.binary else "sensor"

    def parse(self, state: dict) -> int | float | str | None:
        raw = state.get("state")
        if not isinstance(raw, str):
            return None
        if self.binary:
            return dict(zip(("off", "on"), self.binary)).get(raw)
        if self.choices:
            return raw if raw in self.choices else None
        unit = _attrs(state).get("unit_of_measurement")
        if not self.bounds or unit != self.unit or not re.fullmatch(r"-?\d{1,6}(?:\.\d{1,8})?", raw):
            return None
        value = float(raw)
        if not self.bounds[0] <= value <= self.bounds[1]:
            return None
        return int(value) if value.is_integer() else value


SIGNALS = {
    "online_status": Signal("在线状态", "connection", choices=("在线", "离线")),
    "battery_level": Signal("电量", "battery", "%", (0, 100)),
    "range_elec_cltc": Signal("CLTC 纯电续航", "range", "km", (0, 2000)),
    "range_elec_wltc": Signal("WLTC 纯电续航", "range", "km", (0, 2000)),
    "charge_status": Signal("充电状态", "charging", choices=_CHARGING),
    "charge_remain_time": Signal("剩余充电时间", "charging", "min", (0, 10000)),
    "charge_gun_ac": Signal("交流充电枪", "charging", binary=("未插入", "已插入")),
    "charge_gun_dc": Signal("直流充电枪", "charging", binary=("未插入", "已插入")),
    # The readback extension exposes FOffStatus. Never infer it from climate.*, fan speed or SetTemp.
    "ac_on": Signal("空调开关", "climate", binary=("关闭", "开启")),
    "ac_set_temp": Signal("空调设定温度", "climate", "°C", (16, 30)),
    "inside_temp": Signal("车内温度", "temperature", "°C", (-60, 100)),
    "outside_temp": Signal("车外温度", "temperature", "°C", (-60, 80)),
}
for key, seat in (("main", "主驾"), ("copilot", "副驾"), ("back_left", "左后"), ("back_right", "右后")):
    SIGNALS["lock_" + key] = Signal(seat + "门锁", "locks", binary=("已锁", "未锁"))
    SIGNALS["door_" + key] = Signal(seat + "车门", "doors", binary=("关闭", "打开"))
    SIGNALS["window_" + key] = Signal(seat + "车窗开度", "windows", "%", (0, 100))
GROUPS = sorted({spec.group for spec in SIGNALS.values()} - {"connection"})


def _attrs(state: dict) -> dict:
    attrs = state.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _model(state: dict) -> bool | None:
    """Return None if the state offers no model evidence. Never guess from a nickname."""
    attrs = _attrs(state)
    series, model = attrs.get("车系"), attrs.get("车型")
    names = {s.lower() for s in _MODEL.findall(model)} if isinstance(model, str) else set()
    if isinstance(series, str) and series.strip():
        # carSeries may override ha-lixiang's short code with the full brand and series.
        names.add(series.strip().removeprefix("理想").lstrip().lower())
    return names == {"i6"} if names else None


@dataclass
class Vehicle:
    entities: dict[str, str]
    device_suffix: str


def vehicles(rows: list[dict]) -> dict[str, Vehicle]:
    """Resolve renamed entities. A vehicle must have one consistent route, device and entry."""
    groups: dict[str, Vehicle] = {}
    routes, devices, entities = {}, {}, set()
    for row in rows:
        if row.get("platform") != "lixiang_auto" or row.get("disabled_by") is not None:
            continue
        uid = row.get("unique_id")
        match = _ROUTE.fullmatch(uid) if isinstance(uid, str) else None
        if not match or (key := match[2]) not in SIGNALS:
            continue
        entity = row.get("entity_id")
        entry, device = row.get("config_entry_id"), row.get("device_id")
        if not all(isinstance(i, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", i) for i in (entry, device)):
            continue
        if not isinstance(entity, str) or not re.fullmatch(SIGNALS[key].domain + r"\.[a-z0-9_]{1,255}", entity):
            continue
        route = match[1]
        vehicle = hashlib.sha256(f"{entry}/{device}/{route}".encode()).hexdigest()[:16]
        # The administrator can match a vehicle in HA even when two batteries read the same.
        # Never extract a suffix from an arbitrary unique_id, name or VIN.
        hint = device[-6:] if re.fullmatch("[0-9a-f]{32}", device) else ""
        table = groups.setdefault(vehicle, Vehicle({}, hint)).entities
        if (routes.setdefault(route, vehicle) != vehicle or devices.setdefault(device, vehicle) != vehicle
                or key in table or entity in entities):
            raise PluginError("理想汽车实体归属不唯一，请在 HA 核对车辆和重复条目。")
        table[key] = entity
        entities.add(entity)
    return groups


def _reading(spec: Signal, state: dict, now: datetime, offline: bool) -> dict:
    value = spec.parse(state)
    reading = dict(label=spec.label, group=spec.group, unit=spec.unit, value=value, quality="missing")
    if value is None:
        return reading
    reading["quality"] = "undated"
    stamp = _attrs(state).get("上报时间")
    # HA last_updated, poll time and other sensors' reports cannot date a VSS signal.
    if isinstance(stamp, str) and re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", stamp):
        try:
            reported = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
        except ValueError:
            return reading
        age = int((now - reported).total_seconds())
        if age >= 0:
            quality = "stale" if age > FRESH_SECONDS else "fresh"
            if offline and spec.group != "connection":
                quality = "offline"
            reading.update(reportedAt=reported.isoformat(), ageSeconds=age, quality=quality)
    return reading


class Reader:
    """A single query. Registry and states never outlive this object."""

    def __init__(self, config: dict, authorize: Callable[[], None]):
        self.base, self.token, self.authorize = config["url"], config["token"], authorize
        self.cars = vehicles(client.registry(self.base, self.token, authorize))
        self.cache = {}

    def _read(self, table: dict, key: str) -> dict:
        entity = table.get(key)
        if not entity:
            return {}
        if entity not in self.cache:
            self.cache[entity] = client.sensor_state(self.base, self.token, entity, self.authorize) or {}
        return self.cache[entity]

    def _is_i6(self, table: dict) -> bool:
        for key, spec in SIGNALS.items():
            if not spec.binary and (match := _model(self._read(table, key))) is not None:
                return match
        return False

    def discover(self) -> list[dict]:
        if not self.cars:
            raise PluginError("未发现理想汽车传感器，请在 HA 安装并配置 ha-lixiang，检查实体和账号权限。")
        candidates = []
        for vehicle, car in self.cars.items():
            table = car.entities
            if not self._is_i6(table):
                continue
            battery = self._read(table, "battery_level")
            if _model(battery) is False:
                raise PluginError("车辆的车型信息不一致，请在 HA 核对。")
            candidates.append(dict(id=vehicle, model="理想 i6", sensors=len(table), deviceSuffix=car.device_suffix,
                                   battery=SIGNALS["battery_level"].parse(battery)))
        if not candidates:
            raise PluginError("没有可确认车型的理想 i6，请在 HA 核对传感器的车系和车型。")
        return candidates

    def resolve(self, vehicle: str) -> dict:
        car = self.cars.get(vehicle)
        if not car or not self._is_i6(car.entities):
            raise PluginError("无法确认所选理想 i6，可能已移除、离线或更换。请在 HA 核对后重新发现。")
        return car.entities

    def confirm_mapping(self, vehicle: str) -> None:
        # State responses only carry entity_id. Check the mapping again before releasing data:
        # the same alias might have moved to another car while multiple REST reads were in flight.
        current = vehicles(client.registry(self.base, self.token, self.authorize))
        if current.get(vehicle) != self.cars.get(vehicle):
            raise PluginError("读取期间车辆实体发生变化，请重新查询。")

    def snapshot(self, vehicle: str, fields: list[str]) -> dict:
        table = self.resolve(vehicle)
        # Cabin temperature belongs to both views. A climate-only query never needs the outside sensor.
        selected = {k: s for k, s in SIGNALS.items()
                    if s.group == "connection" or s.group in fields or (k == "inside_temp" and "climate" in fields)}
        states = {k: self._read(table, k) for k in selected}
        if any(_model(s) is False for s in states.values()):
            raise PluginError("车辆的车型信息不一致，已停止查询。")
        self.confirm_mapping(vehicle)
        now = datetime.now(CST)
        online = SIGNALS["online_status"].parse(states["online_status"])
        offline = online == "离线" if online else None
        signals = {k: _reading(s, states[k], now, offline is True) for k, s in selected.items()}
        return dict(model="理想 i6", checkedAt=now.isoformat(timespec="seconds"), offline=offline,
                    freshnessSeconds=FRESH_SECONDS, signals=signals,
                    guidance="仅 fresh 可按上报时间描述。其余为旧值、时间未知或缺失。"
                             "离线时只说明上次记录。设定温度不能说明空调是否开启。不能据此确认整车已锁好或门窗安全。")
