"""One warmed local voice for resident replies, announcements and Mac previews."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
import io
from pathlib import Path
import re
import sys
import threading
import time
import wave

import numpy as np

from . import qa_settings
from .usb_voice import (
    USBVoiceError,
    UnsupportedSpeech,
    _SpeechRenderer,
    _resample,
    _synthesize,
    close_system_tts,
    prepare_tts,
    system_voices,
)

MODEL = Path(__file__).resolve().parents[2] / "models" / "kokoro-82m-v1.1-zh-mlx"
VOICES = (
    dict(id="zf_001", label="A", name="清晰女声", speed=1.20),
    dict(id="zm_010", label="B", name="沉稳男声", speed=1.18),
    dict(id="zf_018", label="C", name="柔和女声", speed=1.25),
)
SAMPLE = "地球的天然卫星是月球，也就是我们常说的月亮。"
LOCAL_TRANSITIONS = ("嗯，我想想。", "好，我看看。", "稍等一下啊。")
_TRANSITION_RATE = 24000


def _valid_speed(value) -> bool:
    return type(value) in (float, int) and 0.8 <= value <= 1.5 and round(value, 2) == value


def _validate(data, sys_voices: tuple[dict, ...] = ()):
    if not isinstance(data, dict):
        raise ValueError("请选择可用音色，语速范围为 0.80 到 1.50 倍，最多两位小数。")
    keys = data.keys()
    if keys == {"voice", "speed"}:
        engine = "kokoro"
    elif keys == {"engine", "voice", "speed"} and data["engine"] in ("kokoro", "system"):
        engine = data["engine"]
    else:
        raise ValueError("请选择可用音色，语速范围为 0.80 到 1.50 倍，最多两位小数。")
    if not _valid_speed(data["speed"]) or not isinstance(data["voice"], str):
        raise ValueError("请选择可用音色，语速范围为 0.80 到 1.50 倍，最多两位小数。")
    if engine == "kokoro":
        if not any(data["voice"] == v["id"] for v in VOICES):
            raise ValueError("请选择可用音色，语速范围为 0.80 到 1.50 倍，最多两位小数。")
    else:
        if not sys_voices:
            raise ValueError("本机未找到可用的中文系统语音。")
        if not any(data["voice"] == v["id"] for v in sys_voices):
            raise ValueError("请选择可用的 Mac 中文系统语音。")
    return {"engine": engine, "voice": data["voice"], "speed": float(data["speed"])}


def _trim_silence(samples: np.ndarray, rate: int) -> np.ndarray:
    audible = np.flatnonzero(np.abs(samples) > .001)
    if not audible.size:
        raise USBVoiceError("本地语音返回静音")
    # Retain 30 ms before the earliest detectable sound, including soft initials.
    return samples[max(0, int(audible[0]) - round(rate * .030)):]


class RoomSpeech:
    def __init__(self, path: Path, root: Path = MODEL, *, system_voices_fn=system_voices):
        self.path, self.root = path, root
        self._system_voices_fn = system_voices_fn
        self._renderer = _SpeechRenderer([sys.executable, "-I", "-B", "-u",
                                          str(Path(__file__).with_name("kokoro_worker.py")), str(root)])
        self._requests = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kokoro")
        self._preview = threading.Lock()
        self._retry_at = 0
        self._transitions: tuple[dict, dict[str, bytes]] | None = None

    def installed(self):
        return (self.root.joinpath("deps").is_dir() and self.root.joinpath("config.json").is_file()
                and self.root.joinpath("model.safetensors").is_file()
                and all((self.root / "voices" / (v["id"] + ".npy")).is_file() for v in VOICES))

    def _system_voices(self) -> tuple[dict, ...]:
        return tuple(self._system_voices_fn())

    def _kokoro_running(self) -> bool:
        check = getattr(self._renderer, "is_running", None)
        return bool(check()) if callable(check) else False

    def _stop_kokoro(self) -> None:
        # Serialize teardown with in-flight Kokoro renders so we never close pipes under active reads.
        task = self._requests.submit(self._renderer.close)
        wait([task], timeout=5)

    def _choice(self, sys_voices: tuple[dict, ...] | None = None):
        if sys_voices is None:
            sys_voices = self._system_voices()
        try:
            raw = qa_settings._load(self.path)
        except FileNotFoundError:
            return dict(engine="kokoro", voice=VOICES[0]["id"], speed=VOICES[0]["speed"])
        except (ValueError, OSError, RecursionError):
            raise RuntimeError("无法读取播报设置。") from None
        try:
            return _validate(raw, sys_voices)
        except ValueError:
            # If a previously saved macOS voice was uninstalled, fall back cleanly to the first available one.
            if (isinstance(raw, dict) and raw.keys() == {"engine", "voice", "speed"}
                    and raw["engine"] == "system" and _valid_speed(raw["speed"]) and sys_voices):
                return dict(engine="system", voice=sys_voices[0]["id"], speed=float(raw["speed"]))
            raise RuntimeError("无法读取播报设置。") from None

    def settings(self, update=None):
        sys_voices = self._system_voices()
        if update is not None:
            parsed = _validate(update, sys_voices)
            if parsed["engine"] == "kokoro":
                if not self.installed():
                    raise RuntimeError("请先安装本地语音模型。")
                qa_settings._save(self.path, {"voice": parsed["voice"], "speed": parsed["speed"]})
                close_system_tts()
            else:
                qa_settings._save(self.path, parsed)
                self._retry_at = 0
                self._stop_kokoro()
        choice = self._choice(sys_voices)
        if update is not None and self._transitions is not None and self._transitions[0] != choice:
            self._prepare_transitions(choice)
        return {
            **choice,
            "voices": VOICES,
            "systemVoices": sys_voices,
            "sample": SAMPLE,
            "installed": self.installed(),
            "degraded": choice["engine"] == "kokoro" and time.monotonic() < self._retry_at,
            "kokoroRunning": self._kokoro_running(),
        }

    def _render(self, text, choice, rate, cancelled):
        if cancelled():
            return None
        # A cancelled turn must return immediately. If synthesis already started, let
        # the reader drain its own frame and discard it, keeping MLX warm for the next turn.
        payload = {"text": text, "voice": choice["voice"], "speed": choice["speed"]}
        task = self._requests.submit(self._renderer.render, payload, lambda: False)
        try:
            while not task.done():
                if cancelled():
                    task.cancel()
                    return None
                wait([task], timeout=.025)
            if cancelled():
                return None
            samples = _resample(task.result(), rate)
            trimmed = _trim_silence(samples, rate)
            self._retry_at = 0
            return trimmed
        except UnsupportedSpeech:
            raise
        except USBVoiceError:
            self._retry_at = time.monotonic() + 60
            raise

    def prepare(self):
        try:
            choice = self._choice()
        except RuntimeError:
            choice = dict(engine="kokoro", voice=VOICES[0]["id"], speed=VOICES[0]["speed"])
        self._prepare_engine(choice)
        self._prepare_transitions(choice)

    def _prepare_engine(self, choice):
        if choice["engine"] == "system":
            self._stop_kokoro()
            prepare_tts(voice=choice["voice"], speed=choice["speed"])
            print("[tts] system voice ready", flush=True)
            return
        if self.installed():
            try:
                self._render("你好，今天过得怎么样？", choice, 16000, lambda: False)
                print("[tts] kokoro ready", flush=True)
                return
            except RuntimeError:
                print("[tts] warmup failed, using system voice", flush=True)
        prepare_tts()

    def _prepare_transitions(self, choice):
        # Keep the same framed PCM format as the workers so either output can resample it.
        clips = {}
        for text in LOCAL_TRANSITIONS:
            try:
                samples = self._synthesize_choice(text, choice, _TRANSITION_RATE, lambda: False)
                if samples is not None:
                    trimmed = _trim_silence(samples, _TRANSITION_RATE)
                    clips[text] = _TRANSITION_RATE.to_bytes(4, "little") + trimmed.astype("<f4").tobytes()
            except (RuntimeError, ValueError):
                # Optional clips must not prevent wake-up or normal replies.
                print("[tts] transition warmup failed", flush=True)
                break
        self._transitions = choice, clips

    def synthesize(self, text, rate, cancelled):
        if cancelled():
            return None
        if not text.strip() or len(text) > 240:
            raise USBVoiceError("本地合成只接受 1–240 字的短答")
        try:
            choice = self._choice()
        except RuntimeError:
            return None if cancelled() else _synthesize(text, rate, cancelled)
        cached = self._transitions
        if cached is not None and cached[0] == choice and text in cached[1]:
            return None if cancelled() else _resample(cached[1][text], rate)
        return self._synthesize_choice(text, choice, rate, cancelled)

    def _synthesize_choice(self, text, choice, rate, cancelled):
        if choice["engine"] == "system":
            return None if cancelled() else _synthesize(
                text, rate, cancelled, voice=choice["voice"], speed=choice["speed"]
            )
        if self.installed() and time.monotonic() >= self._retry_at:
            try:
                return self._render(text, choice, rate, cancelled)
            except RuntimeError:
                print("[tts] using system voice for this reply", flush=True)
        if cancelled():
            return None
        return _synthesize(text, rate, cancelled)

    def preview(self, choice):
        sys_voices = self._system_voices()
        parsed = _validate(choice, sys_voices)
        if parsed["engine"] == "kokoro" and not self.installed():
            raise RuntimeError("试听暂不可用。")
        if not self._preview.acquire(blocking=False):
            raise RuntimeError("试听暂不可用。")
        try:
            # Preview never touches the room player and never substitutes another voice.
            if parsed["engine"] == "kokoro":
                audio = self._render(SAMPLE, parsed, 16000, lambda: False)
            else:
                raw = _synthesize(SAMPLE, 16000, lambda: False,
                                  voice=parsed["voice"], speed=parsed["speed"])
                if raw is None:
                    raise RuntimeError("试听暂不可用。")
                audio = _trim_silence(raw, 16000)
            data = io.BytesIO()
            with wave.open(data, "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", ""))
                f.writeframes(np.rint(audio * 32767).astype("<i2").tobytes())
            return data.getvalue()
        finally:
            self._preview.release()

    def preview_text(self, text: str) -> bytes:
        """Synthesize arbitrary short text with the currently saved voice to WAV bytes without touching room output."""
        clean = " ".join(str(text or "").split()).strip()
        if not clean or len(clean) > 600:
            raise ValueError("试听文本需为 1–600 字。")
        choice = self._choice()
        if choice["engine"] == "kokoro" and not self.installed():
            raise RuntimeError("本地语音模型尚未安装，试听暂不可用。")
        if not self._preview.acquire(blocking=False):
            raise RuntimeError("正在试听其他内容，请稍候再试。")
        try:
            chunks: list[np.ndarray] = []
            # Split long announcements cleanly on sentence boundaries so Kokoro stays well within length limits.
            parts = [p.strip() for p in re.split(r"(?<=[。！？；;!?])", clean) if p.strip()]
            if not parts:
                parts = [clean]
            merged: list[str] = []
            for p in parts:
                if merged and len(merged[-1]) + len(p) <= 120:
                    merged[-1] += p
                else:
                    merged.append(p[:200])
            for seg in merged:
                if choice["engine"] == "kokoro":
                    piece = self._render(seg, choice, 16000, lambda: False)
                else:
                    raw = _synthesize(seg, 16000, lambda: False, voice=choice["voice"], speed=choice["speed"])
                    if raw is None:
                        raise RuntimeError("试听合成失败，请稍后重试。")
                    piece = _trim_silence(raw, 16000)
                if piece is not None and len(piece):
                    chunks.append(piece)
                    chunks.append(np.zeros(int(16000 * 0.12), dtype=np.float32))
            if not chunks:
                raise RuntimeError("试听合成失败，请稍后重试。")
            audio = np.concatenate(chunks)
            data = io.BytesIO()
            with wave.open(data, "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", ""))
                f.writeframes(np.rint(np.clip(audio, -1.0, 1.0) * 32767).astype("<i2").tobytes())
            return data.getvalue()
        finally:
            self._preview.release()

    def close(self):
        self._requests.shutdown(cancel_futures=True)
        self._renderer.close()
        close_system_tts()
