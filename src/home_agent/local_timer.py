"""Local one-shot alarms and countdowns shared by the room and its admin page."""

from __future__ import annotations

import datetime as dt
import logging
import math
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable
from unicodedata import normalize

from .timer_commands import (
    TimerCommand, clock_question, format_duration_zh, next_alarm, parse_cn_number,
    parse_duration_seconds, parse_timer_command, spoken_time,
)

if TYPE_CHECKING:
    from .home_store import HouseholdStore

_DAY = 24 * 3600
_LATE_SECONDS = 60
_NAMES = {"timer": "倒计时", "alarm": "闹钟", "": "计时任务"}
_STALE = "这个计时任务已经结束或变更，请刷新后再试。"
_LOG = logging.getLogger(__name__)


def _local(timestamp: float) -> dt.datetime:
    return dt.datetime.fromtimestamp(timestamp).astimezone()


def _label_key(label: str) -> str:
    return "".join(normalize("NFKC", label).casefold().split())


@dataclass
class ActiveTimer:
    id: int
    kind: str
    label: str = field(repr=False)
    fire_at: float
    duration_s: int
    ringing: bool = False
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    tone_played: bool = False
    output_lost: bool = False

    @property
    def message(self) -> str:
        if self.kind == "alarm":
            return f"闹钟响了，{self.label}。" if self.label else "闹钟响了。"
        if self.label:
            return f"时间到了，{self.label}。"
        return f"{format_duration_zh(self.duration_s)}倒计时时间到了。"

    def snapshot(self, now: float) -> dict:
        return {
            "id": self.id, "kind": self.kind, "label": self.label,
            "fire_at": _local(self.fire_at).isoformat(),
            "remaining_s": 0 if self.ringing else max(0, math.ceil(self.fire_at - now)),
            "status": "ringing" if self.ringing else "active",
        }


class LocalTimerManager:
    """One scheduler per voice service. Only pending jobs survive a service restart.

    A ring is claimed in SQLite before the callback runs. The player eventually
    calls finish(timer). Rescheduling replaces the object, so an old playback
    completion cannot dismiss a newly snoozed alarm with the same id.
    """

    def __init__(
        self,
        on_fire: Callable[[str], None] | None = None,
        *,
        store: HouseholdStore | None = None,
        on_ring: Callable[[ActiveTimer], None] | None = None,
        clock: Callable[[], float] = time.time,
        autostart: bool = True,
        recover_missed: Callable[[], bool] = lambda: True,
    ):
        if (on_fire is None) == (on_ring is None):
            raise ValueError("请指定一个响铃处理方式。")
        self._on_fire, self._on_ring = on_fire, on_ring
        self._store = store
        self._clock = clock
        self._recover_missed = recover_missed
        self._changed = threading.Condition()
        self._closed = False
        self._seq = 0
        self._timers: dict[int, ActiveTimer] = {}
        if store is not None:
            with store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                now = clock()
                if self._can_recover(conn):
                    conn.execute("UPDATE ring_receipts SET reason='interrupted' WHERE reason='ringing'")
                    conn.execute(
                        """INSERT OR IGNORE INTO ring_receipts(timer_id,fire_at,kind,reason)
                           SELECT id,fire_at,kind,'overdue' FROM local_timers WHERE fire_at BETWEEN ? AND ?""",
                        (now - _DAY, now),
                    )
                else:
                    conn.execute("DELETE FROM ring_receipts WHERE reason='ringing'")
                conn.execute("DELETE FROM local_timers WHERE fire_at <= ?", (now,))
                for row in conn.execute("SELECT id,kind,label,fire_at,duration_s FROM local_timers"):
                    self._timers[row["id"]] = ActiveTimer(**row)
        self._worker = threading.Thread(target=self._run, name="local-timers", daemon=True)
        if autostart:
            self.start()

    def start(self) -> None:
        """Allow the player to finish wiring callbacks before a restored task fires."""
        with self._changed:
            if self._closed:
                raise RuntimeError("计时服务已关闭。")
            if self._worker.ident is None:
                self._worker.start()

    def close(self) -> None:
        with self._changed:
            self._closed = True
            for timer in self._timers.values():
                timer.cancel.set()
            self._timers.clear()
            self._changed.notify()
        if self._worker.ident is not None and threading.current_thread() is not self._worker:
            self._worker.join(timeout=2)

    def active_count(self) -> int:
        with self._changed:
            return len(self._timers)

    def has_label(self, label: str) -> bool:
        key = _label_key(label)
        with self._changed:
            return bool(key) and any(_label_key(t.label) == key for t in self._timers.values())

    def snapshot(self) -> list[dict]:
        with self._changed:
            now = self._clock()
            timers = sorted(self._timers.values(), key=lambda t: (t.fire_at, t.id))
            return [t.snapshot(now) for t in timers]

    def _can_recover(self, conn) -> bool:
        return bool(self._recover_missed() and conn.execute(
            "SELECT 1 FROM household_state WHERE key='guest_mode' AND value='0'"
        ).fetchone())

    def _resolve_ring(self, timer: ActiveTimer, missed: bool) -> None:
        if self._store is None:
            return
        with self._store._connect() as conn:
            sql = ("UPDATE ring_receipts SET reason='output'" if missed and self._can_recover(conn)
                   else "DELETE FROM ring_receipts")
            conn.execute(sql + " WHERE timer_id=? AND fire_at=? AND reason='ringing'", (timer.id, timer.fire_at))

    def confirm_tone(self, timer: ActiveTimer) -> None:
        """A completed tone counts even if the following speech or later rounds fail."""
        with self._changed:
            if not timer.tone_played and self._timers.get(timer.id) is timer:
                self._resolve_ring(timer, False)
                timer.tone_played = True

    def finish(self, timer: ActiveTimer, *, missed: bool = False) -> None:
        with self._changed:
            if timer.ringing and self._timers.get(timer.id) is timer:
                if not timer.tone_played:
                    try:
                        self._resolve_ring(timer, missed)
                    except (sqlite3.Error, OSError) as exc:
                        _LOG.warning("Alarm receipt unavailable (%s)", type(exc).__name__)
                del self._timers[timer.id]
                timer.cancel.set()

    def _delete_pending(self, timers: list[ActiveTimer], *, claim: str = "") -> None:
        rows = [(t.id, t.fire_at) for t in timers if not t.ringing]
        if self._store is None:
            return
        with self._store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = conn.executemany("DELETE FROM local_timers WHERE id=? AND fire_at=?", rows)
            if result.rowcount != len(rows):
                raise ValueError(_STALE)
            if claim and self._can_recover(conn):
                conn.executemany(
                    "INSERT INTO ring_receipts(timer_id,fire_at,kind,reason) VALUES(?,?,?,?)",
                    [(t.id, t.fire_at, t.kind, claim) for t in timers],
                )
            else:
                conn.executemany(
                    "DELETE FROM ring_receipts WHERE timer_id=? AND fire_at=? AND reason='ringing'",
                    [(t.id, t.fire_at) for t in timers if t.ringing],
                )

    def _cancel(self, timers: list[ActiveTimer]) -> None:
        self._delete_pending(timers)
        for timer in timers:
            del self._timers[timer.id]
            timer.cancel.set()
        self._changed.notify()

    def _schedule(self, kind: str, label: str, due: float, duration: int,
                  previous: ActiveTimer | None = None) -> ActiveTimer:
        # Always commit before changing the live schedule or stopping playback.
        timer_id = previous.id if previous else None
        if self._store is not None:
            with self._store._connect() as conn:
                if previous and not previous.ringing:
                    result = conn.execute(
                        "UPDATE local_timers SET fire_at=?,duration_s=? WHERE id=? AND fire_at=?",
                        (due, duration, previous.id, previous.fire_at),
                    )
                    if not result.rowcount:
                        raise ValueError(_STALE)
                else:
                    if previous:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("DELETE FROM ring_receipts WHERE timer_id=? AND fire_at=? AND reason='ringing'",
                                     (previous.id, previous.fire_at))
                    timer_id = conn.execute(
                        "INSERT INTO local_timers(id,kind,label,fire_at,duration_s) VALUES(?,?,?,?,?)",
                        (timer_id, kind, label, due, duration),
                    ).lastrowid
        elif timer_id is None:
            self._seq += 1
            timer_id = self._seq
        timer = ActiveTimer(timer_id, kind, label, due, duration)
        self._timers[timer.id] = timer
        if previous:
            previous.cancel.set()
        self._changed.notify()
        return timer

    def _run(self) -> None:
        storage_unavailable = False
        while True:
            with self._changed:
                if self._closed:
                    return
                pending = (t for t in self._timers.values() if not t.ringing)
                timer = min(pending, key=lambda t: (t.fire_at, t.id), default=None)
                if not timer:
                    self._changed.wait()
                    continue
                delay = timer.fire_at - self._clock()
                if delay > 0:
                    # Recheck wall time after macOS sleep or a clock correction.
                    self._changed.wait(min(delay, 1.0))
                    continue
                try:
                    # A long sleep or a wall-clock jump must not replay old alarms.
                    late = delay < -_LATE_SECONDS
                    self._delete_pending([timer], claim="overdue" if late else "ringing")
                except ValueError:  # Already claimed or changed by another process.
                    del self._timers[timer.id]
                    timer.cancel.set()
                    continue
                except (sqlite3.Error, OSError) as exc:
                    if not storage_unavailable:
                        _LOG.warning("Local timer storage unavailable (%s), retrying", type(exc).__name__)
                        storage_unavailable = True
                    self._changed.wait(1)
                    continue
                storage_unavailable = False
                if late:
                    del self._timers[timer.id]
                    timer.cancel.set()
                    continue
                timer.ringing = True
            # Never hold the scheduler lock while entering the playback worker.
            try:
                if not timer.cancel.is_set():
                    if self._on_ring:
                        self._on_ring(timer)
                    else:
                        self._on_fire(timer.message)
                        self.finish(timer)
            except Exception as exc:
                _LOG.warning("Local timer playback failed (%s)", type(exc).__name__)
                self.finish(timer, missed=True)

    def _create(self, kind: str, label: str, seconds: int, when: dt.datetime | None, now: float) -> ActiveTimer:
        if not isinstance(label, str) or len(label) > 32 or not label.isprintable():
            raise ValueError("名称最多 32 个字，不能包含换行或控制字符。")
        if kind == "alarm":
            if not isinstance(when, dt.datetime) or when.tzinfo is None:
                raise ValueError("请指定闹钟时间。")
            due = when.timestamp()
            if not now < due <= now + _DAY:
                raise ValueError("请设置未来 24 小时内的闹钟。")
            seconds = 0
        elif kind == "timer":
            if type(seconds) is not int or not 1 <= seconds <= _DAY:
                raise ValueError("倒计时请设在 1 秒到 24 小时之间。")
            due = now + seconds
        else:
            raise ValueError("请选择倒计时或闹钟。")
        return self._schedule(kind, label.strip(), due, seconds)

    def _change(self, timer: ActiveTimer, action: str, seconds: int, now: float) -> ActiveTimer:
        if type(seconds) is not int or not 1 <= abs(seconds) <= _DAY:
            raise ValueError("调整时长请设在 1 秒到 24 小时之间。")
        if action == "snooze":
            if not timer.ringing or timer.cancel.is_set() or seconds <= 0:
                raise ValueError("只能将正在响铃的任务推迟一段时间。")
            due, duration = now + seconds, seconds
        else:
            if timer.ringing or timer.fire_at <= now:
                raise ValueError("已经到点，请使用稍后提醒。")
            due, duration = timer.fire_at + seconds, timer.duration_s + seconds
            if not now < due <= now + _DAY:
                raise ValueError("调整后的时间需要在未来 24 小时内。")
        return self._schedule(timer.kind, timer.label, due, duration if timer.kind == "timer" else 0, timer)

    def apply(self, data: dict) -> dict | None:
        """Validate and perform one admin operation; use stable ids rather than list indexes."""
        if not isinstance(data, dict):
            raise ValueError("计时请求格式无效。")
        action, kind = data.get("action"), data.get("kind")
        with self._changed:
            if self._closed:
                raise RuntimeError("计时服务已关闭。")
            now = self._clock()
            if action == "create":
                key = "time" if kind == "alarm" else "seconds"
                if data.keys() - {"action", "kind", "label", key} or key not in data:
                    raise ValueError("请指定正确的时间和计时类型。")
                when = next_alarm(data["time"], _local(now)) if kind == "alarm" else None
                task = self._create(kind, data.get("label", ""), data.get("seconds", 0), when, now)
            elif action in ("cancel", "adjust", "snooze"):
                keys = {"action", "id"} if action == "cancel" else {"action", "id", "seconds"}
                if data.keys() != keys or type(data["id"]) is not int:
                    raise ValueError("计时请求格式无效。")
                timer = self._timers.get(data["id"])
                if timer is None:
                    raise ValueError(_STALE)
                if action == "cancel":
                    self._cancel([timer])
                    return None
                task = self._change(timer, action, data["seconds"], now)
            else:
                raise ValueError("不支持的计时操作。")
            return task.snapshot(now)

    def handle_utterance(self, text: str) -> str | None:
        with self._changed:
            ringing = any(t.ringing for t in self._timers.values())
            command = parse_timer_command(text, now=_local(self._clock()), ringing=ringing, context=bool(self._timers))
            if command and not command.kind and command.label and not self.has_label(command.label):
                return None
            return self.handle_command(command) if command else None

    def handle_command(self, command: TimerCommand) -> str:
        with self._changed:
            if self._closed:
                raise RuntimeError("计时服务已关闭。")
            try:
                return self._respond(command, self._clock())
            except ValueError as exc:
                return str(exc)

    @staticmethod
    def _when(task: ActiveTimer, now: float) -> str:
        when = _local(task.fire_at)
        day = "今天" if when.date() == _local(now).date() else "明天"
        return day + when.strftime("%H:%M:%S" if when.second else "%H:%M")

    def _respond(self, command: TimerCommand, now: float) -> str:
        action, kind, label = command.action, command.kind, command.label
        if action == "error":
            return command.error
        if action == "create":
            task = self._create(kind, label, command.seconds, command.fire_at, now)
            if kind == "alarm":
                return f"好，已设好{self._when(task, now)}的{label}闹钟。"
            duration = format_duration_zh(command.seconds)
            return f"好，{duration}后提醒你{label}。" if label else f"好，已开始{duration}倒计时。"

        candidates = [t for t in self._timers.values() if not kind or t.kind == kind]
        if action in ("stop", "snooze"):
            candidates = [t for t in candidates if t.ringing]
        if label:
            key = _label_key(label)
            candidates = [t for t in candidates if _label_key(t.label) == key]
        name = _NAMES[kind]
        if not candidates:
            return f"没有找到{label}的{name}。" if label else f"当前没有进行中的{name}。"
        if action == "query":
            return self._query(candidates, now)
        if len(candidates) > 1 and not (action == "cancel" and command.all):
            if len({_label_key(t.label) for t in candidates}) == 1:
                return f"有多个同名{name}，请在管理页选择。"
            return f"有多个{name}，请说出要操作的名称。"
        task = candidates[0]
        subject = task.label + _NAMES[task.kind]
        if action in ("cancel", "stop"):
            self._cancel(candidates)
            return f"已取消 {len(candidates)} 个{name}。" if len(candidates) > 1 else f"已取消{subject}。"
        if action in ("adjust", "snooze"):
            updated = self._change(task, action, command.seconds, now)
            if action == "snooze":
                return f"好，{format_duration_zh(command.seconds)}后再提醒你。"
            if task.kind == "alarm":
                return f"{subject}已改到{self._when(updated, now)}。"
            return f"{subject}还剩{format_duration_zh(math.ceil(updated.fire_at - now))}。"
        raise ValueError("不支持的计时操作。")

    def _query(self, timers: list[ActiveTimer], now: float) -> str:
        parts = []
        for timer in sorted(timers, key=lambda t: t.fire_at)[:3]:
            subject = timer.label + _NAMES[timer.kind]
            if timer.ringing:
                parts.append(f"{subject}正在响铃")
            elif timer.kind == "alarm":
                parts.append(f"{subject}定在{self._when(timer, now)}")
            else:
                parts.append(f"{subject}还剩{format_duration_zh(math.ceil(timer.fire_at - now))}")
        if len(timers) > 3:
            parts.append(f"另有{len(timers) - 3}个")
        return "；".join(parts) + "。"
