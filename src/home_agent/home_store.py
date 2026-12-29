"""Deterministic household fact store backed by SQLite (WAL mode).

Stores structured household facts plus relays, room fallback
announcements, and lightweight global household settings. Safe for concurrent
access from multiple standard SuperAgent instances (`homeagent`, member
instances, and the local admin service).
"""

from __future__ import annotations

import calendar
import json
import os
import re
import secrets
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from .cn_calendar import WEEKDAY_NAMES_ZH, classify_cn_day, parse_date_input, parse_weekday
from .school_notice import (
    EFFECTIVE_BREAKS, SUPPRESSED_PICKUPS, apply_school_changes, change_school_status,
    expand_school_changes, migrate_dismissal_keys,
)
from .weather import DEFAULT_CITY, DayWeather, WeatherForecast, parse_wind_kmh

DEFAULT_DB_PATH = Path.home() / ".home-agent" / "household.db"
DEFAULT_OUTPUT_VOLUME = 0.85
_OUTPUT_DEFAULTS = {
    "output_volume": str(DEFAULT_OUTPUT_VOLUME),
    "night_whisper_enabled": "1",
    "night_whisper_start": "21:00",
    "night_whisper_end": "07:30",
    "night_whisper_scale": "0.55",
    "notice_chime_enabled": "1",
    "alarm_volume": str(DEFAULT_OUTPUT_VOLUME),
    "alarm_gradual": "1",
}

VALID_ROLES = frozenset({"parent", "adult", "child"})
VALID_SCHEDULE_KINDS = frozenset({"event", "reminder", "todo"})
VALID_SCHEDULE_STATUSES = frozenset({"active", "done", "cancelled"})
VALID_SCHEDULE_CHANNELS = frozenset({"none", "auto", "weixin", "room"})
VALID_RECURRENCES = frozenset({"none", "daily", "weekly", "monthly", "weekdays", "weekends", "custom"})
VALID_RELAY_CHANNELS = frozenset({"weixin", "room"})
ROOM_QUEUE_TTL_S = 30
VALID_COURSE_CATEGORIES = frozenset({"school", "extracurricular"})
VALID_OVERRIDE_KINDS = frozenset({"note", "skip_all", "skip_school", "skip_extracurricular", "use_weekday"})
AUTO_CAPTURE_SOURCE = "auto_capture"
VALID_AUTO_CAPTURE_KINDS = frozenset({"list_item", "item_location", "schedule", "soft_memory"})
VALID_AUTO_CAPTURE_STATUSES = frozenset({"applied", "pending", "reverted", "dismissed", "unconfirmed"})
VALID_SOFT_CATEGORIES = ("preferences", "entities", "events")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

_WEEKDAY_MAP = {
    "MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6,
    "周一": 0, "周二": 1, "周三": 2, "周四": 3, "周五": 4, "周六": 5, "周日": 6, "周天": 6,
    "星期一": 0, "星期二": 1, "星期三": 2, "星期四": 3, "星期五": 4, "星期六": 5, "星期日": 6, "星期天": 6,
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    role TEXT NOT NULL DEFAULT 'adult',
    instance_id TEXT,
    voice_id TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL UNIQUE,
    item_name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    location TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS medicine_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES item_locations(id) ON DELETE CASCADE,
    specification TEXT NOT NULL DEFAULT '',
    expires_on TEXT NOT NULL DEFAULT '',
    UNIQUE(item_id, specification, expires_on)
);

CREATE TABLE IF NOT EXISTS household_pickups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    station_key TEXT NOT NULL,
    code TEXT NOT NULL,
    deadline TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(station_key, code)
);
CREATE TABLE IF NOT EXISTS collected_pickups (
    fingerprint TEXT PRIMARY KEY,
    collected_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'reminder',
    due_at TEXT,
    recurrence TEXT NOT NULL DEFAULT 'none',
    recurrence_rule TEXT NOT NULL DEFAULT '',
    target_member_id TEXT,
    channel TEXT NOT NULL DEFAULT 'auto',
    status TEXT NOT NULL DEFAULT 'active',
    next_notify_at TEXT,
    last_notified_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    school_key TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS list_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_name TEXT NOT NULL DEFAULT '买菜清单',
    content TEXT NOT NULL,
    quantity TEXT NOT NULL DEFAULT '',
    checked INTEGER NOT NULL DEFAULT 0,
    added_by TEXT NOT NULL DEFAULT '',
    checked_by TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS relays (
    id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    recipient_id TEXT,
    recipient_name TEXT NOT NULL,
    message TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'weixin',
    fallback_to_room INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    send_after TEXT NOT NULL,
    notice_file TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS room_announcements (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'relay',
    text TEXT NOT NULL,
    source_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    spoken_at TEXT
);

CREATE TABLE IF NOT EXISTS household_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_timers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('timer', 'alarm')),
    label TEXT NOT NULL DEFAULT '',
    fire_at REAL NOT NULL,
    duration_s INTEGER NOT NULL
);

-- The scheduler moves a due job here before handing it to the speaker.
-- No label, spoken text, or personal data survives in a playback receipt.
CREATE TABLE IF NOT EXISTS ring_receipts (
    timer_id INTEGER NOT NULL,
    fire_at REAL NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY(timer_id, fire_at)
);

CREATE TABLE IF NOT EXISTS health_target (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    instance_id TEXT NOT NULL,
    binding TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS revoke_health_target
AFTER UPDATE OF instance_id, role ON members
WHEN OLD.instance_id IS NOT NEW.instance_id OR NEW.role NOT IN ('parent', 'adult')
BEGIN
    DELETE FROM health_target WHERE member_id = OLD.id;
END;

CREATE TABLE IF NOT EXISTS health_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    faults TEXT NOT NULL,
    repaired_at REAL,
    recovered_at REAL,
    binding TEXT,
    alerted_at REAL,
    alert TEXT,
    recovery TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_health_active ON health_incidents((1)) WHERE recovered_at IS NULL;

CREATE TABLE IF NOT EXISTS course_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id TEXT NOT NULL,
    weekday INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT 'school',
    name TEXT NOT NULL,
    time_slot TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    reminder_note TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS course_breaks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    pause_school INTEGER NOT NULL DEFAULT 1,
    pause_extracurricular INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT '',
    schedule_id INTEGER,
    resume_schedule_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS course_day_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id TEXT NOT NULL DEFAULT '',
    target_date TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'note',
    extra_note TEXT NOT NULL DEFAULT '',
    use_weekday INTEGER,
    source TEXT NOT NULL DEFAULT '',
    schedule_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auto_capture_records (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    speaker TEXT NOT NULL DEFAULT '家人',
    target_table TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    previous_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schedules_notify ON schedules(status, next_notify_at);
CREATE INDEX IF NOT EXISTS idx_relays_status ON relays(status, send_after);
CREATE INDEX IF NOT EXISTS idx_list_items_list ON list_items(list_name, checked);
CREATE INDEX IF NOT EXISTS idx_room_ann_status ON room_announcements(status, created_at);
CREATE INDEX IF NOT EXISTS idx_course_entries_member ON course_entries(member_id, weekday, category);
CREATE INDEX IF NOT EXISTS idx_course_breaks_dates ON course_breaks(start_date, end_date);
CREATE INDEX IF NOT EXISTS idx_course_overrides_date ON course_day_overrides(target_date, member_id);
CREATE INDEX IF NOT EXISTS idx_auto_capture_status ON auto_capture_records(status, created_at);
"""


def local_now() -> datetime:
    return datetime.now().astimezone()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_now().tzinfo)
    return dt


def format_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_now().tzinfo)
    return dt.isoformat(timespec="seconds")


def to_utc_epoch(dt: datetime) -> float:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_now().tzinfo)
    return dt.astimezone(timezone.utc).timestamp()


def _normalize_key(text: str) -> str:
    return " ".join(text.strip().lower().split())


def _clean_aliases(aliases: list[str] | None) -> list[str]:
    if not aliases:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for raw in aliases:
        val = str(raw).strip()
        key = _normalize_key(val)
        if val and key not in seen:
            seen.add(key)
            result.append(val)
    return result


def compute_next_occurrence(
    current: datetime,
    recurrence: str,
    recurrence_rule: str = "",
    *,
    after: datetime | None = None,
) -> datetime | None:
    """Compute the next scheduled time after `current` (and strictly > `after` if given)."""
    if recurrence == "none" or recurrence == "custom":
        return None
    tz = current.tzinfo or local_now().tzinfo
    cur = current.astimezone(tz)
    floor = after.astimezone(tz) if after is not None else cur

    def step(dt: datetime) -> datetime:
        if recurrence == "daily":
            return dt + timedelta(days=1)
        if recurrence == "weekdays":
            nxt = dt + timedelta(days=1)
            while nxt.weekday() >= 5:
                nxt += timedelta(days=1)
            return nxt
        if recurrence == "weekends":
            nxt = dt + timedelta(days=1)
            while nxt.weekday() < 5:
                nxt += timedelta(days=1)
            return nxt
        if recurrence == "weekly":
            days: list[int] = []
            if recurrence_rule.strip():
                for part in recurrence_rule.replace("，", ",").split(","):
                    token = part.strip().upper()
                    if token in _WEEKDAY_MAP:
                        days.append(_WEEKDAY_MAP[token])
                    elif part.strip() in _WEEKDAY_MAP:
                        days.append(_WEEKDAY_MAP[part.strip()])
            if days:
                unique = sorted(set(days))
                for offset in range(1, 8):
                    cand = dt + timedelta(days=offset)
                    if cand.weekday() in unique:
                        return cand
            return dt + timedelta(days=7)
        if recurrence == "monthly":
            year, month = dt.year, dt.month + 1
            if month > 12:
                year += 1
                month = 1
            target_day = dt.day
            if recurrence_rule.strip().lower().startswith("day="):
                try:
                    target_day = max(1, min(31, int(recurrence_rule.strip().split("=", 1)[1])))
                except ValueError:
                    pass
            last_day = calendar.monthrange(year, month)[1]
            return dt.replace(year=year, month=month, day=min(target_day, last_day))
        return dt + timedelta(days=1)

    nxt = step(cur)
    # Catch up cleanly if the host slept through multiple occurrences.
    guard = 0
    while nxt <= floor and guard < 400:
        nxt = step(nxt)
        guard += 1
    return nxt


def is_in_quiet_hours(dt: datetime, start_hhmm: str = "22:00", end_hhmm: str = "07:00") -> bool:
    """Return True if local time of `dt` falls within [start_hhmm, end_hhmm)."""
    try:
        sh, sm = (int(x) for x in start_hhmm.split(":", 1))
        eh, em = (int(x) for x in end_hhmm.split(":", 1))
    except ValueError:
        sh, sm, eh, em = 22, 0, 7, 0
    cur_m = dt.hour * 60 + dt.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


class PreparedSchoolChanges(NamedTuple):
    child_id: str
    items: list[dict]


class HouseholdStore:
    """Thread- and multi-process-safe SQLite store for deterministic household facts."""

    def __init__(self, db_path: str | Path | None = None):
        env_path = os.environ.get("HOME_AGENT_DB")
        self.db_path = Path(db_path or env_path or DEFAULT_DB_PATH).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Serialize schema upgrades across concurrently starting MCP clients.
            conn.execute("BEGIN IMMEDIATE")
            text_column = "TEXT NOT NULL DEFAULT ''"
            for table, additions in (
                ("list_items", {"source": text_column}),
                ("schedules", {"school_key": text_column}),
                ("course_breaks", {"source": text_column, "schedule_id": "INTEGER", "resume_schedule_id": "INTEGER"}),
                ("course_day_overrides", {"source": text_column, "schedule_id": "INTEGER"}),
            ):
                columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, definition in additions.items():
                    if name not in columns:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            for table in ("course_breaks", "course_day_overrides"):
                conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_schedule ON {table}(schedule_id)")
            migrate_dismissal_keys(conn)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_school_event ON schedules(target_member_id,school_key) "
                "WHERE source='school_notice' AND school_key<>''"
            )
            now = format_iso(local_now())
            defaults = {
                **_OUTPUT_DEFAULTS,
                "guest_mode": "0",
                "quiet_hours_start": "22:00",
                "quiet_hours_end": "07:00",
                "timetable_enabled": "1",
                "timetable_paused": "0",
                "timetable_weekday_time": "07:40",
                "timetable_weekend_time": "08:30",
                "timetable_default_member_id": "",
                "timetable_last_announced_date": "",
                "timetable_last_announced_text": "",
                "briefing_city": DEFAULT_CITY,
                "briefing_morning_enabled": "1",
                "briefing_morning_include_weather": "1",
                "briefing_morning_include_courses": "1",
                "briefing_morning_include_schedules": "1",
                "briefing_morning_include_lists": "0",
                "briefing_morning_every_day": "0",
                "briefing_morning_last_sent_date": "",
                "briefing_morning_last_sent_text": "",
                "briefing_bedtime_enabled": "1",
                "briefing_bedtime_time": "21:00",
                "briefing_bedtime_include_courses": "1",
                "briefing_bedtime_include_schedules": "1",
                "briefing_bedtime_include_lists": "1",
                "briefing_bedtime_include_weather": "1",
                "briefing_bedtime_only_incremental": "1",
                "briefing_bedtime_target_members": "",
                "briefing_bedtime_last_sent_date": "",
                "briefing_bedtime_last_sent_text": "",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO household_state(key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    # ------------------------------------------------------------------
    # Household global state
    # ------------------------------------------------------------------
    def get_state(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM household_state WHERE key IN ('guest_mode','quiet_hours_start','quiet_hours_end')"
            ).fetchall()
        raw = {row["key"]: row["value"] for row in rows}
        now = local_now()
        start = raw.get("quiet_hours_start", "22:00")
        end = raw.get("quiet_hours_end", "07:00")
        return {
            "guest_mode": raw.get("guest_mode", "0") == "1",
            "quiet_hours_start": start,
            "quiet_hours_end": end,
            "in_quiet_hours": is_in_quiet_hours(now, start, end),
            "now": format_iso(now),
        }

    def set_state_value(self, key: str, value: str) -> None:
        # Even a quick on/off transition must invalidate pre-guest playback.
        now = local_now().isoformat(timespec="microseconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO household_state(key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )

    def set_guest_mode(self, enabled: bool) -> dict[str, Any]:
        self.set_state_value("guest_mode", "1" if enabled else "0")
        return self.get_state()

    def replay_scope(self) -> tuple[str, int, int, int] | None:
        """Only non-content metadata, including withdrawals made by another process."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT updated_at, (SELECT count(*) FROM auto_capture_records WHERE status='reverted'),
                          (SELECT count(*) FROM household_pickups),
                          coalesce((SELECT max(id) FROM household_pickups),0)
                   FROM household_state WHERE key='guest_mode' AND value='0'"""
            ).fetchone()
        # AUTOINCREMENT distinguishes a new parcel even when the count is unchanged.
        return tuple(row) if row else None

    @staticmethod
    def _output_settings(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
        keys = ",".join("?" for _ in _OUTPUT_DEFAULTS)
        rows = conn.execute(f"SELECT key,value FROM household_state WHERE key IN ({keys})", tuple(_OUTPUT_DEFAULTS))
        values = {**_OUTPUT_DEFAULTS, **dict(rows)}
        volume = float(values["output_volume"])
        scale = float(values["night_whisper_scale"])
        enabled = values["night_whisper_enabled"] == "1"
        start, end = values["night_whisper_start"], values["night_whisper_end"]
        active = enabled and is_in_quiet_hours(now, start, end)
        return {
            "output_volume": volume,
            "night_whisper_enabled": enabled,
            "night_whisper_start": start,
            "night_whisper_end": end,
            "night_whisper_scale": scale,
            "notice_chime_enabled": values["notice_chime_enabled"] == "1",
            "alarm_volume": float(values["alarm_volume"]),
            "alarm_gradual": values["alarm_gradual"] == "1",
            "night_whisper_active": active,
            "effective_volume": round(volume * scale, 4) if active else volume,
        }

    def get_output_settings(self, *, now: datetime | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            return self._output_settings(conn, now or local_now())

    def output_gain(self) -> float:
        """Read once per clip, outside the audio callback and UDP send loop."""
        try:
            return self.get_output_settings()["effective_volume"]
        except (sqlite3.Error, ValueError, OSError):
            # Keep local speech available without a sudden jump to full volume.
            return 0.1

    def update_output_settings(self, changes: dict, *, step: int = 0, alarm: bool = False) -> dict[str, Any]:
        """Patch only the requested controls. Serialize relative voice steps with slider writes."""
        if (not isinstance(changes, dict) or changes.keys() - _OUTPUT_DEFAULTS.keys()
                or (not changes and not step) or (step and changes) or step not in (-1, 0, 1)):
            raise ValueError("请提供有效的音量或提示音设置。")
        updates = {}
        for key, value in changes.items():
            if key.endswith("_enabled") or key == "alarm_gradual":
                if type(value) is not bool:
                    raise ValueError("请提供有效的开关状态。")
                updates[key] = "1" if value else "0"
            elif key in ("night_whisper_start", "night_whisper_end"):
                updates[key] = self._validate_hhmm(value)
            else:
                if type(value) not in (float, int) or not 0.2 <= value <= 1 or round(value, 2) != value:
                    raise ValueError("音量和轻声比例需在 20% 到 100% 之间，按整数百分比设置。")
                updates[key] = str(value)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = local_now()
            if step:
                target = "alarm_volume" if alarm else "output_volume"
                current = self._output_settings(conn, now)[target]
                updates[target] = str(max(0.2, min(1.0, round(current + step * 0.1, 2))))
            conn.executemany(
                """INSERT INTO household_state(key,value,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                [(key, value, format_iso(now)) for key, value in updates.items()],
            )
            result = self._output_settings(conn, now)
            if result["night_whisper_start"] == result["night_whisper_end"]:
                raise ValueError("轻声开始和结束时间不能相同。")
            return result

    # ------------------------------------------------------------------
    # 1. Family Members
    # ------------------------------------------------------------------
    def _row_to_member(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "aliases": json.loads(row["aliases_json"] or "[]"),
            "role": row["role"],
            "instance_id": row["instance_id"],
            "voice_id": row["voice_id"],
            "notes": row["notes"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_member(
        self,
        member_id: str,
        name: str,
        *,
        role: str = "adult",
        aliases: list[str] | None = None,
        instance_id: str | None = None,
        voice_id: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        mid = _normalize_key(member_id).replace(" ", "_")
        if not mid:
            raise ValueError("member_id 不能为空")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("name 不能为空")
        if role not in VALID_ROLES:
            raise ValueError(f"role 必须为 {sorted(VALID_ROLES)} 之一")
        clean_aliases = _clean_aliases(aliases)
        inst = instance_id.strip() if isinstance(instance_id, str) and instance_id.strip() else None
        vid = voice_id.strip() if isinstance(voice_id, str) and voice_id.strip() else None
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO members(id, name, aliases_json, role, instance_id, voice_id, notes, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    aliases_json=excluded.aliases_json,
                    role=excluded.role,
                    instance_id=excluded.instance_id,
                    voice_id=excluded.voice_id,
                    notes=excluded.notes,
                    updated_at=excluded.updated_at
                """,
                (mid, clean_name, json.dumps(clean_aliases, ensure_ascii=False), role, inst, vid, notes.strip(), now, now),
            )
            row = conn.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
        return self._row_to_member(row)

    def delete_member(self, member_id: str) -> bool:
        mid = _normalize_key(member_id).replace(" ", "_")
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM members WHERE id = ?", (mid,))
        return cur.rowcount > 0

    def list_members(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM members ORDER BY created_at ASC, id ASC").fetchall()
        return [self._row_to_member(r) for r in rows]

    def resolve_member(self, query: str | None) -> dict[str, Any] | None:
        """Resolve a member by id, name, alias, instance_id, or voice_id."""
        if not query:
            return None
        needle = _normalize_key(query)
        if not needle:
            return None
        members = self.list_members()
        # Pass 1: exact match on id, instance_id, voice_id, name, or alias
        for m in members:
            candidates = [m["id"], m["name"], *(m["aliases"] or [])]
            if m["instance_id"]:
                candidates.append(m["instance_id"])
            if m["voice_id"]:
                candidates.append(m["voice_id"])
            if any(_normalize_key(c) == needle for c in candidates):
                return m
        # Pass 2: substring match on name/aliases if unique
        hits = []
        for m in members:
            candidates = [m["name"], *(m["aliases"] or [])]
            if any(needle in _normalize_key(c) or _normalize_key(c) in needle for c in candidates if c):
                hits.append(m)
        if len(hits) == 1:
            return hits[0]
        return None

    # ------------------------------------------------------------------
    # 2. Item Locations (arbitrary household items)
    # ------------------------------------------------------------------
    def _row_to_item(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "item_name": row["item_name"],
            "aliases": json.loads(row["aliases_json"] or "[]"),
            "location": row["location"],
            "note": row["note"],
            "updated_by": row["updated_by"],
            "source": row["source"],
            "updated_at": row["updated_at"],
        }

    def set_item_location(
        self,
        item_name: str,
        location: str,
        *,
        aliases: list[str] | None = None,
        note: str = "",
        updated_by: str = "",
        source: str = "",
    ) -> dict[str, Any]:
        clean_name = item_name.strip()
        clean_loc = location.strip()
        if not clean_name:
            raise ValueError("item_name 不能为空")
        if not clean_loc:
            raise ValueError("location 不能为空")
        key = _normalize_key(clean_name)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Also check if an existing item lists this name in its aliases
            existing = conn.execute("SELECT * FROM item_locations WHERE item_key = ?", (key,)).fetchone()
            if existing is None:
                for row in conn.execute("SELECT * FROM item_locations").fetchall():
                    row_aliases = [_normalize_key(a) for a in json.loads(row["aliases_json"] or "[]")]
                    if key in row_aliases:
                        existing = row
                        break

            return self.write_location(conn, existing, clean_name, clean_loc, aliases or [], note.strip(),
                                       updated_by.strip(), source.strip())

    def write_location(self, conn, existing, name, location, aliases, note, updated_by, source):
        """Share the current transaction with a reviewed batch. None preserves an existing note."""
        previous = json.loads(existing["aliases_json"]) if existing else []
        merged = json.dumps(_clean_aliases(previous + aliases), ensure_ascii=False)
        now = format_iso(local_now())
        if existing:
            item_id = existing["id"]
            conn.execute(
                """UPDATE item_locations SET location=?, aliases_json=?, note=coalesce(?,note),
                   updated_by=?, source=?, updated_at=? WHERE id=?""",
                (location, merged, note, updated_by, source, now, item_id),
            )
        else:
            item_id = conn.execute(
                """INSERT INTO item_locations(item_key,item_name,aliases_json,location,note,updated_by,source,updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (_normalize_key(name), name, merged, location, note or "", updated_by, source, now),
            ).lastrowid
        row = conn.execute("SELECT * FROM item_locations WHERE id=?", (item_id,)).fetchone()
        return self._row_to_item(row)

    def find_item_locations(self, query: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM item_locations ORDER BY updated_at DESC, id DESC").fetchall()
        items = [self._row_to_item(r) for r in rows]
        if not query or not query.strip():
            return items
        needle = _normalize_key(query)
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for item in items:
            names = [item["item_name"], *item["aliases"]]
            if any(_normalize_key(n) == needle for n in names):
                exact.append(item)
                continue
            haystack = " ".join([item["item_name"], *item["aliases"], item["location"], item["note"]]).lower()
            if needle in haystack or any(_normalize_key(n) in needle for n in names if len(_normalize_key(n)) >= 2):
                partial.append(item)
        return exact + partial

    def delete_item_location(self, item_name: str) -> dict[str, Any] | None:
        needle = _normalize_key(item_name)
        if not needle:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM item_locations WHERE item_key = ?", (needle,)).fetchone()
            if row is None:
                for cand in conn.execute("SELECT * FROM item_locations").fetchall():
                    if needle in [_normalize_key(a) for a in json.loads(cand["aliases_json"] or "[]")]:
                        row = cand
                        break
            if row is None:
                return None
            removed = self._row_to_item(row)
            conn.execute("DELETE FROM item_locations WHERE id = ?", (row["id"],))
        return removed

    # ------------------------------------------------------------------
    # 3. Schedules & Reminders (one-shot & recurring)
    # ------------------------------------------------------------------
    def _row_to_schedule(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "kind": row["kind"],
            "due_at": row["due_at"],
            "recurrence": row["recurrence"],
            "recurrence_rule": row["recurrence_rule"],
            "target_member_id": row["target_member_id"],
            "channel": row["channel"],
            "status": row["status"],
            "next_notify_at": row["next_notify_at"],
            "last_notified_at": row["last_notified_at"],
            "notes": row["notes"],
            "created_by": row["created_by"],
            "source": row["source"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_schedule(
        self,
        title: str,
        *,
        kind: str = "reminder",
        due_at: str | None = None,
        recurrence: str = "none",
        recurrence_rule: str = "",
        target_member: str | None = None,
        channel: str | None = None,
        notes: str = "",
        created_by: str = "",
        source: str = "",
        schedule_id: int | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("title 不能为空")
        if kind not in VALID_SCHEDULE_KINDS:
            raise ValueError(f"kind 必须为 {sorted(VALID_SCHEDULE_KINDS)} 之一")
        if recurrence not in VALID_RECURRENCES:
            raise ValueError(f"recurrence 必须为 {sorted(VALID_RECURRENCES)} 之一")

        if channel is None:
            resolved_channel = "auto" if kind == "reminder" else "none"
        else:
            resolved_channel = channel.strip().lower()
        if resolved_channel not in VALID_SCHEDULE_CHANNELS:
            raise ValueError(f"channel 必须为 {sorted(VALID_SCHEDULE_CHANNELS)} 之一")

        due_dt = parse_iso(due_at) if due_at else None
        due_iso = format_iso(due_dt)
        next_notify = due_iso if (due_iso and resolved_channel != "none") else None

        target_id: str | None = None
        if target_member and target_member.strip() and target_member.strip() not in ("全家", "家人", "all", "family"):
            resolved = self.resolve_member(target_member)
            target_id = resolved["id"] if resolved else target_member.strip()

        now = format_iso(local_now())
        with self._connect() as conn:
            if schedule_id is not None:
                existing = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
                if existing is None:
                    raise ValueError(f"找不到编号为 {schedule_id} 的日程或提醒")
                if existing["source"] == "school_notice" and existing["school_key"]:
                    raise ValueError("学校日程与课表联动，请通过 save_family_notes 的 school_changes 同步更正")
                conn.execute(
                    """
                    UPDATE schedules
                    SET title=?, kind=?, due_at=?, recurrence=?, recurrence_rule=?,
                        target_member_id=?, channel=?, next_notify_at=?, notes=?, updated_at=?
                    WHERE id=?
                    """,
                    (
                        clean_title,
                        kind,
                        due_iso,
                        recurrence,
                        recurrence_rule.strip(),
                        target_id,
                        resolved_channel,
                        next_notify,
                        notes.strip(),
                        now,
                        schedule_id,
                    ),
                )
                row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
            else:
                cur = conn.execute(
                    """
                    INSERT INTO schedules(
                        title, kind, due_at, recurrence, recurrence_rule,
                        target_member_id, channel, status, next_notify_at,
                        notes, created_by, source, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_title,
                        kind,
                        due_iso,
                        recurrence,
                        recurrence_rule.strip(),
                        target_id,
                        resolved_channel,
                        next_notify,
                        notes.strip(),
                        created_by.strip(),
                        source.strip(),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM schedules WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_schedule(row)

    def list_schedules(
        self,
        *,
        query: str | None = None,
        member: str | None = None,
        status: str | None = "active",
        kind: str | None = None,
        from_time: str | None = None,
        to_time: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = [f"id NOT IN ({SUPPRESSED_PICKUPS})"]
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if kind and kind != "all":
            clauses.append("kind = ?")
            params.append(kind)
        if member and member.strip():
            resolved = self.resolve_member(member)
            mid = resolved["id"] if resolved else member.strip()
            clauses.append("(target_member_id IS NULL OR target_member_id = ?)")
            params.append(mid)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM schedules {where} ORDER BY CASE WHEN due_at IS NULL THEN 1 ELSE 0 END, due_at ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [self._row_to_schedule(r) for r in rows]

        from_dt = parse_iso(from_time) if from_time else None
        to_dt = parse_iso(to_time) if to_time else None
        q = query.strip().lower() if query and query.strip() else None

        filtered: list[dict[str, Any]] = []
        for item in items:
            if q and q not in f"{item['title']} {item['notes']}".lower():
                continue
            if from_dt or to_dt:
                dt = parse_iso(item["next_notify_at"] or item["due_at"])
                if dt is None:
                    continue
                if from_dt and dt < from_dt:
                    continue
                if to_dt and dt > to_dt:
                    continue
            filtered.append(item)
        return filtered

    def update_schedule_status(self, schedule_id: int, status: str) -> dict[str, Any] | None:
        if status not in VALID_SCHEDULE_STATUSES and status != "delete":
            raise ValueError(f"status 必须为 {sorted(VALID_SCHEDULE_STATUSES | {'delete'})} 之一")
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
            if row is None:
                return None
            if row["source"] == "school_notice":
                change_school_status(conn, row, status, now)
            if status == "delete":
                conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
                return {**self._row_to_schedule(row), "status": "deleted"}
            next_notify = row["next_notify_at"]
            if status != "active":
                next_notify = None
            elif not next_notify and row["due_at"] and row["channel"] != "none":
                next_notify = row["due_at"]
            conn.execute(
                "UPDATE schedules SET status=?, next_notify_at=?, updated_at=? WHERE id=?",
                (status, next_notify, now, schedule_id),
            )
            updated = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return self._row_to_schedule(updated)

    def update_schedule_channel(self, schedule_id: int, channel: str) -> dict[str, Any] | None:
        resolved = channel.strip().lower()
        if resolved not in VALID_SCHEDULE_CHANNELS:
            raise ValueError(f"channel 必须为 {sorted(VALID_SCHEDULE_CHANNELS)} 之一")
        now = format_iso(local_now())
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
            if row is None:
                return None
            next_notify: str | None = None
            if row["status"] == "active" and resolved != "none" and row["due_at"]:
                next_notify = row["due_at"]
            conn.execute(
                "UPDATE schedules SET channel=?, next_notify_at=?, updated_at=? WHERE id=?",
                (resolved, next_notify, now, schedule_id),
            )
            updated = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        return self._row_to_schedule(updated)

    def claim_due_schedules(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Atomically claim due active schedules and advance recurring ones."""
        current = now or local_now()
        current_epoch = to_utc_epoch(current)
        claimed: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    f"""
                    SELECT * FROM schedules
                    WHERE status = 'active' AND channel != 'none' AND next_notify_at IS NOT NULL
                      AND id NOT IN ({SUPPRESSED_PICKUPS})
                    ORDER BY next_notify_at ASC, id ASC
                    """
                ).fetchall()
                for row in rows:
                    due_dt = parse_iso(row["next_notify_at"])
                    if due_dt is None or to_utc_epoch(due_dt) > current_epoch:
                        continue
                    next_dt = compute_next_occurrence(
                        due_dt,
                        row["recurrence"],
                        row["recurrence_rule"],
                        after=current,
                    )
                    next_iso = format_iso(next_dt)
                    now_iso = format_iso(current)
                    cur = conn.execute(
                        """
                        UPDATE schedules
                        SET last_notified_at = ?, next_notify_at = ?, due_at = COALESCE(?, due_at), updated_at = ?
                        WHERE id = ? AND next_notify_at = ?
                        """,
                        (now_iso, next_iso, next_iso, now_iso, row["id"], row["next_notify_at"]),
                    )
                    if cur.rowcount == 1:
                        claimed.append(self._row_to_schedule(row))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return claimed

    # ------------------------------------------------------------------
    # 4. Shared Lists
    # ------------------------------------------------------------------
    def _row_to_list_item(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "list_name": row["list_name"],
            "content": row["content"],
            "quantity": row["quantity"],
            "checked": bool(row["checked"]),
            "added_by": row["added_by"],
            "checked_by": row["checked_by"],
            "source": row["source"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def add_list_items(
        self,
        items: list[str | dict[str, Any]],
        *,
        list_name: str = "买菜清单",
        added_by: str = "",
        source: str = "",
    ) -> list[dict[str, Any]]:
        clean_list = list_name.strip() or "买菜清单"
        now = format_iso(local_now())
        added: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for entry in items:
                    if isinstance(entry, dict):
                        content = str(entry.get("content", "")).strip()
                        quantity = str(entry.get("quantity", "")).strip()
                    else:
                        content = str(entry).strip()
                        quantity = ""
                    if not content:
                        continue
                    # Avoid duplicate unchecked item with the same name in the same list
                    dup = conn.execute(
                        "SELECT * FROM list_items WHERE list_name=? AND lower(content)=lower(?) AND checked=0",
                        (clean_list, content),
                    ).fetchone()
                    if dup is not None:
                        if quantity and quantity != dup["quantity"]:
                            conn.execute(
                                "UPDATE list_items SET quantity=?, updated_at=? WHERE id=?",
                                (quantity, now, dup["id"]),
                            )
                            dup = conn.execute("SELECT * FROM list_items WHERE id=?", (dup["id"],)).fetchone()
                        added.append(self._row_to_list_item(dup))
                        continue
                    cur = conn.execute(
                        """
                        INSERT INTO list_items(list_name, content, quantity, checked, added_by, source, created_at, updated_at)
                        VALUES (?, ?, ?, 0, ?, ?, ?, ?)
                        """,
                        (clean_list, content, quantity, added_by.strip(), source.strip(), now, now),
                    )
                    row = conn.execute("SELECT * FROM list_items WHERE id=?", (cur.lastrowid,)).fetchone()
                    added.append(self._row_to_list_item(row))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return added

    def get_lists(self, *, list_name: str | None = None, include_checked: bool = False) -> dict[str, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []
        if list_name and list_name.strip():
            clauses.append("list_name = ?")
            params.append(list_name.strip())
        if not include_checked:
            clauses.append("checked = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM list_items {where} ORDER BY list_name ASC, checked ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            item = self._row_to_list_item(row)
            grouped.setdefault(item["list_name"], []).append(item)
        return grouped

    def update_list_items(
        self,
        action: str,
        *,
        list_name: str | None = None,
        item_ids: list[int] | None = None,
        contents: list[str] | None = None,
        actor: str = "",
    ) -> int:
        if action not in {"check", "uncheck", "delete", "clear_checked"}:
            raise ValueError("action 必须为 check / uncheck / delete / clear_checked 之一")
        now = format_iso(local_now())
        with self._connect() as conn:
            if action == "clear_checked":
                if list_name and list_name.strip():
                    cur = conn.execute("DELETE FROM list_items WHERE list_name=? AND checked=1", (list_name.strip(),))
                else:
                    cur = conn.execute("DELETE FROM list_items WHERE checked=1")
                return cur.rowcount

            target_ids = list(item_ids or [])
            if contents:
                for text in contents:
                    needle = text.strip().lower()
                    if not needle:
                        continue
                    if list_name and list_name.strip():
                        rows = conn.execute(
                            "SELECT id FROM list_items WHERE list_name=? AND lower(content) LIKE ?",
                            (list_name.strip(), f"%{needle}%"),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT id FROM list_items WHERE lower(content) LIKE ?",
                            (f"%{needle}%",),
                        ).fetchall()
                    target_ids.extend(int(r["id"]) for r in rows)

            unique_ids = sorted(set(target_ids))
            if not unique_ids:
                return 0
            placeholders = ",".join("?" for _ in unique_ids)
            if action == "delete":
                cur = conn.execute(f"DELETE FROM list_items WHERE id IN ({placeholders})", unique_ids)
                return cur.rowcount
            checked_val = 1 if action == "check" else 0
            checked_by = actor.strip() if checked_val else ""
            cur = conn.execute(
                f"UPDATE list_items SET checked=?, checked_by=?, updated_at=? WHERE id IN ({placeholders})",
                [checked_val, checked_by, now, *unique_ids],
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # Only structured calendar changes belong here. Validate before sharing.
    # ------------------------------------------------------------------
    def prepare_school_changes(self, changes: list[dict], member: str | None = None) -> PreparedSchoolChanges:
        children = [m for m in self.list_members() if m["role"] == "child"]
        if member is not None:
            if not isinstance(member, str) or not member.strip():
                raise ValueError("请指定已登记的孩子")
            children = [m for m in children if member.strip() in (m["id"], m["name"], *m["aliases"])]
        if len(children) != 1:
            raise ValueError("请先核对学校通知对应的孩子，使用已登记的唯一姓名或编号")
        return PreparedSchoolChanges(child_id=children[0]["id"], items=expand_school_changes(changes))

    def save_school_changes(self, child_id: str, items: list[dict], *, added_by: str) -> dict:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM members WHERE id=? AND role='child'", (child_id,)).fetchone():
                raise ValueError("请重新核对孩子的家庭档案")
            return apply_school_changes(conn, items, child_id, added_by, local_now())

    # ------------------------------------------------------------------
    # 5. Relays (5s cancelable delayed delivery + status tracking)
    # ------------------------------------------------------------------
    def _row_to_relay(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "sender_id": row["sender_id"],
            "sender_name": row["sender_name"],
            "recipient_id": row["recipient_id"],
            "recipient_name": row["recipient_name"],
            "message": row["message"],
            "channel": row["channel"],
            "fallback_to_room": bool(row["fallback_to_room"]),
            "status": row["status"],
            "send_after": row["send_after"],
            "notice_file": row["notice_file"],
            "detail": row["detail"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_relay(
        self,
        *,
        sender_id: str,
        sender_name: str,
        recipient_id: str | None,
        recipient_name: str,
        message: str,
        channel: str = "weixin",
        delay_seconds: float = 5.0,
        fallback_to_room: bool = True,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if channel not in VALID_RELAY_CHANNELS:
            raise ValueError(f"channel 必须为 {sorted(VALID_RELAY_CHANNELS)} 之一")
        clean_msg = message.strip()
        if not clean_msg:
            raise ValueError("message 不能为空")
        cur_dt = now or local_now()
        delay = max(0.0, float(delay_seconds))
        send_dt = cur_dt + timedelta(seconds=delay)
        rid = f"rl_{secrets.token_hex(4)}"
        now_iso = format_iso(cur_dt)
        send_iso = format_iso(send_dt)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO relays(
                    id, sender_id, sender_name, recipient_id, recipient_name,
                    message, channel, fallback_to_room, status, send_after,
                    notice_file, detail, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, '', '', ?, ?)
                """,
                (
                    rid,
                    sender_id.strip() or "family",
                    sender_name.strip() or "家人",
                    recipient_id,
                    recipient_name.strip(),
                    clean_msg,
                    channel,
                    1 if fallback_to_room else 0,
                    send_iso,
                    now_iso,
                    now_iso,
                ),
            )
            row = conn.execute("SELECT * FROM relays WHERE id = ?", (rid,)).fetchone()
        return self._row_to_relay(row)

    def cancel_relay(self, relay_id: str | None = None, *, sender_id: str | None = None) -> dict[str, Any] | None:
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if relay_id:
                    row = conn.execute("SELECT * FROM relays WHERE id = ?", (relay_id.strip(),)).fetchone()
                elif sender_id:
                    row = conn.execute(
                        "SELECT * FROM relays WHERE status='pending' AND sender_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (sender_id.strip(),),
                    ).fetchone()
                    if row is None:
                        row = conn.execute(
                            "SELECT * FROM relays WHERE status='pending' ORDER BY created_at DESC, rowid DESC LIMIT 1"
                        ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM relays WHERE status='pending' ORDER BY created_at DESC, rowid DESC LIMIT 1"
                    ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                if row["status"] != "pending":
                    conn.execute("COMMIT")
                    return self._row_to_relay(row)
                conn.execute(
                    "UPDATE relays SET status='cancelled', detail='已取消发送', updated_at=? WHERE id=? AND status='pending'",
                    (now, row["id"]),
                )
                updated = conn.execute("SELECT * FROM relays WHERE id = ?", (row["id"],)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_relay(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def claim_ready_relays(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Atomically claim `pending` relays whose `send_after <= now`."""
        current = now or local_now()
        current_epoch = to_utc_epoch(current)
        now_iso = format_iso(current)
        claimed: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Expire unanswered requests even when the room worker is down.
                # A crashed playback has unknown progress and must not be replayed.
                conn.execute(
                    """UPDATE relays SET status='failed', detail='客厅播放确认超时', updated_at=?
                       WHERE (status='queued_room' AND datetime(updated_at) <= datetime(?))
                          OR (status='playing_room' AND datetime(updated_at) <= datetime(?))
                          OR (channel='room' AND status IN ('pending','dispatching')
                              AND datetime(send_after) <= datetime(?))""",
                    (now_iso, format_iso(current - timedelta(seconds=ROOM_QUEUE_TTL_S)),
                     format_iso(current - timedelta(minutes=5)),
                     format_iso(current - timedelta(seconds=ROOM_QUEUE_TTL_S))),
                )
                rows = conn.execute(
                    "SELECT * FROM relays WHERE status='pending' ORDER BY send_after ASC, created_at ASC"
                ).fetchall()
                for row in rows:
                    send_dt = parse_iso(row["send_after"])
                    if send_dt is None or to_utc_epoch(send_dt) > current_epoch:
                        continue
                    cur = conn.execute(
                        "UPDATE relays SET status='dispatching', updated_at=? WHERE id=? AND status='pending'",
                        (now_iso, row["id"]),
                    )
                    if cur.rowcount == 1:
                        updated = conn.execute("SELECT * FROM relays WHERE id=?", (row["id"],)).fetchone()
                        claimed.append(self._row_to_relay(updated))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return claimed

    def claim_room_relay(self, now: datetime) -> dict[str, Any] | None:
        """Reserve one queued relay for the idle player, without locking during TTS."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM relays WHERE status='queued_room' ORDER BY updated_at, rowid LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            # The player can come back before the dispatcher's first sweep.
            queued = parse_iso(row["updated_at"])
            if queued is None or (now - queued).total_seconds() >= ROOM_QUEUE_TTL_S:
                conn.execute(
                    "UPDATE relays SET status='failed', detail='等待客厅播放超时', updated_at=? "
                    "WHERE id=? AND status='queued_room'", (format_iso(now), row["id"]),
                )
                return None
            claimed = conn.execute(
                "UPDATE relays SET status='playing_room', detail='客厅正在播放', updated_at=? "
                "WHERE id=? AND status='queued_room'",
                (format_iso(now), row["id"]),
            )
        return self._row_to_relay(row) if claimed.rowcount else None

    def update_relay_delivery(
        self,
        relay_id: str,
        status: str,
        *,
        notice_file: str | None = None,
        expected_status: str | None = None,
        detail: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        now_iso = format_iso(now or local_now())
        with self._connect() as conn:
            row = conn.execute(
                """UPDATE relays SET status=?, notice_file=COALESCE(?, notice_file), detail=?, updated_at=?
                   WHERE id=? AND (? IS NULL OR status=?) RETURNING *""",
                (status, notice_file, detail, now_iso, relay_id, expected_status, expected_status),
            ).fetchone()
        return self._row_to_relay(row) if row else None

    def get_relay(self, relay_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM relays WHERE id=?", (relay_id,)).fetchone()
        return self._row_to_relay(row) if row else None

    def list_queued_weixin_relays(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM relays WHERE status='queued_weixin' ORDER BY updated_at ASC").fetchall()
        return [self._row_to_relay(r) for r in rows]

    def list_recent_relays(self, limit: int = 10) -> list[dict[str, Any]]:
        bounded = max(1, min(50, int(limit)))
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM relays ORDER BY created_at DESC, rowid DESC LIMIT ?", (bounded,)).fetchall()
        return [self._row_to_relay(r) for r in rows]

    # ------------------------------------------------------------------
    # 6. Living-Room Announcement Queue (fallback & direct room broadcasts)
    # ------------------------------------------------------------------
    def enqueue_room_announcement(self, text: str, *, kind: str = "relay", source_id: str = "") -> dict[str, Any]:
        aid = f"rm_{secrets.token_hex(4)}"
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO room_announcements(id, kind, text, source_id, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (aid, kind, text.strip(), source_id, now),
            )
            row = conn.execute("SELECT * FROM room_announcements WHERE id=?", (aid,)).fetchone()
        return dict(row)

    def pop_room_announcements(self) -> list[dict[str, Any]]:
        """Atomically fetch and mark pending room announcements as spoken."""
        now = format_iso(local_now())
        items: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT * FROM room_announcements WHERE status='pending' ORDER BY created_at ASC"
                ).fetchall()
                for row in rows:
                    cur = conn.execute(
                        "UPDATE room_announcements SET status='spoken', spoken_at=? WHERE id=? AND status='pending'",
                        (now, row["id"]),
                    )
                    if cur.rowcount == 1:
                        items.append(dict(row))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return items

    def list_room_announcements(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM room_announcements WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM room_announcements ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 7. School Timetable & Extracurricular Daily Reminders
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_hhmm(value: str) -> str:
        text = str(value or "").strip()
        m = _HHMM_RE.match(text)
        if not m:
            raise ValueError(f"时间格式无效（请使用 HH:MM，例如 07:40）：{value}")
        hour, minute = int(m.group(1)), int(m.group(2))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"时间超出范围（00:00–23:59）：{value}")
        return f"{hour:02d}:{minute:02d}"

    def _resolve_course_member_id(self, member: str | None) -> tuple[str, str]:
        """Resolve an optional member ref into `(member_id, display_name)`."""
        if member and str(member).strip():
            raw = str(member).strip()
            resolved = self.resolve_member(raw)
            if resolved:
                return resolved["id"], resolved["name"]
            return _normalize_key(raw).replace(" ", "_"), raw

        settings = self.get_timetable_settings()
        default_id = settings.get("default_member_id") or ""
        if default_id:
            resolved = self.resolve_member(default_id)
            if resolved:
                return resolved["id"], resolved["name"]
            return default_id, default_id

        members = self.list_members()
        for m in members:
            if m["role"] == "child":
                return m["id"], m["name"]
        if members:
            return members[0]["id"], members[0]["name"]
        return "child", "孩子"

    def _row_to_course(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "member_id": row["member_id"],
            "weekday": row["weekday"],
            "weekday_zh": WEEKDAY_NAMES_ZH.get(row["weekday"], str(row["weekday"])),
            "category": row["category"],
            "name": row["name"],
            "time_slot": row["time_slot"],
            "sort_order": row["sort_order"],
            "reminder_note": row["reminder_note"],
            "location": row["location"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _row_to_break(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "member_id": row["member_id"],
            "title": row["title"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "pause_school": bool(row["pause_school"]),
            "pause_extracurricular": bool(row["pause_extracurricular"]),
            "source": row["source"],
            "schedule_id": row["schedule_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _row_to_override(self, row: sqlite3.Row) -> dict[str, Any]:
        uw = row["use_weekday"]
        return {
            "id": row["id"],
            "member_id": row["member_id"],
            "target_date": row["target_date"],
            "kind": row["kind"],
            "source": row["source"],
            "schedule_id": row["schedule_id"],
            "extra_note": row["extra_note"],
            "use_weekday": uw,
            "use_weekday_zh": WEEKDAY_NAMES_ZH.get(uw, "") if isinstance(uw, int) else "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_timetable_settings(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM household_state WHERE key LIKE 'timetable_%'"
            ).fetchall()
        raw = {r["key"]: r["value"] for r in rows}
        return {
            "enabled": raw.get("timetable_enabled", "1") == "1",
            "paused": raw.get("timetable_paused", "0") == "1",
            "weekday_time": raw.get("timetable_weekday_time", "07:40") or "07:40",
            "weekend_time": raw.get("timetable_weekend_time", "08:30") or "08:30",
            "default_member_id": raw.get("timetable_default_member_id", ""),
            "last_announced_date": raw.get("timetable_last_announced_date", ""),
            "last_announced_text": raw.get("timetable_last_announced_text", ""),
        }

    def update_timetable_settings(
        self,
        *,
        enabled: bool | None = None,
        paused: bool | None = None,
        weekday_time: str | None = None,
        weekend_time: str | None = None,
        default_member: str | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, str] = {}
        if enabled is not None:
            updates["timetable_enabled"] = "1" if bool(enabled) else "0"
        if paused is not None:
            updates["timetable_paused"] = "1" if bool(paused) else "0"
        if weekday_time is not None:
            updates["timetable_weekday_time"] = self._validate_hhmm(weekday_time)
        if weekend_time is not None:
            updates["timetable_weekend_time"] = self._validate_hhmm(weekend_time)
        if default_member is not None:
            clean = str(default_member).strip()
            if not clean:
                updates["timetable_default_member_id"] = ""
            else:
                resolved = self.resolve_member(clean)
                updates["timetable_default_member_id"] = resolved["id"] if resolved else _normalize_key(clean).replace(" ", "_")
        for k, v in updates.items():
            self.set_state_value(k, v)
        return self.get_timetable_settings()

    def save_courses(
        self,
        entries: list[dict[str, Any]],
        *,
        member: str | None = None,
        replace_scope: str = "none",
    ) -> list[dict[str, Any]]:
        """Atomically insert or update one or more school/extracurricular courses."""
        if replace_scope not in ("none", "school", "extracurricular", "all"):
            raise ValueError("replace_scope 必须为 none / school / extracurricular / all 之一")
        if not isinstance(entries, list):
            raise ValueError("entries 必须是课程列表")
        if not entries and replace_scope == "none":
            raise ValueError("请至少提供一门课程")

        member_id, _ = self._resolve_course_member_id(member)
        now = format_iso(local_now())

        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(entries):
            if not isinstance(raw, dict):
                raise ValueError("每条课程必须为对象")
            wd = parse_weekday(raw["weekday"])
            cat = str(raw.get("category") or "school").strip().lower()
            if cat in ("校内", "校内课", "校内课程", "学校", "学科"):
                cat = "school"
            elif cat in ("兴趣班", "课外", "课外班", "特长班", "社团", "after_school", "extra"):
                cat = "extracurricular"
            if cat not in VALID_COURSE_CATEGORIES:
                raise ValueError(f"category 必须为 school 或 extracurricular，收到：{raw.get('category')}")
            cname = str(raw.get("name") or "").strip()
            if not cname:
                raise ValueError("课程名称 name 不能为空")
            time_slot = str(raw.get("time_slot") or "").strip()
            reminder_note = str(raw.get("reminder_note") or "").strip()
            location = str(raw.get("location") or "").strip()
            enabled = 1 if bool(raw.get("enabled", True)) else 0
            raw_order = raw.get("sort_order")
            sort_order = int(raw_order) if isinstance(raw_order, int) else (idx + 1)
            cid = raw.get("course_id") if raw.get("course_id") is not None else raw.get("id")
            course_id = int(cid) if cid is not None and str(cid).strip() != "" else None
            normalized.append({
                "course_id": course_id,
                "weekday": wd,
                "category": cat,
                "name": cname,
                "time_slot": time_slot,
                "sort_order": sort_order,
                "reminder_note": reminder_note,
                "location": location,
                "enabled": enabled,
                "has_time_slot": "time_slot" in raw,
                "has_reminder_note": "reminder_note" in raw,
                "has_location": "location" in raw,
                "has_sort_order": "sort_order" in raw,
            })

        saved: list[dict[str, Any]] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if replace_scope == "all":
                    conn.execute("DELETE FROM course_entries WHERE member_id = ?", (member_id,))
                elif replace_scope in ("school", "extracurricular"):
                    conn.execute(
                        "DELETE FROM course_entries WHERE member_id = ? AND category = ?",
                        (member_id, replace_scope),
                    )

                for item in normalized:
                    row = None
                    if item["course_id"] is not None:
                        existing = conn.execute(
                            "SELECT * FROM course_entries WHERE id = ?",
                            (item["course_id"],),
                        ).fetchone()
                        if existing is None:
                            raise ValueError(f"找不到编号 #{item['course_id']} 的课程")
                        conn.execute(
                            """
                            UPDATE course_entries
                            SET member_id=?, weekday=?, category=?, name=?, time_slot=?,
                                sort_order=?, reminder_note=?, location=?, enabled=?, updated_at=?
                            WHERE id=?
                            """,
                            (
                                member_id,
                                item["weekday"],
                                item["category"],
                                item["name"],
                                item["time_slot"],
                                item["sort_order"],
                                item["reminder_note"],
                                item["location"],
                                item["enabled"],
                                now,
                                item["course_id"],
                            ),
                        )
                        row = conn.execute("SELECT * FROM course_entries WHERE id = ?", (item["course_id"],)).fetchone()
                    else:
                        matched = None
                        if replace_scope == "none":
                            candidates = conn.execute(
                                """
                                SELECT * FROM course_entries
                                WHERE member_id=? AND weekday=? AND category=?
                                ORDER BY sort_order ASC, id ASC
                                """,
                                (member_id, item["weekday"], item["category"]),
                            ).fetchall()
                            name_key = _normalize_key(item["name"])
                            same_name = [c for c in candidates if _normalize_key(c["name"]) == name_key]
                            if item["time_slot"]:
                                matched = next(
                                    (c for c in same_name if _normalize_key(c["time_slot"]) == _normalize_key(item["time_slot"])),
                                    None,
                                )
                            elif len(same_name) == 1:
                                matched = same_name[0]
                        if matched is not None:
                            new_time = item["time_slot"] if item["has_time_slot"] else matched["time_slot"]
                            new_note = item["reminder_note"] if item["has_reminder_note"] else matched["reminder_note"]
                            new_loc = item["location"] if item["has_location"] else matched["location"]
                            new_order = item["sort_order"] if item["has_sort_order"] else matched["sort_order"]
                            conn.execute(
                                """
                                UPDATE course_entries
                                SET name=?, time_slot=?, sort_order=?, reminder_note=?, location=?, enabled=?, updated_at=?
                                WHERE id=?
                                """,
                                (item["name"], new_time, new_order, new_note, new_loc, item["enabled"], now, matched["id"]),
                            )
                            row = conn.execute("SELECT * FROM course_entries WHERE id = ?", (matched["id"],)).fetchone()
                        else:
                            cur = conn.execute(
                                """
                                INSERT INTO course_entries(
                                    member_id, weekday, category, name, time_slot, sort_order,
                                    reminder_note, location, enabled, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    member_id,
                                    item["weekday"],
                                    item["category"],
                                    item["name"],
                                    item["time_slot"],
                                    item["sort_order"],
                                    item["reminder_note"],
                                    item["location"],
                                    item["enabled"],
                                    now,
                                    now,
                                ),
                            )
                            row = conn.execute("SELECT * FROM course_entries WHERE id = ?", (cur.lastrowid,)).fetchone()
                    if row is not None:
                        saved.append(self._row_to_course(row))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return saved

    def list_courses(
        self,
        *,
        member: str | None = None,
        category: str | None = None,
        weekday: int | str | None = None,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if member and str(member).strip():
            mid, _ = self._resolve_course_member_id(member)
            clauses.append("member_id = ?")
            params.append(mid)
        if category and category != "all":
            if category not in VALID_COURSE_CATEGORIES:
                raise ValueError("category 必须为 school / extracurricular / all")
            clauses.append("category = ?")
            params.append(category)
        if weekday is not None and str(weekday).strip() != "":
            clauses.append("weekday = ?")
            params.append(parse_weekday(weekday))
        if not include_disabled:
            clauses.append("enabled = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM course_entries{where} ORDER BY member_id ASC, weekday ASC, category DESC, sort_order ASC, time_slot ASC, id ASC",
                params,
            ).fetchall()
        return [self._row_to_course(r) for r in rows]

    def delete_course(
        self,
        *,
        course_id: int | None = None,
        member: str | None = None,
        weekday: int | str | None = None,
        name: str | None = None,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if course_id is not None:
                row = conn.execute("SELECT * FROM course_entries WHERE id = ?", (int(course_id),)).fetchone()
                if row is None:
                    return []
                conn.execute("DELETE FROM course_entries WHERE id = ?", (int(course_id),))
                return [self._row_to_course(row)]

            if not name or not str(name).strip():
                raise ValueError("删除课程请提供 course_id 或课程名称 name")
            clauses = ["1=1"]
            params: list[Any] = []
            if member and str(member).strip():
                mid, _ = self._resolve_course_member_id(member)
                clauses.append("member_id = ?")
                params.append(mid)
            if weekday is not None and str(weekday).strip() != "":
                clauses.append("weekday = ?")
                params.append(parse_weekday(weekday))
            if category and category != "all":
                clauses.append("category = ?")
                params.append(category)
            rows = conn.execute(
                f"SELECT * FROM course_entries WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            key = _normalize_key(str(name))
            matched = [r for r in rows if _normalize_key(r["name"]) == key]
            if not matched:
                return []
            for r in matched:
                conn.execute("DELETE FROM course_entries WHERE id = ?", (r["id"],))
            return [self._row_to_course(r) for r in matched]

    def add_course_break(
        self,
        title: str,
        start_date: str | date,
        end_date: str | date,
        *,
        member: str | None = None,
        pause_school: bool = True,
        pause_extracurricular: bool = False,
    ) -> dict[str, Any]:
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("假期名称 title 不能为空")
        sd = parse_date_input(start_date)
        ed = parse_date_input(end_date)
        if ed < sd:
            raise ValueError("结束日期不能早于开始日期")
        member_id = ""
        if member and str(member).strip() and str(member).strip() not in ("all", "全家"):
            member_id, _ = self._resolve_course_member_id(member)
        now = format_iso(local_now())
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO course_breaks(
                    member_id, title, start_date, end_date,
                    pause_school, pause_extracurricular, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    member_id,
                    clean_title,
                    sd.isoformat(),
                    ed.isoformat(),
                    1 if pause_school else 0,
                    1 if pause_extracurricular else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM course_breaks WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_break(row)

    def list_course_breaks(self, *, member: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if member and str(member).strip():
                mid, _ = self._resolve_course_member_id(member)
                rows = conn.execute(
                    f"SELECT * FROM ({EFFECTIVE_BREAKS}) WHERE member_id IN ('', ?) ORDER BY start_date ASC, id ASC",
                    (mid,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"{EFFECTIVE_BREAKS} ORDER BY start_date ASC, id ASC"
                ).fetchall()
        return [self._row_to_break(r) for r in rows]

    def delete_course_break(self, break_id: int) -> bool:
        return self._delete_course_exception("course_breaks", break_id)

    def _delete_course_exception(self, table: str, item_id: int) -> bool:
        if table not in ("course_breaks", "course_day_overrides"):
            raise ValueError("未知课表调整")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (int(item_id),)).fetchone()
            if not row:
                return False
            if row["source"] == "school_notice":
                event = conn.execute("SELECT * FROM schedules WHERE id=? AND source='school_notice'",
                                     (row["schedule_id"],)).fetchone()
                if event:
                    change_school_status(conn, event, "delete", format_iso(local_now()))
                    conn.execute("DELETE FROM schedules WHERE id=?", (event["id"],))
                    return True
            conn.execute(f"DELETE FROM {table} WHERE id=?", (row["id"],))
        return True

    def resume_course_break(self, break_id: int, resume_date: str) -> dict[str, Any]:
        if type(break_id) is not int or not 0 < break_id < 2**63:
            raise ValueError("请指定假期编号")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(f"SELECT * FROM ({EFFECTIVE_BREAKS}) WHERE id=?", (break_id,)).fetchone()
            if not row or row["end_date"] or row["source"] != "school_notice":
                raise ValueError("请指定结束日期待定的学校假期")
            # A later notice can move this return using the same calendar key.
            apply_school_changes(
                conn, expand_school_changes([{"kind": "return", "date": resume_date, "title": "正式复课"}]),
                row["member_id"], "家人", local_now(), resume_id=break_id,
            )
            return self._row_to_break(conn.execute("SELECT * FROM course_breaks WHERE id=?", (break_id,)).fetchone())

    def upsert_course_day_override(
        self,
        target_date: str | date,
        *,
        kind: str = "note",
        extra_note: str = "",
        use_weekday: int | str | None = None,
        member: str | None = None,
        today: date | None = None,
    ) -> dict[str, Any]:
        if kind not in VALID_OVERRIDE_KINDS:
            raise ValueError(f"kind 必须为 {sorted(VALID_OVERRIDE_KINDS)} 之一")
        d = parse_date_input(target_date, today=today)
        clean_note = str(extra_note or "").strip()
        uw: int | None = None
        if kind == "use_weekday":
            if use_weekday is None or str(use_weekday).strip() == "":
                raise ValueError("kind=use_weekday 时必须指定 use_weekday（如 周三 或 3）")
            uw = parse_weekday(use_weekday)
        elif use_weekday is not None and str(use_weekday).strip() != "":
            uw = parse_weekday(use_weekday)
        if kind == "note" and not clean_note:
            raise ValueError("单日特别提醒 extra_note 不能为空")

        member_id = ""
        if member and str(member).strip() and str(member).strip() not in ("all", "全家"):
            member_id, _ = self._resolve_course_member_id(member)
        now = format_iso(local_now())
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO course_day_overrides(
                    member_id, target_date, kind, extra_note, use_weekday, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (member_id, d.isoformat(), kind, clean_note, uw, now, now),
            )
            row = conn.execute("SELECT * FROM course_day_overrides WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_override(row)

    def list_course_day_overrides(
        self,
        *,
        from_date: str | date | None = None,
        to_date: str | date | None = None,
        member: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = [
            "(schedule_id IS NULL OR schedule_id IN "
            f"(SELECT id FROM schedules WHERE status='active' AND id NOT IN ({SUPPRESSED_PICKUPS})))"
        ]
        params: list[Any] = []
        if from_date is not None:
            clauses.append("target_date >= ?")
            params.append(parse_date_input(from_date).isoformat())
        if to_date is not None:
            clauses.append("target_date <= ?")
            params.append(parse_date_input(to_date).isoformat())
        if member and str(member).strip():
            mid, _ = self._resolve_course_member_id(member)
            clauses.append("member_id IN ('', ?)")
            params.append(mid)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM course_day_overrides{where} ORDER BY target_date ASC, "
                "(SELECT due_at FROM schedules WHERE id=course_day_overrides.schedule_id), id ASC",
                params,
            ).fetchall()
        return [self._row_to_override(r) for r in rows]

    def delete_course_day_override(self, override_id: int) -> bool:
        return self._delete_course_exception("course_day_overrides", override_id)

    def _display_member_name(self, member_id: str) -> str:
        resolved = self.resolve_member(member_id)
        return resolved["name"] if resolved else member_id

    @staticmethod
    def _format_extra_item(course: dict[str, Any]) -> str:
        parts: list[str] = []
        if course.get("time_slot"):
            parts.append(course["time_slot"])
        if course.get("location"):
            parts.append(course["location"])
        if parts:
            return f"{course['name']}（{'，'.join(parts)}）"
        return course["name"]

    def resolve_daily_courses(
        self,
        target_date: str | date | datetime | None = None,
        *,
        member: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Deterministically evaluate courses, holiday/break rules, and morning speech for a date."""
        current = now or local_now()
        d = parse_date_input(target_date, today=current.date())
        iso = d.isoformat()
        cal = classify_cn_day(d)
        settings = self.get_timetable_settings()

        all_courses = self.list_courses(include_disabled=False)
        active_breaks = [
            b for b in self.list_course_breaks()
            if b["start_date"] <= iso and (not b["end_date"] or iso <= b["end_date"])
        ]
        day_overrides = self.list_course_day_overrides(from_date=iso, to_date=iso)

        # A timetable imported before any member existed uses the placeholder
        # "child". Resolve it for this plan only, never rewrite the original.
        if any(c["member_id"] == "child" for c in all_courses):
            members = self.list_members()
            children = [m["id"] for m in members if m["role"] == "child"]
            if len(children) == 1 and not any(m["id"] == "child" for m in members):
                for entry in all_courses + day_overrides + active_breaks:
                    if entry["member_id"] == "child":
                        entry["member_id"] = children[0]

        if member and str(member).strip():
            mid, _ = self._resolve_course_member_id(member)
            target_member_ids = [mid]
        else:
            seen_ids: list[str] = []
            for c in all_courses:
                if c["member_id"] not in seen_ids:
                    seen_ids.append(c["member_id"])
            for entry in day_overrides + active_breaks:
                if entry["member_id"] and entry["member_id"] not in seen_ids:
                    seen_ids.append(entry["member_id"])
            if not seen_ids:
                default_mid, _ = self._resolve_course_member_id(None)
                seen_ids = [default_mid]
            target_member_ids = seen_ids

        member_plans: list[dict[str, Any]] = []
        uses_weekday_time = False
        spoken_segments: list[str] = []

        for mid in target_member_ids:
            mname = self._display_member_name(mid)
            m_courses = [c for c in all_courses if c["member_id"] == mid]
            has_any_school = any(c["category"] == "school" for c in m_courses)
            m_breaks = [b for b in active_breaks if b["member_id"] in ("", mid)]
            m_overrides = [ov for ov in day_overrides if ov["member_id"] in ("", mid)]

            skip_all = any(ov["kind"] == "skip_all" for ov in m_overrides)
            skip_school = skip_all or any(ov["kind"] == "skip_school" for ov in m_overrides)
            skip_extra = skip_all or any(ov["kind"] == "skip_extracurricular" for ov in m_overrides)
            mapped_weekday: int | None = None
            for ov in m_overrides:
                if isinstance(ov.get("use_weekday"), int):
                    mapped_weekday = ov["use_weekday"]

            school_pause_reason = ""
            extra_pause_reason = ""
            adjusted_unmapped = False
            school_active = False
            extra_active = False

            if skip_all:
                school_pause_reason = "当日已设置跳过提醒"
                extra_pause_reason = "当日已设置跳过提醒"
            else:
                # 1. School courses
                if skip_school:
                    school_pause_reason = "当日已设置暂停校内课"
                elif any(b["pause_school"] for b in m_breaks):
                    titles = "、".join(b["title"] for b in m_breaks if b["pause_school"])
                    school_pause_reason = f"假期暂停（{titles}）"
                elif cal.kind == "statutory_holiday":
                    school_pause_reason = f"法定节假日（{cal.holiday_name}）"
                elif cal.kind == "weekend":
                    school_pause_reason = "周末休息"
                elif cal.kind == "adjusted_workday":
                    if mapped_weekday is not None:
                        school_active = True
                    elif has_any_school:
                        adjusted_unmapped = True
                    else:
                        school_pause_reason = "尚未录入校内课程"
                else:
                    school_active = True

                # 2. Extracurricular courses (continue on weekends/holidays/breaks unless paused)
                if skip_extra:
                    extra_pause_reason = "当日已设置暂停兴趣班"
                elif any(b["pause_extracurricular"] for b in m_breaks):
                    titles = "、".join(b["title"] for b in m_breaks if b["pause_extracurricular"])
                    extra_pause_reason = f"假期暂停（{titles}）"
                else:
                    extra_active = True

            effective_school_wd = mapped_weekday if mapped_weekday is not None else cal.weekday
            school_courses = (
                [c for c in m_courses if c["category"] == "school" and c["weekday"] == effective_school_wd]
                if school_active
                else []
            )
            extra_courses = (
                [c for c in m_courses if c["category"] == "extracurricular" and c["weekday"] == cal.weekday]
                if extra_active
                else []
            )

            special_notes: list[str] = []
            seen_notes: set[str] = set()
            for c in school_courses + extra_courses:
                note = c["reminder_note"].strip()
                if note:
                    line = f"{c['name']}{note}" if note.startswith("：") else f"{c['name']}：{note}"
                    if line not in seen_notes:
                        seen_notes.add(line)
                        special_notes.append(line)
            if not skip_all:
                for ov in m_overrides:
                    note = ov["extra_note"].strip()
                    if ov["source"] == "school_notice" and note:
                        # An assembly can replace regular classes even on a Sunday.
                        uses_weekday_time = True
                    if note and note not in seen_notes:
                        seen_notes.add(note)
                        special_notes.append(note)

            if cal.is_school_day and (school_courses or adjusted_unmapped):
                uses_weekday_time = True

            # Assemble crisp spoken segment for this member
            seg_parts: list[str] = []
            if adjusted_unmapped:
                seg_parts.append(f"今天是法定调休上课日，请按学校通知帮{mname}准备课本")
            elif school_courses:
                unique_names: list[str] = []
                for c in school_courses:
                    if c["name"] not in unique_names:
                        unique_names.append(c["name"])
                school_str = "、".join(unique_names)
                if cal.kind == "adjusted_workday" and mapped_weekday is not None:
                    seg_parts.append(
                        f"今天是法定调休上课日，按{WEEKDAY_NAMES_ZH[mapped_weekday]}课表，{mname}校内课有{school_str}"
                    )
                elif mapped_weekday is not None and mapped_weekday != cal.weekday:
                    seg_parts.append(
                        f"今天按{WEEKDAY_NAMES_ZH[mapped_weekday]}课表，{mname}校内课有{school_str}"
                    )
                else:
                    seg_parts.append(f"{mname}校内课有{school_str}")

            if extra_courses:
                extra_str = "、".join(self._format_extra_item(c) for c in extra_courses)
                if school_courses:
                    seg_parts.append(f"放学后有{extra_str}")
                elif adjusted_unmapped:
                    seg_parts.append(f"另外有兴趣班：{extra_str}")
                else:
                    seg_parts.append(f"{mname}有兴趣班：{extra_str}")

            if special_notes:
                if not seg_parts:
                    seg_parts.append(f"{mname}特别提醒：{'，'.join(special_notes)}")
                else:
                    seg_parts.append(f"特别提醒：{'，'.join(special_notes)}")

            if seg_parts:
                spoken_segments.append("。".join(seg_parts) + "。")

            member_plans.append({
                "member_id": mid,
                "member_name": mname,
                "school_active": school_active,
                "extracurricular_active": extra_active,
                "school_pause_reason": school_pause_reason,
                "extracurricular_pause_reason": extra_pause_reason,
                "adjusted_workday_unmapped": adjusted_unmapped,
                "mapped_weekday": mapped_weekday,
                "mapped_weekday_zh": WEEKDAY_NAMES_ZH.get(mapped_weekday, "") if mapped_weekday else "",
                "active_breaks": m_breaks,
                "day_overrides": m_overrides,
                "school_courses": school_courses,
                "extracurricular_courses": extra_courses,
                "special_notes": special_notes,
            })

        broadcast_time = settings["weekday_time"] if uses_weekday_time else settings["weekend_time"]
        announcement_text = f"早上好，今天{cal.weekday_zh}，{''.join(spoken_segments)}" if spoken_segments else ""

        blocked_reason = ""
        if not settings["enabled"]:
            blocked_reason = "课表每日播报开关已关闭"
        elif settings["paused"]:
            blocked_reason = "课表提醒已手动暂停"
        elif not announcement_text:
            if cal.kind == "statutory_holiday":
                blocked_reason = f"今天是{cal.holiday_name}假期，无课表提醒"
            elif cal.kind == "weekend":
                blocked_reason = "今天是周末，暂无兴趣班或特别提醒"
            else:
                blocked_reason = "今日暂无需要播报的课程或提醒"

        should_announce = bool(announcement_text and not blocked_reason)

        return {
            "date": iso,
            "calendar": cal.to_dict(),
            "settings": settings,
            "broadcast_time": broadcast_time,
            "should_announce": should_announce,
            "blocked_reason": blocked_reason,
            "announcement_text": announcement_text,
            "spoken_segments": spoken_segments,
            "member_plans": member_plans,
        }

    def claim_daily_timetable_broadcast(
        self,
        now: datetime | None = None,
        *,
        window_minutes: int = 15,
    ) -> dict[str, Any] | None:
        """Atomically claim today's morning living-room timetable broadcast when due."""
        current = now or local_now()
        today_iso = current.date().isoformat()
        state = self.get_state()
        if state["guest_mode"] or is_in_quiet_hours(current, state["quiet_hours_start"], state["quiet_hours_end"]):
            return None

        settings = self.get_timetable_settings()
        if not settings["enabled"] or settings["paused"]:
            return None
        if settings["last_announced_date"] == today_iso:
            return None

        plan = self.resolve_daily_courses(today_iso, now=current)
        if not plan["should_announce"] or not plan["announcement_text"]:
            return None

        hh, mm = (int(x) for x in plan["broadcast_time"].split(":", 1))
        scheduled = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
        window_end = scheduled + timedelta(minutes=max(1, int(window_minutes)))
        if not (scheduled <= current <= window_end):
            return None

        now_iso = format_iso(current)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT value FROM household_state WHERE key='timetable_last_announced_date'"
                ).fetchone()
                if row is not None and row["value"] == today_iso:
                    conn.execute("COMMIT")
                    return None
                for k, v in (
                    ("timetable_last_announced_date", today_iso),
                    ("timetable_last_announced_text", plan["announcement_text"]),
                ):
                    conn.execute(
                        """
                        INSERT INTO household_state(key, value, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, v, now_iso),
                    )
                aid = f"rm_{secrets.token_hex(4)}"
                conn.execute(
                    """
                    INSERT INTO room_announcements(id, kind, text, source_id, status, created_at)
                    VALUES (?, 'timetable', ?, ?, 'pending', ?)
                    """,
                    (aid, plan["announcement_text"], today_iso, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return plan

    # ------------------------------------------------------------------
    # 8. Family Morning Briefing & Bedtime Light Summary
    # ------------------------------------------------------------------
    def get_briefing_settings(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM household_state WHERE key LIKE 'briefing_%'"
            ).fetchall()
        raw = {r["key"]: r["value"] for r in rows}
        target_raw = raw.get("briefing_bedtime_target_members", "").strip()
        targets = [t.strip() for t in target_raw.split(",") if t.strip()] if target_raw else []
        return {
            "city": raw.get("briefing_city", DEFAULT_CITY) or DEFAULT_CITY,
            "morning_enabled": raw.get("briefing_morning_enabled", "1") == "1",
            "morning_include_weather": raw.get("briefing_morning_include_weather", "1") == "1",
            "morning_include_courses": raw.get("briefing_morning_include_courses", "1") == "1",
            "morning_include_schedules": raw.get("briefing_morning_include_schedules", "1") == "1",
            "morning_include_lists": raw.get("briefing_morning_include_lists", "0") == "1",
            "morning_every_day": raw.get("briefing_morning_every_day", "0") == "1",
            "morning_last_sent_date": raw.get("briefing_morning_last_sent_date", ""),
            "morning_last_sent_text": raw.get("briefing_morning_last_sent_text", ""),
            "bedtime_enabled": raw.get("briefing_bedtime_enabled", "1") == "1",
            "bedtime_time": raw.get("briefing_bedtime_time", "21:00") or "21:00",
            "bedtime_include_courses": raw.get("briefing_bedtime_include_courses", "1") == "1",
            "bedtime_include_schedules": raw.get("briefing_bedtime_include_schedules", "1") == "1",
            "bedtime_include_lists": raw.get("briefing_bedtime_include_lists", "1") == "1",
            "bedtime_include_weather": raw.get("briefing_bedtime_include_weather", "1") == "1",
            "bedtime_only_incremental": raw.get("briefing_bedtime_only_incremental", "1") == "1",
            "bedtime_target_members": targets,
            "bedtime_last_sent_date": raw.get("briefing_bedtime_last_sent_date", ""),
            "bedtime_last_sent_text": raw.get("briefing_bedtime_last_sent_text", ""),
        }

    def update_briefing_settings(
        self,
        *,
        city: str | None = None,
        morning_enabled: bool | None = None,
        morning_include_weather: bool | None = None,
        morning_include_courses: bool | None = None,
        morning_include_schedules: bool | None = None,
        morning_include_lists: bool | None = None,
        morning_every_day: bool | None = None,
        bedtime_enabled: bool | None = None,
        bedtime_time: str | None = None,
        bedtime_include_courses: bool | None = None,
        bedtime_include_schedules: bool | None = None,
        bedtime_include_lists: bool | None = None,
        bedtime_include_weather: bool | None = None,
        bedtime_only_incremental: bool | None = None,
        bedtime_target_members: list[str] | str | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, str] = {}
        if city is not None:
            clean_city = str(city).strip()
            if not clean_city or len(clean_city) > 40:
                raise ValueError("城市名称需为 1–40 个字符")
            updates["briefing_city"] = clean_city
        bool_fields = (
            ("briefing_morning_enabled", morning_enabled),
            ("briefing_morning_include_weather", morning_include_weather),
            ("briefing_morning_include_courses", morning_include_courses),
            ("briefing_morning_include_schedules", morning_include_schedules),
            ("briefing_morning_include_lists", morning_include_lists),
            ("briefing_morning_every_day", morning_every_day),
            ("briefing_bedtime_enabled", bedtime_enabled),
            ("briefing_bedtime_include_courses", bedtime_include_courses),
            ("briefing_bedtime_include_schedules", bedtime_include_schedules),
            ("briefing_bedtime_include_lists", bedtime_include_lists),
            ("briefing_bedtime_include_weather", bedtime_include_weather),
            ("briefing_bedtime_only_incremental", bedtime_only_incremental),
        )
        for key, val in bool_fields:
            if val is not None:
                updates[key] = "1" if bool(val) else "0"
        if bedtime_time is not None:
            updates["briefing_bedtime_time"] = self._validate_hhmm(bedtime_time)
        if bedtime_target_members is not None:
            if isinstance(bedtime_target_members, str):
                raw_list = [x.strip() for x in bedtime_target_members.replace("，", ",").split(",") if x.strip()]
            elif isinstance(bedtime_target_members, list):
                raw_list = [str(x).strip() for x in bedtime_target_members if str(x).strip()]
            else:
                raise ValueError("bedtime_target_members 必须为成员列表或逗号分隔字符串")
            resolved_ids: list[str] = []
            for item in raw_list:
                m = self.resolve_member(item)
                mid = m["id"] if m else item
                if mid not in resolved_ids:
                    resolved_ids.append(mid)
            updates["briefing_bedtime_target_members"] = ",".join(resolved_ids)
        for k, v in updates.items():
            self.set_state_value(k, v)
        return self.get_briefing_settings()

    @staticmethod
    def _coerce_day_weather(
        weather: DayWeather | WeatherForecast | dict[str, Any] | None,
        target_iso: str,
    ) -> DayWeather | None:
        if weather is None:
            return None
        if isinstance(weather, DayWeather):
            return weather
        if isinstance(weather, WeatherForecast):
            return weather.for_date(target_iso)
        if isinstance(weather, dict):
            try:
                return DayWeather(
                    date=str(weather.get("date") or target_iso),
                    city=str(weather.get("city") or DEFAULT_CITY),
                    weather_code=int(weather.get("weather_code", 0)),
                    condition=str(weather.get("condition") or "多云"),
                    temp_min=float(weather["temp_min"]),
                    temp_max=float(weather["temp_max"]),
                    precip_prob=int(weather.get("precip_prob", 0)),
                    wind_max_kmh=parse_wind_kmh(weather.get("wind_max_kmh")),
                    current_temp=weather.get("current_temp"),
                    current_wind_kmh=parse_wind_kmh(weather.get("current_wind_kmh")),
                )
            except (KeyError, TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _schedule_time_on_date(sched: dict[str, Any], target_date: date) -> str | None:
        """Return 'HH:MM' if active schedule occurs on `target_date`, else None."""
        raw = sched.get("next_notify_at") or sched.get("due_at")
        dt = parse_iso(raw)
        if dt is None:
            return None
        local_dt = dt.astimezone(local_now().tzinfo)
        if local_dt.date() == target_date:
            return local_dt.strftime("%H:%M")

        rec = sched.get("recurrence") or "none"
        if rec in ("none", "custom"):
            return None
        if local_dt.date() > target_date:
            return None

        if rec == "daily":
            return local_dt.strftime("%H:%M")
        if rec == "weekdays":
            return local_dt.strftime("%H:%M") if target_date.weekday() < 5 else None
        if rec == "weekends":
            return local_dt.strftime("%H:%M") if target_date.weekday() >= 5 else None
        if rec == "weekly":
            rule = (sched.get("recurrence_rule") or "").strip()
            days: list[int] = []
            if rule:
                for part in rule.replace("，", ",").split(","):
                    tok = part.strip().upper()
                    if tok in _WEEKDAY_MAP:
                        days.append(_WEEKDAY_MAP[tok])
                    elif part.strip() in _WEEKDAY_MAP:
                        days.append(_WEEKDAY_MAP[part.strip()])
            if not days:
                days = [local_dt.weekday()]
            return local_dt.strftime("%H:%M") if target_date.weekday() in days else None
        if rec == "monthly":
            target_day = local_dt.day
            rule = (sched.get("recurrence_rule") or "").strip().lower()
            if rule.startswith("day="):
                try:
                    target_day = max(1, min(31, int(rule.split("=", 1)[1])))
                except ValueError:
                    pass
            last_day = calendar.monthrange(target_date.year, target_date.month)[1]
            return local_dt.strftime("%H:%M") if target_date.day == min(target_day, last_day) else None
        return None

    def schedules_for_date(self, target_date: str | date | datetime) -> list[dict[str, Any]]:
        """List active household schedules occurring on `target_date`, sorted by clock time."""
        d = parse_date_input(target_date)
        members = {m["id"]: m["name"] for m in self.list_members()}
        matched: list[dict[str, Any]] = []
        for s in self.list_schedules(status="active"):
            hhmm = self._schedule_time_on_date(s, d)
            if hhmm is None:
                continue
            target_name = members.get(s["target_member_id"], s["target_member_id"]) if s["target_member_id"] else "全家"
            matched.append({
                "id": s["id"],
                "title": s["title"],
                "kind": s["kind"],
                "time": hhmm,
                "source": s["source"],
                "all_day": s["source"] == "school_notice" and hhmm == "00:00",
                "target_member_id": s["target_member_id"],
                "target_member_name": target_name,
                "notes": s["notes"],
            })
        matched.sort(key=lambda x: (x["time"], x["id"]))
        return matched

    def _briefing_schedules(self, day: date, plan: dict[str, Any]) -> list[dict[str, Any]]:
        # A school item has two projections. Muting the timetable for one child
        # must not let the same item through the calendar part of a briefing.
        muted = {
            mp["member_id"] for mp in plan["member_plans"]
            if any(ov["kind"] == "skip_all" for ov in mp["day_overrides"])
        }
        return [s for s in self.schedules_for_date(day)
                if s["source"] != "school_notice" or s["target_member_id"] not in muted]

    @staticmethod
    def _briefing_schedule_lines(
        schedules: list[dict[str, Any]], announced_plans: list[dict[str, Any]],
    ) -> tuple[list[str], list[str]]:
        """Render only events not already included in the spoken timetable."""
        covered = {
            (mp["member_id"], ov["schedule_id"])
            for mp in announced_plans for ov in mp["day_overrides"]
            if ov["source"] == "school_notice" and ov["extra_note"].strip() in mp["special_notes"]
        }
        spoken, written = [], []
        for s in schedules:
            if s["source"] == "school_notice" and (s["target_member_id"], s["id"]) in covered:
                continue
            who = s["target_member_name"] if s["target_member_name"] != "全家" else ""
            clock = "" if s["all_day"] else HouseholdStore._spoken_clock_zh(s["time"])
            when = "" if s["all_day"] else f"{s['time']} "
            spoken.append(f"{clock}{who}{s['title']}")
            written.append(f"  · {when}{s['title']}" + (f"（{who}）" if who else ""))
        return spoken, written

    @staticmethod
    def _spoken_clock_zh(hhmm: str) -> str:
        try:
            h, m = (int(x) for x in hhmm.split(":", 1))
        except ValueError:
            return hhmm
        if h < 6:
            period = "凌晨"
        elif h < 9:
            period = "早上"
        elif h < 12:
            period = "上午"
        elif h < 13:
            period = "中午"
        elif h < 18:
            period = "下午"
        else:
            period = "晚上"
        h12 = h % 12 or 12
        return f"{period}{h12}点" if m == 0 else f"{period}{h12}点{m:02d}分"

    def _resolve_bedtime_recipients(self, settings: dict[str, Any]) -> list[dict[str, Any]]:
        members = self.list_members()
        configured = settings.get("bedtime_target_members") or []
        if configured:
            selected: list[dict[str, Any]] = []
            seen: set[str] = set()
            for ref in configured:
                m = self.resolve_member(ref)
                if m and m.get("instance_id") and m["id"] not in seen:
                    seen.add(m["id"])
                    selected.append(m)
            return selected
        parents = [m for m in members if m.get("role") == "parent" and m.get("instance_id")]
        if parents:
            return parents
        return [m for m in members if m.get("instance_id")]

    def resolve_morning_briefing(
        self,
        target_date: str | date | datetime | None = None,
        *,
        weather: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compose unified morning briefing (weather + courses + today's schedules + optional lists)."""
        current = now or local_now()
        d = parse_date_input(target_date, today=current.date())
        iso = d.isoformat()
        cal = classify_cn_day(d)
        settings = self.get_briefing_settings()
        tt_settings = self.get_timetable_settings()

        day_label = "今天" if d == current.date() else ("明天" if d == current.date() + timedelta(days=1) else f"{d.month}月{d.day}日")

        # 1. Weather
        day_weather = self._coerce_day_weather(weather, iso) if settings["morning_include_weather"] else None
        weather_dict = day_weather.to_dict(day_label=day_label) if day_weather is not None else None

        # 2. Courses (reuses deterministic timetable evaluation & holiday/break/pause rules)
        course_plan = self.resolve_daily_courses(d, now=current)
        include_courses = (
            settings["morning_include_courses"]
            and tt_settings["enabled"]
            and not tt_settings["paused"]
            and bool(course_plan.get("spoken_segments"))
        )
        course_segments = list(course_plan.get("spoken_segments") or []) if include_courses else []

        # 3. Schedules for the day
        day_schedules = self._briefing_schedules(d, course_plan) if settings["morning_include_schedules"] else []
        sched_bits, sched_lines = self._briefing_schedule_lines(
            day_schedules, course_plan["member_plans"] if include_courses else [],
        )

        # 4. Unchecked shared lists (optional for morning voice)
        unchecked_lists = self.get_lists(include_checked=False) if settings["morning_include_lists"] else {}
        list_count = sum(len(v) for v in unchecked_lists.values())

        # Assemble natural TTS spoken_text
        spoken_parts: list[str] = []
        if weather_dict is not None:
            spoken_parts.append(weather_dict["spoken_summary"])
        if course_segments:
            spoken_parts.extend(course_segments)
        if sched_bits:
            tail = f"等共{len(sched_bits)}项安排" if len(sched_bits) > 4 else ""
            spoken_parts.append(f"{day_label}日程：{'，'.join(sched_bits[:4])}{tail}。")
        if list_count > 0:
            first_list_name = next(iter(unchecked_lists))
            first_items = [x["content"] for x in unchecked_lists[first_list_name][:3]]
            more = f"等{list_count}项" if list_count > len(first_items) else ""
            spoken_parts.append(f"{first_list_name}还有{'、'.join(first_items)}{more}待买。")

        if spoken_parts:
            greeting = f"早上好，今天{cal.weekday_zh}。" if d == current.date() else f"{d.month}月{d.day}日{cal.weekday_zh}晨报："
            spoken_text = greeting + "".join(spoken_parts)
        else:
            spoken_text = ""

        # Assemble clean multi-line WeChat text
        wx_lines = [f"【家庭晨报 · {d.month}月{d.day}日 {cal.weekday_zh}】"]
        if weather_dict is not None:
            wx_lines.append(f"🌤 天气：{weather_dict['compact_summary']}")
        if course_segments:
            wx_lines.append(f"📚 课程：{' '.join(course_segments)}")
        if sched_lines:
            wx_lines.append("📅 日程：")
            wx_lines.extend(sched_lines[:8])
        if list_count > 0:
            for lname, entries in unchecked_lists.items():
                joined = "、".join(
                    f"{e['content']}{('(' + e['quantity'] + ')') if e['quantity'] else ''}" for e in entries[:8]
                )
                extra = f" 等{len(entries)}项" if len(entries) > 8 else ""
                wx_lines.append(f"🛒 {lname}：{joined}{extra}")
        weixin_text = "\n".join(wx_lines) if len(wx_lines) > 1 else ""

        # A school break can cover official makeup days. A sibling's classes or
        # a timed school event still need the earlier slot, even with courses off.
        school_break = any(
            b["pause_school"] for mp in course_plan["member_plans"] for b in mp["active_breaks"]
        )
        school_event = any(s["source"] == "school_notice" and not s["all_day"] for s in day_schedules)
        if school_event or (cal.is_school_day and not school_break):
            broadcast_time = tt_settings["weekday_time"]
        elif include_courses:
            broadcast_time = course_plan["broadcast_time"]
        else:
            broadcast_time = tt_settings["weekend_time"]

        has_plan = bool(course_segments or day_schedules or list_count > 0)
        blocked_reason = ""
        if not settings["morning_enabled"]:
            blocked_reason = "家庭晨报开关已关闭"
        elif not spoken_text:
            blocked_reason = "当日暂无天气、课程或日程可播报"
        elif not has_plan and not settings["morning_every_day"]:
            blocked_reason = "今日无课程和日程（未开启无安排日也定时播报天气）"

        should_announce = bool(spoken_text and not blocked_reason)

        return {
            "date": iso,
            "calendar": cal.to_dict(),
            "settings": settings,
            "broadcast_time": broadcast_time,
            "should_announce": should_announce,
            "blocked_reason": blocked_reason,
            "spoken_text": spoken_text,
            "weixin_text": weixin_text,
            "weather": weather_dict,
            "has_courses": bool(course_segments),
            "has_schedules": bool(day_schedules),
            "has_lists": list_count > 0,
            "schedules": day_schedules,
            "list_count": list_count,
            "course_plan": course_plan,
        }

    def claim_morning_briefing_broadcast(
        self,
        now: datetime | None = None,
        *,
        weather: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        window_minutes: int = 15,
    ) -> dict[str, Any] | None:
        """Atomically claim today's unified morning living-room broadcast (never double-fires with timetable)."""
        current = now or local_now()
        today_iso = current.date().isoformat()
        state = self.get_state()
        if state["guest_mode"] or is_in_quiet_hours(current, state["quiet_hours_start"], state["quiet_hours_end"]):
            return None

        settings = self.get_briefing_settings()
        if not settings["morning_enabled"]:
            return None
        if settings["morning_last_sent_date"] == today_iso:
            return None
        tt_settings = self.get_timetable_settings()
        if tt_settings["last_announced_date"] == today_iso:
            return None

        plan = self.resolve_morning_briefing(today_iso, weather=weather, now=current)
        if not plan["should_announce"] or not plan["spoken_text"]:
            return None

        hh, mm = (int(x) for x in plan["broadcast_time"].split(":", 1))
        scheduled = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
        window_end = scheduled + timedelta(minutes=max(1, int(window_minutes)))
        if not (scheduled <= current <= window_end):
            return None

        now_iso = format_iso(current)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT key, value FROM household_state WHERE key IN ('briefing_morning_last_sent_date', 'timetable_last_announced_date')"
                ).fetchall()
                existing = {r["key"]: r["value"] for r in rows}
                if existing.get("briefing_morning_last_sent_date") == today_iso or existing.get("timetable_last_announced_date") == today_iso:
                    conn.execute("COMMIT")
                    return None
                kv = [
                    ("briefing_morning_last_sent_date", today_iso),
                    ("briefing_morning_last_sent_text", plan["spoken_text"]),
                ]
                if plan["has_courses"]:
                    kv.extend([
                        ("timetable_last_announced_date", today_iso),
                        ("timetable_last_announced_text", plan["spoken_text"]),
                    ])
                for k, v in kv:
                    conn.execute(
                        """
                        INSERT INTO household_state(key, value, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, v, now_iso),
                    )
                aid = f"rm_{secrets.token_hex(4)}"
                conn.execute(
                    """
                    INSERT INTO room_announcements(id, kind, text, source_id, status, created_at)
                    VALUES (?, 'morning_briefing', ?, ?, 'pending', ?)
                    """,
                    (aid, plan["spoken_text"], today_iso, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return plan

    def resolve_bedtime_summary(
        self,
        target_date: str | date | datetime | None = None,
        *,
        weather_today: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        weather_tomorrow: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Compose calm, incremental-only bedtime summary for tomorrow (pushed to parents' WeChat)."""
        current = now or local_now()
        d = parse_date_input(target_date if target_date is not None else "tomorrow", today=current.date())
        iso = d.isoformat()
        today_iso = (d - timedelta(days=1)).isoformat()
        cal = classify_cn_day(d)
        settings = self.get_briefing_settings()
        tt_settings = self.get_timetable_settings()

        # 1. Tomorrow's weather (only included when notable change, to stay quiet!)
        w_today = self._coerce_day_weather(weather_today, today_iso)
        w_tom = self._coerce_day_weather(weather_tomorrow if weather_tomorrow is not None else weather_today, iso)
        weather_dict = w_tom.to_dict(prev_day=w_today, day_label="明天") if w_tom is not None else None
        weather_alert = (
            weather_dict["notable_note"]
            if (settings["bedtime_include_weather"] and weather_dict is not None and weather_dict["is_notable"])
            else ""
        )

        # 2. Tomorrow's courses & packing/clothing notes
        course_plan = self.resolve_daily_courses(d, now=current)
        include_courses = (
            settings["bedtime_include_courses"]
            and tt_settings["enabled"]
            and not tt_settings["paused"]
            and bool(course_plan.get("spoken_segments"))
        )
        course_segments = list(course_plan.get("spoken_segments") or []) if include_courses else []
        special_notes: list[str] = []
        if include_courses:
            for mp in course_plan.get("member_plans") or []:
                school_notices = {
                    ov["extra_note"].strip() for ov in mp["day_overrides"] if ov["source"] == "school_notice"
                }
                for note in mp.get("special_notes") or []:
                    if note not in school_notices and note not in special_notes:
                        special_notes.append(note)

        # 3. Tomorrow's schedules
        tomorrow_schedules = self._briefing_schedules(d, course_plan) if settings["bedtime_include_schedules"] else []
        sched_bits, sched_lines = self._briefing_schedule_lines(
            tomorrow_schedules, course_plan["member_plans"] if include_courses else [],
        )

        # 4. Unchecked shared lists (e.g. grocery items still to buy)
        unchecked_lists = self.get_lists(include_checked=False) if settings["bedtime_include_lists"] else {}
        list_count = sum(len(v) for v in unchecked_lists.values())

        sections: list[str] = []
        spoken_parts: list[str] = []

        if weather_alert:
            # The alert already includes wind strength and the relevant precautions.
            sections.append(f"🌦 天气提醒：{w_tom.compact_conditions}（{weather_dict['clothing_tip']}）；{weather_alert}")
            spoken_parts.append(f"天气方面，明天{weather_alert}。")
        if course_segments:
            if special_notes:
                sections.append(f"🎒 明日带物/穿搭：{'；'.join(special_notes)}")
            sections.append(f"📚 明日课程：{' '.join(course_segments)}")
            spoken_parts.extend(course_segments)
        if sched_lines:
            sections.append("\n".join(["📅 明日日程：", *sched_lines[:8]]))
            spoken_parts.append(f"明天有{'，'.join(sched_bits[:4])}。")
        if list_count > 0:
            list_lines = ["🛒 待办清单未买项："]
            first_list_name = next(iter(unchecked_lists))
            first_names = [e["content"] for e in unchecked_lists[first_list_name][:3]]
            for lname, entries in unchecked_lists.items():
                joined = "、".join(
                    f"{e['content']}{('(' + e['quantity'] + ')') if e['quantity'] else ''}" for e in entries[:10]
                )
                extra = f" 等{len(entries)}项" if len(entries) > 10 else ""
                list_lines.append(f"  · {lname}：{joined}{extra}")
            sections.append("\n".join(list_lines))
            spoken_parts.append(f"{first_list_name}还有{'、'.join(first_names)}等{list_count}项未买。")

        has_incremental = bool(sections)
        recipients = self._resolve_bedtime_recipients(settings)

        if has_incremental:
            weixin_text = f"【睡前轻汇总 · 明日 {d.month}月{d.day}日 {cal.weekday_zh}】\n" + "\n".join(sections)
            spoken_text = f"明天{cal.weekday_zh}睡前汇总：" + "".join(spoken_parts)
        else:
            weixin_text = f"【睡前轻汇总 · 明日 {d.month}月{d.day}日 {cal.weekday_zh}】\n明天暂无课程、日程、未买清单或天气突变，安心休息。"
            spoken_text = f"明天{cal.weekday_zh}暂无特别安排或天气突变，可以安心休息。"

        blocked_reason = ""
        if not settings["bedtime_enabled"]:
            blocked_reason = "睡前轻汇总开关已关闭"
        elif not recipients:
            blocked_reason = "尚未关联可接收微信推送的家长实例"
        elif not has_incremental and settings["bedtime_only_incremental"]:
            blocked_reason = "明日无新增安排、未买清单或天气突变，按防打扰原则保持静默"

        should_send = bool(not blocked_reason)

        return {
            "date": iso,
            "calendar": cal.to_dict(),
            "settings": settings,
            "send_time": settings["bedtime_time"],
            "has_incremental": has_incremental,
            "should_send": should_send,
            "blocked_reason": blocked_reason,
            "weixin_text": weixin_text,
            "spoken_text": spoken_text,
            "weather": weather_dict,
            "weather_alert": weather_alert,
            "has_courses": bool(course_segments),
            "has_schedules": bool(tomorrow_schedules),
            "has_lists": list_count > 0,
            "schedules": tomorrow_schedules,
            "list_count": list_count,
            "recipients": [
                {"id": m["id"], "name": m["name"], "instance_id": m["instance_id"], "role": m["role"]}
                for m in recipients
            ],
        }

    def claim_bedtime_summary_push(
        self,
        now: datetime | None = None,
        *,
        weather_today: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        weather_tomorrow: DayWeather | WeatherForecast | dict[str, Any] | None = None,
        window_minutes: int = 15,
    ) -> dict[str, Any] | None:
        """Atomically claim tonight's bedtime WeChat summary push when due."""
        current = now or local_now()
        today_iso = current.date().isoformat()
        tomorrow_iso = (current.date() + timedelta(days=1)).isoformat()

        settings = self.get_briefing_settings()
        if not settings["bedtime_enabled"]:
            return None
        if settings["bedtime_last_sent_date"] == today_iso:
            return None

        hh, mm = (int(x) for x in settings["bedtime_time"].split(":", 1))
        scheduled = current.replace(hour=hh, minute=mm, second=0, microsecond=0)
        window_end = scheduled + timedelta(minutes=max(1, int(window_minutes)))
        if not (scheduled <= current <= window_end):
            return None

        plan = self.resolve_bedtime_summary(
            tomorrow_iso,
            weather_today=weather_today,
            weather_tomorrow=weather_tomorrow,
            now=current,
        )
        if not plan["should_send"] or not plan["recipients"]:
            return None

        now_iso = format_iso(current)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT value FROM household_state WHERE key='briefing_bedtime_last_sent_date'"
                ).fetchone()
                if row is not None and row["value"] == today_iso:
                    conn.execute("COMMIT")
                    return None
                for k, v in (
                    ("briefing_bedtime_last_sent_date", today_iso),
                    ("briefing_bedtime_last_sent_text", plan["weixin_text"]),
                ):
                    conn.execute(
                        """
                        INSERT INTO household_state(key, value, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                        """,
                        (k, v, now_iso),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return plan

    # ------------------------------------------------------------------
    # 8. Wake-free Auto-Capture Records & Plan-A Guardrails
    # ------------------------------------------------------------------
    def _row_to_auto_capture(self, row: sqlite3.Row) -> dict[str, Any]:
        # Older versions copied memory text into the audit row. Ignore those
        # fields on every read, including previously reverted records.
        memory = row["kind"] == "soft_memory"
        payload = json.loads(row["payload_json"] or "{}")
        if memory:
            category = payload.get("category") if isinstance(payload, dict) else None
            payload = {"category": category} if category in VALID_SOFT_CATEGORIES else {}
        return {
            "id": row["id"],
            "batch_id": row["batch_id"],
            "kind": row["kind"],
            "status": row["status"],
            "title": "家庭记忆" if memory else row["title"],
            "summary": "" if memory else row["summary"],
            "reason": "" if memory else row["reason"],
            "speaker": "" if memory else row["speaker"],
            "target_table": row["target_table"],
            "target_id": row["target_id"],
            "payload": payload,
            "previous": {} if memory else json.loads(row["previous_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def apply_auto_capture_list_item(
        self,
        batch_id: str,
        list_name: str,
        content: str,
        *,
        quantity: str = "",
        added_by: str = "家人",
        reason: str = "",
    ) -> dict[str, Any] | None:
        clean_list = list_name.strip() or "买菜清单"
        clean_content = content.strip()
        clean_qty = quantity.strip()
        clean_actor = added_by.strip() or "家人"
        if not clean_content:
            return None
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                dup = conn.execute(
                    "SELECT * FROM list_items WHERE list_name=? AND lower(content)=lower(?) AND checked=0",
                    (clean_list, clean_content),
                ).fetchone()
                if dup is not None:
                    conn.execute("COMMIT")
                    return None
                cur = conn.execute(
                    """
                    INSERT INTO list_items(list_name, content, quantity, checked, added_by, source, created_at, updated_at)
                    VALUES (?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (clean_list, clean_content, clean_qty, clean_actor, AUTO_CAPTURE_SOURCE, now, now),
                )
                item_id = int(cur.lastrowid)
                rec_id = f"ac_{secrets.token_hex(6)}"
                qty_text = f"（{clean_qty}）" if clean_qty else ""
                summary = f"已加入「{clean_list}」：{clean_content}{qty_text}"
                payload = {
                    "list_name": clean_list,
                    "content": clean_content,
                    "quantity": clean_qty,
                    "added_by": clean_actor,
                }
                conn.execute(
                    """
                    INSERT INTO auto_capture_records(
                        id, batch_id, kind, status, title, summary, reason, speaker,
                        target_table, target_id, payload_json, previous_json, created_at, updated_at
                    ) VALUES (?, ?, 'list_item', 'applied', ?, ?, ?, ?, 'list_items', ?, ?, '{}', ?, ?)
                    """,
                    (
                        rec_id,
                        batch_id,
                        clean_content,
                        summary,
                        reason.strip(),
                        clean_actor,
                        str(item_id),
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (rec_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_auto_capture(row)

    def apply_auto_capture_item_location(
        self,
        batch_id: str,
        item_name: str,
        location: str,
        *,
        aliases: list[str] | None = None,
        note: str = "",
        updated_by: str = "家人",
        reason: str = "",
    ) -> dict[str, Any] | None:
        """Plan A guardrail: new/auto items apply directly; manual items queue for confirmation."""
        clean_name = item_name.strip()
        clean_loc = location.strip()
        clean_note = note.strip()
        clean_actor = updated_by.strip() or "家人"
        clean_aliases = _clean_aliases(aliases)
        if not clean_name or not clean_loc:
            return None
        key = _normalize_key(clean_name)
        now = format_iso(local_now())

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute("SELECT * FROM item_locations WHERE item_key = ?", (key,)).fetchone()
                if existing is None:
                    for cand in conn.execute("SELECT * FROM item_locations").fetchall():
                        cand_aliases = [_normalize_key(a) for a in json.loads(cand["aliases_json"] or "[]")]
                        if key in cand_aliases or any(_normalize_key(a) == cand["item_key"] for a in clean_aliases):
                            existing = cand
                            break

                if existing is not None and _normalize_key(existing["location"]) == _normalize_key(clean_loc):
                    conn.execute("COMMIT")
                    return None

                payload = {
                    "item_name": existing["item_name"] if existing is not None else clean_name,
                    "location": clean_loc,
                    "aliases": clean_aliases,
                    "note": clean_note,
                    "updated_by": clean_actor,
                }
                rec_id = f"ac_{secrets.token_hex(6)}"

                if existing is not None and (existing["source"] or "") != AUTO_CAPTURE_SOURCE:
                    # Guardrail: never silently overwrite a manually recorded item location.
                    prev = self._row_to_item(existing)
                    pending_rows = conn.execute(
                        """
                        SELECT * FROM auto_capture_records
                        WHERE kind='item_location' AND status='pending' AND target_id=?
                        """,
                        (str(existing["id"]),),
                    ).fetchall()
                    for pr in pending_rows:
                        p = json.loads(pr["payload_json"] or "{}")
                        if _normalize_key(str(p.get("location", ""))) == _normalize_key(clean_loc):
                            conn.execute("COMMIT")
                            return None
                    summary = f"建议将「{existing['item_name']}」位置从「{existing['location']}」改为「{clean_loc}」（待确认）"
                    conn.execute(
                        """
                        INSERT INTO auto_capture_records(
                            id, batch_id, kind, status, title, summary, reason, speaker,
                            target_table, target_id, payload_json, previous_json, created_at, updated_at
                        ) VALUES (?, ?, 'item_location', 'pending', ?, ?, ?, ?, 'item_locations', ?, ?, ?, ?, ?)
                        """,
                        (
                            rec_id,
                            batch_id,
                            existing["item_name"],
                            summary,
                            reason.strip(),
                            clean_actor,
                            str(existing["id"]),
                            json.dumps(payload, ensure_ascii=False),
                            json.dumps(prev, ensure_ascii=False),
                            now,
                            now,
                        ),
                    )
                elif existing is not None:
                    # Updating an item previously created by auto-capture.
                    prev = self._row_to_item(existing)
                    merged_aliases = _clean_aliases(json.loads(existing["aliases_json"] or "[]") + clean_aliases)
                    conn.execute(
                        """
                        UPDATE item_locations
                        SET location=?, aliases_json=?, note=?, updated_by=?, source=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            clean_loc,
                            json.dumps(merged_aliases, ensure_ascii=False),
                            clean_note or existing["note"],
                            clean_actor,
                            AUTO_CAPTURE_SOURCE,
                            now,
                            existing["id"],
                        ),
                    )
                    summary = f"更新「{existing['item_name']}」位置：{existing['location']} → {clean_loc}"
                    conn.execute(
                        """
                        INSERT INTO auto_capture_records(
                            id, batch_id, kind, status, title, summary, reason, speaker,
                            target_table, target_id, payload_json, previous_json, created_at, updated_at
                        ) VALUES (?, ?, 'item_location', 'applied', ?, ?, ?, ?, 'item_locations', ?, ?, ?, ?, ?)
                        """,
                        (
                            rec_id,
                            batch_id,
                            existing["item_name"],
                            summary,
                            reason.strip(),
                            clean_actor,
                            str(existing["id"]),
                            json.dumps(payload, ensure_ascii=False),
                            json.dumps(prev, ensure_ascii=False),
                            now,
                            now,
                        ),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO item_locations(item_key, item_name, aliases_json, location, note, updated_by, source, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            key,
                            clean_name,
                            json.dumps(clean_aliases, ensure_ascii=False),
                            clean_loc,
                            clean_note,
                            clean_actor,
                            AUTO_CAPTURE_SOURCE,
                            now,
                        ),
                    )
                    item_id = int(cur.lastrowid)
                    summary = f"记录物品「{clean_name}」→ {clean_loc}"
                    conn.execute(
                        """
                        INSERT INTO auto_capture_records(
                            id, batch_id, kind, status, title, summary, reason, speaker,
                            target_table, target_id, payload_json, previous_json, created_at, updated_at
                        ) VALUES (?, ?, 'item_location', 'applied', ?, ?, ?, ?, 'item_locations', ?, ?, '{}', ?, ?)
                        """,
                        (
                            rec_id,
                            batch_id,
                            clean_name,
                            summary,
                            reason.strip(),
                            clean_actor,
                            str(item_id),
                            json.dumps(payload, ensure_ascii=False),
                            now,
                            now,
                        ),
                    )
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (rec_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_auto_capture(row)

    def apply_auto_capture_schedule(
        self,
        batch_id: str,
        title: str,
        *,
        kind: str = "reminder",
        due_at: str | None = None,
        recurrence: str = "none",
        recurrence_rule: str = "",
        target_member: str | None = None,
        notes: str = "",
        created_by: str = "家人",
        reason: str = "",
    ) -> dict[str, Any] | None:
        """Plan A guardrail: auto-captured schedules always default to silent (`channel='none'`)."""
        clean_title = title.strip()
        if not clean_title:
            return None
        resolved_kind = kind if kind in VALID_SCHEDULE_KINDS else "reminder"
        resolved_rec = recurrence if recurrence in VALID_RECURRENCES else "none"
        clean_actor = created_by.strip() or "家人"
        try:
            due_dt = parse_iso(due_at) if due_at else None
        except ValueError:
            due_dt = None
        due_iso = format_iso(due_dt)
        due_day = due_iso[:10] if due_iso else ""

        target_id: str | None = None
        if target_member and target_member.strip() and target_member.strip() not in ("全家", "家人", "all", "family"):
            resolved = self.resolve_member(target_member)
            target_id = resolved["id"] if resolved else None

        now = format_iso(local_now())
        norm_title = _normalize_key(clean_title)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing_rows = conn.execute(
                    "SELECT id, title, due_at FROM schedules WHERE status = 'active'"
                ).fetchall()
                for row in existing_rows:
                    row_day = (row["due_at"] or "")[:10]
                    if _normalize_key(row["title"]) == norm_title and row_day == due_day:
                        conn.execute("COMMIT")
                        return None

                cur = conn.execute(
                    """
                    INSERT INTO schedules(
                        title, kind, due_at, recurrence, recurrence_rule,
                        target_member_id, channel, status, next_notify_at,
                        notes, created_by, source, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'none', 'active', NULL, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_title,
                        resolved_kind,
                        due_iso,
                        resolved_rec,
                        recurrence_rule.strip(),
                        target_id,
                        notes.strip(),
                        clean_actor,
                        AUTO_CAPTURE_SOURCE,
                        now,
                        now,
                    ),
                )
                sched_id = int(cur.lastrowid)
                rec_id = f"ac_{secrets.token_hex(6)}"
                time_hint = f"（{due_iso.replace('T', ' ')[:16]}）" if due_iso else ""
                summary = f"记录日程「{clean_title}」{time_hint} · 默认静音"
                payload = {
                    "schedule_id": sched_id,
                    "title": clean_title,
                    "kind": resolved_kind,
                    "due_at": due_iso,
                    "recurrence": resolved_rec,
                    "target_member_id": target_id,
                    "channel": "none",
                }
                conn.execute(
                    """
                    INSERT INTO auto_capture_records(
                        id, batch_id, kind, status, title, summary, reason, speaker,
                        target_table, target_id, payload_json, previous_json, created_at, updated_at
                    ) VALUES (?, ?, 'schedule', 'applied', ?, ?, ?, ?, 'schedules', ?, ?, '{}', ?, ?)
                    """,
                    (
                        rec_id,
                        batch_id,
                        clean_title,
                        summary,
                        reason.strip(),
                        clean_actor,
                        str(sched_id),
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (rec_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_auto_capture(row)

    def record_auto_capture_soft_memory(
        self,
        batch_id: str,
        *,
        record_id: str,
        category: str,
        ov_uri: str,
        confirmed: bool = True,
    ) -> dict[str, Any]:
        """Record only the reference needed to display or revoke an OpenViking memory."""
        if category not in VALID_SOFT_CATEGORIES or not ov_uri.startswith("viking://"):
            raise ValueError("请核对自动收录记忆的类别和 OpenViking 地址")
        now = format_iso(local_now())
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO auto_capture_records(
                    id, batch_id, kind, status, title, summary, speaker,
                    target_table, target_id, payload_json, created_at, updated_at
                ) VALUES (?, ?, 'soft_memory', ?, '', '', '', 'openviking', ?, ?, ?, ?)
                RETURNING *
                """,
                (record_id, batch_id, "applied" if confirmed else "unconfirmed", ov_uri,
                 json.dumps({"category": category}), now, now),
            ).fetchone()
        return self._row_to_auto_capture(row)

    def list_auto_capture_records(
        self,
        *,
        limit: int = 50,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM auto_capture_records {where} ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_auto_capture(r) for r in rows]

    def auto_capture_summary(self) -> dict[str, int]:
        today_prefix = local_now().date().isoformat()
        with self._connect() as conn:
            pending = conn.execute(
                "SELECT COUNT(*) FROM auto_capture_records WHERE status = 'pending'"
            ).fetchone()[0]
            today_applied = conn.execute(
                "SELECT COUNT(*) FROM auto_capture_records WHERE status = 'applied' AND created_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()[0]
            active_applied = conn.execute(
                "SELECT COUNT(*) FROM auto_capture_records WHERE status = 'applied'"
            ).fetchone()[0]
            unconfirmed = conn.execute(
                "SELECT COUNT(*) FROM auto_capture_records WHERE status = 'unconfirmed'"
            ).fetchone()[0]
        return {
            "pending_count": int(pending),
            "today_applied_count": int(today_applied),
            "active_applied_count": int(active_applied),
            "unconfirmed_count": int(unconfirmed),
        }

    def approve_auto_capture_record(self, record_id: str) -> dict[str, Any] | None:
        now = format_iso(local_now())
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                if row["status"] != "pending":
                    rec = self._row_to_auto_capture(row)
                    conn.execute("COMMIT")
                    return rec

                payload = json.loads(row["payload_json"] or "{}")
                if row["kind"] == "item_location":
                    item_name = str(payload.get("item_name") or row["title"]).strip()
                    new_loc = str(payload.get("location") or "").strip()
                    new_aliases = _clean_aliases(payload.get("aliases"))
                    new_note = str(payload.get("note") or "").strip()
                    actor = str(payload.get("updated_by") or row["speaker"] or "家人").strip()
                    if not item_name or not new_loc:
                        raise ValueError("待确认物品位置数据不完整")
                    existing = None
                    if row["target_id"].isdigit():
                        existing = conn.execute(
                            "SELECT * FROM item_locations WHERE id = ?",
                            (int(row["target_id"]),),
                        ).fetchone()
                    if existing is None:
                        existing = conn.execute(
                            "SELECT * FROM item_locations WHERE item_key = ?",
                            (_normalize_key(item_name),),
                        ).fetchone()
                    prev = self._row_to_item(existing) if existing is not None else {}
                    if existing is not None:
                        merged_aliases = _clean_aliases(json.loads(existing["aliases_json"] or "[]") + new_aliases)
                        conn.execute(
                            """
                            UPDATE item_locations
                            SET location=?, aliases_json=?, note=?, updated_by=?, source=?, updated_at=?
                            WHERE id=?
                            """,
                            (
                                new_loc,
                                json.dumps(merged_aliases, ensure_ascii=False),
                                new_note or existing["note"],
                                actor,
                                AUTO_CAPTURE_SOURCE,
                                now,
                                existing["id"],
                            ),
                        )
                        target_id = str(existing["id"])
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO item_locations(item_key, item_name, aliases_json, location, note, updated_by, source, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                _normalize_key(item_name),
                                item_name,
                                json.dumps(new_aliases, ensure_ascii=False),
                                new_loc,
                                new_note,
                                actor,
                                AUTO_CAPTURE_SOURCE,
                                now,
                            ),
                        )
                        target_id = str(cur.lastrowid)
                    summary = f"已采纳「{item_name}」新位置 → {new_loc}"
                    conn.execute(
                        """
                        UPDATE auto_capture_records
                        SET status='applied', summary=?, target_id=?, previous_json=?, updated_at=?
                        WHERE id=?
                        """,
                        (summary, target_id, json.dumps(prev, ensure_ascii=False), now, record_id),
                    )
                updated = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_auto_capture(updated)

    def dismiss_auto_capture_record(self, record_id: str) -> dict[str, Any] | None:
        now = format_iso(local_now())
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
            if row is None:
                return None
            if row["status"] == "pending":
                conn.execute(
                    "UPDATE auto_capture_records SET status='dismissed', updated_at=? WHERE id=?",
                    (now, record_id),
                )
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
        return self._row_to_auto_capture(row)

    def _revert_record_in_tx(self, conn: sqlite3.Connection, row: sqlite3.Row, now: str) -> str | None:
        """Revert local state, or return the URI for deletion outside the transaction."""
        kind = row["kind"]
        target_id = row["target_id"]
        if kind == "soft_memory":
            return target_id
        if kind == "list_item" and target_id.isdigit():
            conn.execute("DELETE FROM list_items WHERE id = ?", (int(target_id),))
        elif kind == "schedule" and target_id.isdigit():
            conn.execute("DELETE FROM schedules WHERE id = ?", (int(target_id),))
        elif kind == "item_location" and target_id.isdigit():
            item_row = conn.execute("SELECT * FROM item_locations WHERE id = ?", (int(target_id),)).fetchone()
            if item_row is not None and (item_row["source"] or "") == AUTO_CAPTURE_SOURCE:
                prev = json.loads(row["previous_json"] or "{}")
                if prev and prev.get("location"):
                    conn.execute(
                        """
                        UPDATE item_locations
                        SET location=?, aliases_json=?, note=?, updated_by=?, source=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            str(prev["location"]),
                            json.dumps(prev.get("aliases") or [], ensure_ascii=False),
                            str(prev.get("note") or ""),
                            str(prev.get("updated_by") or ""),
                            str(prev.get("source") or ""),
                            str(prev.get("updated_at") or now),
                            int(target_id),
                        ),
                    )
                else:
                    conn.execute("DELETE FROM item_locations WHERE id = ?", (int(target_id),))
        conn.execute(
            "UPDATE auto_capture_records SET status='reverted', updated_at=? WHERE id=?",
            (now, row["id"]),
        )
        return None

    def confirm_soft_memory_reverted(self, ov_uri: str) -> dict[str, Any] | None:
        """Only count the first confirmation after OpenViking acknowledged deletion."""
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE auto_capture_records SET status='reverted', updated_at=?
                WHERE kind='soft_memory' AND status IN ('applied', 'unconfirmed') AND target_id=?
                RETURNING *
                """,
                (format_iso(local_now()), ov_uri),
            ).fetchone()
        return self._row_to_auto_capture(row) if row is not None else None

    def revert_auto_capture_record(self, record_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return (record, ov_uri_to_delete). A memory stays applied until confirmed."""
        now = format_iso(local_now())
        ov_uri: str | None = None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None, None
                if row["status"] in ("applied", "unconfirmed"):
                    ov_uri = self._revert_record_in_tx(conn, row, now)
                elif row["status"] == "pending":
                    conn.execute(
                        "UPDATE auto_capture_records SET status='dismissed', updated_at=? WHERE id=?",
                        (now, record_id),
                    )
                updated = conn.execute("SELECT * FROM auto_capture_records WHERE id = ?", (record_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self._row_to_auto_capture(updated), ov_uri

    def clear_auto_capture_records(self, *, scope: str = "today") -> dict[str, Any]:
        """Revert local records and return pending OV deletions separately from the count."""
        if scope not in ("today", "all"):
            raise ValueError("scope 必须为 today 或 all")
        now = format_iso(local_now())
        today_prefix = local_now().date().isoformat()
        reverted = 0
        dismissed = 0
        ov_uris: list[str] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if scope == "today":
                    rows = conn.execute(
                        """
                        SELECT * FROM auto_capture_records
                        WHERE status IN ('applied', 'pending', 'unconfirmed') AND created_at LIKE ?
                        ORDER BY created_at DESC, rowid DESC
                        """,
                        (f"{today_prefix}%",),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT * FROM auto_capture_records
                        WHERE status IN ('applied', 'pending', 'unconfirmed')
                        ORDER BY created_at DESC, rowid DESC
                        """
                    ).fetchall()
                for row in rows:
                    if row["status"] in ("applied", "unconfirmed"):
                        uri = self._revert_record_in_tx(conn, row, now)
                        if uri is not None:
                            ov_uris.append(uri)
                        else:
                            reverted += 1
                    elif row["status"] == "pending":
                        conn.execute(
                            "UPDATE auto_capture_records SET status='dismissed', updated_at=? WHERE id=?",
                            (now, row["id"]),
                        )
                        dismissed += 1
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {"scope": scope, "reverted": reverted, "dismissed": dismissed, "ov_uris": ov_uris}
