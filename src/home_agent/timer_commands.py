"""Exact local commands for the room clock, countdowns and one-time alarms."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from unicodedata import normalize


@dataclass(frozen=True)
class TimerCommand:
    action: str
    kind: str = ""
    label: str = ""
    seconds: int = 0
    fire_at: dt.datetime | None = None
    all: bool = False
    error: str = ""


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


_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")
_INTEGER = r"(?:[0-9]{1,6}|[零〇一二两三四五六七八九十百]{1,6})"
_NUMBER = rf"(?:[0-9]{{1,6}}\.[0-9]{{1,3}}|{_INTEGER})"
_DURATION = re.compile(
    rf"(?:(?P<hours>{_NUMBER})(?:(?P<half>个半)小时|个?小时(?P<half_hour>半)?)|(?P<only_half>半个?小时))?"
    rf"(?:(?P<minutes>{_NUMBER})分钟?(?P<half_min>半)?|(?P<quarter>[一三13])刻钟)?"
    rf"(?:(?P<seconds>{_NUMBER})秒钟?)?"
)
_KIND = r"(?:倒计时|计时器?|闹钟)"
_AMOUNT_ERROR = "请说一个从一秒到二十四小时的时长。"


def parse_cn_number(token: str) -> float | None:
    s = token.strip().translate(_DIGITS)
    if s == "半":
        return 0.5
    if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", s):
        return float(s)
    m = re.fullmatch(r"(?:([1-9])百)?(?:([1-9]?)十|0)?([1-9])?", s)
    if not m or not s or s.endswith("0") or re.search(r"百[1-9]$", s):
        return None
    hundreds, tens, ones = m.groups()
    return int(hundreds or 0) * 100 + (int(tens or 1) * 10 if tens is not None else 0) + int(ones or 0)


def _duration(text: str) -> tuple[int, str] | None:
    m = _DURATION.match(text)
    if not m or not m.end():
        return None
    total = 1800 if m["half"] or m["half_hour"] or m["only_half"] else 0
    total += 30 if m["half_min"] else 0
    for name, factor in (("hours", 3600), ("minutes", 60), ("quarter", 900), ("seconds", 1)):
        if m[name]:
            amount = parse_cn_number(m[name])
            if amount is None:
                return None
            total += amount * factor
    if not 1 <= total <= 86400:
        return None
    return round(total), text[m.end():]


def _compact(text: str) -> str:
    # Keep decimal points. Dropping punctuation between digits can turn 1.5 into 15.
    s = "".join(normalize("NFKC", text).split()).strip(",。!?").rstrip(".")
    return re.sub(r"(?<![0-9]),|,(?![0-9])", "", s)


def parse_duration_seconds(expr: str) -> tuple[int, str] | None:
    """Parse a duration prefix and its optional trailing label."""
    result = _duration(_compact(expr))
    if result is None:
        return None
    seconds, rest = result
    return seconds, re.sub(rf"^的?{_KIND}", "", rest)


def _alarm_at(hour: int, minute: int, day: str, now: dt.datetime | None) -> dt.datetime:
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        raise ValueError("闹钟时间无效，请再说一次。")
    now = now or dt.datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day == "明" or (not day and target <= now):
        target += dt.timedelta(days=1)
    if target <= now:
        raise ValueError("今天这个时间已经过了，请换个时间。")
    if target.timestamp() - now.timestamp() > 86400:
        raise ValueError("闹钟只能设在未来二十四小时内。")
    return target


def next_alarm(time: str, now: dt.datetime | None = None) -> dt.datetime:
    """Return the next local occurrence of a strict HH:MM value from the admin page."""
    if not isinstance(time, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", time):
        raise ValueError("请使用 24 小时制填写闹钟时间，例如 07:30。")
    hour, minute = map(int, time.split(":"))
    return _alarm_at(hour, minute, "", now)


_ALARM = re.compile(
    r"(?:(?P<day>[今明])天?)?(?P<period>凌晨|早上?|上午|中午|下午|傍晚|晚上?)?"
    rf"(?P<hour>{_INTEGER})(?::(?P<digits>[0-9]{{2}})|[点时](?:钟|整|(?P<part>半|一刻|三刻)|(?P<minute>{_INTEGER})分?)?)"
    r"(?:(?:的?(?P<wake>起床))?的?闹钟|(?:的?闹钟)?(?:叫醒我|叫我|喊我|提醒我)(?P<label>.*))"
)


def _absolute(m: re.Match, now: dt.datetime | None) -> TimerCommand:
    h = parse_cn_number(m["hour"])
    mins = parse_cn_number(m["minute"] or m["digits"] or "0")
    if h is None or mins is None:
        return TimerCommand("error", error="没有听清闹钟时间，请再说一次。")
    hour = int(h)
    minute = {"半": 30, "一刻": 15, "三刻": 45}.get(m["part"], int(mins))
    period = m["period"]
    if ((period in ("下午", "傍晚", "晚上", "晚") and 1 <= hour < 12)
            or (period == "中午" and hour in (1, 2))):
        hour += 12
    if period == "凌晨" and hour == 12:
        hour = 0
    if ((period in ("凌晨", "早", "早上", "上午") and hour >= 12)
            or (period == "中午" and not 11 <= hour <= 14)
            or (period in ("晚", "晚上", "傍晚") and hour <= 12)
            or (period == "下午" and hour < 12)):
        return TimerCommand("error", error="请用二十四小时制再说一次闹钟时间。")
    try:
        when = _alarm_at(hour, minute, m["day"], now)
    except ValueError as exc:
        return TimerCommand("error", error=str(exc))
    return TimerCommand("create", "alarm", label=m["label"] or m["wake"] or "", fire_at=when)


_STOP = {"停", "停一下", "停止", "关掉", "知道了", "我知道了", "关掉闹钟", "关闭闹钟", "停止响铃", "别响了", "关掉这个闹钟"}
_SNOOZE = {"稍后提醒", "稍后提醒我", "等会儿再叫我", "稍后再提醒", "稍后再提醒我", "再响一次", "再睡一会儿", "再睡一会"}
_CANCEL = r"(?:取消掉?|关掉|关闭|删掉|删除|停止)"
_QUERY = r"(?:还剩|还有)(?:多久|多长时间|几分钟|几分几秒|多少秒|多少时间)"
_ADJUST = re.compile(
    r"(?:把|再?给|将)?(?P<target>.*?)再?(?P<op>增加|加上?|延长|推迟|延后|提前|缩短|减少|减掉?)(?P<duration>.+)"
)


def _ring_action(s: str) -> TimerCommand | None:
    if s in _STOP:
        return TimerCommand("stop")
    if s in _SNOOZE:
        return TimerCommand("snooze", seconds=300)
    again = r"(?:叫我(?:起床)?|响(?:一次)?|提醒我)"
    m = re.fullmatch(rf"再(?:睡|等|过|延迟)(.+?)(?:后?再?{again})?|(.+?)后再{again}", s)
    if m:
        duration = _duration(m[1] or m[2])
        if duration and not duration[1]:
            return TimerCommand("snooze", seconds=duration[0])
    return None


def _target(text: str) -> tuple[str, str]:
    text = re.sub(r"^(?:刚才(?:那个)?|那个|这个|我的)的?", "", text)
    match = re.search(rf"{_KIND}$", text)
    if not match:
        return "", text
    return ("alarm" if match[0] == "闹钟" else "timer"), text[:match.start()].removesuffix("的")


def _operation(s: str, context: bool) -> TimerCommand | None:
    cancel = re.fullmatch(rf"{_CANCEL}(.+)|把?(.+?)(?:给我)?{_CANCEL}", s)
    if cancel:
        target = cancel[1] or cancel[2]
        all_tasks = target.startswith(("全部", "所有")) or target.endswith("全部")
        target = re.sub(r"^(?:全部|所有)的?|全部$", "", target)
        kind, label = _target(target)
        if kind or (context and label and not all_tasks):
            return TimerCommand("cancel", kind, label, all=all_tasks)
    query = re.fullmatch(rf"(.*?)(?:{_QUERY}|是?几点(?:响)?)|(?:还有哪些|有哪些|有几个|查看|查询)({_KIND})", s)
    if query:
        kind, label = _target(query[2] or query[1])
        if kind or re.search(rf"{_QUERY}$", s):
            return TimerCommand("query", kind, label)
    adjust = _ADJUST.fullmatch(s)
    if adjust:
        duration = _duration(adjust["duration"])
        if duration and not duration[1]:
            kind, label = _target(adjust["target"])
            if label and not (kind or context or s.startswith(("给", "再给"))):
                return None
            sign = -1 if adjust["op"].startswith(("提前", "缩短", "减")) else 1
            return TimerCommand("adjust", kind, label, sign * duration[0])
    return None


def _countdown(s: str) -> TimerCommand | None:
    relative = re.fullmatch(r"(?:倒计时)?(.+?)(?:之后|以后|后)(?:叫我|提醒我|响一下|告诉我|喊我|提醒$)(.*)", s)
    if relative:
        result = _duration(relative[1])
        if result and not result[1]:
            return TimerCommand("create", "timer", relative[2].removeprefix("去"), result[0])
        return None
    # Either “炖汤倒计时20分钟” / “倒计时20分钟炖汤”, or “炖汤20分钟倒计时”.
    lead = re.fullmatch(r"(.*?)(?:倒计时|计时器?)(.+)", s)
    if lead:
        result = _duration(lead[2])
        if result:
            seconds, label = result
            if not (lead[1] and label):
                return TimerCommand("create", "timer", lead[1].removesuffix("的") or label.removeprefix("提醒我"), seconds)
        elif not lead[1] and _DURATION.match(lead[2]).end():
            return TimerCommand("error", error=_AMOUNT_ERROR)
    tail = re.fullmatch(rf"(.*?)([0-9零〇一二两三四五六七八九十百半].*?)的?{_KIND}(.*)", s)
    if tail:
        result = _duration(tail[2])
        if result and not result[1] and not (tail[1] and tail[3]):
            return TimerCommand("create", "timer", tail[1].removesuffix("的") or tail[3], result[0])
    return None


def parse_timer_command(text: str, *, now: dt.datetime | None = None, ringing: bool = False,
                        context: bool = False) -> TimerCommand | None:
    """Match a whole local command. Keep family schedules and multi-step requests with homeagent."""
    if not text or len(text) > 80:
        return None
    s = _compact(text).removeprefix("请问").removeprefix("请").removeprefix("帮我").removeprefix("给我")
    if not s or any(word in s for word in (
        "微信", "日程", "每天", "每周", "工作日", "每月", "每隔", "然后", "并且", "顺便", "同时帮",
    )):
        return None
    if ringing:
        action = _ring_action(s)
        if action:
            return action
    if s.startswith(("告诉", "提醒", "通知", "别", "不", "先别", "如果", "假如", "为什么", "怎么", "如何",
                     "我不", "我没", "我想知道", "什么是", "你说", "你知道", "能不能不")):
        return None
    change = _operation(s, context)
    if change is not None:
        return change
    if s.startswith(("给", "发消息", "转告")):
        return None
    # In “设一个小时的倒计时” the 一 belongs to the duration, not a filler.
    s = re.sub(r"^(?:设定|设置|设|定|开始|开启?|来)(?:一个(?!半?小时)|个)?", "", s)
    if s.startswith("闹钟"):
        s = re.sub(r"^闹钟(?:设在|设为|定在)?", "", s)
        if not _ALARM.fullmatch(s):
            s += "的闹钟"
    alarm = _ALARM.fullmatch(s)
    command = _absolute(alarm, now) if alarm else _countdown(s)
    if command and command.label:
        # Reject narration, questions and negated requests that would otherwise
        # look like a named countdown (“我不想要” is not a timer label).
        if command.label.endswith(("说", "说了", "吗", "呢", "怎么用", "怎么设", "要不要", "可以吗")):
            return None
        if any(word in command.label for word in ("倒计时", "计时器", "闹钟", "提醒我", "叫我", "后提醒", "是不是")):
            return None
        if command.label.startswith(("和", "或者", "再加")):
            return None
        if len(command.label) > 32 or not command.label.isprintable():
            return TimerCommand("error", error="名称最多三十二个字，请简短一些。")
    return command
