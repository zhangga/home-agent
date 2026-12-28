"""Opt-in XVF3800 duplex audio for the isolated voice trial on macOS."""

from __future__ import annotations

import atexit
import json
import math
import os
import queue
import select
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator

import numpy as np
from scipy.signal import resample_poly

from .udp_audio import AudioFrame, StreamStats


class USBVoiceError(RuntimeError):
    """A hardware or speech error safe to report without disclosing the text."""


class UnsupportedSpeech(USBVoiceError):
    """A healthy worker declined the whole sentence."""


@dataclass(frozen=True)
class USBDevice:
    index: int
    rate: int
    outputs: int


def _audio():
    try:
        import sounddevice
    except (ImportError, OSError) as exc:
        raise USBVoiceError("USB 试验需要 sounddevice 和 PortAudio") from exc
    return sounddevice


def check_device(device_name: str, *, channel: int = 0) -> USBDevice:
    """Enumerate only. Never let PortAudio resolve a partial or default name."""
    name = device_name.casefold()
    if ("xvf3800" not in name and "respeaker" not in name) or any(
        marker in name for marker in ("macbook", "built-in", "内置", "aggregate", "聚集设备")
    ):
        raise USBVoiceError("请指定 XVF3800 或 ReSpeaker 阵列设备的完整名称")
    sd = _audio()
    try:
        matches = [(i, d) for i, d in enumerate(sd.query_devices()) if d["name"] == device_name]
    except sd.PortAudioError as exc:
        raise USBVoiceError("无法枚举 USB 音频设备") from exc
    if len(matches) != 1:
        raise USBVoiceError("未找到唯一的指定阵列，不使用系统默认设备")
    index, dev = matches[0]
    if not 0 <= channel < dev["max_input_channels"] or dev["max_output_channels"] < 1:
        raise USBVoiceError("指定阵列需同时提供选定的输入声道和音箱输出")
    if dev["default_samplerate"] not in (16000, 48000):
        raise USBVoiceError("阵列当前采样率不支持，请核对 16 kHz 或 48 kHz 模式")
    return USBDevice(index, int(dev["default_samplerate"]), min(2, dev["max_output_channels"]))


# Launch Swift once. Each JSON line on stdin yields a length-prefixed PCM
# buffer on stdout. AVFoundation.write never opens a playback device.
_RENDER = r"""
import AVFoundation
guard let defaultVoice = AVSpeechSynthesisVoice(language: "zh-CN") else { exit(2) }
let synth = AVSpeechSynthesizer()
let output = FileHandle.standardOutput
struct Request: Decodable {
    let text: String
    let voice: String?
    let rate: Float?
}
func receive() {
    DispatchQueue.global().async {
        guard let line = readLine() else { exit(0) }
        DispatchQueue.main.async { render(line) }
    }
}
func render(_ line: String) {
    let data = Data(line.utf8)
    let text: String
    var voice = defaultVoice
    var customRate: Float? = nil
    if let req = try? JSONDecoder().decode(Request.self, from: data) {
        text = req.text
        if let id = req.voice, !id.isEmpty, let chosen = AVSpeechSynthesisVoice(identifier: id) {
            voice = chosen
        }
        customRate = req.rate
    } else if let plain = try? JSONDecoder().decode(String.self, from: data) {
        text = plain
    } else {
        exit(1)
    }
    let speech = AVSpeechUtterance(string: text)
    speech.voice = voice
    if let r = customRate {
        speech.rate = max(AVSpeechUtteranceMinimumSpeechRate, min(AVSpeechUtteranceMaximumSpeechRate, r))
    }
    var rate: UInt32 = 0
    var samples = Data()
    synth.write(speech) { buffer in
        guard let audio = buffer as? AVAudioPCMBuffer else { exit(3) }
        // The final buffer has zero frames or one silent frame.
        if audio.frameLength <= 1 {
            var size = UInt32(samples.count + 4)
            output.write(Data(bytes: &size, count: 4))
            output.write(Data(bytes: &rate, count: 4))
            output.write(samples)
            receive()
            return
        }
        guard let channels = audio.floatChannelData, audio.format.channelCount == 1 else { exit(4) }
        if rate == 0 { rate = UInt32(audio.format.sampleRate) }
        guard audio.format.sampleRate == Double(rate) else { exit(5) }
        samples.append(Data(bytes: channels[0], count: Int(audio.frameLength) * 4))
    }
}
receive()
RunLoop.main.run()
"""

_LIST_VOICES = r"""
import AVFoundation
import Foundation
struct VoiceInfo: Encodable {
    let id: String
    let name: String
    let language: String
    let quality: Int
}
let items = AVSpeechSynthesisVoice.speechVoices()
    .filter { $0.language.lowercased().hasPrefix("zh") }
    .map { VoiceInfo(id: $0.identifier, name: $0.name, language: $0.language, quality: $0.quality.rawValue) }
if let data = try? JSONEncoder().encode(items), let text = String(data: data, encoding: .utf8) {
    print(text)
}
"""

_LANG_ORDER = {"zh-cn": 0, "zh-tw": 1, "zh-hk": 2}
_LANG_LABEL = {"zh-cn": "普通话", "zh-tw": "台湾普通话", "zh-hk": "粤语"}
_voices_lock = threading.Lock()
_cached_voices: tuple[dict, ...] | None = None


def _speed_to_av_rate(speed: float) -> float:
    """Map user speed multiplier (0.80-1.50, default 1.00) to AVSpeechUtterance rate."""
    if speed <= 1.0:
        return max(0.1, round(0.50 + (speed - 1.0) * 0.50, 4))
    return min(0.9, round(0.50 + (speed - 1.0) * 0.20, 4))


def system_voices(*, refresh: bool = False) -> tuple[dict, ...]:
    """Enumerate installed macOS Chinese system voices (Mandarin, Taiwan, Cantonese)."""
    global _cached_voices
    with _voices_lock:
        if _cached_voices is not None and not refresh:
            return _cached_voices
        try:
            res = subprocess.run(
                ["/usr/bin/swift", "-e", _LIST_VOICES],
                capture_output=True, text=True, timeout=10, check=False,
            )
            raw = json.loads(res.stdout) if res.returncode == 0 and res.stdout.strip() else []
        except (OSError, ValueError, subprocess.SubprocessError):
            raw = []
        items = []
        seen = set()
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            vid, name, lang = entry.get("id"), entry.get("name"), entry.get("language")
            quality = entry.get("quality", 1)
            if (not isinstance(vid, str) or not vid or vid in seen
                    or not isinstance(name, str) or not name or not isinstance(lang, str)):
                continue
            seen.add(vid)
            lang_key = lang.replace("_", "-").casefold()
            if not lang_key.startswith("zh"):
                continue
            suffix = "（优质）" if isinstance(quality, int) and quality >= 3 else (
                "（增强）" if quality == 2 else ""
            )
            items.append((
                _LANG_ORDER.get(lang_key, 3),
                0 if name.casefold() == "tingting" else 1,
                -(quality if isinstance(quality, int) else 1),
                name.casefold(),
                dict(
                    id=vid,
                    name=f"{name}{suffix}",
                    label=_LANG_LABEL.get(lang_key, "中文"),
                    language=lang,
                    speed=1.0,
                ),
            ))
        items.sort(key=lambda row: row[:4])
        _cached_voices = tuple(row[4] for row in items)
        return _cached_voices


class _SpeechRenderer:
    """Serialize JSON requests to a persistent worker returning framed float32 PCM."""

    def __init__(self, command=None):
        self._lock = threading.Lock()
        self._proc = None
        self._command = command or ["/usr/bin/swift", "-e", _RENDER]

    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def close(self):
        proc, self._proc = self._proc, None
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()

    @staticmethod
    def _read(pipe, size, deadline, cancelled):
        data = bytearray()
        while len(data) < size:
            if cancelled():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise USBVoiceError("本地语音合成超时")
            if not select.select([pipe], [], [], min(remaining, 0.025))[0]:
                continue
            block = os.read(pipe.fileno(), min(size - len(data), 65536))
            if not block:
                raise USBVoiceError("中文语音合成中断，请检查本地中文声音和 Swift 命令行工具")
            data.extend(block)
        return data

    def render(self, text, cancelled):
        with self._lock:
            if cancelled():
                return None
            complete = False
            try:
                if self._proc is None or self._proc.poll() is not None:
                    self.close()
                    self._proc = subprocess.Popen(
                        self._command, stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                    )
                proc = self._proc
                deadline = time.monotonic() + 12
                proc.stdin.write(json.dumps(text, ensure_ascii=False).encode("utf-8") + b"\n")
                header = self._read(proc.stdout, 4, deadline, cancelled)
                if header is None:
                    return None
                size = int.from_bytes(header, "little")
                if size == 0 and isinstance(text, dict):
                    complete = True
                    raise UnsupportedSpeech("本地语音不支持这段文字")
                if not 8 <= size <= 32 * 1024 * 1024 or size % 4:
                    raise USBVoiceError("本地合成返回了无效音频长度")
                pcm = self._read(proc.stdout, size, deadline, cancelled)
                complete = pcm is not None
                return pcm
            except OSError as exc:
                raise USBVoiceError("无法运行本地合成，请检查 Swift 命令行工具") from exc
            finally:
                # Never let a late or partially read reply become the next turn.
                if not complete:
                    self.close()


_speech = _SpeechRenderer()
atexit.register(_speech.close)


def close_system_tts() -> None:
    """Terminate any idle macOS speech worker process."""
    with _speech._lock:
        _speech.close()


def prepare_tts(*, voice: str | None = None, speed: float | None = None) -> None:
    """Warm the local Chinese voice before listening. Discard the audio."""
    _synthesize("好。", 16000, lambda: False, voice=voice, speed=speed)


def _synthesize(
    text: str,
    rate: int,
    cancelled: Callable[[], bool],
    *,
    voice: str | None = None,
    speed: float | None = None,
) -> np.ndarray | None:
    if not text.strip() or len(text) > 240:
        raise USBVoiceError("本地合成只接受 1–240 字的短答")
    if voice is None and speed is None:
        payload: str | dict = text
    else:
        payload = {"text": text}
        if voice:
            payload["voice"] = voice
        if speed is not None:
            payload["rate"] = _speed_to_av_rate(speed)
    pcm = _speech.render(payload, cancelled)
    if pcm is None or cancelled():
        return None
    return _resample(pcm, rate)


def _resample(pcm, rate):
    source_rate = int.from_bytes(pcm[:4], "little")
    samples = np.frombuffer(pcm, dtype="<f4", offset=4)
    if not 8000 <= source_rate <= 96000 or not np.isfinite(samples).all():
        raise USBVoiceError("本地合成返回了无效音频")
    unit = math.gcd(rate, source_rate)
    return np.clip(resample_poly(samples, rate // unit, source_rate // unit), -1, 1)


@dataclass
class _Reply:
    cancel: threading.Event
    done: threading.Event = field(default_factory=threading.Event)
    samples: np.ndarray | None = None
    offset: int = 0


class USBVoice:
    """One explicitly bound stream. Consume frames continuously, speak on a worker."""

    def __init__(self, device_name: str, *, channel: int = 0):
        self.device_name = device_name
        self.channel = channel
        self.stats = StreamStats()
        self.playing = threading.Event()
        self.disconnected = threading.Event()
        self.first_output_at: float | None = None
        self._stream = None
        self._input = queue.Queue(maxsize=50)  # Never accumulate more than 1 s of speech.
        self._lock = threading.Lock()
        self._reply: _Reply | None = None

    def __enter__(self) -> USBVoice:
        if self._stream is not None or self.disconnected.is_set():
            raise USBVoiceError("断开后请重新核对设备并创建新会话")
        dev = check_device(self.device_name, channel=self.channel)
        sd = _audio()
        self._rate = dev.rate
        try:
            self._stream = sd.Stream(
                device=(dev.index, dev.index), channels=(self.channel + 1, dev.outputs),
                samplerate=dev.rate, blocksize=dev.rate // 50, dtype="float32",
                callback=self._duplex, finished_callback=self.disconnected.set,
            )
            self._stream.start()
        except sd.PortAudioError as exc:
            self.close()
            raise USBVoiceError("无法打开指定阵列的双向音频，请核对设备和麦克风权限") from exc
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.disconnected.set()
        self.stop_playback()
        if self._stream is not None:
            self._stream.close()  # PortAudio discards unplayed buffers on close.
            self._stream = None
        while not self._input.empty():
            try:
                self._input.get_nowait()
            except queue.Empty:
                break

    def _duplex(self, inputs, outputs, n, timing, status):
        outputs.fill(0)
        if status or self.disconnected.is_set():
            self.disconnected.set()
            return
        try:
            self._input.put_nowait((time.monotonic(), inputs[:, self.channel:self.channel + 1].copy()))
        except queue.Full:
            self.disconnected.set()
            return
        with self._lock:
            reply = self._reply
            if reply is None or reply.samples is None or reply.cancel.is_set() or self.disconnected.is_set():
                self.playing.clear()
                return
            block = reply.samples[reply.offset:reply.offset + n]
            if block.size:
                self.playing.set()
                outputs[:len(block)] = block[:, None]
                if self.first_output_at is None and block.any():
                    self.first_output_at = time.monotonic()
                reply.offset += len(block)
            else:
                self.playing.clear()
                reply.done.set()

    def frames(self) -> Iterator[AudioFrame | None]:
        """Yield the selected mono channel for speech_stream.utterances(channel=0)."""
        if self._stream is None:
            raise USBVoiceError("USB 阵列尚未开启")
        seq = 0
        last = time.monotonic()
        while not self.disconnected.is_set():
            try:
                now, samples = self._input.get(timeout=0.05)
            except queue.Empty:
                if time.monotonic() - last >= 1:
                    break
                continue
            if self.disconnected.is_set() or time.monotonic() - now >= 1:
                break
            last = now
            self.stats.update(seq, now)
            yield AudioFrame(seq, self._rate, 1, 0, seq * 20, now, "usb", samples)
            seq += 1
        self.close()
        yield None

    def stop_playback(self):
        with self._lock:
            self._reply = None
            self.playing.clear()

    def speak(self, text: str, cancel: threading.Event) -> bool:
        """Return False if stopped, superseded or disconnected, even during synthesis."""
        if cancel.is_set() or self.disconnected.is_set():
            return False
        if self._stream is None:
            raise USBVoiceError("USB 阵列尚未开启")
        reply = _Reply(cancel)
        with self._lock:
            self._reply = reply
            self.first_output_at = None
            self.playing.clear()

        def cancelled():
            return cancel.is_set() or self.disconnected.is_set() or self._reply is not reply

        try:
            samples = _synthesize(text, self._rate, cancelled)
            if samples is None or cancelled():
                return False
            reply.samples = samples
            deadline = time.monotonic() + len(samples) / self._rate + 1
            while not cancelled():
                if reply.done.wait(0.02):
                    if not cancelled() and self.first_output_at is None:
                        raise USBVoiceError("没有提交有效的回答音频")
                    return not cancelled()
                if time.monotonic() > deadline:
                    self.disconnected.set()
                    raise USBVoiceError("阵列播放超时，请检查 USB 连接")
            return False
        finally:
            with self._lock:
                if self._reply is reply:
                    self._reply = None
                    self.playing.clear()
