"""Exact, local controls for the room speaker. Other requests stay with homeagent."""
from __future__ import annotations

from dataclasses import dataclass
from unicodedata import normalize

from .home_store import DEFAULT_OUTPUT_VOLUME, HouseholdStore
from .local_timer import parse_cn_number

_REPEAT = {
    "再说一遍", "再说一次", "重复一下", "重复一遍", "再重复一遍", "复述一下", "复述一遍",
    "再念一遍", "再播一遍", "再讲一遍", "再读一遍",
    "没听清", "没听清楚", "我没听清", "刚才没听清", "刚才没听清再说一遍", "没听清再说一遍",
}
_STEPS = {
    phrase: step
    for word, step in (("大", 1), ("小", -1))
    for phrase in (
        f"{word}声点", f"{word}声一点", f"{word}点声", f"调{word}音量", f"再{word}声一点", f"再{word}声点",
        f"声音{word}点", f"声音{word}一点", f"音量{word}点", f"音量{word}一点",
        f"音量调{word}", f"音量调{word}一点", f"声音调{word}", f"声音调{word}一点",
    )
}
_TARGETS = tuple(noun + verb for noun in ("音量", "声音") for verb in ("调到", "调成", "设为", "设置为", "设置到", "调至"))


@dataclass(frozen=True)
class PlaybackCommand:
    action: str
    value: int = 0
    alarm: bool = False


def playback_command(text: str, *, volume_context: bool = False) -> PlaybackCommand | None:
    if len(text) > 40:
        return None
    words = "".join(normalize("NFKC", text).split()).strip(",。.!?").removeprefix("请").removeprefix("帮我")
    words = words.replace(",", "")
    if words in _REPEAT:
        return PlaybackCommand("repeat")
    if volume_context and words in ("大一点", "小一点", "再大一点", "再小一点"):
        return PlaybackCommand("step", 1 if "大" in words else -1)
    words = words.removeprefix("把")
    for name in ("闹钟", "响铃"):
        if words.startswith(name):
            return _volume_command(words[len(name):].removeprefix("的"), alarm=True)
    return _volume_command(words, alarm=False)


def _volume_command(words: str, *, alarm: bool) -> PlaybackCommand | None:
    if words in _STEPS:
        return PlaybackCommand("step", _STEPS[words], alarm)
    if words in ("恢复默认音量", "音量恢复默认", "音量恢复默认值", "恢复默认声音"):
        return PlaybackCommand("volume", round(DEFAULT_OUTPUT_VOLUME * 100), alarm)
    if words in ("音量多少", "现在音量多少", "现在音量是多少", "音量是多少"):
        return PlaybackCommand("query", alarm=alarm)
    for prefix in _TARGETS:
        if not words.startswith(prefix):
            continue
        number = words[len(prefix):].removeprefix("百分之").removesuffix("%")
        if number.isdecimal() and len(number) <= 3:
            return PlaybackCommand("volume", int(number), alarm)
        if number == "一百" or (1 <= len(number) <= 3 and all(n in "零一二两三四五六七八九十" for n in number)):
            value = parse_cn_number(number)
            if value is not None:
                return PlaybackCommand("volume", int(value), alarm)
        break
    return None


def adjust_volume(store: HouseholdStore, command: PlaybackCommand) -> str:
    if command.action == "step":
        settings = store.update_output_settings({}, step=command.value, alarm=command.alarm)
    elif command.action == "volume":
        if not 20 <= command.value <= 100:
            return "音量可以设在百分之二十到百分之一百之间。"
        key = "alarm_volume" if command.alarm else "output_volume"
        settings = store.update_output_settings({key: command.value / 100})
    else:
        settings = store.get_output_settings()
    if command.alarm:
        return f"响铃音量百分之{round(settings['alarm_volume'] * 100)}。"
    suffix = "，夜间轻声中" if settings["night_whisper_active"] else ""
    return f"音量百分之{round(settings['output_volume'] * 100)}{suffix}。"
