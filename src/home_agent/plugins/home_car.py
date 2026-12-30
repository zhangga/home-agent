"""Li Auto status plus separately authorized, default-off front climate control."""

import json
import re
import sqlite3
from contextlib import closing
from time import monotonic

from . import PluginError
from .home_assistant import check_connection, client, lixiang

TOOLS = [{
    "name": "car_status",
    "description": (
        "只读查询已绑定的理想 i6。fields 仅选用户所问的分组，查全部车况时可省略。"
        "空调开关、设定温度、车内温度及各自的上报时间只需 climate，车内外温度用 temperature。"
        "电量 battery，CLTC 和 WLTC 续航 range，充电 charging，门锁 locks，车门 doors，车窗 windows。"
        "优先按 answer 原文回答，保留每项的上报时间和限制。不能确认已锁好。本工具不能定位、刷新或控制车辆。"
    ),
    "annotations": {"readOnlyHint": True},
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {"fields": {"type": "array", "uniqueItems": True, "minItems": 1,
                                  "maxItems": len(lixiang.GROUPS),
                                  "items": {"type": "string", "enum": lixiang.GROUPS}}},
    },
}]


def summary(config: dict) -> dict:
    from . import car_climate

    vehicle = config.get("vehicle")
    owners = car_climate.authorized_instances(config)
    bound = bool(isinstance(vehicle, str) and re.fullmatch("[0-9a-f]{16}", vehicle)
                 and (config.get("controlDisabled") is True or bool(owners)))
    return dict(
        bound=bound,
        vehicle=vehicle if bound else "",
        readOnly=not owners,
        climateOwners=owners if bound else [],
        climateOwner=owners[0] if bound and len(owners) == 1 else None,
    )


def clear_climate(config: dict) -> None:
    config.pop("climate", None)
    config["controlDisabled"] = True


def revoke_climate_instances(manager, config: dict, aids: list[str]) -> None:
    from . import car_climate
    car_climate.revoke_instances(manager, config, aids)


def eligible(manager, config: dict, aid: str, grant: dict) -> bool:
    from . import car_climate
    if not manager.voice_allowed():
        return False
    ok, _ = car_climate.eligible_target(manager, aid, grant["voice"])
    return ok


def climate_authorized(manager, config: dict, aid: str, grant: dict) -> bool:
    from . import car_climate
    return car_climate.allowed(manager, config, (aid, grant["id"]))


def tools(manager, config: dict, session: tuple[str, str]) -> list[dict]:
    if config.get("controlDisabled") is not False:
        return TOOLS
    from . import car_climate
    if car_climate.allowed(manager, config, session):
        return TOOLS + car_climate.TOOLS
    return TOOLS


def connection(manager) -> dict:
    parent = manager.parent.read()
    config = parent["config"]
    if not parent["enabled"] or not config.get("url") or not config.get("token"):
        raise PluginError("请先启用 Home Assistant 并保存地址和令牌。")
    return config


def _bound(config: dict) -> str:
    vehicle = summary(config)["vehicle"]
    if not vehicle:
        raise PluginError("请先选择理想 i6 并确认已在 HA 关闭车控。")
    return vehicle


def require_access(manager, config: dict, aid: str, voice: bool) -> None:
    connection(manager)
    _bound(config)
    if voice:
        return  # Shared voice guest-mode checks are applied by PluginService and require_current.
    try:
        with closing(sqlite3.connect(manager.db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            roles = db.execute("SELECT role FROM members WHERE instance_id=? LIMIT 2", (aid,)).fetchall()
        if len(roles) == 1 and roles[0][0] in ("parent", "adult"):
            return
    except sqlite3.Error:
        pass
    raise PluginError("个人助手需要唯一关联一位成年家庭成员。")


def _fields(data: dict) -> list[str]:
    fields = data.get("fields", lixiang.GROUPS)
    if (data.keys() - {"fields"} or not isinstance(fields, list) or not 1 <= len(fields) <= len(lixiang.GROUPS)
            or any(k not in lixiang.GROUPS for k in fields) or len(fields) != len(set(fields))):
        raise PluginError("只允许查询指定车况分组，不支持定位、刷新或控制。")
    return fields


def _reader(manager, config: dict, session=None) -> tuple[lixiang.Reader, dict]:
    parent = connection(manager)
    deadline = monotonic() + 12

    def authorize():
        manager.parent.require_current(parent)
        manager.require_current(config, session)
        if monotonic() > deadline:
            raise client.Problem("timeout")

    check_connection(manager.parent, parent, authorize=authorize)
    return lixiang.Reader(parent, authorize), parent


def _status(manager, config: dict, data: dict, session=None) -> dict:
    vehicle, fields = _bound(config), _fields(data)
    reader, _ = _reader(manager, config, session)
    result = reader.snapshot(vehicle, fields)
    if session:
        manager.authorized(*session)
    reader.authorize()
    return result


def perform(manager, config: dict, action: str, data: dict) -> dict:
    if action in ("enable-climate", "disable-climate"):
        from . import car_climate
        return car_climate.configure(manager, config, action, data)
    if action == "discover" and not data:
        reader, _ = _reader(manager, config)
        vehicles = reader.discover()
        reader.authorize()
        return {"vehicles": vehicles}
    if action == "bind":
        vehicle = data.get("vehicle")
        if (data.keys() != {"vehicle", "controlDisabled"} or data.get("controlDisabled") is not True
                or not isinstance(vehicle, str) or not re.fullmatch("[0-9a-f]{16}", vehicle)):
            raise PluginError("请选择发现的车辆，并确认已在 HA 关闭车控。")
        reader, parent = _reader(manager, config)
        reader.resolve(vehicle)
        reader.authorize()
        return manager.bind(config, parent, {"vehicle": vehicle, "controlDisabled": True})
    if action == "check":
        return _status(manager, config, data)
    raise PluginError("未知车况操作。")


def _answer(snapshot: dict) -> str:
    """Keep time and uncertainty next to each allowlisted value, including for small models."""
    lines = []
    if snapshot["offline"] is True:
        lines.append("HA 显示车辆离线，只能查看上次记录")
    elif snapshot["offline"] is None:
        lines.append("车辆在线状态未知")
    signals = snapshot["signals"]
    for key, signal in signals.items():
        if signal["group"] == "connection":
            continue
        label, quality = signal["label"], signal["quality"]
        if quality == "missing":
            lines.append(f"{label}未知")
            continue
        unit = {"km": " 公里", "min": " 分钟"}.get(signal["unit"], signal["unit"])
        value = f"{label}{' ' if unit or key == 'ac_on' else ''}{signal['value']}{unit}"
        if quality == "undated":
            lines.append(f"上次记录显示{value}（上报时间未知）")
        else:
            stamp = signal["reportedAt"][:19].replace("T", " ")
            prefix = "上报于" if quality == "fresh" else "上次记录"
            lines.append(f"{value}（{prefix} {stamp}）")
    if "ac_on" in signals:
        lines.append("各项上报时间均为北京时间")
        if signals["ac_on"]["quality"] != "fresh" or snapshot["offline"] is not False:
            lines.append("无法确认空调此刻是否开启")
    if any(s["group"] in {"locks", "doors", "windows"} for s in signals.values()):
        lines.append("仅凭这些记录无法确认车辆此刻是否锁好或门窗是否关严")
    return "。".join(lines) + "。"


def call(manager, config: dict, name: str, session: tuple[str, str], arguments: dict) -> str:
    if name in ("car_climate", "confirm_car_climate", "car_command_status"):
        from . import car_climate
        return car_climate.call(manager, config, name, session, arguments)
    if name != "car_status":
        raise PluginError("只允许查车况。")
    try:
        result = _status(manager, config, arguments, session)
    except client.Problem:
        raise PluginError("车况暂不可用，请检查 Home Assistant 连接。") from None
    return json.dumps({"answer": _answer(result), **result}, ensure_ascii=False)
