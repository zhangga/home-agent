"""Ephemeral Mac audio input/output routing for local testing without altering array defaults."""

from __future__ import annotations

import errno
import queue
import sys
import threading
import time
from typing import Callable, Iterator

import numpy as np

from .udp_audio import AudioFrame, StreamStats
from .usb_voice import _synthesize
from .wifi_voice import PlaybackError

MAC_MIC_SOURCE = "mac-mic"


def _sounddevice(sd_mod=None):
    if sd_mod is not None:
        return sd_mod
    try:
        import sounddevice
    except (ImportError, OSError) as exc:
        raise RuntimeError("本机音频切换需要 sounddevice 和 PortAudio") from exc
    return sounddevice


def _default_index(sd_mod, kind: str) -> int | None:
    try:
        pair = sd_mod.default.device
        idx = pair[0] if kind == "input" else pair[1]
        if isinstance(idx, (int, np.integer)) and int(idx) >= 0:
            return int(idx)
    except Exception:
        pass
    return None


def _safe_rate(raw, fallback: int) -> int:
    try:
        rate = int(round(float(raw)))
    except (TypeError, ValueError):
        return fallback
    return rate if 8000 <= rate <= 96000 else fallback


def list_audio_devices(sd_mod=None) -> tuple[list[dict], list[dict]]:
    """Return (mac_inputs, mac_outputs) with a leading system-default entry."""
    try:
        sd = _sounddevice(sd_mod)
        devices = list(sd.query_devices())
    except Exception:
        return [], []
    default_in = _default_index(sd, "input")
    default_out = _default_index(sd, "output")

    inputs: list[dict] = []
    outputs: list[dict] = []
    seen_in: set[str] = set()
    seen_out: set[str] = set()
    default_in_name = default_out_name = ""
    default_in_rate = default_out_rate = 48000

    for idx, dev in enumerate(devices):
        if not isinstance(dev, dict):
            continue
        name = dev.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        if int(dev.get("max_input_channels") or 0) >= 1 and name not in seen_in:
            seen_in.add(name)
            rate = _safe_rate(dev.get("default_samplerate"), 48000)
            is_def = idx == default_in
            if is_def:
                default_in_name, default_in_rate = name, rate
            inputs.append({"id": name, "name": name, "rate": rate, "isDefault": is_def})
        if int(dev.get("max_output_channels") or 0) >= 1 and name not in seen_out:
            seen_out.add(name)
            rate = _safe_rate(dev.get("default_samplerate"), 48000)
            is_def = idx == default_out
            if is_def:
                default_out_name, default_out_rate = name, rate
            outputs.append({"id": name, "name": name, "rate": rate, "isDefault": is_def})

    if inputs:
        label = f"跟随系统默认（{default_in_name}）" if default_in_name else "跟随系统默认"
        inputs.insert(0, {"id": "", "name": label, "rate": default_in_rate, "isDefault": True})
    if outputs:
        label = f"跟随系统默认（{default_out_name}）" if default_out_name else "跟随系统默认"
        outputs.insert(0, {"id": "", "name": label, "rate": default_out_rate, "isDefault": True})
    return inputs, outputs


def resolve_mac_device(kind: str, device_name: str = "", *, sd_mod=None) -> tuple[int, str, int, int]:
    """Resolve (index, name, samplerate, channels) for a Mac input or output device."""
    sd = _sounddevice(sd_mod)
    ch_key = "max_input_channels" if kind == "input" else "max_output_channels"
    label = "麦克风" if kind == "input" else "音频输出设备"
    try:
        devices = list(sd.query_devices())
    except Exception as exc:
        raise RuntimeError(f"无法枚举 Mac {label}") from exc

    if not device_name:
        idx = _default_index(sd, kind)
        if idx is not None and 0 <= idx < len(devices):
            dev = devices[idx]
            if int(dev.get(ch_key) or 0) >= 1:
                return (idx, str(dev["name"]),
                        _safe_rate(dev.get("default_samplerate"), 48000),
                        int(dev[ch_key]))
        for idx, dev in enumerate(devices):
            if int(dev.get(ch_key) or 0) >= 1:
                return (idx, str(dev["name"]),
                        _safe_rate(dev.get("default_samplerate"), 48000),
                        int(dev[ch_key]))
        raise RuntimeError(f"未找到可用的 Mac {label}")

    for idx, dev in enumerate(devices):
        if dev.get("name") == device_name and int(dev.get(ch_key) or 0) >= 1:
            return (idx, str(dev["name"]),
                    _safe_rate(dev.get("default_samplerate"), 48000),
                    int(dev[ch_key]))
    raise RuntimeError(f"未找到指定的 Mac {label}")


class MacAudioInput:
    """On-demand CoreAudio input stream. Only open while Mac input is actively selected."""

    def __init__(self, device_name: str, on_frame: Callable[[AudioFrame | None], None],
                 stats: StreamStats, *, sd_mod=None):
        self._sd = _sounddevice(sd_mod)
        idx, name, rate, _ = resolve_mac_device("input", device_name, sd_mod=self._sd)
        self.device_index = idx
        self.device_name = name
        self.rate = rate
        self._on_frame = on_frame
        self._stats = stats
        self._closed = threading.Event()
        self._seq = 0
        self._started = time.monotonic()
        self._stream = None
        blocksize = max(160, rate // 50)
        try:
            self._stream = self._sd.InputStream(
                device=idx, channels=1, samplerate=rate, blocksize=blocksize, dtype="float32",
                callback=self._callback, finished_callback=self._finished,
            )
            self._stream.start()
        except Exception as exc:
            self.close()
            raise RuntimeError("无法打开 Mac 麦克风，请检查设备连接和系统设置中的麦克风权限") from exc

    def _callback(self, indata, _frames, _timing, status) -> None:
        if self._closed.is_set():
            return
        now = time.monotonic()
        if status:
            self._stats.packets_lost += 1
        seq = self._seq
        self._seq += 1
        self._stats.update(seq, now)
        mono = np.asarray(indata[:, :1], dtype=np.float32).copy()
        frame = AudioFrame(
            seq=seq,
            sample_rate=self.rate,
            channels=1,
            flags=0,
            uptime_ms=int((now - self._started) * 1000),
            received_at=now,
            source_ip=MAC_MIC_SOURCE,
            samples=mono,
        )
        self._on_frame(frame)

    def _finished(self) -> None:
        if not self._closed.is_set():
            self._on_frame(None)

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass


class AudioInputMux:
    """Keep UDP array heartbeats alive while allowing ephemeral live switching to a Mac mic."""

    def __init__(self, array_rx, *, on_array_frame: Callable[[AudioFrame | None], None] | None = None,
                 sd_mod=None, input_factory=MacAudioInput):
        self._array_rx = array_rx
        self._on_array_frame = on_array_frame
        self._sd_mod = sd_mod
        self._input_factory = input_factory
        self._lock = threading.Lock()
        self._source = "array"
        self._mac_device_pref = ""
        self._mac_stream: MacAudioInput | None = None
        self._mac_stats = StreamStats()
        self._last_array_frame = 0.0
        self._queue: queue.Queue[AudioFrame | None] = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._pump: threading.Thread | None = None

    @property
    def source(self) -> str:
        with self._lock:
            return self._source

    @property
    def mac_device(self) -> str:
        with self._lock:
            return self._mac_device_pref

    @property
    def active_device_name(self) -> str:
        with self._lock:
            if self._source == "mac" and self._mac_stream is not None:
                return self._mac_stream.device_name
            return "ReSpeaker XVF3800"

    @property
    def array_online(self) -> bool:
        with self._lock:
            return self._last_array_frame > 0 and time.monotonic() - self._last_array_frame < 1.5

    @property
    def stats(self) -> StreamStats:
        with self._lock:
            return self._mac_stats if self._source == "mac" else self._array_rx.stats

    def _enqueue(self, frame: AudioFrame | None) -> None:
        try:
            self._queue.put_nowait(frame)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(frame)
            except queue.Full:
                pass

    def _clear_and_signal(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._enqueue(None)

    def _pump_array(self) -> None:
        last_err_log = 0.0
        try:
            while not self._stop.is_set():
                try:
                    for frame in self._array_rx.frames():
                        if self._stop.is_set():
                            return
                        if frame is not None:
                            with self._lock:
                                self._last_array_frame = frame.received_at
                        if self._on_array_frame is not None:
                            try:
                                self._on_array_frame(frame)
                            except Exception:
                                pass
                        with self._lock:
                            forward = self._source == "array"
                        if forward:
                            self._enqueue(frame)
                    return
                except (OSError, RuntimeError, AttributeError) as exc:
                    if self._stop.is_set():
                        return
                    if isinstance(exc, OSError) and exc.errno in (errno.EBADF, errno.ENOTSOCK):
                        return
                    if hasattr(self._array_rx, "sock") and getattr(self._array_rx, "sock") is None:
                        return
                    now = time.monotonic()
                    if now - last_err_log >= 10.0:
                        print(
                            f"[AUDIO] Array receiver transient error ({type(exc).__name__}: {exc}), retrying...",
                            file=sys.stderr,
                            flush=True,
                        )
                        last_err_log = now
                    if self._on_array_frame is not None:
                        try:
                            self._on_array_frame(None)
                        except Exception:
                            pass
                    with self._lock:
                        if self._source == "array":
                            self._enqueue(None)
                    if self._stop.wait(0.2):
                        return
        finally:
            if not self._stop.is_set():
                with self._lock:
                    if self._source == "array":
                        self._enqueue(None)

    def recover(self) -> bool:
        """Reopen only the selected Mac mic, never fall back to a different source."""
        with self._lock:
            if self._stop.is_set() or self._source != "mac" or self._mac_stream is None:
                return False
            old, device = self._mac_stream, self._mac_device_pref
        return self._switch("mac", device, replace=old)

    def switch(self, source: str, device: str = "") -> None:
        self._switch(source, device)

    def _switch(self, source: str, device: str, *, replace: MacAudioInput | None = None) -> bool:
        if source not in ("array", "mac"):
            raise ValueError("不支持的收音来源")
        device = device if source == "mac" else ""
        with self._lock:
            if replace is None and source == self._source and device == self._mac_device_pref:
                return False
        new_stream: MacAudioInput | None = None
        new_stats = StreamStats()
        if source == "mac":
            def on_mac_frame(frame: AudioFrame | None) -> None:
                with self._lock:
                    active = self._source == "mac" and self._mac_stream is new_stream
                if active:
                    self._enqueue(frame)

            new_stream = self._input_factory(device, on_mac_frame, new_stats, sd_mod=self._sd_mod)

        old_stream: MacAudioInput | None = None
        with self._lock:
            # An explicit user switch or shutdown wins over an in-flight repair.
            changed = not self._stop.is_set() and (replace is None or self._mac_stream is replace)
            if changed:
                old_stream = self._mac_stream
                self._source = source
                self._mac_device_pref = device
                self._mac_stream = new_stream
                if source == "mac":
                    self._mac_stats = new_stats
                self._clear_and_signal()
            else:
                old_stream = new_stream
        if old_stream is not None:
            old_stream.close()
        return changed

    def frames(self) -> Iterator[AudioFrame | None]:
        self._pump = threading.Thread(target=self._pump_array, name="array-rx-pump", daemon=True)
        self._pump.start()
        try:
            while not self._stop.is_set():
                try:
                    frame = self._queue.get(timeout=0.35)
                except queue.Empty:
                    yield None
                    continue
                yield frame
        finally:
            self.close()

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            stream, self._mac_stream = self._mac_stream, None
            self._source = "array"
        if stream is not None:
            stream.close()
        self._enqueue(None)


class MacPlayer:
    """Direct local macOS audio output with immediate cancellation and first-output timing."""

    def __init__(self, *, synth=None, sd_mod=None, gain=None):
        self._synth = synth
        self._gain = gain
        self._sd_mod = sd_mod
        self._lock = threading.Lock()
        self._device_pref = ""
        self._cancel: threading.Event | None = None
        self._turn = 0
        self.first_output_at: float | None = None

    @property
    def device(self) -> str:
        with self._lock:
            return self._device_pref

    def set_device(self, device_name: str = "") -> None:
        # Validate target before mutating active preference.
        resolve_mac_device("output", device_name, sd_mod=self._sd_mod)
        with self._lock:
            self._device_pref = device_name

    @property
    def ready(self) -> bool:
        with self._lock:
            pref = self._device_pref
        try:
            resolve_mac_device("output", pref, sd_mod=self._sd_mod)
            return True
        except RuntimeError:
            return False

    def stop_playback(self) -> None:
        with self._lock:
            if self._cancel is not None:
                self._cancel.set()

    def speak(self, text: str, cancel: threading.Event) -> bool:
        synth = self._synth or _synthesize
        return self._play(cancel, lambda rate, cancelled: synth(text, rate, cancelled))

    def output_rate(self) -> int:
        with self._lock:
            pref = self._device_pref
        try:
            sd = _sounddevice(self._sd_mod)
            _idx, _name, rate, _ch = resolve_mac_device("output", pref, sd_mod=sd)
            return rate
        except Exception:
            return 48000

    def play_pcm(self, samples: np.ndarray, sample_rate: int, cancel: threading.Event, *, gain=None) -> bool:
        import math
        from scipy.signal import resample_poly

        def render(rate, _cancelled):
            arr = np.asarray(samples, dtype=np.float32).reshape(-1)
            if sample_rate == rate:
                return arr
            unit = math.gcd(rate, sample_rate)
            return np.clip(resample_poly(arr, rate // unit, sample_rate // unit), -1.0, 1.0).astype(np.float32)

        return self._play(cancel, render, gain=gain)

    def acknowledge(self, cancel: threading.Event) -> bool:
        def tone(rate, _):
            n = rate // 10
            t = np.arange(n) / rate
            return 0.10 * np.sin(2 * np.pi * 760 * t) * np.hanning(n)

        return self._play(cancel, tone)

    def _play(self, cancel: threading.Event, render, *, gain=None) -> bool:
        with self._lock:
            if cancel.is_set():
                return False
            if self._cancel is not None:
                raise PlaybackError("busy")
            pref = self._device_pref
            self._turn += 1
            turn = self._turn
            self._cancel = cancel
            self.first_output_at = None

        stream = None
        try:
            sd = _sounddevice(self._sd_mod)
            idx, _name, rate, max_ch = resolve_mac_device("output", pref, sd_mod=sd)
            out_ch = min(2, max_ch)

            def cancelled() -> bool:
                return cancel.is_set()

            samples = render(rate, cancelled)
            if samples is None or cancelled():
                return False
            samples = np.asarray(samples, dtype=np.float32).reshape(-1)
            if not samples.size or not np.isfinite(samples).all():
                raise PlaybackError("invalid_audio")
            if gain is not None:
                samples = samples * gain
            elif self._gain is not None:
                samples = samples * self._gain()
            clipped = np.clip(samples, -1.0, 1.0)
            if not np.any(np.abs(clipped) > 1e-5):
                raise PlaybackError("silent")

            done = threading.Event()
            offset = 0

            def callback(outdata, frames, _timing, _status) -> None:
                nonlocal offset
                outdata.fill(0)
                if cancel.is_set():
                    done.set()
                    return
                block = clipped[offset:offset + frames]
                if block.size:
                    outdata[:block.size] = block[:, None]
                    if self.first_output_at is None and np.any(np.abs(block) > 1e-5):
                        self.first_output_at = time.monotonic()
                    offset += block.size
                else:
                    done.set()

            blocksize = max(160, rate // 50)
            stream = sd.OutputStream(
                device=idx, channels=out_ch, samplerate=rate, blocksize=blocksize,
                dtype="float32", callback=callback,
            )
            stream.start()
            deadline = time.monotonic() + (clipped.size / rate) + 2.0
            while not cancel.is_set():
                if done.wait(0.02):
                    return not cancel.is_set()
                if time.monotonic() >= deadline:
                    raise PlaybackError("ack_timeout")
            return False
        except PlaybackError:
            raise
        except RuntimeError:
            raise
        except Exception as exc:
            raise OSError("Mac 音频输出失败") from exc
        finally:
            if stream is not None:
                try:
                    if cancel.is_set():
                        stream.abort()
                    else:
                        stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
            with self._lock:
                if self._cancel is cancel and self._turn == turn:
                    self._cancel = None


class OutputRouter:
    """Ephemeral router between the paired XVF3800 speaker and local Mac output."""

    def __init__(self, array_player, mac_player: MacPlayer, *, array_observed_externally: bool = False):
        self.array_player = array_player
        self.mac_player = mac_player
        self._array_observed_externally = array_observed_externally
        self._lock = threading.Lock()
        self._mode = "array"
        self._generation = array_player.generation
        self._array_gen = array_player.generation

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def device(self) -> str:
        return self.mac_player.device

    @property
    def generation(self) -> int:
        with self._lock:
            if self._mode == "array" and self.array_player.generation != self._array_gen:
                self._array_gen = self.array_player.generation
                self._generation += 1
            return self._generation

    @property
    def ready(self) -> bool:
        with self._lock:
            mode = self._mode
        return self.mac_player.ready if mode == "mac" else self.array_player.ready

    @property
    def array_ready(self) -> bool:
        return self.array_player.ready

    @property
    def first_output_at(self) -> float | None:
        with self._lock:
            mode = self._mode
        return self.mac_player.first_output_at if mode == "mac" else self.array_player.first_output_at

    def observe(self, frame) -> bool:
        if not self._array_observed_externally:
            if frame is not None and getattr(frame, "source_ip", None) != MAC_MIC_SOURCE:
                self.array_player.observe(frame)
            elif frame is None and self._mode == "array":
                self.array_player.observe(None)
        with self._lock:
            if self._mode == "array":
                if self.array_player.generation != self._array_gen:
                    self._array_gen = self.array_player.generation
                    self._generation += 1
            else:
                self._array_gen = self.array_player.generation
        return self.ready

    def set_output(self, mode: str, device: str = "") -> None:
        if mode not in ("array", "mac"):
            raise ValueError("不支持的播报输出设备")
        device = device if mode == "mac" else ""
        prev_device = self.mac_player.device
        if mode == "mac":
            self.mac_player.set_device(device)
        with self._lock:
            if mode == self._mode and (mode == "array" or device == prev_device):
                return
            self._mode = mode
            self._array_gen = self.array_player.generation
            self._generation += 1
        self.stop_playback()

    def stop_playback(self) -> None:
        self.array_player.stop_playback()
        self.mac_player.stop_playback()

    def speak(self, text: str, cancel: threading.Event, *, generation=None) -> bool:
        with self._lock:
            if generation is not None and generation != self._generation:
                return False
            mode = self._mode
            array_gen = self.array_player.generation
        if mode == "mac":
            return self.mac_player.speak(text, cancel)
        return self.array_player.speak(text, cancel, generation=array_gen)

    def output_rate(self) -> int:
        with self._lock:
            mode = self._mode
        if mode == "mac":
            return self.mac_player.output_rate()
        return self.array_player.output_rate()

    def play_pcm(self, samples: np.ndarray, sample_rate: int, cancel: threading.Event, *,
                 generation=None, gain=None) -> bool:
        with self._lock:
            if generation is not None and generation != self._generation:
                return False
            mode = self._mode
            array_gen = self.array_player.generation
        if mode == "mac":
            return self.mac_player.play_pcm(samples, sample_rate, cancel, gain=gain)
        return self.array_player.play_pcm(samples, sample_rate, cancel, generation=array_gen, gain=gain)

    def acknowledge(self, cancel: threading.Event, *, generation=None) -> bool:
        with self._lock:
            if generation is not None and generation != self._generation:
                return False
            mode = self._mode
            array_gen = self.array_player.generation
        if mode == "mac":
            return self.mac_player.acknowledge(cancel)
        return self.array_player.acknowledge(cancel, generation=array_gen)


class AudioRouter:
    """Coordinate ephemeral Mac/array input and output switching for the local admin UI."""

    def __init__(self, input_mux: AudioInputMux | None = None, output_router: OutputRouter | None = None,
                 *, sd_mod=None, on_change: Callable[[str], None] | None = None):
        self.input_mux = input_mux
        self.output_router = output_router
        self._sd_mod = sd_mod
        self._on_change = on_change
        self._lock = threading.Lock()

    @property
    def input_mode(self) -> str:
        return self.input_mux.source if self.input_mux is not None else "array"

    @property
    def output_mode(self) -> str:
        return self.output_router.mode if self.output_router is not None else "array"

    @property
    def active_input_name(self) -> str:
        return self.input_mux.active_device_name if self.input_mux is not None else "ReSpeaker XVF3800"

    def status(self) -> dict:
        mac_inputs, mac_outputs = list_audio_devices(self._sd_mod)
        return {
            "input": self.input_mode,
            "inputDevice": self.input_mux.mac_device if self.input_mux is not None else "",
            "activeInputName": self.active_input_name,
            "output": self.output_mode,
            "outputDevice": self.output_router.device if self.output_router is not None else "",
            "arrayInputOnline": self.input_mux.array_online if self.input_mux is not None else False,
            "arrayOutputReady": self.output_router.array_ready if self.output_router is not None else False,
            "macInputs": mac_inputs,
            "macOutputs": mac_outputs,
            "ephemeral": True,
        }

    def update(self, data: dict) -> dict:
        allowed = {"input", "inputDevice", "output", "outputDevice"}
        if not isinstance(data, dict) or not data or not data.keys() <= allowed:
            raise ValueError("音频通道设置格式无效。")
        for key in ("input", "output"):
            if key in data and data[key] not in ("array", "mac"):
                raise ValueError("请选择客厅设备或 Mac 本机。")
        for key in ("inputDevice", "outputDevice"):
            if key in data:
                val = data[key]
                if not isinstance(val, str) or len(val) > 160 or not val.isprintable():
                    raise ValueError("音频设备名称无效。")

        with self._lock:
            changed = False
            if "output" in data or "outputDevice" in data:
                if self.output_router is None:
                    raise RuntimeError("播报输出切换尚未就绪。")
                target_out = data.get("output", self.output_router.mode)
                target_out_dev = data.get("outputDevice", self.output_router.device) if target_out == "mac" else ""
                prev = (self.output_router.mode, self.output_router.device)
                self.output_router.set_output(target_out, target_out_dev)
                changed |= prev != (self.output_router.mode, self.output_router.device)
            if "input" in data or "inputDevice" in data:
                if self.input_mux is None:
                    raise RuntimeError("收音来源切换尚未就绪。")
                target_in = data.get("input", self.input_mux.source)
                target_in_dev = data.get("inputDevice", self.input_mux.mac_device) if target_in == "mac" else ""
                prev = (self.input_mux.source, self.input_mux.mac_device)
                self.input_mux.switch(target_in, target_in_dev)
                changed |= prev != (self.input_mux.source, self.input_mux.mac_device)
            if changed and self._on_change is not None:
                self._on_change("音频通道已切换，已中断")
        return self.status()
