"""Opt-in front AC for one owner grant. No scheduler, refresh, retry, or vehicle cache."""

from __future__ import annotations

import json
import math
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime
from time import time

from ..mcp_config import atomic_write
from ..ovsa_status import admin_agents
from . import PluginError, home_car
from .home_assistant import client, front_ac, lixiang

WINDOW = 300
RATE_WINDOW = 600
MAX_REQUESTS = 6
# P3.2 on-vehicle checks showed ac_on and battery_level report on change, not on every poll.
# Keep 5-minute freshness for post-command confirmation and unspecified-temp defaults, while
# bounding unchanged preflight signals so overnight parking and >5 min runs still work safely.
AC_OFF_MAX_AGE = 30 * 86400
AC_ADJUST_MAX_AGE = 2 * 3600
AC_ON_MAX_AGE = 24 * 3600
BATTERY_MAX_AGE = 7 * 86400
ACTIONS = ("on", "off", "set_temperature")
INSTRUCTIONS = """你是理想 i6 车主的个人助手。只根据本次指令选用一个工具。问状态用 car_status，追问前一次是否生效用 car_command_status。
明确要求操作空调才使用 car_climate。先判断有没有要求开机，有“开启、打开、开到”就用 on，包括同时指定温度。只调温用 set_temperature。关闭用 off。
例如打开到 19 度传 {"action":"on","temperature":19}，调至 26 度传 {"action":"set_temperature","temperature":26}，关掉传 {"action":"off"}。
调用一次后原样返回 answer，不能宣称已执行或重发。"""
TOOLS = [{
    "name": "car_climate",
    "description": (
        "打开、关闭或调整理想 i6 前排空调，限车主明确要求操作时调用一次。"
        '例如「开空调到 23 度」传 {"action":"on","temperature":23}，只说开启可省略 temperature。'
        '「关空调」传 {"action":"off"}。「调到 21 度」传 {"action":"set_temperature","temperature":21}。'
        "只调温不会开机。不能选择模式或唤醒。按 answer 回答，提交后不能宣称已生效，禁止重发。"
    ),
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["action"],
                    "properties": {"action": {"type": "string", "enum": list(ACTIONS),
                                              "description": "on 开启，off 关闭，set_temperature 只调温。"},
                                   "temperature": {"type": "integer", "minimum": 16, "maximum": 30,
                                                   "description": "整数摄氏度。仅调温时必填，关闭时省略。"}}},
}, {
    "name": "car_command_status",
    "description": "仅当用户追问上次操作是否生效时只读核对车辆回读。查最近一条传空对象 {}。此工具无法操作空调。",
    "annotations": {"readOnlyHint": True},
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "properties": {"command_id": {"type": "string", "pattern": "^[a-f0-9]{16}$",
                                                   "description": "仅使用上次工具返回的编号，未知就省略。"}}},
}]


def owner_member(manager, aid: str) -> str | None:
    """A personal channel and unique adult are prerequisites, never proof of ownership."""
    if aid == "homeagent" or admin_agents(manager.ovsa).get(aid, {}).get("channel") != "weixin":
        return None
    try:
        with closing(sqlite3.connect(manager.db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
            rows = db.execute("SELECT id, role FROM members WHERE instance_id=? LIMIT 2", (aid,)).fetchall()
        if len(rows) == 1 and rows[0][1] in ("adult", "parent") and isinstance(rows[0][0], str):
            return rows[0][0] or None
    except sqlite3.Error:
        pass
    return None


def allowed(manager, config: dict, session: tuple[str, str]) -> bool:
    ac = config.get("climate")
    if (config.get("controlDisabled") is not False or not isinstance(ac, dict)
            or (ac.get("instance"), ac.get("grant")) != session or ac.get("vehicle") != config.get("vehicle")
            or not isinstance(ac.get("generation"), str) or not re.fullmatch("[0-9a-f]{32}", ac["generation"])):
        return False
    try:
        return bool(client.token_value(ac.get("token")) != home_car.connection(manager)["token"]
                    and ac.get("member") and owner_member(manager, session[0]) == ac["member"]
                    and manager.voice_allowed())
    except PluginError:
        return False


def configure(manager, config: dict, action: str, data: dict) -> dict:
    if action == "disable-climate" and not data:
        with manager._edit() as state:
            if "climate" in state["config"]:
                home_car.clear_climate(state["config"])
                manager._save(state)
        return manager.status()
    if (action != "enable-climate" or set(data) != {"instance", "confirm", "vehicle", "token"}
            or data["confirm"] is not True or data["vehicle"] != home_car._bound(config)
            or config.get("controlDisabled") is not True or "climate" in config):
        raise PluginError("请先停用原控制授权，核对车辆及唯一车主后单独确认。")
    aid = data["instance"]
    grant = manager.read()["grants"].get(aid) if isinstance(aid, str) else None
    if not grant or grant["voice"] or not (member := owner_member(manager, aid)) or not manager.voice_allowed():
        raise PluginError("仅允许已获查车授权的车主个人微信助手，访客模式下不可启用。")
    session = (aid, grant["id"])
    manager.authorized(*session)
    token = client.token_value(data["token"])
    if token == home_car.connection(manager)["token"]:
        raise PluginError("控制需使用独立的 HA 令牌，不能沿用查询令牌。")
    # Arming performs GET/registry checks only. Never use a command as a permission probe.
    reader, parent = home_car._reader(manager, config, session)
    reader.resolve(config["vehicle"])
    front_ac.resolve(reader, config["vehicle"], token)
    with manager.parent._edit(), manager._edit() as state:
        manager.authorized(*session)
        reader.authorize()
        if member != owner_member(manager, aid) or not manager.voice_allowed() or token == parent["token"]:
            raise PluginError("授权期间身份或连接发生变化，请重新核对。")
        state["config"].update(controlDisabled=False, climate=dict(
            instance=aid, grant=grant["id"], member=member, generation=secrets.token_hex(16),
            vehicle=config["vehicle"], token=token,
        ))
        manager._save(state)
    return manager.status()


def _validate(args: dict) -> None:
    action, temp = args.get("action"), args.get("temperature")
    if (args.keys() - {"action", "temperature"} or action not in ACTIONS
            or action == "off" and "temperature" in args
            or action == "set_temperature" and "temperature" not in args
            or "temperature" in args and (type(temp) is not int or not 16 <= temp <= 30)):
        raise PluginError("仅支持开启、关闭和单独调温。温度必须是 16–30°C 的整数，关闭时不传温度。")


def _within(item: dict, max_age: int) -> bool:
    age = item.get("ageSeconds")
    return item.get("quality") in ("fresh", "stale") and type(age) is int and 0 <= age <= max_age


def _current_target(switch: dict, target: dict) -> bool:
    if target.get("quality") == "fresh":
        return True
    if not _within(target, AC_ADJUST_MAX_AGE) or "reportedAt" not in switch:
        return False
    return (datetime.fromisoformat(target["reportedAt"]).timestamp()
            >= datetime.fromisoformat(switch["reportedAt"]).timestamp())


def _plan(args: dict, snapshot: dict) -> tuple[str, int | None] | None:
    signals = snapshot["signals"]
    switch, target = signals["ac_on"], signals["ac_set_temp"]
    if snapshot["offline"] is not False or switch["quality"] not in ("fresh", "stale"):
        raise PluginError("车辆不在线或空调开关缺少有效上报，未操作。请在理想 App 核对。")
    running = switch["value"] == "开启"
    if args["action"] == "off":
        if running:
            if not _within(switch, AC_ON_MAX_AGE):
                raise PluginError("空调开启记录已超过 24 小时，未操作。请在理想 App 核对。")
            return ("off", None)
        if not _within(switch, AC_OFF_MAX_AGE):
            raise PluginError("空调开关记录已超过 30 天，未操作。请在理想 App 核对。")
        return None
    if running:
        if not _within(switch, AC_ADJUST_MAX_AGE):
            raise PluginError("空调开启记录已超过 2 小时，无法确认仍在运行。请在理想 App 核对。")
    else:
        if args["action"] == "set_temperature":
            raise PluginError("空调未开启，单独调温不会开机。请先明确是否要开启。")
        if not _within(switch, AC_OFF_MAX_AGE):
            raise PluginError("空调开关记录已超过 30 天，未操作。请在理想 App 核对。")
    temp = args.get("temperature")
    if running and (temp is None or _current_target(switch, target) and temp == target["value"]):
        return None
    battery = signals["battery_level"]
    if not _within(battery, BATTERY_MAX_AGE) or battery["value"] < 15:
        raise PluginError("电量低于 15% 或缺少 7 天内有效电量上报，未开启或调温。")
    if temp is None:
        temp = target["value"]
        if target["quality"] != "fresh" or type(temp) is not int:
            raise PluginError("没有可靠的最近设温，请明确指定 16–30°C 的整数温度。")
    return ("set_temperature" if running else "on", temp)


def _evidence(command: dict, snapshot: dict) -> tuple[str, str]:
    """The request and HA state timestamps cannot substitute for either vehicle signal."""
    signals = snapshot["signals"]
    switch, target = signals["ac_on"], signals["ac_set_temp"]
    start = command["issued"]
    action = command["action"]

    def newer(item, expected):
        if snapshot["offline"] is not False or item["quality"] != "fresh" or item["value"] != expected:
            return False
        reported = datetime.fromisoformat(item["reportedAt"]).timestamp()
        return start < reported <= start + WINDOW

    required = {}
    if action != "set_temperature":
        required["开关"] = newer(switch, "关闭" if action == "off" else "开启")
    if command["temperature"] is not None:
        required["设定温度"] = newer(target, command["temperature"])
        if action == "set_temperature" and (snapshot["offline"] is not False
                                            or switch["value"] != "开启"
                                            or not _within(switch, AC_ADJUST_MAX_AGE)):
            required["开关"] = False
    if all(required.values()):
        result = "confirmed"
    elif any(required.values()):
        result = "partial"
    else:
        result = "pending"
    parts = [name + ("已确认" if matched else "未确认") for name, matched in required.items()]
    return result, "，".join(parts)


def _read(path, now: float) -> list[dict]:
    # Short-lived operational metadata only. Never save vehicle samples, raw HA data or credentials.
    try:
        if path.is_symlink():
            raise ValueError
        if not path.exists():
            return []
        entries = json.loads(path.read_text())
        if not isinstance(entries, list) or len(entries) > MAX_REQUESTS:
            raise ValueError
        for c in entries:
            if (not isinstance(c, dict) or type(c["issued"]) not in (int, float)
                    or not math.isfinite(c["issued"]) or not 0 < c["issued"] <= now
                    or not re.fullmatch("[a-f0-9]{16}", c["id"]) or not re.fullmatch("[a-f0-9]{16}", c["vehicle"])
                    or not re.fullmatch("[a-f0-9]{32}", c["generation"])
                    or c["status"] not in ("unknown", "submitted", "rejected", "confirmed")):
                raise ValueError
            _validate({"action": c["action"]} if c["temperature"] is None else
                      {"action": c["action"], "temperature": c["temperature"]})
        return [c for c in entries if now - c["issued"] < RATE_WINDOW]
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, PluginError):
        raise PluginError("无法确认最近的空调请求，已停止操作。") from None


def _observe(command, snapshot, entries, path):
    # Only a complete match is final. Combining partial reports across reads could mask a reversal.
    if command["status"] == "confirmed":
        return "confirmed", "该请求此前已由车辆新上报确认。以下为最近车况"
    if time() - command["issued"] >= WINDOW:
        return "unconfirmed", "5 分钟内未确认该请求"
    result, detail = _evidence(command, snapshot)
    if result == "confirmed":
        command["status"] = result
        atomic_write(path, json.dumps(entries))
    return result, detail


def _status(manager, config, session, args, entries, path):
    cid = args.get("command_id")
    if args and (set(args) != {"command_id"} or not isinstance(cid, str) or not re.fullmatch("[a-f0-9]{16}", cid)):
        raise PluginError("请使用空调指令编号。")
    command = next((c for c in reversed(entries) if c["vehicle"] == config["vehicle"]
                    and c["generation"] == config["climate"]["generation"]
                    and (cid is None or cid == c["id"])), None)
    if not command:
        raise PluginError("没有本次授权下的近期空调指令。")
    if command["status"] == "rejected":
        return {"command_id": command["id"], "status": "rejected", "answer": "HA 已拒绝请求，不要重发。"}
    snapshot = home_car._status(manager, config, {"fields": ["climate"]}, session)
    result, detail = _observe(command, snapshot, entries, path)
    tip = "。" if result == "confirmed" else "。请在理想 App 核对，不要重发。"
    return {"command_id": command["id"], "status": result,
            "answer": detail + tip + home_car._answer(snapshot), "signals": snapshot["signals"]}


def _prepare(manager, config, session, args, entries, path):
    ac = config["climate"]
    vehicle = home_car._bound(config)
    if len(entries) >= MAX_REQUESTS:
        raise PluginError("10 分钟内空调请求过多，未操作。")
    reader, parent = home_car._reader(manager, config, session)
    snapshot = reader.snapshot(vehicle, ["climate", "battery"])
    for c in entries:
        if c["vehicle"] == vehicle and c["status"] not in ("rejected", "confirmed") and time() - c["issued"] < WINDOW:
            if _observe(c, snapshot, entries, path)[0] != "confirmed":
                raise PluginError("上一条空调指令仍未确认，请查询结果，不要重发。")
    plan = _plan(args, snapshot)
    if plan is None:
        return None, snapshot, reader, parent
    entity = front_ac.resolve(reader, vehicle, ac["token"])
    reader.authorize()
    return (*plan, entity), snapshot, reader, parent


def _question(plan, snapshot):
    action, temp, _ = plan
    requested = {"on": f"开启并设为 {temp}°C", "off": "关闭",
                 "set_temperature": f"将设定温度调至 {temp}°C（保持开启）"}[action]
    signals = snapshot["signals"]
    notes = []
    switch, battery = signals["ac_on"], signals["battery_level"]
    if switch["quality"] == "stale":
        notes.append(f"开关 {switch['value']}（{switch['reportedAt'][:16].replace('T', ' ')}）")
    if action != "off" and battery["quality"] == "stale":
        notes.append(f"电量 {battery['value']}%（{battery['reportedAt'][:16].replace('T', ' ')}）")
    basis = f"上次记录：{'，'.join(notes)}。" if notes else ""
    return f"理想 i6 前排空调 · {requested}。{basis}确认后将提交这一次车辆操作。若只想查车况，请取消。"


def _submit(config, args, entries, path, authorize, plan, reader, parent):
    ac, vehicle = config["climate"], config["vehicle"]
    action, temp, entity = plan
    command = dict(id=secrets.token_hex(8), generation=ac["generation"], vehicle=vehicle,
                   issued=time(), action=action, temperature=args.get("temperature"), status="unknown")
    entries.append(command)
    authorize()
    # Record uncertainty before the only POST. A crash cannot turn a possibly sent request into a retry.
    atomic_write(path, json.dumps(entries))

    def before_send():
        authorize()
        reader.authorize()

    result = front_ac.submit(parent["url"], ac["token"], vehicle, entity, action, temp, before_send)
    command["status"] = result
    try:
        atomic_write(path, json.dumps(entries))
    except OSError:
        result = "unknown"  # The pre-dispatch record still prevents replay after an I/O failure.
    answer = {"submitted": "空调请求已提交，车辆执行结果未确认。请稍后查询回读，不要重发。",
              "unknown": "空调请求结果未知，请核对理想 App 或查询回读，不要重发。",
              "rejected": "HA 拒绝了空调请求，请核对控制权限，不要重发。"}[result]
    return {"command_id": command["id"], "status": result, "answer": answer}


def call(manager, config, name, session, args, *, confirm=None):
    def authorize():
        manager.authorized(*session)
        manager.require_current(config, session)
        if not allowed(manager, config, session):
            raise PluginError("此助手未获空调控制授权。")

    authorize()
    if name == "car_climate":
        _validate(args)
        if confirm is None:
            raise PluginError("客户端无法逐次确认，未操作。")
    elif name != "car_command_status":
        raise PluginError("不支持此操作。")
    try:
        path = manager.directory / "climate-commands.json"
        with manager._edit(".climate.lock"):
            authorize()
            entries = _read(path, time())
            if name == "car_command_status":
                result = _status(manager, config, session, args, entries, path)
                authorize()
                return json.dumps(result, ensure_ascii=False)
            proposed, snapshot, _, _ = _prepare(manager, config, session, args, entries, path)
            authorize()
            if proposed is None:
                return json.dumps({"status": "unchanged", "answer": "最近的车辆上报已符合要求，未下发指令。"
                                   + home_car._answer(snapshot)}, ensure_ascii=False)
        # An MCP client form, never a model-provided tool argument. Hold no locks while the user decides.
        if confirm(_question(proposed, snapshot)) is not True:
            return json.dumps({"status": "cancelled", "answer": "未收到本次操作的确认，未提交。请勿重发。"},
                              ensure_ascii=False)
        with manager._edit(".climate.lock"):
            authorize()
            entries = _read(path, time())
            plan, _, reader, parent = _prepare(manager, config, session, args, entries, path)
            if plan != proposed:
                raise PluginError("确认期间车辆状态或空调实体已变化，未操作。")
            result = _submit(config, args, entries, path, authorize, plan, reader, parent)
            authorize()
            return json.dumps(result, ensure_ascii=False)
    except client.Problem:
        raise PluginError("HA 只读核验失败，未执行新的空调请求。") from None
