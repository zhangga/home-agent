"""Local, bounded health checks for the resident voice service."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from .health_delivery import DAY, HealthDelivery
from .home_delivery import DEFAULT_OVSA_DIR
from .home_store import HouseholdStore
from .household_intake import purge_pickup_receipts

CHECK_INTERVAL = 60
FAULT_INTERVAL = 10
ALERT_AFTER = 300
COOLDOWN = 600
CHECKS = {
    "microphone": ("麦克风", "收音中断"),
    "speaker": ("音箱", "音箱未就绪"),
    "asr": ("语音识别", "语音识别无响应"),
    "wake": ("唤醒与播报", "唤醒或播报未就绪"),
    "bridge": ("语音连接", "语音连接无响应"),
    "mike": ("麦克实例", "麦克后台未就绪"),
}
_LOG = logging.getLogger(__name__)


def _reasons(faults) -> list[str]:
    return [reason for key, (_, reason) in CHECKS.items() if key in faults]


class HealthWatch:
    def __init__(self, store: HouseholdStore, probe: Callable[[], dict[str, bool]], *,
                 enabled: Callable[[], bool], repair: Callable[[set[str]], bool],
                 room: Callable[[str], bool | None] | None = None,
                 ovsa_dir: Path = DEFAULT_OVSA_DIR, clock: Callable[[], float] = time.time):
        self.store = store
        self.delivery = HealthDelivery(store, ovsa_dir)
        self.probe, self.enabled, self.repair, self.room = probe, enabled, repair, room
        self.clock = clock
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True, name="room-health")
        self._latest: tuple[float, dict] | None = None
        self._last_repair = 0.
        self._last_cleanup = 0.

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        # Let the first audio frames and voice handshake arrive before sampling.
        while not self._stop.wait(5):
            try:
                latest = self._latest
                interval = FAULT_INTERVAL if latest and not all(latest[1].values()) else CHECK_INTERVAL
                if (not latest or bool(latest[1]) != self.enabled()
                        or not 0 <= self.clock() - latest[0] < interval):
                    self.check()
            except Exception as exc:
                _LOG.warning("Health check unavailable (%s)", type(exc).__name__)
            if not self._stop.is_set():
                try:
                    self.delivery.compensate(self.clock(), self.room, self.enabled)
                except Exception as exc:
                    _LOG.warning("Missed alarm check unavailable (%s)", type(exc).__name__)

    def spoken(self) -> str:
        # Voice requests are read-only and never speak recipients or incident history.
        if not self.enabled():
            return "语音服务已暂停。"
        sample = self.probe()
        reasons = _reasons({k for k in CHECKS if not sample.get(k)})
        if reasons:
            return "、".join(reasons) + "，请稍后再试。"
        return "我现在正常，麦克风、音箱和语音服务都在线。"

    def check(self) -> None:
        with self._lock:
            sample = self.probe() if self.enabled() else None
            now = self.clock()
            if self._stop.is_set():
                return
            if sample is None or not self.enabled():
                # A deliberate pause is neither proof of recovery nor continuous
                # failure. Preserve alerts already sent, restart unalerted clocks.
                if self._latest is None or self._latest[1]:
                    with self.store._connect() as conn:
                        conn.execute("""UPDATE health_incidents SET last_seen=0
                                        WHERE recovered_at IS NULL AND alert IS NULL""")
                self._latest = (now, {})
                return
            sample = {key: sample.get(key) is True for key in CHECKS}
            self._latest = (now, sample)
            faults = {key for key, ok in sample.items() if not ok}
            episode = self._record(now, faults)
            if faults:
                age = now - episode["started_at"]
                if age >= FAULT_INTERVAL and now - self._last_repair >= CHECK_INTERVAL:
                    self._last_repair = now
                    repaired = False
                    try:
                        repaired = self.repair(faults)
                        if repaired:
                            with self.store._connect() as conn:
                                conn.execute("UPDATE health_incidents SET repaired_at=? WHERE id=?",
                                             (now, episode["id"]))
                    except Exception as exc:
                        _LOG.warning("Health repair unavailable (%s)", type(exc).__name__)
                    if repaired and age >= ALERT_AFTER and not episode["alert"]:
                        # Never issue an alert based on a pre-repair probe alone.
                        current = self.probe()
                        if not self.enabled() or self._stop.is_set():
                            return
                        sample = {key: current.get(key) is True for key in CHECKS}
                        self._latest = (now, sample)
                        faults = {key for key, ok in sample.items() if not ok}
                        episode = self._record(now, faults)
                        if not faults or now - episode["started_at"] < ALERT_AFTER:
                            return
                if age >= ALERT_AFTER and not episode["alert"]:
                    self._notice(now, episode, recovery=False)
            elif episode:
                self._notice(now, episode, recovery=True)

    def _record(self, now: float, faults: set[str]) -> sqlite3.Row | None:
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if now - self._last_cleanup >= 3600:
                purge_pickup_receipts(conn, now)
                conn.execute("DELETE FROM ring_receipts WHERE fire_at<?", (now - DAY * 7,))
                conn.execute("""UPDATE ring_receipts SET result='expired'
                                WHERE result='pending' AND fire_at<? AND reason!='ringing'""", (now - DAY,))
                conn.execute("""DELETE FROM health_incidents WHERE recovered_at IS NOT NULL
                                AND id NOT IN (SELECT id FROM health_incidents ORDER BY id DESC LIMIT 30)""")
                self._last_cleanup = now
            active = conn.execute("SELECT * FROM health_incidents WHERE recovered_at IS NULL").fetchone()
            if faults:
                codes = ",".join(sorted(faults))
                if active:
                    # A sleep/wall-clock jump is not evidence of a continuous failure.
                    start = active["started_at"]
                    if not active["alert"] and (
                        not 0 <= now - active["last_seen"] <= 2 * CHECK_INTERVAL
                        or faults.isdisjoint(active["faults"].split(","))
                    ):
                        start = now
                    conn.execute("UPDATE health_incidents SET last_seen=?,started_at=?,faults=? WHERE id=?",
                                 (now, start, codes, active["id"]))
                else:
                    conn.execute("INSERT INTO health_incidents(started_at,last_seen,faults) VALUES(?,?,?)",
                                 (now, now, codes))
                return conn.execute("SELECT * FROM health_incidents WHERE recovered_at IS NULL").fetchone()
            if active:
                conn.execute("UPDATE health_incidents SET recovered_at=? WHERE id=?", (now, active["id"]))
            # Only the latest incident can still generate a recovery notice.
            last = conn.execute("SELECT * FROM health_incidents ORDER BY id DESC LIMIT 1").fetchone()
            if (last and last["alert"] == "queued" and not last["recovery"]
                    and now - last["recovered_at"] <= DAY):
                return last
            return None

    def _notice(self, now: float, episode, *, recovery: bool) -> None:
        event_id = episode["id"]
        field = "recovery" if recovery else "alert"
        notice_id = f"home-fault-{event_id}"
        if not recovery:
            with self.store._connect() as conn:
                if conn.execute("SELECT 1 FROM health_incidents WHERE alerted_at>?", (now - COOLDOWN,)).fetchone():
                    return
        binding = self.delivery.ready(binding=episode["binding"] if recovery else None,
                                      wait_for=notice_id if recovery else "")
        if not binding or not self.enabled() or self._stop.is_set():
            return
        if recovery:
            notice_id = f"home-recovered-{event_id}"
            body = "麦克已恢复在线，可以正常使用了。"
        else:
            reason = "、".join(_reasons(episode["faults"].split(",")))
            body = f"麦克已连续异常 {int((now - episode['started_at']) // 60)} 分钟，{reason}。请查看管理页。"
        # Reserve across restarts before calling the owner's external inbox.
        with self.store._connect() as conn:
            claimed = conn.execute(f"UPDATE health_incidents SET {field}='unconfirmed' "
                                   f"WHERE id=? AND {field} IS NULL", (event_id,))
            if not claimed.rowcount:
                return
        queued = self.delivery.queue(binding, notice_id, body, now)
        with self.store._connect() as conn:
            if queued and not recovery:
                conn.execute("UPDATE health_incidents SET alert='queued',binding=?,alerted_at=? WHERE id=?",
                             (binding, now, event_id))
            else:
                conn.execute(f"UPDATE health_incidents SET {field}=? WHERE id=?",
                             ("queued" if queued else None, event_id))

    def snapshot(self) -> dict:
        latest = self._latest
        now = self.clock()
        checked, sample = latest or (None, {})
        paused = not self.enabled()
        stale = not checked or not 0 <= now - checked < 2 * CHECK_INTERVAL
        state = ("paused" if paused else "checking" if not sample else "stale" if stale
                 else "healthy" if all(sample.values()) else "fault")
        with self.store._connect() as conn:
            rows = conn.execute("""SELECT started_at,repaired_at,recovered_at,faults,alert,recovery
                                   FROM health_incidents ORDER BY id DESC LIMIT 10""").fetchall()
        return {
            "status": state, "checked_at": checked,
            "checks": [{"key": key, "name": title, "reason": reason,
                        "ok": sample.get(key) if state in ("healthy", "fault") else None}
                       for key, (title, reason) in CHECKS.items()],
            "incidents": [{**dict(row), "faults": _reasons(row["faults"].split(","))} for row in rows],
            "notices": self.delivery.settings(), "missed": self.delivery.receipts(now),
        }
