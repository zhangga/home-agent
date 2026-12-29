"""Wake and reply ownership, using final local ASR text.

The audio owner supplies a verified speaker and marks playback echo. It must
cancel on loss of audio or identity, check begin_reply just before playback,
and stop audio as soon as the request's cancellation event is set.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field

from pypinyin import Style, lazy_pinyin

from .speakers import MEMBERS

DEFAULT_WAKE_NAMES = ("小维同学",)
_SUFFIX = "同学"
_RESERVED_NAMES = frozenset({
    "不", "别", "不要", "不用", "别再", "不要再", "取消", "别记", "别记这段", "刚才别记", "刚刚别记",
})


def reserved_wake_name(name: str) -> bool:
    return name in _RESERVED_NAMES


def wake_name_forms(name: str) -> tuple[str, ...]:
    """Accept either spelling, without making the suffix a wake word by itself."""
    compact = "".join(name.split())
    short = compact.removesuffix(_SUFFIX)
    if not any(char.isalnum() for char in short) or reserved_wake_name(short):
        return (compact,)
    return short, short + _SUFFIX


def _pronunciation(name: str) -> tuple[str, ...]:
    # Keep syllable boundaries (西安 != 先) and distinguish Latin A from 啊.
    # Convert the whole name so the local dictionary can disambiguate 音乐 etc.
    return tuple(lazy_pinyin(name, style=Style.NORMAL,
                             errors=lambda run: ["=" + char.casefold() for char in run]))


@dataclass(frozen=True, slots=True)
class WakeRequest:
    question: str = field(repr=False)
    speaker: str | None
    cancelled: threading.Event = field(repr=False)


class WakeTurn:
    """Thread-safe gate between final ASR, one answer worker and the player."""

    def __init__(self, word: str | tuple[str, ...] = DEFAULT_WAKE_NAMES, *, followup_s: float = 6.0,
                 reply_s: float = 10.0, clock=time.monotonic):
        names = (word,) if isinstance(word, str) else word
        if (not isinstance(names, tuple) or not names
                or any(not isinstance(name, str) or not name.strip() for name in names)
                or not all(math.isfinite(t) and t > 0 for t in (followup_s, reply_s))):
            raise ValueError("需要有效的唤醒词和等待时间")
        self._names = tuple(name.strip() for name in names)
        compact = {form for name in self._names for form in wake_name_forms(name)}
        if DEFAULT_WAKE_NAMES[0] in compact:
            compact.update(wake_name_forms("小V"))  # Existing ASR spelling with a literal letter.
        self._readings: dict[int, set[tuple[str, ...]]] = {}
        for name in compact:
            self._readings.setdefault(len(name), set()).add(_pronunciation(name))
        self._longest = max(self._readings)
        self._followup_s, self._reply_s = followup_s, reply_s
        self._clock = clock
        self._lock = threading.Lock()
        self._mode = "normal"
        self._speaker: str | None = None
        self._deadline: float | None = None
        self._current: threading.Event | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return self._names

    def _reset(self) -> None:
        if self._current is not None:
            self._current.set()
        self._current = self._speaker = self._deadline = None

    def cancel(self) -> None:
        """Invalidate both an outstanding question and a wake awaiting speech."""
        with self._lock:
            self._reset()

    def set_mode(self, mode: str) -> None:
        if mode not in ("normal", "guest", "off"):
            raise ValueError("未知的客厅模式")
        with self._lock:
            if mode != self._mode:
                self._reset()
                self._mode = mode

    def observe_speaker(self, speaker: str | None) -> None:
        """Withdraw a previous speaker's turn before potentially slow ASR."""
        with self._lock:
            member = speaker if self._mode == "normal" and speaker in MEMBERS else None
            if member != self._speaker:
                self._reset()

    def has_pending_reply(self) -> bool:
        """True during a query or playback, when speaker changes are urgent."""
        with self._lock:
            return self._current is not None

    def waiting(self, *, speech_start_at: float | None = None) -> bool:
        with self._lock:
            start = self._clock() if speech_start_at is None else speech_start_at
            return (self._current is None and self._deadline is not None
                    and start < self._deadline)

    def acknowledged(self) -> None:
        """Give the caller the full window after the local acknowledgement finishes."""
        with self._lock:
            if self._current is None and self._deadline is not None:
                self._deadline = self._clock() + self._followup_s

    def _prefix_end(self, text: str) -> int:
        """Match only name-length prefixes. Never cache transcripts or rewrite a question."""
        prefix = ""
        end = 0
        for index, char in enumerate(text, 1):
            if char.isspace():
                continue
            prefix += char
            readings = self._readings.get(len(prefix))
            if readings and _pronunciation(prefix) in readings and not reserved_wake_name(prefix):
                end = index  # A longer name wins, including over an exact shorter spelling.
            if len(prefix) == self._longest:
                break
        if end and text[end:].lstrip().startswith(("风", "尔")):
            name = "".join(text[:end].split())
            if name.casefold() == "mike" or _pronunciation(name) == ("mai", "ke"):
                return 0  # 麦克风 and 迈克尔 are not directed requests.
        return end

    def starts_with_wake(self, text: str) -> bool:
        return bool(self._prefix_end(text))

    def without_wake_name(self, text: str) -> str:
        """Inspect a ringing command without starting a new conversation."""
        return text[self._prefix_end(text):].lstrip(" \t\n，。！？：、…,.!?:")

    def _start(self, question, member, now):
        self._speaker = member
        self._current = threading.Event()
        self._deadline = now + self._reply_s
        return WakeRequest(question, member, self._current)

    def hear(self, text: str, speaker: str | None = None, *, echo: bool = False,
             allow_wake: bool = True, speech_start_at: float | None = None) -> WakeRequest | None:
        """Consume one complete utterance. No text is retained by the gate."""
        if echo:
            return None
        with self._lock:
            if self._mode == "off":
                return None
            # The pre-enrollment "家人" fallback is not an identity.
            member = speaker if self._mode == "normal" and speaker in MEMBERS else None
            now = self._clock()
            # A question may finish (and reach ASR) well after the user started talking.
            start = now if self._current is not None or speech_start_at is None else speech_start_at
            if member != self._speaker or (self._deadline is not None and start >= self._deadline):
                self._reset()
            text = text.strip()
            if allow_wake and (end := self._prefix_end(text)):
                self._reset()
                self._speaker = member
                text = text[end:].lstrip(" \t\n，。！？：、…,.!?:")
                if not text:
                    self._deadline = now + self._followup_s
                    return None
            elif self._current is not None or self._deadline is None:
                return None
            elif not text:
                self._reset()
                return None

            return self._start(text, member, now)

    def begin_reply(self, request: WakeRequest) -> bool:
        """Claim this answer once. Old workers cannot interrupt a newer turn."""
        with self._lock:
            if request.cancelled is not self._current or self._deadline is None:
                return False
            if request.cancelled.is_set() or self._clock() >= self._deadline:
                self._reset()
                return False
            self._deadline = None  # Playback can outlast the model response timeout.
            return True

    def finish(self, request: WakeRequest) -> None:
        """Release this turn after playback or an error."""
        with self._lock:
            if request.cancelled is self._current:
                self._current = self._speaker = self._deadline = None
