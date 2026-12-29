"""Apply structured, reviewed school changes on the caller's household transaction."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, time, timedelta

from .cn_calendar import classify_cn_day

# Retain the routine pickup when a closure or a one-day exception takes precedence.
EFFECTIVE_BREAKS = """
    SELECT * FROM course_breaks WHERE schedule_id IS NULL OR
        schedule_id IN (SELECT id FROM schedules WHERE status != 'cancelled')
"""
SUPPRESSED_PICKUPS = f"""
    SELECT s.id FROM schedules s
    WHERE s.source='school_notice' AND s.school_key GLOB 'dismissal_range:*'
    AND (
        EXISTS (
            SELECT 1 FROM ({EFFECTIVE_BREAKS}) b
            WHERE b.member_id IN ('',s.target_member_id) AND b.pause_school=1
              AND b.start_date<=substr(s.due_at,1,10)
              AND (b.end_date='' OR b.end_date>=substr(s.due_at,1,10))
        )
        OR (s.target_member_id, 'dismissal:' || substr(s.due_at,1,10)) IN (
            SELECT target_member_id, school_key FROM schedules
            WHERE source='school_notice' AND school_key GLOB 'dismissal:*' AND status!='cancelled'
        )
    )
"""

CHANGE_SCHEMA = {
    "type": "array", "minItems": 1, "maxItems": 50,
    "description": "学校通知中的确定安排。自动写入静默家庭日程和课表例外，不另加推送，不改兴趣班。",
    "items": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "kind": {"type": "string",
                     "enum": ["break", "exam", "dismissal", "activity", "return", "bring", "wear", "payment"],
                     "description": "放假/居家、考试、放学调整、到校活动、正式复课、独立带物、穿着、缴费期限。报到活动不等于正式复课。"},
            "date": {"type": "string", "description": "实际日期或起始日 YYYY-MM-DD，按通知学年判断跨年"},
            "previous_date": {"type": "string", "description": "明确改期的单日事项原日期 YYYY-MM-DD，保持原事项名。假期和区间不用。"},
            "title": {"type": "string", "maxLength": 60, "description": "简短事项名，如带水壶、穿校服、缴纳活动费。不含时间、金额、账号或链接。"},
            "time": {"type": "string", "description": "HH:MM。放学必填，假期不填，考试或活动未说明时间时省略。"},
            "end_time": {"type": "string", "description": "考试或活动结束时间 HH:MM"},
            "details": {"type": "string", "maxLength": 180, "description": "简短的带物、穿搭、接送地点或听力时段等"},
            "end_date": {"type": "string", "description": "放假最后一天，或阶段性放学调整的最后一天（含），YYYY-MM-DD"},
            "until_notice": {"type": "boolean", "description": "只用于已明确放假、复课另行通知。不得猜测复课日期。"},
            "replaces_classes": {"type": "boolean", "description": "只有明确取代当日常规课的活动或考试才传 true，考后照常上课传 false。"},
        },
        "required": ["kind", "date", "title"],
    },
}


def migrate_dismissal_keys(conn: sqlite3.Connection) -> None:
    """Older rows used the same date key for routine and one-day pickups."""
    conn.execute(
        "UPDATE schedules SET school_key='dismissal_range:' || substr(school_key,-10) "
        "WHERE source='school_notice' AND school_key GLOB 'dismissal:*' AND notes='阶段性放学安排'"
    )


def _date(value: str) -> date:
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("学校安排请使用有效日期 YYYY-MM-DD")
    return date.fromisoformat(value)


def _clock(value: str) -> time:
    if not isinstance(value, str) or len(value) != 5 or time.fromisoformat(value).strftime("%H:%M") != value:
        raise ValueError("学校时间请使用 HH:MM")
    return time.fromisoformat(value)


def expand_school_changes(changes: list[dict]) -> list[dict]:
    """Regular dismissal ranges are lower priority than dated exceptions."""
    if not isinstance(changes, list) or not 1 <= len(changes) <= 50:
        raise ValueError("每份学校通知需要 1–50 条明确安排")
    props = CHANGE_SCHEMA["items"]["properties"]
    expanded = {}
    for change in changes:
        if not isinstance(change, dict) or change.keys() - props.keys():
            raise ValueError("学校安排包含不支持的字段")
        kind = change.get("kind")
        if kind not in props["kind"]["enum"]:
            raise ValueError("请指定学校安排类型")
        for key in ("title", "details"):
            text = change.get(key, "")
            if not isinstance(text, str) or len(text) > props[key]["maxLength"] or (key == "title" and not text.strip()):
                raise ValueError("学校安排需要简短标题和说明")
        for key in ("until_notice", "replaces_classes"):
            if type(change.get(key, False)) is not bool:
                raise ValueError("学校安排的开关必须是布尔值")
        title = change["title"].strip()
        start = _date(change.get("date"))
        end = _date(change["end_date"]) if "end_date" in change else start
        if end < start or ("end_date" in change and kind not in ("break", "dismissal")):
            raise ValueError("仅假期和阶段性放学调整可传结束日期，且不得早于开始日期")
        if kind == "break":
            if ("end_date" in change) == change.get("until_notice", False) or "time" in change:
                raise ValueError("假期请指定最后一天，或明确 until_notice=true，不填时间")
        elif change.get("until_notice"):
            raise ValueError("仅假期可设为结束待通知")
        if change.get("replaces_classes") and kind not in ("activity", "exam"):
            raise ValueError("仅考试或到校活动可取代常规课")
        if kind == "payment" and (
            change.get("details") or not title.isprintable()
            or re.search(r"[:：/@￥¥$]|\d{6}|[\d一二三四五六七八九十百千万两]\s*[元块]|账号|卡号|收款码|付款码", title)
        ):
            raise ValueError("缴费只记事项名和截止日期或时间，不填写支付详情。")
        if kind == "dismissal" or "time" in change:
            _clock(change.get("time"))
        if "end_time" in change and (kind not in ("activity", "exam") or "time" not in change
                                     or _clock(change["end_time"]) <= _clock(change["time"])):
            raise ValueError("仅考试和活动可传结束时间，且必须晚于开始时间")
        ranged = kind == "dismissal" and start != end
        if "previous_date" in change and (kind == "break" or ranged or _date(change["previous_date"]) == start):
            raise ValueError("只有单日事项改期可提供不同的原日期")
        if ranged and (end - start).days > 366:
            raise ValueError("请按学期提供放学调整")
        for i in range((end - start).days + 1 if ranged else 1):
            day = start + timedelta(days=i)
            if ranged and classify_cn_day(day).kind != "workday":
                continue
            key = f"{'dismissal_range' if ranged else kind}:{day.isoformat()}"
            if kind in ("exam", "activity", "bring", "wear", "payment"):
                key += ":" + title
            item = dict(change, date=day.isoformat(), title=title, key=key, ranged=ranged)
            previous = expanded.get(key)
            if previous and previous != item:
                raise ValueError("同一事项有冲突的安排，请核对后再同步")
            expanded[key] = item
    if not expanded or len(expanded) > 300:
        raise ValueError("请核对学校安排的生效日期和范围")
    return list(expanded.values())


def _set_end(conn: sqlite3.Connection, row: sqlite3.Row, end: str, return_id: int | None, now: str) -> None:
    conn.execute("UPDATE course_breaks SET end_date=?,resume_schedule_id=?,updated_at=? WHERE id=?",
                 (end, return_id, now, row["id"]))
    suffix = f"至{end}" if end else "复课待通知"
    conn.execute(
        "UPDATE schedules SET title=?, updated_at=? WHERE id=? AND source='school_notice'",
        (f"{row['title']}（{suffix}）", now, row["schedule_id"]),
    )


def resume_break(conn: sqlite3.Connection, break_id: int, resume_date: str, now: str,
                 return_id: int | None = None) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM ({EFFECTIVE_BREAKS}) WHERE id=?", (break_id,)).fetchone()
    if not row or (row["end_date"] and (not return_id or row["resume_schedule_id"] != return_id)):
        raise ValueError("请指定结束日期待定的假期")
    if _date(resume_date) <= _date(row["start_date"]):
        raise ValueError("复课日必须晚于放假首日")
    end = (_date(resume_date) - timedelta(days=1)).isoformat()
    _set_end(conn, row, end, return_id, now)
    return conn.execute("SELECT * FROM course_breaks WHERE id=?", (break_id,)).fetchone()


def change_school_status(conn: sqlite3.Connection, event: sqlite3.Row, status: str, now: str) -> None:
    """Keep both sides of a school event consistent, including retracted returns."""
    sid = event["id"]
    for b in conn.execute("SELECT * FROM course_breaks WHERE resume_schedule_id=?", (sid,)).fetchall():
        end = "" if status in ("delete", "cancelled") else (
            _date(event["due_at"][:10]) - timedelta(days=1)
        ).isoformat()
        _set_end(conn, b, end, None if status == "delete" else sid, now)
    if status == "delete":
        for table in ("course_day_overrides", "course_breaks"):
            conn.execute(f"DELETE FROM {table} WHERE schedule_id=? AND source='school_notice'", (sid,))


def _existing_event(conn: sqlite3.Connection, member_id: str, item: dict) -> sqlite3.Row | None:
    def lookup(key):
        return conn.execute(
            "SELECT * FROM schedules WHERE source='school_notice' AND target_member_id=? AND school_key=?",
            (member_id, key),
        ).fetchone()

    event = lookup(item["key"])
    if "previous_date" in item:
        prior = lookup(item["key"].replace(item["date"], item["previous_date"], 1))
        if bool(prior) == bool(event):
            raise ValueError("原日程缺失或新旧日期均有安排，请先核对")
        event = prior or event
    if event and (event["status"] != "active" or event["channel"] != "none"):
        raise ValueError("该学校日程已手动变更，请先核对")
    return event


def apply_school_changes(conn: sqlite3.Connection, items: list[dict], member_id: str,
                         added_by: str, now: datetime, *, resume_id: int | None = None) -> dict:
    """An explicit date wins over a range. Never match a manually entered event."""
    stamp = now.isoformat(timespec="seconds")
    ids = []
    # Process breaks and confirmed returns before expanding school-day dismissal rules.
    for item in sorted(items, key=lambda x: (x["kind"] not in ("break", "return"), x["date"], x.get("time", ""))):
        kind, day, title = item["kind"], item["date"], item["title"]
        old = _existing_event(conn, member_id, item)
        end = item.get("end_date", "")
        if kind == "break":
            if old and not end:
                # Replaying an open holiday must not undo a separate confirmed return.
                prior = conn.execute(
                    "SELECT end_date FROM course_breaks WHERE schedule_id=? AND resume_schedule_id IS NOT NULL",
                    (old["id"],),
                ).fetchone()
                if prior:
                    end = prior["end_date"]
            event = title + (f"（至{end}）" if end else "（复课待通知）")
        else:
            event = title + (f"（至{item['end_time']}）" if item.get("end_time") else "")
        if details := item.get("details", "").strip():
            event += "，" + details
        clock = item.get("time", "00:00")
        due = datetime.combine(_date(day), _clock(clock), tzinfo=now.tzinfo).isoformat(timespec="seconds")
        info = "阶段性放学安排" if item["ranged"] else "学校通知"
        if old:
            sid = old["id"]
            conn.execute("UPDATE schedules SET title=?,due_at=?,notes=?,school_key=?,updated_at=? WHERE id=?",
                         (event, due, info, item["key"], stamp, sid))
        else:
            sid = conn.execute(
                "INSERT INTO schedules(title,kind,due_at,target_member_id,channel,notes,school_key,"
                "created_by,source,created_at,updated_at) VALUES (?,'event',?,?,'none',?,?,?,'school_notice',?,?)",
                (event, due, member_id, info, item["key"], added_by, stamp, stamp),
            ).lastrowid
        ids.append(sid)
        if kind == "return" and resume_id is not None:
            resume_break(conn, resume_id, day, stamp, sid)
        elif kind == "return":
            pending = conn.execute(
                f"SELECT id FROM ({EFFECTIVE_BREAKS}) WHERE member_id=? AND source='school_notice' "
                "AND (resume_schedule_id=? OR (end_date='' AND start_date<?))", (member_id, sid, day),
            ).fetchall()
            if len(pending) > 1:
                raise ValueError("有多个待确认的假期，请先按编号指定复课日期")
            if pending:
                resume_break(conn, pending[0]["id"], day, stamp, sid)
        if kind == "break":
            conn.execute(
                "INSERT INTO course_breaks(member_id,title,start_date,end_date,source,schedule_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'school_notice',?,?,?) ON CONFLICT(schedule_id) DO UPDATE SET "
                "title=excluded.title, end_date=excluded.end_date, updated_at=excluded.updated_at",
                (member_id, title, day, end, sid, stamp, stamp),
            )
        else:
            note = f"{clock} {event}" if "time" in item else event
            override = "skip_school" if item.get("replaces_classes") else "note"
            conn.execute(
                "INSERT INTO course_day_overrides(member_id,target_date,kind,extra_note,source,schedule_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'school_notice',?,?,?) ON CONFLICT(schedule_id) DO UPDATE SET "
                "target_date=excluded.target_date, kind=excluded.kind, extra_note=excluded.extra_note, updated_at=excluded.updated_at",
                (member_id, day, override, note, sid, stamp, stamp),
            )
    return {"member_id": member_id, "schedule_ids": ids}
