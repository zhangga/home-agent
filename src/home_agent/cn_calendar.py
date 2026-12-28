"""Offline China statutory holiday and adjusted workday calendar (2025–2027).

Pure Python stdlib, zero network calls. Encodes official State Council
(国务院办公厅) holiday & adjusted-workday schedules so daily morning school
timetable broadcasts automatically stay silent on statutory holidays and
recognize adjusted makeup workdays cleanly.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from typing import Any

WEEKDAY_NAMES_ZH = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

_WEEKDAY_ALIASES: dict[str, int] = {
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
    "mon": 1, "monday": 1, "tue": 2, "tuesday": 2, "wed": 3, "wednesday": 3,
    "thu": 4, "thursday": 4, "fri": 5, "friday": 5, "sat": 6, "saturday": 6,
    "sun": 7, "sunday": 7,
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7,
    "周一": 1, "周二": 2, "周三": 3, "周四": 4, "周五": 5, "周六": 6, "周日": 7, "周天": 7,
    "星期一": 1, "星期二": 2, "星期三": 3, "星期四": 4, "星期五": 5, "星期六": 6, "星期日": 7, "星期天": 7,
    "礼拜一": 1, "礼拜二": 2, "礼拜三": 3, "礼拜四": 4, "礼拜五": 5, "礼拜六": 6, "礼拜日": 7, "礼拜天": 7,
}


def _expand_range(start_iso: str, end_iso: str, name: str) -> dict[str, str]:
    cur = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
    out: dict[str, str] = {}
    while cur <= end:
        out[cur.isoformat()] = name
        cur += timedelta(days=1)
    return out


# Official State Council schedules:
# - 2025: 国办发明电〔2024〕12号
# - 2026: 国办发明电〔2025〕7号
# - 2027: 国务院办公厅关于2027年部分节假日安排的通知
CN_STATUTORY_HOLIDAYS: dict[str, str] = {
    # 2025
    **_expand_range("2025-01-01", "2025-01-01", "元旦"),
    **_expand_range("2025-01-28", "2025-02-04", "春节"),
    **_expand_range("2025-04-04", "2025-04-06", "清明节"),
    **_expand_range("2025-05-01", "2025-05-05", "劳动节"),
    **_expand_range("2025-05-31", "2025-06-02", "端午节"),
    **_expand_range("2025-10-01", "2025-10-08", "国庆节与中秋节"),
    # 2026 (国办发明电〔2025〕7号)
    **_expand_range("2026-01-01", "2026-01-03", "元旦"),
    **_expand_range("2026-02-15", "2026-02-23", "春节"),
    **_expand_range("2026-04-04", "2026-04-06", "清明节"),
    **_expand_range("2026-05-01", "2026-05-05", "劳动节"),
    **_expand_range("2026-06-19", "2026-06-21", "端午节"),
    **_expand_range("2026-09-25", "2026-09-27", "中秋节"),
    **_expand_range("2026-10-01", "2026-10-07", "国庆节"),
    # 2027
    **_expand_range("2027-01-01", "2027-01-03", "元旦"),
    **_expand_range("2027-02-05", "2027-02-13", "春节"),
    **_expand_range("2027-04-03", "2027-04-05", "清明节"),
    **_expand_range("2027-05-01", "2027-05-05", "劳动节"),
    **_expand_range("2027-06-09", "2027-06-09", "端午节"),
    **_expand_range("2027-09-15", "2027-09-15", "中秋节"),
    **_expand_range("2027-10-01", "2027-10-07", "国庆节"),
}

CN_ADJUSTED_WORKDAYS: dict[str, str] = {
    # 2025
    "2025-01-26": "春节调休",
    "2025-02-08": "春节调休",
    "2025-04-27": "劳动节调休",
    "2025-09-28": "国庆节调休",
    "2025-10-11": "国庆节调休",
    # 2026 (国办发明电〔2025〕7号)
    "2026-01-04": "元旦调休",
    "2026-02-14": "春节调休",
    "2026-02-28": "春节调休",
    "2026-05-09": "劳动节调休",
    "2026-09-20": "国庆节调休",
    "2026-10-10": "国庆节调休",
    # 2027
    "2027-01-31": "春节调休",
    "2027-02-14": "春节调休",
    "2027-05-08": "劳动节调休",
    "2027-09-26": "国庆节调休",
    "2027-10-09": "国庆节调休",
}


@dataclass(frozen=True)
class DayCalendarInfo:
    date: str
    weekday: int
    weekday_zh: str
    kind: str  # 'workday' | 'weekend' | 'statutory_holiday' | 'adjusted_workday'
    holiday_name: str
    is_school_day: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_cn_day(target: date | datetime | str) -> DayCalendarInfo:
    """Classify a calendar date against China statutory holidays and adjusted workdays."""
    if isinstance(target, datetime):
        d = target.date()
    elif isinstance(target, date):
        d = target
    else:
        d = date.fromisoformat(str(target).strip()[:10])
    iso = d.isoformat()
    wd = d.isoweekday()
    wd_zh = WEEKDAY_NAMES_ZH[wd]
    if iso in CN_STATUTORY_HOLIDAYS:
        return DayCalendarInfo(
            date=iso,
            weekday=wd,
            weekday_zh=wd_zh,
            kind="statutory_holiday",
            holiday_name=CN_STATUTORY_HOLIDAYS[iso],
            is_school_day=False,
        )
    if iso in CN_ADJUSTED_WORKDAYS:
        return DayCalendarInfo(
            date=iso,
            weekday=wd,
            weekday_zh=wd_zh,
            kind="adjusted_workday",
            holiday_name=CN_ADJUSTED_WORKDAYS[iso],
            is_school_day=True,
        )
    if wd >= 6:
        return DayCalendarInfo(
            date=iso,
            weekday=wd,
            weekday_zh=wd_zh,
            kind="weekend",
            holiday_name="",
            is_school_day=False,
        )
    return DayCalendarInfo(
        date=iso,
        weekday=wd,
        weekday_zh=wd_zh,
        kind="workday",
        holiday_name="",
        is_school_day=True,
    )


def parse_weekday(value: int | str) -> int:
    """Parse 1..7, 周一..周日, 星期一..星期天, or MON..SUN into ISO weekday 1..7."""
    if isinstance(value, bool):
        raise ValueError("星期几格式无效")
    if isinstance(value, int):
        if 1 <= value <= 7:
            return value
        raise ValueError("weekday 必须在 1 到 7 之间（1=周一，7=周日）")
    key = str(value or "").strip().lower()
    if key in _WEEKDAY_ALIASES:
        return _WEEKDAY_ALIASES[key]
    raise ValueError(f"无法识别星期：{value}")


def parse_date_input(value: str | date | datetime | None, *, today: date | None = None) -> date:
    """Parse ISO date or common Chinese/English relative day names into a local `date`."""
    base = today or datetime.now().astimezone().date()
    if value is None:
        return base
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip().lower()
    if raw in ("", "today", "今天", "今日"):
        return base
    if raw in ("tomorrow", "明天", "明日"):
        return base + timedelta(days=1)
    if raw in ("day_after_tomorrow", "后天"):
        return base + timedelta(days=2)
    if raw in ("大后天",):
        return base + timedelta(days=3)
    if raw in ("yesterday", "昨天", "昨日"):
        return base - timedelta(days=1)
    try:
        return date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise ValueError(f"无法解析日期（请使用 YYYY-MM-DD 或今天/明天）：{value}") from exc
