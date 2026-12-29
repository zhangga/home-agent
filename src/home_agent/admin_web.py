"""Loopback administration, household fact management API, and optional paired Wi-Fi access."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
from contextlib import suppress
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import qa_settings
from .family_notes import FamilyNotes, NoteConflict
from .home_delivery import DEFAULT_OVSA_DIR, HouseholdDispatcher
from .home_store import HouseholdStore
from .household_intake import HouseholdIntake
from .hotwords import (
    MAX_HOTWORDS_BYTES,
    inspect_hotwords_file,
    merge_member_hotwords,
    save_hotwords_file,
    suggest_member_hotwords,
)
from .ovsa_status import admin_agents, current_mike_router, mike_router
from .phone_access import COOKIE, PORT, SESSION_SECONDS, Pairing, PhoneAccess
from .weather import fetch_weather_forecast
from .wifi_tls import discover_wifi

_HOST = "127.0.0.1"
_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
_MAX_COMMAND = 8192
_INTERVAL = 0.15


def _execute(runtime, client_id: str, command: dict) -> dict:
    reply = {"type": "ack", "id": command["id"], "ok": False}
    action, payload = command.get("action"), command.get("payload")
    if not isinstance(action, str) or not 0 < len(action) <= 64 or not isinstance(payload, dict):
        return {**reply, "error": "操作格式无效"}
    try:
        runtime.command(client_id, action, payload)
    except (ValueError, RuntimeError) as exc:
        message = str(exc)
        if message.isprintable() and len(message) <= 160 and re.search(r"[\u4e00-\u9fff]", message):
            return {**reply, "error": message}
    except Exception:
        pass
    else:
        return {**reply, "ok": True}
    return {**reply, "error": "操作失败，请稍后再试"}


async def _live(ws: WebSocket, runtime, phones=None) -> None:
    client_id = secrets.token_hex(16)
    await ws.accept()
    loop = asyncio.get_running_loop()
    deadline = 0.0
    try:
        while True:
            if loop.time() >= deadline:
                state = {**runtime.snapshot(client_id), "type": "state"}
                if phones:
                    state["phone"] = phones.indicator
                await asyncio.wait_for(ws.send_json(state), timeout=3)
                deadline = loop.time() + _INTERVAL
            try:
                event = await asyncio.wait_for(ws.receive(), timeout=deadline - loop.time())
            except TimeoutError:
                continue
            if event["type"] == "websocket.disconnect":
                return
            raw = event.get("text")
            if raw is None or len(raw.encode("utf-8")) > _MAX_COMMAND:
                await ws.close(code=1003 if raw is None else 1009)
                return
            try:
                command = json.loads(raw)
            except (ValueError, RecursionError):
                command = None
            identifier = command.get("id") if isinstance(command, dict) else None
            if not isinstance(identifier, str) or not 0 < len(identifier) <= 96 or not identifier.isprintable():
                await ws.close(code=1008)
                return
            reply = _execute(runtime, client_id, command)
            await asyncio.wait_for(ws.send_json(reply), timeout=3)
    except (WebSocketDisconnect, OSError):
        pass
    except Exception:
        with suppress(Exception):
            await ws.close(code=1011)
    finally:
        runtime.disconnect(client_id)


def _base_app(host: str, dist: Path, session: Pairing | None = None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    origin = ("https://" if session else "http://") + host
    connect = "'self'" if session else f"'self' ws://{host}"
    dist = Path(dist).resolve()

    @app.middleware("http")
    async def restrict(request: Request, call_next):
        headers = request.headers
        if session and (session.closed.is_set() or not request.client
                        or not session.network.allows(request.client.host)):
            return Response(status_code=403)
        origins = headers.getlist("origin")
        if headers.getlist("host") != [host] or origins not in ([], [origin]):
            return Response(status_code=403)
        if request.method in ("POST", "PUT", "DELETE") and (
            origins != [origin] or (
                request.method in ("POST", "PUT")
                and headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
            )
        ):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Security-Policy": (
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                f"connect-src {connect}"
            ),
        })
        return response

    @app.get("/")
    def index():
        page = dist / "index.html"
        if not page.is_file() or page.is_symlink():
            return PlainTextResponse("管理界面未构建，请在 web 目录运行 npm run build。", 503)
        return FileResponse(page)

    @app.get("/assets/{path:path}")
    def asset(path: str):
        base = dist / "assets"
        try:
            file = (base / path).resolve()
            if file.is_relative_to(base) and file.is_file():
                return FileResponse(file)
        except (OSError, ValueError, RuntimeError):
            pass
        return Response(status_code=404)

    return app


async def _payload(request, *, limit: int = _MAX_COMMAND):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return None
        body.extend(chunk)
    if not body:
        return {}
    try:
        value = json.loads(body)
    except (ValueError, RecursionError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def _household_snapshot(store: HouseholdStore, ovsa_dir: Path = DEFAULT_OVSA_DIR) -> dict:
    agents = admin_agents(ovsa_dir)
    instances = [
        {
            "id": aid,
            "displayName": a.get("displayName", aid),
            "channel": a.get("channel", ""),
            **(mike_router(a) if aid == "homeagent" else {
                "runtime": a.get("primaryRuntime", ""),
                "model": a.get("model", ""),
            }),
        }
        for aid, a in agents.items()
    ]
    brief_settings = store.get_briefing_settings()
    need_weather = brief_settings["morning_include_weather"] or brief_settings["bedtime_include_weather"]
    forecast = fetch_weather_forecast(brief_settings["city"]) if need_weather else None
    intake = HouseholdIntake(store)
    return {
        "state": store.get_state(),
        "members": store.list_members(),
        "items": store.find_item_locations(),
        "medicine_batches": intake.medicines({})["batches"],
        "pickups": intake.pickups({}),  # Never include codes in dashboard polling.
        "schedules": store.list_schedules(status="active"),
        "lists": store.get_lists(include_checked=True),
        "relays": store.list_recent_relays(limit=20),
        "instances": instances,
        "auto_capture_summary": store.auto_capture_summary(),
        "timetable": {
            "settings": store.get_timetable_settings(),
            "courses": store.list_courses(include_disabled=True),
            "breaks": store.list_course_breaks(),
            "overrides": store.list_course_day_overrides(),
            "today": store.resolve_daily_courses("today"),
            "tomorrow": store.resolve_daily_courses("tomorrow"),
        },
        "briefings": {
            "settings": brief_settings,
            "morning_today": store.resolve_morning_briefing("today", weather=forecast),
            "morning_tomorrow": store.resolve_morning_briefing("tomorrow", weather=forecast),
            "bedtime_tonight": store.resolve_bedtime_summary(
                "tomorrow", weather_today=forecast, weather_tomorrow=forecast
            ),
        },
    }


def _household_routes(
    app: FastAPI,
    store: HouseholdStore | None,
    *,
    runtime=None,
    ovsa_dir: Path = DEFAULT_OVSA_DIR,
) -> None:
    def need_store() -> HouseholdStore:
        if store is None:
            raise RuntimeError("家庭事实库尚未启用。")
        return store

    def room_health_status(update: dict | None):
        watch = getattr(runtime, "health", None)
        if watch is None:
            raise RuntimeError("自检尚未启动。")
        if update is not None:
            if update == {"action": "check"}:
                watch.check()
            elif update.keys() == {"action", "member_id"} and update["action"] == "notifications":
                watch.delivery.configure(update["member_id"])
            else:
                raise ValueError("请提供有效的自检或通知设置。")
        return watch.snapshot()

    @app.api_route("/api/health/room", methods=["GET", "POST"])
    async def room_health(request: Request):
        update = None
        if request.method == "POST":
            update = await _payload(request)
            if not update:
                return JSONResponse({"error": "请提供自检或通知设置。"}, status_code=400)
        try:
            return await asyncio.to_thread(room_health_status, update)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError, sqlite3.Error):
            return JSONResponse({"error": "暂时无法核对自检状态或通知设置。"}, status_code=503)

    def timer_status(update: dict | None):
        db = need_store()
        if runtime is None:
            raise RuntimeError("语音服务尚未就绪。")
        timers, enabled = runtime.timer_manager()
        guest = db.get_state()["guest_mode"]
        if update is not None:
            action = update.get("action")
            if action == "settings":
                changes = {k: v for k, v in update.items() if k != "action"}
                if not changes or changes.keys() - {"alarm_volume", "alarm_gradual"}:
                    raise ValueError("请提供有效的响铃设置。")
                db.update_output_settings(changes)
            else:
                if action in ("create", "snooze", "adjust") and (guest or not enabled):
                    raise ValueError("请先退出访客模式、开启常驻唤醒并确认音箱已就绪。")
                timers.apply(update)
        output = db.get_output_settings()
        return {
            "items": timers.snapshot(), "enabled": enabled, "guest_mode": guest,
            "alarm_volume": output["alarm_volume"], "alarm_gradual": output["alarm_gradual"],
        }

    @app.api_route("/api/timers", methods=["GET", "POST"])
    async def local_timers(request: Request):
        update = None
        if request.method == "POST":
            update = await _payload(request)
            if not update:
                return JSONResponse({"error": "请提供有效的计时操作。"}, status_code=400)
        try:
            return await asyncio.to_thread(timer_status, update)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError, sqlite3.Error):
            return JSONResponse({"error": "计时器暂不可用，请刷新页面核对。"}, status_code=503)

    @app.api_route("/api/tts/output", methods=["GET", "PUT"])
    async def speech_output(request: Request):
        try:
            if request.method == "GET":
                return await asyncio.to_thread(need_store().get_output_settings)
            body = await _payload(request)
            return await asyncio.to_thread(need_store().update_output_settings, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError, sqlite3.Error):
            return JSONResponse({"error": "暂时无法读取或保存音量设置。"}, status_code=503)

    @app.get("/api/tts/chime")
    def preview_chime():
        from .room_speech import notice_chime, preview_wav

        return Response(preview_wav(notice_chime(16000)), media_type="audio/wav")

    @app.get("/api/household")
    async def household_get():
        try:
            return await asyncio.to_thread(_household_snapshot, need_store(), ovsa_dir)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    # Only the loopback app registers these routes. Run blocking OpenViking
    # requests in FastAPI's thread pool, independently of dashboard polling.
    @app.get("/api/household/notes")
    def household_notes(
        category: str | None = None, query: str | None = None, limit: int = 20, offset: int = 0,
    ):
        if not 1 <= limit <= 50 or offset < 0:
            return JSONResponse({"error": "请核对分页范围。"}, status_code=400)
        try:
            notes = FamilyNotes(ovsa_dir=ovsa_dir).find(
                category=category or None, query=query or None, limit=limit + 1, offset=offset,
            )
            return {"notes": notes[:limit], "has_more": len(notes) > limit}
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError:
            return JSONResponse({"error": "暂时无法读取家庭 OpenViking 共享资料，请稍后刷新。"}, status_code=503)

    @app.delete("/api/household/notes/{note_id}")
    def household_note_delete(note_id: str, revision: str = ""):
        if not revision:
            return JSONResponse({"error": "缺少资料版本，请刷新后重新确认。"}, status_code=400)
        try:
            deleted = FamilyNotes(ovsa_dir=ovsa_dir).delete(note_id, revision=revision)
            return {"deleted": deleted}
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except NoteConflict:
            return JSONResponse({"error": "资料已更正，请刷新后重新确认。"}, status_code=409)
        except RuntimeError:
            return JSONResponse({"error": "未能确认家庭 OpenViking 撤回结果，请刷新核对。"}, status_code=503)

    @app.post("/api/household/guest-mode")
    async def household_guest(request: Request):
        body = await _payload(request)
        if body is None or type(body.get("enabled")) is not bool:
            return JSONResponse({"error": "请传入 enabled 布尔值。"}, status_code=400)
        try:
            state = await asyncio.to_thread(need_store().set_guest_mode, body["enabled"])
            resident = getattr(runtime, "resident", None)
            if state["guest_mode"] and resident is not None:
                await asyncio.to_thread(resident.interrupt_for_mode, "guest")
            return state
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/members")
    async def household_member_upsert(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("id"), str) or not isinstance(body.get("name"), str):
            return JSONResponse({"error": "请提供成员编号和名称。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().upsert_member,
                body["id"],
                body["name"],
                role=str(body.get("role") or "adult"),
                aliases=body.get("aliases"),
                instance_id=body.get("instance_id"),
                voice_id=body.get("voice_id"),
                notes=str(body.get("notes") or ""),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.delete("/api/household/members/{member_id}")
    async def household_member_delete(member_id: str):
        try:
            deleted = await asyncio.to_thread(need_store().delete_member, member_id)
            return {"deleted": deleted}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    async def household_operation(request: Request, operation):
        body = await _payload(request, limit=128 * 1024)
        if not body or "action" not in body:
            return JSONResponse({"error": "请指定要执行的操作。"}, status_code=400)
        try:
            intake = HouseholdIntake(need_store(), actor="管理页")
            return await asyncio.to_thread(operation, intake, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, sqlite3.Error):
            return JSONResponse({"error": "暂时无法处理家庭登记，请刷新后重试。"}, status_code=503)

    @app.post("/api/household/intake")
    async def household_intake(request: Request):
        return await household_operation(request, HouseholdIntake.intake)

    @app.post("/api/household/pickups")
    async def household_pickups(request: Request):
        return await household_operation(request, HouseholdIntake.pickups)

    @app.post("/api/household/medicines")
    async def household_medicines(request: Request):
        return await household_operation(request, HouseholdIntake.medicines)

    @app.post("/api/household/items")
    async def household_item_set(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("item_name"), str) or not isinstance(body.get("location"), str):
            return JSONResponse({"error": "请提供物品名称和位置。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().set_item_location,
                body["item_name"],
                body["location"],
                aliases=body.get("aliases"),
                note=str(body.get("note") or ""),
                updated_by="管理页",
                source="admin",
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.delete("/api/household/items/{item_name}")
    async def household_item_delete(item_name: str):
        try:
            removed = await asyncio.to_thread(need_store().delete_item_location, item_name)
            return {"deleted": removed is not None}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/schedules")
    async def household_schedule_upsert(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("title"), str):
            return JSONResponse({"error": "请提供事项标题。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().upsert_schedule,
                body["title"],
                kind=str(body.get("kind") or "reminder"),
                due_at=body.get("due_at"),
                recurrence=str(body.get("recurrence") or "none"),
                recurrence_rule=str(body.get("recurrence_rule") or ""),
                target_member=body.get("target_member"),
                channel=body.get("channel"),
                notes=str(body.get("notes") or ""),
                created_by="管理页",
                source="admin",
                schedule_id=body.get("schedule_id"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/schedules/{schedule_id}/status")
    async def household_schedule_status(schedule_id: int, request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("status"), str):
            return JSONResponse({"error": "请提供目标状态。"}, status_code=400)
        try:
            updated = await asyncio.to_thread(need_store().update_schedule_status, schedule_id, body["status"])
            if updated is None:
                return JSONResponse({"error": "找不到该事项。"}, status_code=404)
            return updated
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/schedules/{schedule_id}/channel")
    async def household_schedule_channel(schedule_id: int, request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("channel"), str):
            return JSONResponse({"error": "请提供目标提醒渠道。"}, status_code=400)
        try:
            updated = await asyncio.to_thread(need_store().update_schedule_channel, schedule_id, body["channel"])
            if updated is None:
                return JSONResponse({"error": "找不到该事项。"}, status_code=404)
            return updated
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/lists")
    async def household_list_add(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("items"), list):
            return JSONResponse({"error": "请提供清单条目列表。"}, status_code=400)
        try:
            added = await asyncio.to_thread(
                need_store().add_list_items,
                body["items"],
                list_name=str(body.get("list_name") or "买菜清单"),
                added_by="管理页",
            )
            return {"items": added}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/lists/update")
    async def household_list_update(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("action"), str):
            return JSONResponse({"error": "请提供操作类型。"}, status_code=400)
        try:
            count = await asyncio.to_thread(
                need_store().update_list_items,
                body["action"],
                list_name=body.get("list_name"),
                item_ids=body.get("item_ids"),
                contents=body.get("contents"),
                actor="管理页",
            )
            return {"affected": count}
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/relays/{relay_id}/cancel")
    async def household_relay_cancel(relay_id: str):
        try:
            relay = await asyncio.to_thread(need_store().cancel_relay, relay_id)
            if relay is None:
                return JSONResponse({"error": "找不到该传话。"}, status_code=404)
            return relay
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.put("/api/household/timetable/settings")
    async def household_timetable_settings(request: Request):
        body = await _payload(request)
        if not body:
            return JSONResponse({"error": "请提供课表提醒配置项。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().update_timetable_settings,
                enabled=body.get("enabled") if isinstance(body.get("enabled"), bool) else None,
                paused=body.get("paused") if isinstance(body.get("paused"), bool) else None,
                weekday_time=body.get("weekday_time"),
                weekend_time=body.get("weekend_time"),
                default_member=body.get("default_member"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/timetable/courses")
    async def household_timetable_courses_save(request: Request):
        body = await _payload(request, limit=32768)
        if not body:
            return JSONResponse({"error": "请提供课程数据。"}, status_code=400)
        entries = body.get("entries")
        if entries is None and "name" in body and "weekday" in body:
            entries = [body]
        if not isinstance(entries, list):
            return JSONResponse({"error": "请提供有效的课程列表。"}, status_code=400)
        try:
            saved = await asyncio.to_thread(
                need_store().save_courses,
                entries,
                member=body.get("member"),
                replace_scope=str(body.get("replace_scope") or "none"),
            )
            return {"courses": saved}
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.delete("/api/household/timetable/courses/{course_id}")
    async def household_timetable_course_delete(course_id: int):
        try:
            removed = await asyncio.to_thread(need_store().delete_course, course_id=course_id)
            return {"deleted": bool(removed)}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/timetable/breaks")
    async def household_timetable_break_add(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("title"), str):
            return JSONResponse({"error": "请提供假期名称和起止日期。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().add_course_break,
                body["title"],
                str(body.get("start_date") or ""),
                str(body.get("end_date") or ""),
                member=body.get("member"),
                pause_school=bool(body.get("pause_school", True)),
                pause_extracurricular=bool(body.get("pause_extracurricular", False)),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/timetable/breaks/{break_id}/resume")
    async def household_timetable_resume(break_id: int, request: Request):
        body = await _payload(request)
        if not body or set(body) != {"resume_date"}:
            return JSONResponse({"error": "请指定复课日期。"}, status_code=400)
        try:
            return await asyncio.to_thread(need_store().resume_course_break, break_id, body["resume_date"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.delete("/api/household/timetable/breaks/{break_id}")
    async def household_timetable_break_delete(break_id: int):
        try:
            deleted = await asyncio.to_thread(need_store().delete_course_break, break_id)
            return {"deleted": deleted}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/timetable/overrides")
    async def household_timetable_override_add(request: Request):
        body = await _payload(request)
        if not body or not isinstance(body.get("target_date"), str):
            return JSONResponse({"error": "请提供目标日期。"}, status_code=400)
        try:
            return await asyncio.to_thread(
                need_store().upsert_course_day_override,
                body["target_date"],
                kind=str(body.get("kind") or "note"),
                extra_note=str(body.get("extra_note") or ""),
                use_weekday=body.get("use_weekday"),
                member=body.get("member"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.delete("/api/household/timetable/overrides/{override_id}")
    async def household_timetable_override_delete(override_id: int):
        try:
            deleted = await asyncio.to_thread(need_store().delete_course_day_override, override_id)
            return {"deleted": deleted}
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/timetable/preview-audio")
    async def household_timetable_preview_audio(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
        try:
            date_arg = body.get("date") or "today"
            plan = await asyncio.to_thread(need_store().resolve_daily_courses, date_arg)
            text = str(body.get("text") or plan.get("announcement_text") or "").strip()
            if not text:
                return JSONResponse({"error": plan.get("blocked_reason") or "该日暂无可试听的课表播报内容。"}, status_code=400)
            if runtime is None or getattr(runtime, "tts", None) is None:
                return JSONResponse({"error": "本地语音合成暂不可用。"}, status_code=503)
            audio = await asyncio.to_thread(runtime.tts.preview_text, text)
            return Response(audio, media_type="audio/wav")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "试听暂不可用，请稍后重试。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.post("/api/household/timetable/announce")
    async def household_timetable_announce(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
        try:
            date_arg = body.get("date") or "today"
            plan = await asyncio.to_thread(need_store().resolve_daily_courses, date_arg)
            text = str(body.get("text") or plan.get("announcement_text") or "").strip()
            if not text:
                return JSONResponse({"error": plan.get("blocked_reason") or "该日暂无可播报的课表内容。"}, status_code=400)
            if runtime is None or getattr(runtime, "speak_test_announcement", None) is None:
                return JSONResponse({"error": "语音播报服务暂不可用。"}, status_code=503)
            return await asyncio.to_thread(runtime.speak_test_announcement, text)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法发送到音箱播报，请检查音箱状态。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.put("/api/household/briefings/settings")
    async def household_briefings_settings(request: Request):
        body = await _payload(request)
        if not body:
            return JSONResponse({"error": "请提供简报设置项。"}, status_code=400)
        try:
            bool_or_none = lambda k: body.get(k) if isinstance(body.get(k), bool) else None
            return await asyncio.to_thread(
                need_store().update_briefing_settings,
                city=body.get("city"),
                morning_enabled=bool_or_none("morning_enabled"),
                morning_include_weather=bool_or_none("morning_include_weather"),
                morning_include_courses=bool_or_none("morning_include_courses"),
                morning_include_schedules=bool_or_none("morning_include_schedules"),
                morning_include_lists=bool_or_none("morning_include_lists"),
                morning_every_day=bool_or_none("morning_every_day"),
                bedtime_enabled=bool_or_none("bedtime_enabled"),
                bedtime_time=body.get("bedtime_time"),
                bedtime_include_courses=bool_or_none("bedtime_include_courses"),
                bedtime_include_schedules=bool_or_none("bedtime_include_schedules"),
                bedtime_include_lists=bool_or_none("bedtime_include_lists"),
                bedtime_include_weather=bool_or_none("bedtime_include_weather"),
                bedtime_only_incremental=bool_or_none("bedtime_only_incremental"),
                bedtime_target_members=body.get("bedtime_target_members"),
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

    @app.post("/api/household/briefings/morning/preview-audio")
    async def household_briefings_morning_preview_audio(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
        try:
            st = need_store()
            date_arg = body.get("date") or "today"
            cfg = st.get_briefing_settings()
            forecast = await asyncio.to_thread(fetch_weather_forecast, cfg["city"]) if cfg["morning_include_weather"] else None
            plan = await asyncio.to_thread(st.resolve_morning_briefing, date_arg, weather=forecast)
            text = str(body.get("text") or plan.get("spoken_text") or "").strip()
            if not text:
                return JSONResponse({"error": plan.get("blocked_reason") or "该日暂无可试听的晨报内容。"}, status_code=400)
            if runtime is None or getattr(runtime, "tts", None) is None:
                return JSONResponse({"error": "本地语音合成暂不可用。"}, status_code=503)
            audio = await asyncio.to_thread(runtime.tts.preview_text, text)
            return Response(audio, media_type="audio/wav")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "试听暂不可用，请稍后重试。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.post("/api/household/briefings/morning/announce")
    async def household_briefings_morning_announce(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
        try:
            st = need_store()
            date_arg = body.get("date") or "today"
            cfg = st.get_briefing_settings()
            forecast = await asyncio.to_thread(fetch_weather_forecast, cfg["city"]) if cfg["morning_include_weather"] else None
            plan = await asyncio.to_thread(st.resolve_morning_briefing, date_arg, weather=forecast)
            text = str(body.get("text") or plan.get("spoken_text") or "").strip()
            if not text:
                return JSONResponse({"error": plan.get("blocked_reason") or "该日暂无可播报的晨报内容。"}, status_code=400)
            if runtime is None or getattr(runtime, "speak_test_announcement", None) is None:
                return JSONResponse({"error": "语音播报服务暂不可用。"}, status_code=503)
            return await asyncio.to_thread(runtime.speak_test_announcement, text)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法发送到音箱播报，请检查音箱状态。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.post("/api/household/briefings/bedtime/send")
    async def household_briefings_bedtime_send(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
        try:
            st = need_store()
            dispatcher = HouseholdDispatcher(st, ovsa_dir=ovsa_dir)
            date_arg = body.get("date") or "tomorrow"
            force = bool(body.get("force", True))
            return await asyncio.to_thread(dispatcher.send_bedtime_summary_now, target_date=date_arg, force=force)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法发送睡前汇总到微信，请检查家长实例状态。"
            return JSONResponse({"error": msg}, status_code=503)


def create_app(
    runtime,
    port: int = 8765,
    dist: Path = _DIST,
    *,
    phones=None,
    store: HouseholdStore | None = None,
    ovsa_dir: Path | None = None,
) -> FastAPI:
    ovsa_dir = Path(ovsa_dir or os.environ.get("HOME_AGENT_OVSA_DIR") or DEFAULT_OVSA_DIR).expanduser()
    host = f"{_HOST}:{port}"
    app = _base_app(host, dist)
    _household_routes(app, store, runtime=runtime, ovsa_dir=ovsa_dir)

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    # Local admin only. Neither startup nor dashboard polling imports a device integration.
    @app.get("/api/plugins")
    @app.post("/api/plugins/{plugin}/{action}")
    async def plugins(request: Request, plugin: str = "", action: str = ""):
        from .plugins import CATALOG, PluginError
        from .plugins.manager import PluginManager

        if store is None:
            return JSONResponse({"error": "家庭服务尚未启用。"}, status_code=503)
        try:
            if request.method == "GET":
                return await asyncio.to_thread(
                    lambda: [PluginManager(key, store.db_path, ovsa_dir).status() for key in CATALOG]
                )
            data = await _payload(request)
            if data is None:
                raise PluginError("插件设置格式无效或过长。")
            manager = PluginManager(plugin, store.db_path, ovsa_dir)
            return await asyncio.to_thread(manager.perform, action, data)
        except PluginError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            # Never echo credentials, raw HA responses, file contents or Docker diagnostics.
            return JSONResponse({"error": "插件暂不可用，请检查本机配置和权限。"}, status_code=503)

    @app.api_route("/api/auto-capture", methods=["GET", "PUT"])
    async def auto_capture_route(request: Request):
        try:
            if request.method == "GET":
                return await asyncio.to_thread(runtime.auto_capture_status)
            data = await _payload(request)
            if not data or data.keys() != {"enabled"} or type(data.get("enabled")) is not bool:
                return JSONResponse({"error": "请提供有效的自动收录开关状态。"}, status_code=400)
            return await asyncio.to_thread(runtime.auto_capture_status, data["enabled"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "免唤醒自动收录暂不可用，请检查本机服务状态。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.post("/api/auto-capture/flush")
    async def auto_capture_flush():
        try:
            return await asyncio.to_thread(runtime.flush_auto_capture)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法立即整理客厅发言。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.post("/api/auto-capture/records/{record_id}/approve")
    async def auto_capture_approve(record_id: str):
        try:
            rec = await asyncio.to_thread(runtime.approve_auto_capture, record_id)
            if rec is None:
                return JSONResponse({"error": "找不到该自动收录记录。"}, status_code=404)
            return rec
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "采纳失败，请稍后重试。"}, status_code=503)

    @app.post("/api/auto-capture/records/{record_id}/dismiss")
    async def auto_capture_dismiss(record_id: str):
        try:
            rec = await asyncio.to_thread(runtime.dismiss_auto_capture, record_id)
            if rec is None:
                return JSONResponse({"error": "找不到该自动收录记录。"}, status_code=404)
            return rec
        except (RuntimeError, OSError):
            return JSONResponse({"error": "操作失败，请稍后重试。"}, status_code=503)

    @app.post("/api/auto-capture/records/{record_id}/revert")
    async def auto_capture_revert(record_id: str):
        try:
            rec = await asyncio.to_thread(runtime.revert_auto_capture, record_id)
            if rec is None:
                return JSONResponse({"error": "找不到该自动收录记录。"}, status_code=404)
            return rec
        except (RuntimeError, OSError):
            return JSONResponse({"error": "撤销失败，请稍后重试。"}, status_code=503)

    @app.post("/api/auto-capture/clear")
    async def auto_capture_clear(request: Request):
        body = await _payload(request)
        if body is None:
            return JSONResponse({"error": "请求格式无效。"}, status_code=400)
        scope = str(body.get("scope") or "today")
        disable = bool(body.get("disable", False))
        try:
            return await asyncio.to_thread(runtime.clear_auto_capture, scope=scope, disable=disable)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "清理自动收录记录失败，请稍后重试。"}, status_code=503)

    def wake_status(*args, **kwargs):
        # Probe only after the audio runtime has released its locks.
        status = runtime.wake_status(*args, **kwargs)
        agent = status.get("agent")
        if isinstance(agent, dict) and agent.get("instance") == "homeagent":
            router = current_mike_router(ovsa_dir)
            return {**status, "agent": {**agent, **router}}
        return status

    @app.api_route("/api/wake", methods=["GET", "PUT"])
    async def wake(request: Request):
        try:
            if request.method == "GET":
                return await asyncio.to_thread(wake_status)
            data = await _payload(request)
            if data and data.keys() == {"names"}:
                names = qa_settings.validate_wake_names(data["names"])
                return await asyncio.to_thread(wake_status, names=names)
            if data and data.keys() == {"enabled"} and type(data["enabled"]) is bool:
                return await asyncio.to_thread(wake_status, data["enabled"])
            return JSONResponse({"error": "请单独设置唤醒名字或开关。"}, status_code=400)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "常驻唤醒暂不可用，请检查服务与本机设置。"}, status_code=503)

    @app.post("/api/wake/reset-session")
    async def wake_reset_session():
        try:
            return await asyncio.to_thread(runtime.reset_wake_session)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法重置麦克会话，请检查 homeagent 实例状态。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.put("/api/wake/auto-reset")
    async def wake_auto_reset(request: Request):
        body = await _payload(request)
        if not body or body.keys() != {"enabled"} or type(body.get("enabled")) is not bool:
            return JSONResponse({"error": "请提供有效的自动重置开关状态。"}, status_code=400)
        try:
            return await asyncio.to_thread(runtime.set_wake_auto_reset, body["enabled"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "暂时无法保存自动重置开关，请检查 homeagent 实例状态。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.api_route("/api/audio", methods=["GET", "PUT"])
    async def audio_route(request: Request):
        try:
            if request.method == "GET":
                return await asyncio.to_thread(runtime.audio_status)
            body = await _payload(request)
            if body is None:
                return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
            return await asyncio.to_thread(runtime.audio_status, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError) as exc:
            msg = str(exc)
            if not (msg and msg.isprintable() and len(msg) <= 160 and re.search(r"[\u4e00-\u9fff]", msg)):
                msg = "无法切换音频通道，请检查设备连接和系统权限。"
            return JSONResponse({"error": msg}, status_code=503)

    @app.api_route("/api/tts", methods=["GET", "PUT"])
    async def speech_settings(request: Request):
        try:
            if request.method == "GET":
                return await asyncio.to_thread(runtime.tts.settings)
            body = await _payload(request)
            if body is None:
                return JSONResponse({"error": "请求无效或过长。"}, status_code=400)
            return await asyncio.to_thread(runtime.tts.settings, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "无法读取或保存播报设置，请检查本机配置。"}, status_code=503)

    @app.post("/api/tts/preview")
    async def speech_preview(request: Request):
        try:
            body = await _payload(request)
            audio = await asyncio.to_thread(runtime.tts.preview, body)
            return Response(audio, media_type="audio/wav")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "播报试听暂不可用，请稍后重试。"}, status_code=503)

    def _resolve_hotwords_path() -> Path:
        raw = getattr(runtime, "hotwords_path", None)
        if isinstance(raw, (str, Path)):
            return Path(raw)
        return Path(".local/hotwords.txt")

    def _hotwords_payload(info: dict) -> dict:
        suggestions: list[str] = []
        if store is not None:
            try:
                suggestions = suggest_member_hotwords(list(info.get("terms") or []), store.list_members())
            except Exception:
                suggestions = []
        return {**info, "memberSuggestions": suggestions}

    @app.api_route("/api/hotwords", methods=["GET", "PUT"])
    async def hotwords_api(request: Request):
        hw_path = _resolve_hotwords_path()
        try:
            if request.method == "GET":
                info = await asyncio.to_thread(inspect_hotwords_file, hw_path)
                return await asyncio.to_thread(_hotwords_payload, info)
            body = await _payload(request, limit=MAX_HOTWORDS_BYTES + 2048)
            if body is None or not isinstance(body.get("text"), str):
                return JSONResponse({"error": "请提供有效的热词文本。"}, status_code=400)
            info = await asyncio.to_thread(save_hotwords_file, hw_path, body["text"])
            reload_fn = getattr(runtime, "reload_hotwords", None)
            if callable(reload_fn):
                await asyncio.to_thread(reload_fn)
            return await asyncio.to_thread(_hotwords_payload, info)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "无法读取或保存热词表，请检查本机文件权限。"}, status_code=503)

    @app.post("/api/hotwords/sync-members")
    async def hotwords_sync_members():
        if store is None:
            return JSONResponse({"error": "家庭成员库尚未启用。"}, status_code=503)
        hw_path = _resolve_hotwords_path()
        try:
            members = await asyncio.to_thread(store.list_members)
            info = await asyncio.to_thread(merge_member_hotwords, hw_path, members)
            reload_fn = getattr(runtime, "reload_hotwords", None)
            if callable(reload_fn):
                await asyncio.to_thread(reload_fn)
            return await asyncio.to_thread(_hotwords_payload, info)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (RuntimeError, OSError):
            return JSONResponse({"error": "同步成员热词失败，请稍后重试。"}, status_code=503)

    @app.websocket("/api/live")
    async def live(ws: WebSocket):
        if ws.headers.getlist("host") != [host] or ws.headers.getlist("origin") != [f"http://{host}"]:
            await ws.close(code=1008)
            return
        await _live(ws, runtime, phones)

    if phones:
        app.add_api_route("/api/phone", phones.status, methods=["GET"])
        app.add_api_route("/api/phone/start", phones.start, methods=["POST"])
        app.add_api_route("/api/phone/stop", phones.stop, methods=["POST"])
    return app


def phone_app(session: Pairing, port: int, dist: Path = _DIST):
    """No local control routes or unguarded WebSocket on the Wi-Fi listener."""
    app = _base_app(f"{session.network.address}:{port}", dist, session)

    @app.post("/api/phone/pair")
    async def pair(request: Request):
        data = await _payload(request)
        if data is None:
            return Response(status_code=400)
        token = session.pair(data.get("code"))
        if not token:
            return Response(status_code=401)
        response = Response(status_code=204)
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, secure=True,
                            httponly=True, samesite="strict")
        return response

    @app.post("/api/phone/live")
    async def live(request: Request):
        data = await _payload(request)
        if data is None:
            return Response(status_code=400)
        with session.authorized(request.cookies.get(COOKIE), data.get("tab")) as client:
            if not client:
                return Response(status_code=401)
            ack = None
            if "command" in data:
                cmd = data["command"]
                if not isinstance(cmd, dict):
                    return Response(status_code=400)
                ack = _execute(session.runtime, client, {**cmd, "id": "phone"})
            return {"state": session.runtime.snapshot(client), "ack": ack}

    @app.post("/api/phone/logout")
    async def logout(request: Request):
        data = await _payload(request)
        if data is None:
            return Response(status_code=400)
        with session.authorized(request.cookies.get(COOKIE), data.get("tab")) as client:
            if not client:
                return Response(status_code=401)
            session.revoke()
            response = Response(status_code=204)
            response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
            return response

    return app


class _Listener:
    def __init__(self, host, port, make_app, cert=None):
        listener = socket.create_server((host, port))
        self.port = listener.getsockname()[1]
        try:
            tls = {"ssl_keyfile": str(cert.keyfile), "ssl_certfile": str(cert.certfile), "ws": "none"} if cert else {}
            config = uvicorn.Config(
                make_app(self.port), host=host, port=self.port, loop="asyncio",
                access_log=False, log_config=None, log_level="critical", server_header=False,
                proxy_headers=False, lifespan="off", timeout_graceful_shutdown=2,
                ws_max_size=_MAX_COMMAND, ws_per_message_deflate=False,
                ws_ping_interval=6, ws_ping_timeout=8, **tls,
            )
            config.load()
            self._server = uvicorn.Server(config)
            self._thread = threading.Thread(name="admin-web", target=self._run, args=(listener,), daemon=True)
            self._thread.start()
        except BaseException:
            listener.close()
            raise

    def _run(self, listener: socket.socket) -> None:
        with listener:
            self._server.run(sockets=[listener])

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=4)


class AdminServer(_Listener):
    def __init__(
        self,
        runtime,
        port: int,
        *,
        discover=discover_wifi,
        phone_port=PORT,
        store: HouseholdStore | None = None,
    ):
        self.phones = PhoneAccess(runtime, lambda session, cert, selected_port: _Listener(
            session.network.address, selected_port, lambda p: phone_app(session, p), cert
        ), discover=discover, port=phone_port)
        super().__init__(_HOST, port, lambda p: create_app(runtime, p, phones=self.phones, store=store))

    def stop(self):
        self.phones.stop()
        super().stop()


def start_admin(
    runtime,
    port: int = 8765,
    *,
    discover=discover_wifi,
    phone_port=PORT,
    store: HouseholdStore | None = None,
) -> AdminServer:
    return AdminServer(runtime, port, discover=discover, phone_port=phone_port, store=store)
