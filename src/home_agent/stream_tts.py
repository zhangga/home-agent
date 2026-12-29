"""Markdown-to-speech cleaning and sentence-level pipelined TTS playback.

Synthesizes sentence N+1 in a background worker while sentence N plays on either
the paired XVF3800 Wi-Fi speaker or local Mac audio output, supporting both
Kokoro MLX and macOS system TTS seamlessly.
"""

from __future__ import annotations

import queue
import re
import threading
from datetime import date
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    import numpy as np

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_CODE_BLOCK = re.compile(r"```[\s\S]*?```")
_MD_INLINE_CODE = re.compile(r"`([^`]*)`")
_MD_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_BULLET = re.compile(r"(?m)^\s*[-*•]\s+")
_MD_DECOR = re.compile(r"[*_~]+")
_RAW_URL = re.compile(r"https?://\S+")
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？!?；;\n])")
_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_TIME = re.compile(r"(?<!\d)(?<!\d[:：])([01]?\d|2[0-3])[:：]([0-5]\d)(?:[:：]([0-5]\d))?(?![\d:：])")
_TEMPERATURE = re.compile(
    r"(?<![\d.])([-−]?\d+(?:\.\d+)?)[ \t]*"
    r"(?:(?:℃|°[Cc]|度)?[ \t]*[-–—~～至到][ \t]*([-−]?\d+(?:\.\d+)?)[ \t]*)?(?:℃|°[Cc]|度)"
)
_CODE = re.compile(r"(验证码\s*(?:是|为)?\s*[:：]?\s*)([0-9]{4,6})(?![0-9A-Za-z-])")
_PICKUP = re.compile(
    r"((?:取件码|提货码|取货码|自提码)\s*(?:是|为)?\s*[:：]?\s*)"
    r"([0-9A-Za-z][0-9A-Za-z-]{0,22}[0-9A-Za-z])(?![0-9A-Za-z-])"
)
_UNITS = {"km/h": "公里每小时", "km": "公里", "kg": "千克", "cm": "厘米", "mm": "毫米", "ml": "毫升"}
_MEASURE = re.compile(r"(\d+(?:\.\d+)?)\s*(km/h|km|kg|cm|mm|ml)(?![A-Za-z0-9/])", re.I)


def normalize_for_speech(text: str) -> str:
    """Expand unambiguous written forms for both Chinese voices, never for storage."""
    def spoken_date(match: re.Match) -> str:
        try:
            day = date(*map(int, match.groups()))
        except ValueError:
            return match[0]
        return f"{day.year}年{day.month}月{day.day}日"

    def spoken_time(match: re.Match) -> str:
        hour, minute, second = match.groups()
        suffix = "整" if minute == "00" and second is None else f"{minute}分"
        return f"{int(hour)}点{suffix}" + (f"{second}秒" if second else "")

    def spoken_temperature(match: re.Match) -> str:
        values = ["零下" + value[1:] if value[0] in "-−" else value
                  for value in match.groups() if value]
        return "到".join(values) + "度"

    def pickup_code(match: re.Match) -> str:
        code = match[2]
        if not any(c.isdigit() for c in code) or "--" in code:
            return match[0]
        def group(part):
            return "、".join("零一二三四五六七八九"[int(c)] if c.isdigit() else c.upper() for c in part)
        return match[1] + "，".join(group(part) for part in code.split("-"))

    text = _PICKUP.sub(pickup_code, text)
    text = _DATE.sub(spoken_date, text)
    text = re.sub(r"(?<=[:：]\d\d)[ \t]*[-–—~～][ \t]*(?=\d{1,2}[:：]\d\d)", "到", text)
    text = _TIME.sub(spoken_time, text)
    # Read only explicitly labelled codes digit by digit. Keep leading zeroes.
    text = _CODE.sub(lambda m: m[1] + "、".join("零一二三四五六七八九"[int(n)] for n in m[2]), text)
    text = _TEMPERATURE.sub(spoken_temperature, text)
    text = re.sub(r"(\d+(?:\.\d+)?)\s*[%％]", r"百分之\1", text)
    text = _MEASURE.sub(lambda m: m[1] + _UNITS[m[2].lower()], text)
    text = re.sub(r"(?<![a-z])wi[-‑ ]?fi(?![a-z])", "无线网络", text, flags=re.I)
    return re.sub(r"(?<![a-z])app(?![a-z])", "应用", text, flags=re.I)


def clean_for_speech(text: str) -> str:
    """Strip Markdown symbols and URLs so TTS speaks natural Chinese."""
    if not text:
        return ""
    s = _MD_CODE_BLOCK.sub("", text)
    s = _MD_LINK.sub(r"\1", s)
    s = _MD_INLINE_CODE.sub(r"\1", s)
    s = _MD_HEADING.sub("", s)
    s = _MD_BULLET.sub("", s)
    s = re.sub(r"(?<=[\d℃度Cc])[ \t]*[~～][ \t]*(?=[-−]?\d)", "到", s)
    s = _MD_DECOR.sub("", s)
    s = _RAW_URL.sub("", s)
    lines = [line.strip() for line in s.splitlines() if line.strip()]
    return normalize_for_speech("\n".join(lines).strip())


def split_sentences(text: str, *, min_chars: int = 6, max_chars: int = 120) -> list[str]:
    """Split cleaned text into natural spoken sentences for pipelined synthesis."""
    cleaned = clean_for_speech(text)
    if not cleaned:
        return []
    raw_parts = [p.strip() for p in _SENTENCE_SPLIT.split(cleaned) if p.strip()]
    merged: list[str] = []
    for part in raw_parts:
        # Break unusually long run-on segments at Chinese commas.
        chunks = [part]
        if len(part) > max_chars:
            chunks = [c.strip() for c in re.split(r"(?<=[，,])", part) if c.strip()]
        for chunk in chunks:
            if merged and len(merged[-1]) < min_chars:
                merged[-1] = merged[-1] + chunk
            elif merged and len(chunk) < min_chars and len(merged[-1]) + len(chunk) <= max_chars:
                merged[-1] = merged[-1] + chunk
            else:
                merged.append(chunk)
    # Voice transcripts can omit all punctuation. Keep every chunk within
    # the synthesizer's input limit even after merging short fragments.
    return [s[i:i + max_chars] for s in merged for i in range(0, len(s), max_chars)]


class PipelinedSpeaker:
    """Sentence-level producer/consumer playback over any player supporting speak/play_pcm."""

    def __init__(self, player, synth: Callable[[str, int, Callable[[], bool]], np.ndarray | None] | None = None):
        self.player = player
        self.synth = synth

    def speak_text(
        self,
        text: str,
        cancel: threading.Event,
        *,
        generation=None,
        on_first_audio: Callable[[], None] | None = None,
        can_play: Callable[[], bool] | None = None,
    ) -> bool:
        sentences = split_sentences(text)
        if not sentences:
            return False
        if cancel.is_set():
            return False

        # Guarded playback must check permissions after synthesis too, even
        # for a single sentence. Simple players can only check before speak().
        can_pipeline = (
            (len(sentences) > 1 or can_play is not None)
            and self.synth is not None
            and callable(getattr(self.player, "play_pcm", None))
            and callable(getattr(self.player, "output_rate", None))
        )
        if not can_pipeline:
            played_any = False
            for idx, sentence in enumerate(sentences):
                if cancel.is_set() or (can_play is not None and not can_play()):
                    return False
                ok = self._speak_direct(sentence, cancel, generation=generation)
                if not ok:
                    return False
                if idx == 0 and on_first_audio:
                    on_first_audio()
                played_any = True
            return played_any

        rate = int(self.player.output_rate())
        clips: queue.Queue[tuple[np.ndarray, int] | Exception | None] = queue.Queue(maxsize=2)
        finished = threading.Event()

        def cancelled() -> bool:
            return cancel.is_set() or finished.is_set()

        def producer() -> None:
            try:
                for sentence in sentences:
                    if cancelled():
                        return
                    samples = self.synth(sentence, rate, cancelled)
                    if cancelled() or samples is None:
                        return
                    while not cancelled():
                        try:
                            clips.put((samples, rate), timeout=0.02)
                            break
                        except queue.Full:
                            continue
            except Exception as exc:
                try:
                    clips.put(exc, timeout=0.1)
                except queue.Full:
                    pass
            finally:
                while not cancelled():
                    try:
                        clips.put(None, timeout=0.05)
                        break
                    except queue.Full:
                        continue

        worker = threading.Thread(target=producer, name="tts-pipeline", daemon=True)
        worker.start()
        played = 0
        try:
            while not cancel.is_set():
                try:
                    item = clips.get(timeout=0.05)
                except queue.Empty:
                    if not worker.is_alive():
                        break
                    continue
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                samples, sample_rate = item
                if cancel.is_set() or (can_play is not None and not can_play()):
                    return False
                ok = self.player.play_pcm(samples, sample_rate, cancel, generation=generation)
                if not ok:
                    return False
                played += 1
                if played == 1 and on_first_audio:
                    on_first_audio()
            # A missing synthesis result also ends the producer. A partial
            # announcement must not count as completed playback.
            return played == len(sentences) and not cancel.is_set()
        finally:
            # Release a blocked producer without cancelling a caller's whole turn.
            finished.set()
            worker.join(timeout=2.0)

    def _speak_direct(self, sentence: str, cancel: threading.Event, *, generation=None) -> bool:
        try:
            return bool(self.player.speak(sentence, cancel, generation=generation))
        except TypeError:
            return bool(self.player.speak(sentence, cancel))
