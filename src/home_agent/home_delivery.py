"""Zero-hack delivery dispatcher for WeChat Bot push (`owner-notices`) & room fallback.

Relies on stock SuperAgent 0.6.0's built-in `OwnerNoticeInbox`
(`<ovsa_dir>/data/<instance_id>/owner-notices/<id>.json`), which polls every
10 seconds and pushes via `notifyOwnerOf` to the member's WeChat Bot, then
deletes the notice file upon success.

If the recipient has no linked personal instance, the instance is offline, or
the notice file is not consumed within `weixin_timeout_s`, delivery can fall
back to a living-room speaker announcement (respecting quiet hours and guest
mode).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .home_store import HouseholdStore, is_in_quiet_hours, local_now, parse_iso, to_utc_epoch
from .stream_tts import clean_for_speech
from .weather import fetch_weather_forecast

DEFAULT_OVSA_DIR = Path.home() / ".ov-superagent"
DEFAULT_WEIXIN_TIMEOUT_S = 25.0
_SAFE_NOTICE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def leave_owner_notice(
    ovsa_dir: str | Path,
    instance_id: str,
    *,
    notice_id: str,
    kind: str,
    text: str,
    now: datetime | None = None,
) -> Path:
    """Atomically write an owner-notice file for a standard SuperAgent instance."""
    if not _SAFE_NOTICE_ID.match(notice_id):
        raise ValueError(f"非法通知编号: {notice_id}")
    inst_dir = Path(ovsa_dir).expanduser() / "data" / instance_id
    if not inst_dir.is_dir():
        raise FileNotFoundError(f"找不到实例数据目录: {inst_dir}")
    notice_dir = inst_dir / "owner-notices"
    notice_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = notice_dir / f"{notice_id}.json"
    tmp = notice_dir / f".{notice_id}.{os.getpid()}.{threading.get_ident()}.tmp"
    created = (now or local_now()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "version": 1,
        "id": notice_id,
        "kind": kind,
        "text": text[:2000],
        "createdAt": created,
    }
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, target)
    return target


def format_relay_text(sender_name: str, message: str, *, is_self: bool = False, raw: bool = False) -> str:
    if is_self or raw:
        return message.strip()
    return f"家庭传话 · {sender_name}说：{message.strip()}"


def format_room_text(sender_name: str, recipient_name: str, message: str, *, is_fallback: bool = False) -> str:
    if recipient_name in ("客厅", "全家"):
        return f"{sender_name}说：{message.strip()}"
    prefix = f"提醒{recipient_name}，" if is_fallback else f"转告{recipient_name}，"
    return f"{prefix}{sender_name}说：{message.strip()}"


def _room_blocked_reason(store: HouseholdStore, current: datetime) -> str:
    state = store.get_state()
    if state["guest_mode"]:
        return "当前处于访客模式，暂停客厅主动播报"
    if is_in_quiet_hours(current, state["quiet_hours_start"], state["quiet_hours_end"]):
        return f"当前处于客厅免打扰时段（{state['quiet_hours_start']}-{state['quiet_hours_end']}）"
    return ""


def play_next_room_relay(
    store: HouseholdStore, play: Callable[[str], str | None], *, now: datetime | None = None,
) -> None:
    """The resident player returns its output name only after completed playback."""
    current = now or local_now()
    relay = store.claim_room_relay(current)
    if relay is None:
        return
    blocked = _room_blocked_reason(store, current)
    if blocked:
        store.update_relay_delivery(
            relay["id"], "failed", expected_status="playing_room", detail=blocked, now=current,
        )
        return
    text = format_room_text(
        relay["sender_name"], relay["recipient_name"], relay["message"],
        is_fallback=relay["channel"] != "room",
    )
    try:
        output = play(text)
    except Exception:
        output = None
    store.update_relay_delivery(
        relay["id"], "played_room" if output else "failed", expected_status="playing_room",
        detail=f"{output}播放完成" if output else "播报设备不可用或播放中断", now=now,
    )


class HouseholdDispatcher:
    """Processes delayed relays, due recurring reminders, and WeChat fallback."""

    def __init__(
        self,
        store: HouseholdStore,
        *,
        ovsa_dir: str | Path | None = None,
        weixin_timeout_s: float = DEFAULT_WEIXIN_TIMEOUT_S,
        on_room_announce: Callable[[str], None] | None = None,
        weather_fetcher: Callable[[str], Any] | None = fetch_weather_forecast,
    ):
        env_ovsa = os.environ.get("HOME_AGENT_OVSA_DIR")
        self.store = store
        self.ovsa_dir = Path(ovsa_dir or env_ovsa or DEFAULT_OVSA_DIR).expanduser()
        self.weixin_timeout_s = max(1.0, float(weixin_timeout_s))
        self.on_room_announce = on_room_announce
        self.weather_fetcher = weather_fetcher
        self._car_next_check = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, interval_s: float = 0.5) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            args=(max(0.1, interval_s),),
            name="home-dispatcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _loop(self, interval_s: float) -> None:
        while not self._stop.wait(interval_s):
            try:
                self.tick()
            except Exception:
                # Never crash background thread; errors stay recorded in relay state
                pass

    def _in_hhmm_window(self, current: datetime, hhmm: str, window_minutes: int = 15) -> bool:
        try:
            hh, mm = (int(x) for x in str(hhmm).split(":", 1))
        except ValueError:
            return False
        scheduled = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return scheduled <= current <= (scheduled + timedelta(minutes=max(1, int(window_minutes))))

    def _safe_fetch_weather(self, city: str) -> Any:
        if self.weather_fetcher is None:
            return None
        try:
            return self.weather_fetcher(city)
        except Exception:
            return None

    def send_bedtime_summary_now(
        self,
        *,
        target_date: str | None = None,
        now: datetime | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        """Manually push a bedtime summary to parents' WeChat without consuming tonight's scheduled dedupe slot."""
        current = now or local_now()
        settings = self.store.get_briefing_settings()
        forecast = self._safe_fetch_weather(settings["city"]) if settings["bedtime_include_weather"] else None
        plan = self.store.resolve_bedtime_summary(
            target_date or "tomorrow",
            weather_today=forecast,
            weather_tomorrow=forecast,
            now=current,
        )
        recipients = plan.get("recipients") or []
        if not recipients:
            raise RuntimeError("尚未关联可接收微信推送的家长实例，请先在「成员与实例」中关联。")
        if not force and not plan["should_send"]:
            return {"ok": False, "sent": 0, "reason": plan["blocked_reason"], "plan": plan}
        relays = []
        for rec in recipients:
            relay = self.store.create_relay(
                sender_id="mike_briefing",
                sender_name="麦克晚报",
                recipient_id=rec["id"],
                recipient_name=rec["name"],
                message=plan["weixin_text"],
                channel="weixin",
                delay_seconds=0.0,
                fallback_to_room=False,
                now=current,
            )
            relays.append(relay)
        # Dispatch created relays immediately so owner-notices files are written right away.
        for relay in self.store.claim_ready_relays(current):
            self._dispatch_relay(relay, current)
        return {
            "ok": True,
            "sent": len(relays),
            "recipients": [r["name"] for r in recipients],
            "text": plan["weixin_text"],
            "has_incremental": plan["has_incremental"],
        }

    def tick(self, now: datetime | None = None) -> dict[str, int]:
        """Run one synchronous pass for due schedules, morning/bedtime briefings, relays, and WeChat confirmations."""
        current = now or local_now()
        counts = {
            "schedules_fired": 0,
            "timetable_announced": 0,
            "morning_briefing_announced": 0,
            "bedtime_summaries_sent": 0,
            "relays_dispatched": 0,
            "weixin_confirmed": 0,
            "room_fallbacks": 0,
            "car_climate_notified": 0,
        }

        # 1. Due schedules -> enqueue as immediate relays
        for sched in self.store.claim_due_schedules(current):
            counts["schedules_fired"] += 1
            self._dispatch_schedule(sched, current)

        # 1b. Unified morning living-room broadcast (morning briefing + timetable; never double-announces)
        if self.on_room_announce is not None:
            today_iso = current.date().isoformat()
            brief_cfg = self.store.get_briefing_settings()
            tt_cfg = self.store.get_timetable_settings()
            if brief_cfg["morning_enabled"]:
                if (
                    brief_cfg["morning_last_sent_date"] != today_iso
                    and tt_cfg["last_announced_date"] != today_iso
                    and (
                        self._in_hhmm_window(current, tt_cfg["weekday_time"])
                        or self._in_hhmm_window(current, tt_cfg["weekend_time"])
                    )
                ):
                    forecast = (
                        self._safe_fetch_weather(brief_cfg["city"])
                        if brief_cfg["morning_include_weather"]
                        else None
                    )
                    plan = self.store.claim_morning_briefing_broadcast(current, weather=forecast)
                    if plan and plan.get("spoken_text"):
                        counts["morning_briefing_announced"] += 1
                        if plan.get("has_courses"):
                            counts["timetable_announced"] += 1
                        try:
                            self.on_room_announce(plan["spoken_text"])
                        except Exception:
                            pass
            else:
                plan = self.store.claim_daily_timetable_broadcast(current)
                if plan and plan.get("announcement_text"):
                    counts["timetable_announced"] += 1
                    try:
                        self.on_room_announce(plan["announcement_text"])
                    except Exception:
                        pass

        # 1c. Bedtime light summary (parents' WeChat only, never wakes room speaker)
        if self.on_room_announce is not None:
            today_iso = current.date().isoformat()
            brief_cfg = self.store.get_briefing_settings()
            if (
                brief_cfg["bedtime_enabled"]
                and brief_cfg["bedtime_last_sent_date"] != today_iso
                and self._in_hhmm_window(current, brief_cfg["bedtime_time"])
            ):
                forecast = (
                    self._safe_fetch_weather(brief_cfg["city"])
                    if brief_cfg["bedtime_include_weather"]
                    else None
                )
                bplan = self.store.claim_bedtime_summary_push(
                    current,
                    weather_today=forecast,
                    weather_tomorrow=forecast,
                )
                if bplan and bplan.get("recipients"):
                    counts["bedtime_summaries_sent"] += 1
                    for rec in bplan["recipients"]:
                        self.store.create_relay(
                            sender_id="mike_briefing",
                            sender_name="麦克晚报",
                            recipient_id=rec["id"],
                            recipient_name=rec["name"],
                            message=bplan["weixin_text"],
                            channel="weixin",
                            delay_seconds=0.0,
                            fallback_to_room=False,
                            now=current,
                        )

        # 2. Relays whose delay window has elapsed -> push to WeChat or room
        for relay in self.store.claim_ready_relays(current):
            counts["relays_dispatched"] += 1
            if self._dispatch_relay(relay, current) == "queued_room":
                counts["room_fallbacks"] += 1

        # 3. Check queued WeChat notice files for delivery confirmation or timeout fallback
        for relay in self.store.list_queued_weixin_relays():
            outcome = self._check_queued_weixin(relay, current)
            if outcome == "delivered_weixin":
                counts["weixin_confirmed"] += 1
            elif outcome == "queued_room":
                counts["room_fallbacks"] += 1

        # 4. Read-only car climate confirmation watcher (zero plugin/HA import when unused)
        if self.on_room_announce is not None:
            counts["car_climate_notified"] = self._check_car_climate(current)

        return counts

    def _check_car_climate(self, current: datetime) -> int:
        now_mono = time.monotonic()
        if now_mono < self._car_next_check:
            return 0
        ledger = self.store.db_path.parent / "plugins" / "home_car" / "climate-commands.json"
        if not ledger.is_file():
            return 0
        self._car_next_check = now_mono + 15.0
        try:
            from .plugins.car_climate import poll_notifications

            return poll_notifications(
                self.store.db_path,
                self.ovsa_dir,
                announce=self.on_room_announce,
                notify_weixin=lambda aid, nid, text: leave_owner_notice(
                    self.ovsa_dir, aid, notice_id=nid, kind="car_climate", text=text, now=current,
                ),
            )
        except Exception:
            return 0

    def _queue_room(self, relay: dict[str, Any], current: datetime, reason: str = "") -> str:
        blocked_reason = _room_blocked_reason(self.store, current)
        if not blocked_reason and not clean_for_speech(relay["message"]):
            blocked_reason = "正文没有可播报的文字"
        if blocked_reason:
            detail = f"{reason}；{blocked_reason}" if reason else blocked_reason
            self.store.update_relay_delivery(relay["id"], "failed", detail=detail, now=current)
            return "failed"
        # The relay itself is the durable queue item. A dispatcher may be in the
        # sender's MCP process and cannot establish that the room played anything.
        detail = (f"{reason}，" if reason else "") + "等待客厅音箱播放"
        queued = self.store.update_relay_delivery(
            relay["id"], "queued_room", expected_status="dispatching", detail=detail, now=current,
        )
        return "queued_room" if queued else "failed"

    def _dispatch_schedule(self, sched: dict[str, Any], current: datetime) -> None:
        target_member = self.store.resolve_member(sched["target_member_id"]) if sched["target_member_id"] else None
        channel = sched["channel"]
        msg = f"家庭提醒：{sched['title']}"
        if sched["notes"]:
            msg += f"（{sched['notes']}）"

        if channel == "room" or target_member is None:
            self.store.create_relay(
                sender_id="mike",
                sender_name="麦克提醒",
                recipient_id=target_member["id"] if target_member else "room",
                recipient_name=target_member["name"] if target_member else "全家",
                message=msg,
                channel="room",
                delay_seconds=0.0,
                fallback_to_room=True,
                now=current,
            )
            return

        self.store.create_relay(
            sender_id="mike",
            sender_name="麦克提醒",
            recipient_id=target_member["id"],
            recipient_name=target_member["name"],
            message=msg,
            channel="weixin",
            delay_seconds=0.0,
            fallback_to_room=(channel == "auto"),
            now=current,
        )

    def _dispatch_relay(self, relay: dict[str, Any], current: datetime) -> str:
        if relay["channel"] == "room":
            return self._queue_room(relay, current)

        member = self.store.resolve_member(relay["recipient_id"] or relay["recipient_name"])
        instance_id = member["instance_id"] if member else None
        if not instance_id:
            if relay["fallback_to_room"]:
                return self._queue_room(relay, current, reason="对方未关联个人微信实例")
            self.store.update_relay_delivery(
                relay["id"], "failed", detail="对方未关联个人微信实例，且未启用客厅兜底", now=current
            )
            return "failed"

        is_self = bool(member and relay["sender_id"] == member["id"])
        is_briefing = relay["sender_id"] == "mike_briefing"
        text = format_relay_text(relay["sender_name"], relay["message"], is_self=is_self, raw=is_briefing)
        try:
            notice_path = leave_owner_notice(
                self.ovsa_dir,
                instance_id,
                notice_id=f"home-relay-{relay['id']}",
                kind="family_relay",
                text=text,
                now=current,
            )
        except OSError as exc:
            if relay["fallback_to_room"]:
                return self._queue_room(relay, current, reason=f"写入微信通知失败({exc})")
            self.store.update_relay_delivery(relay["id"], "failed", detail=f"写入微信通知失败({exc})", now=current)
            return "failed"

        self.store.update_relay_delivery(
            relay["id"],
            "queued_weixin",
            notice_file=str(notice_path),
            detail=f"已提交给实例 {instance_id} 推送微信",
            now=current,
        )
        return "queued_weixin"

    def _check_queued_weixin(self, relay: dict[str, Any], current: datetime) -> str | None:
        notice_str = relay.get("notice_file") or ""
        if not notice_str:
            return None
        notice_path = Path(notice_str)
        if not notice_path.exists():
            delivered = self.store.update_relay_delivery(
                relay["id"],
                "delivered_weixin",
                expected_status="queued_weixin",
                detail="微信 Bot 已投递",
                now=current,
            )
            return "delivered_weixin" if delivered else None

        queued_dt = parse_iso(relay["updated_at"])
        if queued_dt is None:
            return None
        elapsed = to_utc_epoch(current) - to_utc_epoch(queued_dt)
        if elapsed < self.weixin_timeout_s:
            return None

        # Claim the timeout before removing the file. Other instances must not
        # mistake our cleanup for a delivery or enqueue the same fallback twice.
        if not self.store.update_relay_delivery(
            relay["id"], "dispatching", expected_status="queued_weixin",
            detail="微信投递超时，正在处理", now=current,
        ):
            return None
        try:
            notice_path.unlink()
        except FileNotFoundError:
            self.store.update_relay_delivery(relay["id"], "delivered_weixin", detail="微信 Bot 已投递", now=current)
            return "delivered_weixin"
        except OSError:
            self.store.update_relay_delivery(relay["id"], "failed", detail="未能撤回超时的微信通知", now=current)
            return "failed"
        if relay["fallback_to_room"]:
            return self._queue_room(relay, current, reason="微信实例离线或投递超时")
        self.store.update_relay_delivery(
            relay["id"],
            "failed",
            detail="微信实例离线或投递超时，且未启用客厅兜底",
            now=current,
        )
        return "failed"
