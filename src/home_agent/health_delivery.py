"""Private, opt-in owner notices and content-free missed-alarm receipts."""
from __future__ import annotations

from datetime import datetime
import re
import secrets
from pathlib import Path
from typing import Callable

from .home_delivery import DEFAULT_OVSA_DIR, leave_owner_notice
from .home_store import HouseholdStore
from .ovsa_status import admin_agents, connector_ready

DAY = 86400
FALLBACK_AFTER = 30


class HealthDelivery:
    def __init__(self, store: HouseholdStore, ovsa_dir: Path = DEFAULT_OVSA_DIR):
        self.store = store
        self.ovsa_dir = ovsa_dir

    def _targets(self, conn) -> dict:
        # Only a uniquely linked adult may be selected. Never resolve aliases or
        # infer the administrator from member order, personal files, or chats.
        agents = admin_agents(self.ovsa_dir)
        rows = conn.execute("""
            SELECT id,name,instance_id FROM members m WHERE role IN ('adult','parent')
            AND instance_id IS NOT NULL AND
            (SELECT count(*) FROM members WHERE instance_id=m.instance_id)=1 ORDER BY name
        """)
        targets = {}
        for row in rows:
            inst = row["instance_id"]
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", inst) or inst == "homeagent":
                continue
            agent = agents.get(inst, {})
            folder = self.ovsa_dir / "data" / inst
            if (agent.get("channel") == "weixin" and folder.is_dir() and not folder.is_symlink()
                    and not (folder / "owner-notices").is_symlink()):
                targets[row["id"]] = (row["name"], inst, agent)
        return targets

    def settings(self) -> dict:
        with self.store._connect() as conn:
            targets = self._targets(conn)
            target = conn.execute("SELECT * FROM health_target").fetchone()
        selected = target["member_id"] if target else ""
        valid = bool(target and selected in targets and targets[selected][1] == target["instance_id"])
        return {
            "options": [{"id": mid, "name": value[0]} for mid, value in targets.items()],
            "selected": selected if valid else "",
            "status": ("configured" if valid else "unavailable" if target else "off"),
        }

    def configure(self, member_id: str) -> None:
        if not isinstance(member_id, str):
            raise ValueError("请选择通知接收人。")
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not member_id:
                conn.execute("DELETE FROM health_target")
                return
            target = self._targets(conn).get(member_id)
            if not target:
                raise ValueError("请选择已独立关联微信实例的成年成员。")
            conn.execute("""
                INSERT INTO health_target VALUES(1,?,?,?)
                ON CONFLICT(singleton) DO UPDATE SET member_id=excluded.member_id,
                  instance_id=excluded.instance_id,binding=excluded.binding
                WHERE member_id!=excluded.member_id OR instance_id!=excluded.instance_id
            """, (member_id, target[1], secrets.token_hex(12)))

    def _current(self, conn):
        row = conn.execute("SELECT * FROM health_target").fetchone()
        if not row:
            return None
        target = self._targets(conn).get(row["member_id"])
        if target and target[1] == row["instance_id"]:
            return row["binding"], target[1], target[2]
        return None

    def ready(self, *, binding: str | None = None, wait_for: str = "") -> str | None:
        with self.store._connect() as conn:
            target = self._current(conn)
        if not target or (binding and binding != target[0]):
            return None
        # Do not overtake an alert still waiting in the owner's inbox.
        if wait_for and (self.ovsa_dir / "data" / target[1] / "owner-notices" / (wait_for + ".json")).exists():
            return None
        return target[0] if connector_ready(target[2], "weixin") else None

    def queue(self, binding: str, notice_id: str, text: str, now: float) -> bool:
        # Recheck under a short write transaction after the live network probe.
        # The recipient may have changed while the probe was waiting.
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = self._current(conn)
            if not target or target[0] != binding:
                return False
            try:
                leave_owner_notice(self.ovsa_dir, target[1], notice_id=notice_id, kind="home_health",
                                   text=text, now=datetime.fromtimestamp(now).astimezone())
            except (ValueError, OSError):
                return False
        return True  # Queued is not proof that the recipient received it.

    def compensate(self, now: float, room: Callable[[str], bool | None] | None,
                   enabled: Callable[[], bool]) -> None:
        """Offer one summary, never replay an old alarm or forward its label."""
        with self.store._connect() as conn:
            rows = conn.execute("""
                SELECT timer_id,fire_at,kind FROM ring_receipts
                WHERE result='pending' AND reason!='ringing' AND fire_at BETWEEN ? AND ?
                ORDER BY fire_at
            """, (now - DAY, now)).fetchall()
        if not rows or not enabled():
            return
        state = self.store.get_state()
        if state["guest_mode"]:
            return
        first = rows[0]
        can_play = room is not None and not state["in_quiet_hours"]
        can_fallback = now - first["fire_at"] >= FALLBACK_AFTER
        binding = None
        if not can_play:
            # Don't repeatedly reserve and release rows throughout quiet hours.
            binding = self.ready() if can_fallback else None
            if not binding:
                return
        moment = datetime.fromtimestamp(first["fire_at"])
        day = "昨天" if moment.date() != datetime.fromtimestamp(now).date() else ""
        kind = "闹钟" if first["kind"] == "alarm" else "倒计时"
        text = (f"{day}{moment:%H:%M} 的{kind}可能没有响，请留意。" if len(rows) == 1
                else f"有{len(rows)}个计时提醒可能没有响，请在管理页查看时间。")
        keys = [(r["timer_id"], r["fire_at"]) for r in rows]
        # Reserve before any irreversible I/O. If the process dies after a
        # send, report uncertainty instead of repeating a possibly heard notice.
        with self.store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = conn.executemany("""
                UPDATE ring_receipts SET result='unconfirmed'
                WHERE timer_id=? AND fire_at=? AND result='pending'
            """, keys)
            if result.rowcount != len(keys):
                conn.rollback()
                return

        result = "pending"
        try:
            if room and can_play and enabled():
                played = room(text)
                if played is True:
                    result = "room"
                    return
                if played is False:  # Playback began, then was interrupted.
                    result = "unconfirmed"
                    return
            if can_fallback and enabled():
                binding = binding or self.ready()
                if binding and not self.store.get_state()["guest_mode"] and enabled():
                    notice = f"home-missed-{first['timer_id']}-{int(first['fire_at'])}"
                    if self.queue(binding, notice, "麦克提醒，" + text, now):
                        result = "weixin"
        except Exception:
            result = "unconfirmed"
            raise
        finally:
            with self.store._connect() as conn:
                conn.executemany("""
                    UPDATE ring_receipts SET result=? WHERE timer_id=? AND fire_at=? AND result='unconfirmed'
                """, [(result, *key) for key in keys])

    def receipts(self, now: float) -> list[dict]:
        with self.store._connect() as conn:
            rows = conn.execute("""
                SELECT kind,fire_at,reason,result FROM ring_receipts
                WHERE reason!='ringing' AND fire_at>=? ORDER BY fire_at DESC LIMIT 10
            """, (now - DAY * 7,)).fetchall()
        return [dict(r) for r in rows]
