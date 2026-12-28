"""One segmentation path for the service, enrollment and blind reading trials."""

from __future__ import annotations

import collections
import datetime as dt
import threading
import time
from dataclasses import dataclass
from typing import Iterator

import numpy as np
from scipy.signal import resample_poly

from .udp_audio import UdpAudioReceiver

TARGET_SR = 16000
VAD_FRAME_SAMPLES = 512
_FRAME_S = VAD_FRAME_SAMPLES / TARGET_SR


@dataclass(slots=True)
class UtteranceJob:
    audio_16k: np.ndarray
    observed_at: dt.datetime
    duration_s: float
    dropped_packets: int
    voiced_s: float
    truncated: bool = False
    invalidated: threading.Event | None = None
    speech_end_at: float | None = None
    speech_start_at: float | None = None
    in_followup: bool = False

    def cancelled(self) -> bool:
        return self.invalidated is not None and self.invalidated.is_set()


def _resample_to_16k(mono: np.ndarray, src_rate: int) -> np.ndarray:
    if src_rate == TARGET_SR:
        return mono
    g = int(np.gcd(src_rate, TARGET_SR))
    return resample_poly(mono, up=TARGET_SR // g, down=src_rate // g).astype(np.float32, copy=False)


def utterances(
    rx: UdpAudioReceiver,
    vad,
    *,
    channel: int = 0,
    vad_threshold: float = 0.5,
    silence_sec: float = 0.7,
    fast_endpoint: tuple[float, float] | None = None,
    min_speech_sec: float = 0.35,
    max_speech_sec: float = 20.0,
    stop=None,
    timeout: float | None = None,
    finish_after_pause: bool = False,
    announce: bool = False,
    observe=None,
) -> Iterator[UtteranceJob | None]:
    """Yield completed jobs. None invalidates pending work on stream loss.

    A time-limited reading window can contain several VAD segments. Never
    assemble speech across senders, device restarts or microphone outages.
    """
    import torch

    min_frames = max(1, round(min_speech_sec / _FRAME_S))
    max_frames = max(10, round(max_speech_sec / _FRAME_S))
    pause = max(1, round(silence_sec / _FRAME_S))
    # The resident service opts in per capture epoch. Enrollment, blind tests
    # and normal capture with wake disabled keep their original endpoints.
    def pauses(fast):
        if not fast:
            return 0, pause
        return max(1, round(fast[0] / _FRAME_S)), max(1, round(fast[1] / _FRAME_S))

    long_voice, short_pause = pauses(fast_endpoint)
    trailing = pause
    pre = collections.deque(maxlen=round(0.25 / _FRAME_S))
    chunks: list[np.ndarray] = []
    carry = np.empty(0, dtype=np.float32)
    voiced = quiet = drops = 0
    deadline = time.monotonic() + timeout if timeout is not None else None
    finished_at = None
    speech_start_at = speech_end_at = None
    in_followup = False
    source = last_seq = None
    epoch = None
    wait_quiet = False
    vad.reset_states()

    def finish(truncated: bool) -> UtteranceJob | None:
        nonlocal voiced, quiet, drops
        job = None
        if voiced >= min_frames:
            wave = np.concatenate(chunks)
            job = UtteranceJob(wave, dt.datetime.now().astimezone(), wave.size / TARGET_SR,
                               drops, voiced * _FRAME_S, truncated, speech_end_at=speech_end_at,
                               speech_start_at=speech_start_at, in_followup=in_followup)
        chunks.clear()
        pre.clear()
        voiced = quiet = drops = 0
        vad.reset_states()
        return job

    for frame in rx.frames():
        if stop is not None and stop.is_set():
            return
        if observe is not None:
            token = observe(frame, rx.stats)
            if token is not epoch:
                # A mode change must also discard partial speech and pre-roll.
                pre.clear()
                chunks.clear()
                voiced = quiet = drops = 0
                carry = np.empty(0, dtype=np.float32)
                vad.reset_states()
                epoch = token
                resident = getattr(epoch, "wake_enabled", False)
                long_voice, short_pause = pauses((1.4, .4) if resident else fast_endpoint)
                trailing = round(1.1 / _FRAME_S) if resident else pause
                wait_quiet = getattr(epoch, "wait_for_silence", False)
                last_seq = None
            if token is None and frame is not None:
                continue
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            if chunks or finished_at is None:
                raise TimeoutError("等待完整语句超时")
            return
        key = None if frame is None else (frame.source_ip, frame.sample_rate, frame.channels)
        delta = 1 if frame is None or last_seq is None else (frame.seq - last_seq) & 0xFFFFFFFF
        if frame is None or (source is not None and (key != source or delta > 0x80000000)):
            # Discard even pre-roll and partial audio before accepting the next source.
            pre.clear()
            chunks.clear()
            voiced = quiet = drops = 0
            vad.reset_states()
            carry = np.empty(0, dtype=np.float32)
            source = last_seq = None
            yield None
            continue
        if finish_after_pause and finished_at is not None and not chunks and now - finished_at >= 1.1:
            return
        is_mac_mic = frame.source_ip == "mac-mic"
        valid_rate = (8000 <= frame.sample_rate <= 96000) if is_mac_mic else (frame.sample_rate in (16000, 48000))
        active_channel = 0 if (is_mac_mic and frame.channels == 1) else channel
        if delta == 0 or not valid_rate or active_channel >= frame.channels:
            continue
        if source is None and announce:
            print(f"[STREAM] Connected from {frame.source_ip} ({frame.sample_rate} Hz, {frame.channels} ch)", flush=True)
        source, last_seq = key, frame.seq
        if chunks:
            drops += delta - 1
        mono = _resample_to_16k(frame.samples[:, active_channel], frame.sample_rate)
        if carry.size:
            mono = np.concatenate((carry, mono))
        offset = 0
        while offset + VAD_FRAME_SAMPLES <= len(mono):
            chunk = mono[offset : offset + VAD_FRAME_SAMPLES].copy()
            offset += VAD_FRAME_SAMPLES
            with torch.no_grad():
                prob = float(vad(torch.from_numpy(chunk), TARGET_SR).item())
            if wait_quiet:
                quiet = quiet + 1 if prob < vad_threshold else 0
                if quiet >= pause:
                    wait_quiet = False
                    quiet = 0
                    vad.reset_states()
                continue
            if prob >= vad_threshold:
                if not chunks:
                    speech_start_at = frame.received_at
                    in_followup = now < getattr(epoch, "followup_until", 0)
                    chunks.extend(pre)
                    pre.clear()
                chunks.append(chunk)
                voiced += 1
                speech_end_at = frame.received_at
                quiet = 0
            elif chunks:
                chunks.append(chunk)
                quiet += 1
            else:
                pre.append(chunk)
            # P2's short endpoint applies only to questions spoken after the
            # speaker confirmed playback, never to normal capture or enrollment.
            if in_followup:
                end_pause = round((.32 if voiced >= long_voice else .448) / _FRAME_S)
            else:
                end_pause = short_pause if voiced >= long_voice else trailing
            if quiet >= end_pause or len(chunks) >= max_frames:
                job = finish(quiet < end_pause)
                if job is not None:
                    finished_at = time.monotonic()
                    job.invalidated = epoch
                    yield job
                    del job
        carry = mono[offset:].copy()
