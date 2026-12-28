"""Instant local countdown timers for kitchen & living-room voice commands.

Handles ultra-frequent timer commands locally without an LLM round-trip:
- "倒计时 8 分钟" / "5 分钟后叫我关火" / "半小时后提醒我"
- "取消倒计时" / "倒计时还有多久"
"""

from __future__ import annotations

import datetime as dt
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

_CLOCK_RE = re.compile(
    r"(?:请问|请?告诉我|请?帮我(?:看看|看一下|看下)?|请)?"
    r"(?:(?:(?:现在|当前)(?:的?时间)?|这会儿)?(?:是|都|已经)?几点(?:钟|几分)?了?|"
    r"现在是?什么时间|(?:现在|当前)的?时间(?:是多少)?|报个?时|报一下时间)[呢呀啊吗啦]?"
)


def clock_question(text: str) -> bool:
    """Return True when the utterance is purely asking for the current local time."""
    return _CLOCK_RE.fullmatch(re.sub(r"[\s，。？?！!,.]", "", text or "")) is not None


def spoken_time(now: dt.datetime) -> str:
    periods = ((5, "凌晨"), (9, "早上"), (12, "上午"), (13, "中午"), (18, "下午"), (24, "晚上"))
    period = next(label for end, label in periods if now.hour < end)
    hour = ("十二", "一", "两", "三", "四", "五", "六", "七", "八", "九", "十", "十一")[now.hour % 12]
    minute = "整"
    if now.minute:
        tens, ones = divmod(now.minute, 10)
        prefix = ("零", "十", "二十", "三十", "四十", "五十")[tens]
        minute = prefix + ("零一二三四五六七八九"[ones] if ones else "") + "分"
    return f"现在是{period}{hour}点{minute}。"

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_NUM_PAT = r"(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百]+)"
_SET_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:设一个?|定一个?|开启?|来一个?)?"
    r"(?:(?:倒计时|计时器?)\s*(?P<d1>.+)|"
    r"(?P<d2>.+?)(?:之?后|以后)(?:叫我|提醒我?|响一下|告诉我|喊我)(?P<label2>.*)|"
    r"(?:设一个?|定一个?)(?P<d3>.+?)(?:的)?(?:倒计时|计时器?|闹钟)(?P<label3>.*))$"
)
_CANCEL_RE = re.compile(r"^(?:请)?(?:帮我)?(?:取消|关掉|关闭|删掉|删除|停止)(?:所有|全部|刚才的|那个)?(?:倒计时|计时器?)$")
_QUERY_RE = re.compile(r"^(?:请问)?(?:倒计时|计时器?)(?:还剩|还有)(?:多久|多长时间|几分钟|多少秒)$|^(?:还剩|还有)(?:多久|几分钟|多少秒)$")


def parse_cn_number(token: str) -> float | None:
    s = token.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    if s == "半":
        return 0.5
    total = 0
    current = 0
    seen = False
    for ch in s:
        if ch in _CN_DIGITS:
            current = _CN_DIGITS[ch]
            seen = True
        elif ch == "十":
            total += (current if current else 1) * 10
            current = 0
            seen = True
        elif ch == "百":
            total += (current if current else 1) * 100
            current = 0
            seen = True
        else:
            return None
    if not seen:
        return None
    return float(total + current)


def parse_duration_seconds(expr: str) -> tuple[int, str] | None:
    """Parse a Chinese duration prefix and return (seconds, trailing_label)."""
    s = re.sub(r"[\s，。！？,.!?]+", "", expr.strip())
    if not s:
        return None

    # Special phrases: 半小时 / 一刻钟 / 三刻钟
    m = re.match(r"^半(?:个)?小时(?P<rest>.*)$", s)
    if m:
        return 1800, m.group("rest")
    m = re.match(r"^([一三])刻钟(?P<rest>.*)$", s)
    if m:
        return (900 if m.group(1) == "一" else 2700), m.group("rest")

    # Compound: X小时Y分 / X分半 / X分Y秒 / X小时 / X分钟 / X秒
    total = 0.0
    pos = 0
    matched_any = False

    # Hours
    m = re.match(rf"^(?P<n>{_NUM_PAT})(?:个)?小时(?P<half>半)?", s[pos:])
    if m:
        n = parse_cn_number(m.group("n"))
        if n is None:
            return None
        total += n * 3600 + (1800 if m.group("half") else 0)
        pos += m.end()
        matched_any = True

    # Minutes
    m = re.match(rf"^(?P<n>{_NUM_PAT})分(?:钟)?(?P<half>半)?", s[pos:])
    if m:
        n = parse_cn_number(m.group("n"))
        if n is None:
            return None
        total += n * 60 + (30 if m.group("half") else 0)
        pos += m.end()
        matched_any = True

    # Seconds
    m = re.match(rf"^(?P<n>{_NUM_PAT})秒(?:钟)?", s[pos:])
    if m:
        n = parse_cn_number(m.group("n"))
        if n is None:
            return None
        total += n
        pos += m.end()
        matched_any = True

    if not matched_any or total < 1 or total > 24 * 3600:
        return None
    rest = s[pos:]
    rest = re.sub(r"^(?:的)?(?:倒计时|计时器?|闹钟)", "", rest)
    return int(round(total)), rest


def format_duration_zh(seconds: int) -> str:
    secs = max(0, int(round(seconds)))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    parts: list[str] = []
    if h:
        parts.append(f"{h}小时")
    if m:
        parts.append(f"{m}分钟")
    if s or not parts:
        parts.append(f"{s}秒")
    return "".join(parts)


@dataclass
class ActiveTimer:
    timer_id: int
    label: str
    duration_s: int
    due_mono: float
    handle: threading.Timer


class LocalTimerManager:
    """Thread-safe in-memory countdown timer manager for the living-room speaker."""

    def __init__(self, on_fire: Callable[[str], None]):
        self._on_fire = on_fire
        self._lock = threading.Lock()
        self._seq = 0
        self._timers: dict[int, ActiveTimer] = {}

    def close(self) -> None:
        with self._lock:
            timers = list(self._timers.values())
            self._timers.clear()
        for t in timers:
            t.handle.cancel()

    def active_count(self) -> int:
        with self._lock:
            return len(self._timers)

    def handle_utterance(self, text: str) -> str | None:
        """If `text` is a local countdown command, execute it and return the spoken reply."""
        clean = re.sub(r"[\s，。！？,.!?]+", "", text.strip())
        if not clean:
            return None

        if _CANCEL_RE.match(clean):
            with self._lock:
                timers = list(self._timers.values())
                self._timers.clear()
            for t in timers:
                t.handle.cancel()
            if not timers:
                return "当前没有进行中的倒计时。"
            return f"已取消 {len(timers)} 个倒计时。" if len(timers) > 1 else "已取消倒计时。"

        if _QUERY_RE.match(clean):
            now = time.monotonic()
            with self._lock:
                timers = sorted(self._timers.values(), key=lambda x: x.due_mono)
            if not timers:
                return "当前没有进行中的倒计时。"
            parts = []
            for t in timers[:3]:
                rem = max(0, int(round(t.due_mono - now)))
                prefix = f"{t.label}的" if t.label else ""
                parts.append(f"{prefix}倒计时还剩{format_duration_zh(rem)}")
            return "；".join(parts) + "。"

        m = _SET_RE.match(clean)
        if not m:
            return None
        dur_text = m.group("d1") or m.group("d2") or m.group("d3") or ""
        extra_label = (m.group("label2") or m.group("label3") or "").strip()
        parsed = parse_duration_seconds(dur_text)
        if parsed is None:
            return None
        seconds, tail_label = parsed
        label = (extra_label or tail_label).strip()
        # Strip leading filler like "去" or "一下"
        label = re.sub(r"^(?:提醒我?|叫我|喊我|去)", "", label).strip()

        self._schedule(seconds, label)
        spoken_dur = format_duration_zh(seconds)
        if label:
            return f"好，{spoken_dur}后提醒你{label}。"
        return f"好，已开始{spoken_dur}倒计时。"

    def _schedule(self, seconds: int, label: str) -> int:
        with self._lock:
            self._seq += 1
            tid = self._seq
            due = time.monotonic() + seconds
            handle = threading.Timer(seconds, self._fire, args=(tid, seconds, label))
            handle.daemon = True
            self._timers[tid] = ActiveTimer(tid, label, seconds, due, handle)
            handle.start()
            return tid

    def _fire(self, tid: int, seconds: int, label: str) -> None:
        with self._lock:
            removed = self._timers.pop(tid, None)
        if removed is None:
            return
        msg = f"时间到了，{label}。" if label else f"{format_duration_zh(seconds)}倒计时时间到了。"
        try:
            self._on_fire(msg)
        except Exception:
            pass
