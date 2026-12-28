"""Paired Wi-Fi wire format. Only encrypted, live UDP sessions can return audio."""

from __future__ import annotations

import os
import re
import secrets
import struct
import threading
import time
from pathlib import Path

PAIR_FILE = Path(__file__).resolve().parents[2] / "esp32/include/audio_pair.h"
_PREFIX = "static constexpr uint8_t AUDIO_PAIR_KEY[32] = {"
HELLO, OPEN, MIC, PING, PLAY, STOP = range(1, 7)
FRAMES = 320
_MAGIC = b"HAV1"
_SESSION_TIMEOUT = 0.8


def create_pair(path: Path = PAIR_FILE) -> None:
    """The ignored local header is the single provisioning source for both ends."""
    data = ", ".join(f"0x{b:02x}" for b in secrets.token_bytes(32))
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise RuntimeError("已有无线配对文件，未覆盖。请使用原配对文件编译。") from None
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(_PREFIX + data + "};\n")


def load_pair(path: Path = PAIR_FILE) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if path.is_symlink() or not path.is_file() or info.st_mode & 0o077:
        raise RuntimeError("无线配对文件应为仅本人可读写的普通文件")
    try:
        raw = path.read_text(encoding="ascii")
    except UnicodeError:
        raise RuntimeError("无线配对文件格式有误，已停止") from None
    if not re.fullmatch(re.escape(_PREFIX) + r"0x[0-9a-f]{2}(, 0x[0-9a-f]{2}){31}\};\n", raw):
        raise RuntimeError("无线配对文件格式有误，已停止")
    return bytes.fromhex("".join(re.findall(r"0x([0-9a-f]{2})", raw)))


class Cipher:
    def __init__(self, key: bytes):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self.aead = AESGCM(key)

    def seal(self, kind: int, body: bytes) -> bytes:
        header = _MAGIC + bytes([kind])
        nonce = secrets.token_bytes(12)
        return header + nonce + self.aead.encrypt(nonce, body, header)

    def open(self, packet: bytes):
        from cryptography.exceptions import InvalidTag
        if not (34 <= len(packet) <= 1460 and packet.startswith(_MAGIC)):
            return None
        try:
            return packet[4], self.aead.decrypt(packet[5:17], packet[17:], packet[:5])
        except InvalidTag:
            return None


class PairedLink:
    """One socket, one array. Only the receive loop establishes and renews a session."""

    def __init__(self, key: bytes):
        self.cipher = Cipher(key)
        self._lock = threading.Lock()
        self.session = self.peer = None
        self.last_rx = self.last_ping = self.opened = 0.0
        self.seq = None
        self.uptime = self.finished = self.missing = 0

    def _send(self, sock, kind, payload):
        packet = self.cipher.seal(kind, self.session + payload)
        sock.sendto(packet, self.peer)

    def _try_send(self, sock, kind, payload) -> bool:
        try:
            self._send(sock, kind, payload)
            return True
        except OSError:
            return False

    def receive(self, sock, packet, addr, now) -> bytes | None:
        message = self.cipher.open(packet)
        if message is None:
            return None
        kind, body = message
        with self._lock:
            if kind == HELLO and len(body) == 12:
                # Only accept new challenges while idle. Responding again to a
                # duplicate must not invalidate the in-flight OPEN response.
                if self.seq is not None and now - self.last_rx < _SESSION_TIMEOUT:
                    return None
                if self.seq is not None or self.peer != addr or now - self.opened >= _SESSION_TIMEOUT or (
                        self.session is None or self.session[:12] != body):
                    self.session = body + secrets.token_bytes(12)
                    self.peer, self.opened = addr, now
                    self.seq = None
                    self.finished = self.missing = 0
                self._try_send(sock, OPEN, b"")
                return None
            if (kind != MIC or addr != self.peer or body[:24] != self.session or len(body) != 1332
                    or body[32:39] != b"HAAU\x01\x02\x10"):
                return None
            seq, rate, uptime = struct.unpack_from("<III", body, 40)
            if rate not in (16000, 48000):
                return None
            if self.seq is not None and not (0 < (seq - self.seq) & 0xffffffff < 0x80000000):
                return None
            if now - (self.last_rx if self.seq is not None else self.opened) > _SESSION_TIMEOUT:
                return None
            self.finished, self.missing = struct.unpack_from("<II", body, 24)
            self.seq, self.last_rx, self.uptime = seq, now, uptime
            if now - self.last_ping >= 0.15 and self._try_send(sock, PING, struct.pack("<I", uptime)):
                self.last_ping = now
            return body[32:]

    def send(self, sock, session, kind, data):
        with self._lock:
            if (not session or session != self.session or self.seq is None
                    or time.monotonic() - self.last_rx > 0.22):
                raise ConnectionError("阵列已离线或连接已变更")
            self._send(sock, kind, struct.pack("<I", self.uptime) + data)
