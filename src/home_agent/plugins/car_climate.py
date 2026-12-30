"""Opt-in front AC for authorized voice/personal assistants with two-step verbal/text confirmation."""

from __future__ import annotations

import hashlib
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
CONFIRM_TTL = 120
MIN_CONFIRM_DELAY = 2.0
# P3.2 on-vehicle checks showed ac_on and battery_level report on change, not on every poll.
# Keep 5-minute freshness for post-command confirmation and unspecified-temp defaults, while
# bounding unchanged preflight signals so overnight parking and >5 min runs still work safely.
AC_OFF_MAX_AGE = 30 * 86400
AC_ADJUST_MAX_AGE = 2 * 3600
AC_ON_MAX_AGE = 24 * 3600
BATTERY_MAX_AGE = 7 * 86400
ACTIONS = ("on", "off", "set_temperature")
_INSTANCE = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}")
INSTRUCTIONS = """你已获得理想 i6 前排空调控制授权。问车况用 car_status，追问前一次是否生效用 car_command_status。
明确要求操作空调时，先调用一次 car_climate 生成待确认请求：开启用 on，只调温用 set_temperature，关闭用 off。
只说打开空调、未指定温度时直接传 {"action":"on"}（自动沿用车辆当前设定温度，不要向用户追问温度）；指定温度时传 {"action":"on","temperature":22}；只调温传 {"action":"set_temperature","temperature":24}；关掉传 {"action":"off"}。
收到 status="needs_confirmation" 后，必须立刻停止调用工具，直接把 answer 复述给用户并等待用户下一轮明确回复，严禁在同一轮自行调用 confirm_car_climate。
用户下一轮明确同意后，调用 confirm_car_climate({"confirmation_id":"...","decision":"confirm"})；用户拒绝或取消时传 decision="cancel"。
调用提交后按 answer 回答，不能宣称车辆已执行，禁止重发。"""
TOOLS = [{
    "name": "car_climate",
    "description": (
        "发起理想 i6 前排空调操作前的检查与两步确认（不会立即向车辆发送指令）。限用户明确要求开关或调温时调用。"
        '只说「打开空调」未提温度时直接传 {"action":"on"}，自动沿用车辆当前设定温度，无需追问温度；'
        '「开空调到 22 度」传 {"action":"on","temperature":22}；'
        '「关空调」传 {"action":"off"}；「调到 24 度」传 {"action":"set_temperature","temperature":24}。'
        "只调温不会开机。返回 needs_confirmation 后必须先向用户复述 answer 并等待下一轮确认，严禁同一轮自行调用 confirm_car_climate。"
    ),
    "annotations": {"readOnlyHint": True},
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["action"],
                    "properties": {"action": {"type": "string", "enum": list(ACTIONS),
                                              "description": "on 开启，off 关闭，set_temperature 只调温。"},
                                   "temperature": {"type": "integer", "minimum": 16, "maximum": 30,
                                                   "description": "整数摄氏度。仅调温时必填，关闭时省略。"}}},
}, {
    "name": "confirm_car_climate",
    "description": (
        "仅在用户下一轮明确答复确认或取消后调用一次，用于提交或取消 car_climate 生成的待确认空调操作。"
        "严禁在未等待用户回复的同一轮中自行调用。提交后按 answer 回答，不能宣称已生效，禁止重发。"
    ),
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "required": ["confirmation_id", "decision"],
                    "properties": {
                        "confirmation_id": {"type": "string", "pattern": "^[a-f0-9]{16}$",
                                            "description": "仅使用 car_climate 返回的 confirmation_id。"},
                        "decision": {"type": "string", "enum": ["confirm", "cancel"],
                                     "description": "用户明确同意传 confirm，拒绝或取消传 cancel。"},
                    }},
}, {
    "name": "car_command_status",
    "description": "仅当用户追问上次操作是否生效时只读核对车辆回读。查最近一条传空对象 {}。此工具无法操作空调。",
    "annotations": {"readOnlyHint": True},
    "inputSchema": {"type": "object", "additionalProperties": False,
                    "properties": {"command_id": {"type": "string", "pattern": "^[a-f0-9]{16}$",
                                                   "description": "仅使用上次工具返回的编号，未知就省略。"}}},
}]


def owner_member(manager, aid: str) -> str | None:
    """A personal WeChat channel and unique adult are prerequisites for personal instances."""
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


def eligible_target(manager, aid: str, voice: bool) -> tuple[bool, str | None]:
    """Allow living-room voice assistant or a personal WeChat assistant of a unique adult."""
    if voice:
        return True, None
    member = owner_member(manager, aid)
    return (True, member) if member else (False, None)


def _valid_entry(aid: str, entry: object) -> bool:
    if not isinstance(aid, str) or not _INSTANCE.fullmatch(aid) or not isinstance(entry, dict):
        return False
    if (not isinstance(entry.get("grant"), str) or not re.fullmatch("[0-9a-f]{32}", entry["grant"])
            or type(entry.get("voice")) is not bool):
        return False
    member = entry.get("member")
    if entry["voice"]:
        return member is None
    return isinstance(member, str) and bool(member)


def climate_grants(config: dict) -> dict[str, dict]:
    """Return validated per-instance climate grants from config (empty if disabled or malformed)."""
    ac = config.get("climate")
    if config.get("controlDisabled") is not False or not isinstance(ac, dict):
        return {}
    raw = ac.get("grants")
    if not isinstance(raw, dict) or not raw:
        return {}
    if not all(_valid_entry(aid, item) for aid, item in raw.items()):
        return {}
    return raw


def authorized_instances(config: dict) -> list[str]:
    return sorted(climate_grants(config))


def allowed(manager, config: dict, session: tuple[str, str]) -> bool:
    ac = config.get("climate")
    grants = climate_grants(config)
    aid, grant_id = session
    entry = grants.get(aid)
    if (not entry or entry["grant"] != grant_id or ac.get("vehicle") != config.get("vehicle")
            or not isinstance(ac.get("generation"), str) or not re.fullmatch("[0-9a-f]{32}", ac["generation"])):
        return False
    grant = manager.read()["grants"].get(aid)
    if not grant or not grant["active"] or grant["id"] != grant_id or grant["voice"] != entry["voice"]:
        return False
    try:
        if client.token_value(ac.get("token")) == home_car.connection(manager)["token"]:
            return False
        if not manager.voice_allowed():
            return False
        if entry["voice"]:
            return True
        return owner_member(manager, aid) == entry["member"]
    except PluginError:
        return False


def _pending_path(manager):
    return manager.directory / "climate-pending.json"


def _clear_pending(manager, aids: list[str] | None = None) -> None:
    path = _pending_path(manager)
    if not path.exists() or path.is_symlink():
        return
    if aids is None:
        path.unlink(missing_ok=True)
        return
    try:
        raw = json.loads(path.read_text())
        if not isinstance(raw, list):
            path.unlink(missing_ok=True)
            return
        kept = [item for item in raw if isinstance(item, dict) and item.get("instance") not in aids]
        if kept:
            atomic_write(path, json.dumps(kept))
        else:
            path.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        path.unlink(missing_ok=True)


def revoke_instances(manager, config: dict, aids: list[str]) -> None:
    ac = config.get("climate")
    if ac is None:
        return
    grants = ac.get("grants") if isinstance(ac, dict) else None
    if not isinstance(grants, dict):
        home_car.clear_climate(config)
        _clear_pending(manager)
        return
    for aid in aids:
        grants.pop(aid, None)
    _clear_pending(manager, aids)
    if not grants:
        home_car.clear_climate(config)


def _requested_instances(data: dict) -> list[str]:
    if "instances" in data and "instance" in data:
        raise PluginError("请只传 instances 或 instance 其中之一。")
    if "instances" in data:
        raw = data["instances"]
        if not isinstance(raw, list) or not raw or any(not isinstance(a, str) or not _INSTANCE.fullmatch(a) for a in raw):
            raise PluginError("请至少选择一个已获查车授权的助手。")
        if len(raw) != len(set(raw)):
            raise PluginError("助手列表包含重复项。")
        return list(raw)
    aid = data.get("instance")
    if not isinstance(aid, str) or not _INSTANCE.fullmatch(aid):
        raise PluginError("请至少选择一个已获查车授权的助手。")
    return [aid]


def configure(manager, config: dict, action: str, data: dict) -> dict:
    if action == "disable-climate":
        if not data:
            with manager._edit() as state:
                if "climate" in state["config"]:
                    home_car.clear_climate(state["config"])
                    manager._save(state)
                _clear_pending(manager)
            return manager.status()
        aid = data.get("instance")
        if set(data) != {"instance"} or not isinstance(aid, str) or not _INSTANCE.fullmatch(aid):
            raise PluginError("撤销单个助手空调控制时请指定有效的助手。")
        with manager._edit() as state:
            if "climate" in state["config"]:
                revoke_instances(manager, state["config"], [aid])
                manager._save(state)
        return manager.status()
    allowed_keys = {"instance", "instances", "confirm", "vehicle", "token"}
    if (action != "enable-climate" or not (set(data) <= allowed_keys)
            or not ({"confirm", "vehicle", "token"} <= set(data))
            or data["confirm"] is not True or data["vehicle"] != home_car._bound(config)
            or config.get("controlDisabled") is not True or "climate" in config):
        raise PluginError("请先停用原控制授权，核对车辆及助手后单独确认。")
    aids = _requested_instances(data)
    if not manager.voice_allowed():
        raise PluginError("访客模式下不可启用空调控制。")
    current_grants = manager.read()["grants"]
    entries: dict[str, dict] = {}
    sessions: list[tuple[str, str]] = []
    for aid in aids:
        grant = current_grants.get(aid)
        if not grant:
            raise PluginError("仅允许已获查车授权的客厅或成年个人微信助手启用空调控制。")
        ok, member = eligible_target(manager, aid, grant["voice"])
        if not ok:
            raise PluginError("仅允许已获查车授权的客厅或成年个人微信助手启用空调控制。")
        session = (aid, grant["id"])
        manager.authorized(*session)
        entries[aid] = dict(grant=grant["id"], voice=grant["voice"], member=member)
        sessions.append(session)
    token = client.token_value(data["token"])
    if token == home_car.connection(manager)["token"]:
        raise PluginError("控制需使用独立的 HA 令牌，不能沿用查询令牌。")
    # Arming performs GET/registry checks only. Never use a command as a permission probe.
    reader, parent = home_car._reader(manager, config, sessions[0])
    reader.resolve(config["vehicle"])
    front_ac.resolve(reader, config["vehicle"], token)
    with manager.parent._edit(), manager._edit() as state:
        for aid, session in zip(aids, sessions):
            manager.authorized(*session)
            ok, member = eligible_target(manager, aid, entries[aid]["voice"])
            if not ok or member != entries[aid]["member"]:
                raise PluginError("授权期间身份或连接发生变化，请重新核对。")
        reader.authorize()
        if not manager.voice_allowed() or token == parent["token"]:
            raise PluginError("授权期间身份或连接发生变化，请重新核对。")
        state["config"].update(controlDisabled=False, climate=dict(
            generation=secrets.token_hex(16),
            vehicle=config["vehicle"],
            token=token,
            grants=entries,
        ))
        manager._save(state)
        _clear_pending(manager)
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
        if not _within(target, AC_OFF_MAX_AGE) or type(temp) is not int or not 16 <= temp <= 30:
            raise PluginError("缺少车辆当前的有效设定温度，请明确指定 16–30°C 的整数温度。")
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
                    or c["status"] not in ("unknown", "submitted", "rejected", "confirmed")
                    or type(c.get("notified", False)) is not bool):
                raise ValueError
            _validate({"action": c["action"]} if c["temperature"] is None else
                      {"action": c["action"], "temperature": c["temperature"]})
        return [c for c in entries if now - c["issued"] < RATE_WINDOW]
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError, PluginError):
        raise PluginError("无法确认最近的空调请求，已停止操作。") from None


def _entity_hash(entity: str) -> str:
    return hashlib.sha256(entity.encode()).hexdigest()[:16]


def _read_pending(path, now: float) -> list[dict]:
    # Short-lived confirmation drafts only. No credentials, raw entity IDs, or vehicle data.
    try:
        if path.is_symlink():
            raise ValueError
        if not path.exists():
            return []
        raw = json.loads(path.read_text())
        if not isinstance(raw, list):
            raise ValueError
        kept = []
        for p in raw:
            if (not isinstance(p, dict) or type(p.get("created")) not in (int, float)
                    or not math.isfinite(p["created"]) or not 0 < p["created"] <= now
                    or not re.fullmatch("[a-f0-9]{16}", str(p.get("id")))
                    or not _INSTANCE.fullmatch(str(p.get("instance")))
                    or not re.fullmatch("[0-9a-f]{32}", str(p.get("grant")))
                    or not re.fullmatch("[0-9a-f]{32}", str(p.get("generation")))
                    or not re.fullmatch("[a-f0-9]{16}", str(p.get("vehicle")))
                    or not re.fullmatch("[a-f0-9]{16}", str(p.get("entity_hash")))
                    or p.get("action") not in ACTIONS
                    or p.get("requested_action") not in ACTIONS):
                continue
            temp = p.get("temperature")
            if p["action"] == "off":
                if temp is not None:
                    continue
            elif type(temp) is not int or not 16 <= temp <= 30:
                continue
            req_temp = p.get("requested_temperature")
            if req_temp is not None and (type(req_temp) is not int or not 16 <= req_temp <= 30):
                continue
            if now - p["created"] <= CONFIRM_TTL:
                kept.append(p)
        return kept
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return []


def _save_pending(path, entries: list[dict]) -> None:
    if entries:
        atomic_write(path, json.dumps(entries))
    else:
        path.unlink(missing_ok=True)


def _observe(command, snapshot, entries, path, *, mark_notified: bool = False):
    # Only a complete match is final. Combining partial reports across reads could mask a reversal.
    if command["status"] == "confirmed":
        return "confirmed", "该请求此前已由车辆新上报确认。以下为最近车况"
    if time() - command["issued"] >= WINDOW:
        return "unconfirmed", "5 分钟内未确认该请求"
    result, detail = _evidence(command, snapshot)
    if result == "confirmed":
        command["status"] = result
        if mark_notified:
            command["notified"] = True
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
    result, detail = _observe(command, snapshot, entries, path, mark_notified=True)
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
                if args["action"] == "off" and c["action"] != "off":
                    continue
                raise PluginError("上一条空调指令仍未确认，请查询结果，不要重发。")
    plan = _plan(args, snapshot)
    if plan is None:
        return None, snapshot, reader, parent
    entity = front_ac.resolve(reader, vehicle, ac["token"])
    reader.authorize()
    return (*plan, entity), snapshot, reader, parent


def _question(plan, snapshot, requested_temp=None):
    action, temp, _ = plan
    if action == "on":
        requested = (f"打开理想 i6 前排空调并设为 {temp}°C" if requested_temp is not None
                     else f"按当前设定温度 {temp}°C 打开理想 i6 前排空调")
    elif action == "off":
        requested = "关闭理想 i6 前排空调"
    else:
        requested = f"将理想 i6 前排空调设定温度调至 {temp}°C（保持开启）"
    signals = snapshot["signals"]
    notes = []
    switch, battery = signals["ac_on"], signals["battery_level"]
    if switch["quality"] == "stale":
        notes.append(f"开关 {switch['value']}（{switch['reportedAt'][:16].replace('T', ' ')}）")
    if action != "off" and battery["quality"] == "stale":
        notes.append(f"电量 {battery['value']}%（{battery['reportedAt'][:16].replace('T', ' ')}）")
    basis = f"上次记录：{'，'.join(notes)}。" if notes else ""
    return f"确认要{requested}吗？{basis}确认请回复「确认」，不想操作请说「取消」。"


def _submit(config, requested_temp, entries, path, authorize, plan, reader, parent):
    ac, vehicle = config["climate"], config["vehicle"]
    action, temp, entity = plan
    command = dict(id=secrets.token_hex(8), generation=ac["generation"], vehicle=vehicle,
                   issued=time(), action=action, temperature=requested_temp, status="unknown")
    for prior in entries:
        if prior["vehicle"] == vehicle and not prior.get("notified"):
            prior["notified"] = True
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
    answer = {"submitted": "空调请求已提交，车辆执行结果未确认，收到回读后会自动提醒，不要重发。",
              "unknown": "空调请求结果未知，请核对理想 App 或查询回读，不要重发。",
              "rejected": "HA 拒绝了空调请求，请核对控制权限，不要重发。"}[result]
    return {"command_id": command["id"], "status": result, "answer": answer}


def _notification_text(command: dict, outcome: str, snapshot: dict) -> str:
    signals = snapshot["signals"]
    inside = signals.get("inside_temp", {})
    inside_val = inside.get("value") if inside.get("quality") in ("fresh", "stale") else None
    target = signals.get("ac_set_temp", {})
    target_val = target.get("value") if target.get("quality") in ("fresh", "stale") else None
    action, temp = command["action"], command["temperature"]
    if outcome == "confirmed":
        if action == "off":
            return "理想 i6 前排空调已确认关闭。"
        if action == "set_temperature":
            extra = f"，车内当前 {inside_val}°C" if inside_val is not None else ""
            return f"理想 i6 前排空调设定温度已确认调至 {temp}°C{extra}。"
        parts = []
        if temp is not None:
            parts.append(f"设为 {temp}°C")
        elif target_val is not None:
            parts.append(f"当前设定 {target_val}°C")
        if inside_val is not None:
            parts.append(f"车内 {inside_val}°C")
        detail = f"（{'，'.join(parts)}）" if parts else ""
        return f"理想 i6 前排空调已确认开启{detail}。"
    # Unconfirmed after the 5-minute observation window: check if switch actually turned on (partial).
    switch = signals.get("ac_on", {})
    if (action == "on" and temp is not None and snapshot["offline"] is False
            and switch.get("quality") in ("fresh", "stale") and switch.get("value") == "开启"
            and "reportedAt" in switch
            and command["issued"] < datetime.fromisoformat(switch["reportedAt"]).timestamp() <= command["issued"] + WINDOW):
        cur = f"（当前仍为 {target_val}°C）" if target_val is not None else ""
        return f"理想 i6 前排空调已开启，但设定温度未确认变更为 {temp}°C{cur}，可在理想 App 核对。"
    label = {"on": "开启", "off": "关闭", "set_temperature": f"调至 {temp}°C"}[action]
    return f"理想 i6 前排空调{label}在 5 分钟内未收到车辆确认回读，请在理想 App 核对，不要重发。"


def poll_notifications(db_path, ovsa_dir, *, announce=None, notify_weixin=None) -> int:
    """Read-only check for pending climate commands; announce to room and push WeChat on confirmation or timeout."""
    from .manager import PluginManager

    manager = PluginManager("home_car", db_path, ovsa_dir)
    path = manager.directory / "climate-commands.json"
    if not path.exists() or path.is_symlink():
        return 0
    now = time()
    try:
        entries = _read(path, now)
    except PluginError:
        return 0
    pending = [c for c in entries if c["status"] in ("submitted", "unknown") and not c.get("notified")]
    if not pending:
        return 0

    state = manager.read()
    config = state["config"]
    if not state["enabled"] or config.get("controlDisabled") is not False:
        return 0
    ac = config.get("climate")
    if not isinstance(ac, dict):
        return 0
    grants = climate_grants(config)
    active_voice = [aid for aid, item in grants.items()
                    if item["voice"] and allowed(manager, config, (aid, item["grant"]))]
    active_weixin = [aid for aid, item in grants.items()
                     if not item["voice"] and allowed(manager, config, (aid, item["grant"]))]
    if not active_voice and not active_weixin:
        return 0

    active_pending = [c for c in pending if c["vehicle"] == config.get("vehicle")
                      and c["generation"] == ac.get("generation")]
    if not active_pending:
        return 0

    notifications: list[tuple[str, str]] = []
    try:
        with manager._edit(".climate.lock"):
            now = time()
            entries = _read(path, now)
            active_pending = [c for c in entries if c["status"] in ("submitted", "unknown")
                              and not c.get("notified") and c["vehicle"] == config.get("vehicle")
                              and c["generation"] == ac.get("generation")]
            if not active_pending:
                return 0
            reader, _ = home_car._reader(manager, config)
            snapshot = reader.snapshot(config["vehicle"], ["climate"])
            dirty = False
            for c in active_pending:
                if now - c["issued"] >= WINDOW:
                    outcome = "unconfirmed"
                else:
                    outcome, _ = _evidence(c, snapshot)
                    if outcome != "confirmed":
                        continue
                    c["status"] = "confirmed"
                c["notified"] = True
                dirty = True
                notifications.append((c["id"], _notification_text(c, outcome, snapshot)))
            if dirty:
                atomic_write(path, json.dumps(entries))
    except (PluginError, client.Problem, OSError):
        return 0

    sent = 0
    for cid, text in notifications:
        delivered = False
        if active_voice and announce is not None:
            try:
                announce(text)
                delivered = True
            except Exception:
                pass
        if active_weixin and notify_weixin is not None:
            for aid in active_weixin:
                try:
                    notify_weixin(aid, f"car-climate-{cid}", text)
                    delivered = True
                except Exception:
                    pass
        if delivered:
            sent += 1
    return sent


def _validate_confirm(args: dict) -> tuple[str, str]:
    cid, decision = args.get("confirmation_id"), args.get("decision")
    if (set(args) != {"confirmation_id", "decision"}
            or not isinstance(cid, str) or not re.fullmatch("[a-f0-9]{16}", cid)
            or decision not in ("confirm", "cancel")):
        raise PluginError("确认参数无效，请提供 confirmation_id 及 confirm 或 cancel。")
    return cid, decision


def call(manager, config, name, session, args):
    def authorize():
        manager.authorized(*session)
        manager.require_current(config, session)
        if not allowed(manager, config, session):
            raise PluginError("此助手未获空调控制授权。")

    authorize()
    if name == "car_climate":
        _validate(args)
    elif name == "confirm_car_climate":
        cid, decision = _validate_confirm(args)
    elif name != "car_command_status":
        raise PluginError("不支持此操作。")
    try:
        path = manager.directory / "climate-commands.json"
        pending_path = _pending_path(manager)
        with manager._edit(".climate.lock"):
            authorize()
            now = time()
            entries = _read(path, now)
            if name == "car_command_status":
                result = _status(manager, config, session, args, entries, path)
                authorize()
                return json.dumps(result, ensure_ascii=False)
            if name == "car_climate":
                proposed, snapshot, _, _ = _prepare(manager, config, session, args, entries, path)
                authorize()
                if proposed is None:
                    return json.dumps({"status": "unchanged", "answer": "最近的车辆上报已符合要求，未下发指令。"
                                       + home_car._answer(snapshot)}, ensure_ascii=False)
                aid, grant_id = session
                pending = [p for p in _read_pending(pending_path, now) if p["instance"] != aid]
                action, temp, entity = proposed
                draft = dict(
                    id=secrets.token_hex(8),
                    instance=aid,
                    grant=grant_id,
                    generation=config["climate"]["generation"],
                    vehicle=config["vehicle"],
                    action=action,
                    temperature=temp,
                    requested_action=args["action"],
                    requested_temperature=args.get("temperature"),
                    entity_hash=_entity_hash(entity),
                    created=now,
                )
                pending.append(draft)
                _save_pending(pending_path, pending)
                return json.dumps({
                    "status": "needs_confirmation",
                    "confirmation_id": draft["id"],
                    "expires_in_seconds": CONFIRM_TTL,
                    "answer": _question(proposed, snapshot, args.get("temperature")),
                    "next_step": (
                        "请立即停止工具调用，直接向用户复述 answer 并等待用户下一轮明确回复。"
                        "严禁在同一轮自行调用 confirm_car_climate。"
                    ),
                }, ensure_ascii=False)
            # name == "confirm_car_climate"
            aid, grant_id = session
            pending = _read_pending(pending_path, now)
            match = next((p for p in pending if p["id"] == cid and p["instance"] == aid
                          and p["grant"] == grant_id and p["generation"] == config["climate"]["generation"]
                          and p["vehicle"] == config["vehicle"]), None)
            if not match:
                raise PluginError("待确认的空调操作不存在、已过期或不属于当前会话，未执行。如需操作请重新发起。")
            # Consume atomically before acting so one confirmation can never be replayed.
            _save_pending(pending_path, [p for p in pending if p["id"] != cid])
            if decision == "cancel":
                return json.dumps({"status": "cancelled", "answer": "已取消本次空调操作，未下发指令。"},
                                  ensure_ascii=False)
            if now - match["created"] < MIN_CONFIRM_DELAY:
                raise PluginError("尚未等待用户回复确认，已作废本次待确认请求。请先向用户复述并等其下一轮确认后重新发起。")
            req_args = {"action": match["requested_action"]}
            if match["requested_temperature"] is not None:
                req_args["temperature"] = match["requested_temperature"]
            plan, _, reader, parent = _prepare(manager, config, session, req_args, entries, path)
            if (plan is None or plan[0] != match["action"] or plan[1] != match["temperature"]
                    or _entity_hash(plan[2]) != match["entity_hash"]):
                raise PluginError("确认期间车辆状态或空调实体已变化，未操作。")
            result = _submit(config, match["requested_temperature"], entries, path, authorize, plan, reader, parent)
            authorize()
            return json.dumps(result, ensure_ascii=False)
    except client.Problem:
        raise PluginError("HA 只读核验失败，未执行新的空调请求。") from None
