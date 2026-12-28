"""UDP audio stream receiver for ReSpeaker XVF3800 + XIAO ESP32-S3 (HAAU protocol)."""

from __future__ import annotations

import errno
import socket
import struct
import time
from dataclasses import dataclass
from typing import Iterator

import numpy as np

from .wifi_audio import PairedLink, load_pair

HEADER_FORMAT = "<4sBBBBIII"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 20 bytes
MAGIC = b"HAAU"


@dataclass(slots=True)
class AudioFrame:
    seq: int
    sample_rate: int
    channels: int
    flags: int
    uptime_ms: int
    received_at: float
    source_ip: str
    # Shape: (n_frames, channels), float32 in [-1.0, 1.0]
    samples: np.ndarray

    @property
    def xvf_is_master(self) -> bool:
        return bool(self.flags & 0x01)

    @property
    def i2c_xvf_found(self) -> bool:
        return bool(self.flags & 0x02)


@dataclass(slots=True)
class StreamStats:
    packets_received: int = 0
    packets_lost: int = 0
    out_of_order: int = 0
    bad_packets: int = 0
    last_seq: int | None = None
    last_received_at: float = 0.0

    @property
    def loss_rate(self) -> float:
        total = self.packets_received + self.packets_lost
        return (self.packets_lost / total) if total > 0 else 0.0

    def update(self, seq: int, now: float) -> int:
        """Update sequence stats and return number of newly detected lost packets."""
        lost = 0
        if self.last_seq is not None:
            delta = (seq - self.last_seq) & 0xFFFFFFFF
            if delta == 0 or delta > 0x80000000:
                self.out_of_order += 1
            elif delta > 1:
                lost = delta - 1
                self.packets_lost += lost
        self.last_seq = seq
        self.packets_received += 1
        self.last_received_at = now
        return lost


class UdpAudioReceiver:
    """Pure in-memory UDP receiver for ESP32-S3 audio packets."""

    def __init__(self, host: str = "0.0.0.0", port: int = 12345, timeout_s: float = 1.0,
                 *, pair_key: bytes | None = None) -> None:
        self.host = host
        self.port = port
        self.timeout_s = timeout_s
        self.sock: socket.socket | None = None
        self.stats = StreamStats()
        key = load_pair() if pair_key is None else pair_key
        self.link = PairedLink(key) if key is not None else None

    def __enter__(self) -> UdpAudioReceiver:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Use an exclusive socket so a second process cannot share enrollment audio.
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
            sock.bind((self.host, self.port))
            sock.settimeout(self.timeout_s)
        except OSError:
            sock.close()
            raise
        self.sock = sock
        return self

    def __exit__(self, *_: object) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def frames(self) -> Iterator[AudioFrame | None]:
        """Yield decoded AudioFrame objects, or None on socket timeout (device offline/silent)."""
        if self.sock is None:
            raise RuntimeError("UdpAudioReceiver must be used as a context manager")

        deadline = time.monotonic() + self.timeout_s
        session = None
        while True:
            sock = self.sock
            if sock is None:
                return
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                sock.settimeout(remaining)
                data, addr = sock.recvfrom(4096)
            except TimeoutError:
                yield None
                deadline = time.monotonic() + self.timeout_s
                continue
            except OSError as exc:
                if self.sock is None or exc.errno in (errno.EBADF, errno.ENOTSOCK):
                    return
                yield None
                deadline = time.monotonic() + self.timeout_s
                time.sleep(0.05)
                continue

            now = time.monotonic()
            if self.link:
                previous = self.link.seq
                data = self.link.receive(sock, data, addr, now)
                if data is None:
                    if previous is not None and self.link.seq is None:
                        yield None
                        session = None
                    continue
                if session != self.link.session:
                    self.stats.last_seq = None
                    session = self.link.session
            if len(data) < HEADER_SIZE:
                self.stats.bad_packets += 1
                continue

            magic, version, channels, bits, flags, seq, sample_rate, uptime_ms = struct.unpack_from(
                HEADER_FORMAT, data, 0
            )
            if magic != MAGIC or version != 1 or bits != 16 or channels not in (1, 2):
                self.stats.bad_packets += 1
                continue

            payload = data[HEADER_SIZE:]
            frame_bytes = channels * 2
            if len(payload) == 0 or (len(payload) % frame_bytes) != 0:
                self.stats.bad_packets += 1
                continue

            deadline = now + self.timeout_s
            self.stats.update(seq, now)
            pcm_i16 = np.frombuffer(payload, dtype="<i2").reshape(-1, channels)
            samples = pcm_i16.astype(np.float32) / 32768.0
            yield AudioFrame(
                seq=seq,
                sample_rate=sample_rate,
                channels=channels,
                flags=flags,
                uptime_ms=uptime_ms,
                received_at=now,
                source_ip=addr[0],
                samples=samples,
            )
