"""Trial and resident playback on the microphone's existing authenticated socket."""

from __future__ import annotations

import socket
import struct
import sys
import threading
import time

import numpy as np

from .udp_audio import UdpAudioReceiver
from .usb_voice import USBVoiceError, _synthesize
from .wifi_audio import FRAMES, PLAY, STOP, load_pair


class PlaybackError(RuntimeError):
    """A bounded device diagnosis. Never use exception text as a history label."""

    _reasons = {
        "busy": "播放通道忙",
        "invalid_audio": "音频无效",
        "silent": "音频静音",
        "send_late": "发送延迟过高",
        "loss": "缺块",
        "ack_timeout": "确认超时",
    }

    def __init__(self, reason: str, *, missing: int = 0):
        self.reason = reason
        self.detail = self._reasons[reason]
        self.missing = missing
        message = self.detail
        if reason == "loss":
            message = f"阵列播放丢失 {missing} 个音频块"
        elif reason == "ack_timeout":
            message = "未收到阵列的末帧写入确认"
        super().__init__(message)


def log_turn_error(stage: str, reason: str, *, missing: int = 0) -> None:
    """Only fixed codes and counts. Never log exceptions or spoken text."""
    extra = f" missing={missing}" if missing else ""
    print(f"[wake] stage={stage} reason={reason}{extra} at={time.strftime('%H:%M:%S')}", flush=True)


def report_playback_error(stage: str, exc: Exception) -> str:
    reason, detail, missing = "failed", "播报失败", 0
    if isinstance(exc, PlaybackError):
        reason, detail, missing = exc.reason, exc.detail, exc.missing
    elif isinstance(exc, USBVoiceError):
        reason, detail = "synthesis", "合成失败"
    elif isinstance(exc, ConnectionError):
        reason, detail = "disconnected", "连接中断"
    elif isinstance(exc, OSError):
        reason, detail = "send_failed", "发送失败"
    log_turn_error(stage, reason, missing=missing)
    return ("提示音" if stage == "cue" else "回答") + detail


def play_cue(acknowledge, cancel, **kwargs) -> tuple[bool, str]:
    """A cue is optional. Callers must revalidate the turn before doing any work."""
    try:
        return acknowledge(cancel, **kwargs), ""
    except (RuntimeError, OSError) as exc:
        warning = report_playback_error("cue", exc)
        return not cancel.is_set() and not isinstance(exc, ConnectionError), warning


def _voice_traffic(sock):
    """Mark this socket's outgoing interactive voice on macOS, when supported."""
    if sys.platform == "darwin":
        # Darwin sys/socket.h: SO_NET_SERVICE_TYPE, NET_SERVICE_TYPE_VO.
        try:
            sock.setsockopt(socket.SOL_SOCKET, 0x1116, 4)
        except OSError:
            pass  # Keep the system default when voice service is unavailable.


def _play_schedule(count: int, rate: int):
    """Yield (clock tick, block index) for the array's 320-frame clock."""
    # Gradually send 60 ms ahead. With the 40 ms preroll, the nominal
    # 100 ms lead still leaves jitter headroom in the 140+ ms device queue.
    lead = rate * 60 // (1000 * FRAMES)
    # Each backup, including the tail, goes out 20 ms after nominal time.
    # At steady state the two copies are 80 ms apart. The array deduplicates
    # by (turn, seq) and polls at most five datagrams per tick.
    delay = rate * 20 // (1000 * FRAMES)
    first = 0
    for tick in range(count + delay):
        if tick >= delay:
            yield tick, tick - delay
        while first < count and first <= tick + lead and first < 2 * (tick + 1):
            yield tick, first
            first += 1


class WiFiVoice(UdpAudioReceiver):
    """One explicit trial. No routing changes, reconnects or fallback speakers."""

    def __init__(self, *, port=12345, channel=0, host="0.0.0.0", pair_key=None):
        key = load_pair() if pair_key is None else pair_key
        if key is None:
            raise RuntimeError("请先用 --pair-wifi 配对并更新 XIAO ESP32-S3 固件")
        if channel not in (0, 1):
            raise RuntimeError("无线输入声道只能为 0 或 1")
        super().__init__(host, port, timeout_s=0.35, pair_key=key)
        self.channel = channel
        self.disconnected = threading.Event()
        self._player = ResidentPlayer(self)

    def __enter__(self):
        if self.disconnected.is_set() or self.sock:
            raise RuntimeError("无线试验需重新建立会话")
        super().__enter__()
        try:
            self._input = super().frames()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                frame = next(self._input)
                if frame is None:
                    continue
                if not self._player.observe(frame):
                    raise RuntimeError("已配对，但阵列未启用 I²S 播放，请检查 XMOS 固件和串口日志")
                self.rate = frame.sample_rate
                self._generation = self._player.generation
                return self
            raise RuntimeError("未收到配对阵列的音频，请核对供电、固件、配对文件和 UDP 端口")
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        self.disconnected.set()
        self._player.observe(None)
        super().__exit__()

    def frames(self):
        try:
            for frame in self._input:
                if (self.disconnected.is_set() or not self._player.observe(frame)
                        or self._player.generation != self._generation):
                    break
                frame.samples = frame.samples[:, self.channel:self.channel + 1]
                frame.channels = 1
                yield frame
        finally:
            self.disconnected.set()
            self._player.observe(None)
        yield None

    @property
    def first_output_at(self):
        return self._player.first_output_at

    def stop_playback(self):
        self._player.stop_playback()

    def speak(self, text, cancel):
        return self._player.speak(text, cancel, generation=self._generation)

    def acknowledge(self, cancel):
        return self._player.acknowledge(cancel, generation=self._generation)


class ResidentPlayer:
    """One output lane. Only the existing receiver consumes UDP packets.

    Forward each frame (including outages) to observe(). Bind each question
    to that generation, including both the cue and the subsequent reply.
    """

    _FRESH_S = .22  # PairedLink.send and the array reject stale audio.

    def __init__(self, rx: UdpAudioReceiver, *, synth=None, gain=None):
        self._rx = rx
        self._synth = synth
        self._gain = gain
        self._lock = threading.Lock()
        self._session = self._rate = self._cancel = None
        self._turn = self.generation = 0
        self._last_frame = 0.0
        self.first_output_at = None

    def _ready(self):
        return (self._session is not None and self._rx.sock is not None
                and self._rx.link is not None and self._rx.link.session == self._session
                and time.monotonic() - self._last_frame <= self._FRESH_S)

    @property
    def ready(self):
        with self._lock:
            return self._ready()

    def observe(self, frame):
        link = self._rx.link
        session = rate = None
        if (frame is not None and link is not None and self._rx.sock is not None
                and frame.flags & 4 and frame.sample_rate in (16000, 48000)
                and frame.seq == link.seq and frame.received_at == link.last_rx
                and time.monotonic() - frame.received_at <= self._FRESH_S):
            session, rate = link.session, frame.sample_rate
        with self._lock:
            if (self._session != session or self._rate != rate
                    or (session and frame.received_at - self._last_frame > self._FRESH_S)):
                self._cancel_locked()
                self.generation += 1
                self._session, self._rate = session, rate
            self._last_frame = frame.received_at if session else 0.0
            return self._ready()

    def _stop(self, turn):
        # STOP supersedes even in-flight packets. If all copies are lost,
        # the array can play at most its bounded queue and then goes silent.
        sock, link = self._rx.sock, self._rx.link
        if sock is not None and link is not None:
            for _ in range(3):
                try:
                    link.send(sock, self._session, STOP, struct.pack("<I", turn))
                except OSError:
                    break

    def _cancel_locked(self):
        if self._cancel is not None:
            self._cancel.set()
            self._stop(self._turn)
            self._cancel = None

    def stop_playback(self):
        with self._lock:
            self._cancel_locked()

    def speak(self, text, cancel, *, generation=None):
        synth = self._synth or _synthesize
        return self._play(cancel, generation, lambda rate, cancelled: synth(text, rate, cancelled))

    def output_rate(self) -> int:
        with self._lock:
            return int(self._rate or 16000)

    def play_pcm(self, samples, sample_rate, cancel, *, generation=None, gain=None):
        import math
        from scipy.signal import resample_poly

        def render(rate, _cancelled):
            arr = np.asarray(samples, dtype=np.float32).reshape(-1)
            if sample_rate == rate:
                return arr
            unit = math.gcd(rate, sample_rate)
            return np.clip(resample_poly(arr, rate // unit, sample_rate // unit), -1.0, 1.0).astype(np.float32)

        return self._play(cancel, generation, render, gain=gain)

    def acknowledge(self, cancel, *, generation=None):
        """Brief local earcon, shorter than the speech detector's minimum duration."""
        def tone(rate, _):
            n = rate // 10
            t = np.arange(n) / rate
            return 0.10 * np.sin(2 * np.pi * 760 * t) * np.hanning(n)

        return self._play(cancel, generation, tone)

    def _play(self, cancel, generation, render, *, gain=None):
        with self._lock:
            if (cancel.is_set() or not self._ready()
                    or (generation is not None and generation != self.generation)):
                return False
            if self._cancel is not None:
                raise PlaybackError("busy")
            rate, session = self._rate, self._session
            link, sock = self._rx.link, self._rx.sock
            self._turn += 1
            turn = self._turn
            self._cancel = cancel
            self.first_output_at = None

        def cancelled():
            # The receiver may still be waiting on a longer socket timeout.
            if not self._ready():
                cancel.set()
            return cancel.is_set()

        ok = False
        try:
            samples = render(rate, cancelled)
            if samples is None or cancelled():
                return False
            if not samples.size or not np.isfinite(samples).all():
                raise PlaybackError("invalid_audio")
            # Send mono at the array clock. GPIO44 feeds both stereo slots
            # and the XVF3800 echo reference, independent of the selected mic.
            if gain is not None:
                samples = samples * gain
            elif self._gain is not None:
                samples = samples * self._gain()
            pcm = np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2")
            blocks = np.pad(pcm, (0, -pcm.size % FRAMES)).reshape(-1, FRAMES)
            if not pcm.any():
                raise PlaybackError("silent")
            _voice_traffic(sock)
            start = time.monotonic()
            for tick, seq in _play_schedule(len(blocks), rate):
                due = start + tick * FRAMES / rate
                if cancel.wait(max(0, due - time.monotonic())) or cancelled():
                    return False
                if time.monotonic() - due > 0.08:
                    raise PlaybackError("send_late")
                last = seq == len(blocks) - 1
                block = blocks[seq]
                payload = struct.pack("<IIB", turn, seq, last) + block.tobytes()
                with self._lock:
                    if cancelled():
                        return False
                    link.send(sock, session, PLAY, payload)
                    if self.first_output_at is None and block.any():
                        self.first_output_at = time.monotonic()
            deadline = time.monotonic() + 0.6
            while not cancelled():
                if link.finished == turn:
                    if link.missing:
                        raise PlaybackError("loss", missing=link.missing)
                    ok = True
                    return True
                if time.monotonic() >= deadline:
                    raise PlaybackError("ack_timeout")
                cancel.wait(0.01)
            return False
        finally:
            with self._lock:
                if self._cancel is cancel and self._turn == turn:
                    if not ok:
                        self._stop(turn)
                    self._cancel = None


def test_output(rx, *, report=True):
    """Run just the physical return-path test. Discard microphone samples."""
    cancel = threading.Event()

    def drain():
        try:
            for frame in rx.frames():
                if frame is None or cancel.is_set():
                    break
                del frame
        finally:
            cancel.set()

    worker = threading.Thread(target=drain, name="wifi-test-rx", daemon=True)
    worker.start()
    try:
        if not rx.speak("无线音箱测试。车钥匙在玄关第二个抽屉。", cancel):
            raise RuntimeError("无线试播已中止")
        if report:
            print(f"阵列已确认最后一帧写入 I²S，采样率 {rx.rate} Hz。请现场核对音箱出声和首尾。")
    finally:
        cancel.set()
        worker.join(timeout=1)
