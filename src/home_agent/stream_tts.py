"""Markdown-to-speech cleaning and sentence-level pipelined TTS playback.

Synthesizes sentence N+1 in a background worker while sentence N plays on either
the paired XVF3800 Wi-Fi speaker or local Mac audio output, supporting both
Kokoro MLX and macOS system TTS seamlessly.
"""

from __future__ import annotations

import queue
import re
import threading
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


def clean_for_speech(text: str) -> str:
    """Strip Markdown symbols and URLs so TTS speaks natural Chinese."""
    if not text:
        return ""
    s = _MD_CODE_BLOCK.sub("", text)
    s = _MD_LINK.sub(r"\1", s)
    s = _MD_INLINE_CODE.sub(r"\1", s)
    s = _MD_HEADING.sub("", s)
    s = _MD_BULLET.sub("", s)
    s = _MD_DECOR.sub("", s)
    s = _RAW_URL.sub("", s)
    lines = [line.strip() for line in s.splitlines() if line.strip()]
    return "\n".join(lines).strip()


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
    ) -> bool:
        sentences = split_sentences(text)
        if not sentences:
            return False
        if cancel.is_set():
            return False

        # Single sentence or test player without play_pcm/synth -> direct speak path.
        can_pipeline = (
            len(sentences) > 1
            and self.synth is not None
            and callable(getattr(self.player, "play_pcm", None))
            and callable(getattr(self.player, "output_rate", None))
        )
        if not can_pipeline:
            played_any = False
            for idx, sentence in enumerate(sentences):
                if cancel.is_set():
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

        def producer() -> None:
            try:
                for sentence in sentences:
                    if cancel.is_set():
                        return
                    samples = self.synth(sentence, rate, cancel.is_set)
                    if cancel.is_set() or samples is None:
                        return
                    while not cancel.is_set():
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
                while True:
                    try:
                        clips.put(None, timeout=0.05)
                        break
                    except queue.Full:
                        if cancel.is_set():
                            break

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
                if cancel.is_set():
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
            worker.join(timeout=2.0)

    def _speak_direct(self, sentence: str, cancel: threading.Event, *, generation=None) -> bool:
        try:
            return bool(self.player.speak(sentence, cancel, generation=generation))
        except TypeError:
            return bool(self.player.speak(sentence, cancel))
