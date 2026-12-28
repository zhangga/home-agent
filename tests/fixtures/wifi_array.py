"""Local UDP peer for the P0 wireless trial. No real keys, services, or devices."""

import os
import socket
import struct
import threading
import time
from contextlib import contextmanager

from home_agent.udp_audio import UdpAudioReceiver
from home_agent.wifi_audio import HELLO, MIC, OPEN, PING, PLAY, STOP, Cipher
from home_agent.wifi_voice import WiFiVoice, test_output


class Array:
    def __init__(self, rate, tx=True, acknowledge=True, *, mic_pcm=b""):
        self.rate, self.tx, self.ack = rate, tx, acknowledge
        self.power = threading.Event()
        self.first = threading.Event()
        self.stopped = threading.Event()
        self.session = None
        self.finished = self.missing = self.pings = self.frames = 0
        self.blocks = {}
        self.error = None
        self.mic_pcm = mic_pcm

    def serve(self, sock, rx, key):
        try:
            cipher = Cipher(key)
            challenge = os.urandom(12)
            while rx.sock is None and not self.power.wait(.002):
                pass
            if self.power.is_set():
                return
            dst = rx.sock.getsockname()
            due = 0
            stopped_turn = 0
            playing, finish_at = 0, float("inf")
            while not self.power.is_set():
                now = time.monotonic()
                if playing > stopped_turn and now >= finish_at:
                    self.finished = playing
                if now >= due:
                    if not self.session:
                        sock.sendto(cipher.seal(HELLO, challenge), dst)
                        due = now + .05
                    else:
                        clock = int(now * 1000) & 0xffffffff
                        mic = struct.pack("<4sBBBBIII", b"HAAU", 1, 2, 16, 7 if self.tx else 3,
                                          self.frames, self.rate, clock)
                        body = self.session + struct.pack("<II", self.finished, self.missing)
                        if self.mic_pcm:
                            offset = self.frames * 1280
                            pcm = self.mic_pcm[offset:offset + 1280].ljust(1280, b"\0")
                        else:
                            pcm = struct.pack("<hh", 1, 2) * 320
                        sock.sendto(cipher.seal(MIC, body + mic + pcm), dst)
                        self.frames += 1
                        due = (due if self.mic_pcm and due else now) + 320 / self.rate
                try:
                    packet, addr = sock.recvfrom(2048)
                except TimeoutError:
                    continue
                if addr != dst:
                    raise AssertionError("Unexpected UDP source")
                kind, body = cipher.open(packet)
                if kind == OPEN and len(body) == 24 and body[:12] == challenge:
                    self.session = body
                    due = 0
                    continue
                if not self.session or body[:24] != self.session:
                    raise AssertionError("Wrong session")
                if kind == PING:
                    self.pings += 1
                elif kind == STOP and len(body) == 32:
                    stopped_turn = max(stopped_turn, struct.unpack_from("<I", body, 28)[0])
                    self.stopped.set()
                elif kind == PLAY and len(body) == 677:
                    echoed, turn, seq, last = struct.unpack_from("<IIIB", body, 24)
                    if (int(time.monotonic() * 1000) - echoed) & 0xffffffff >= 220:
                        raise AssertionError("Stale downlink")
                    if turn > max(stopped_turn, self.finished) and turn >= playing:
                        if turn != playing:
                            playing, started, finish_at = turn, time.monotonic(), float("inf")
                        self.blocks[seq] = body[37:]
                        self.first.set()
                        if last and self.ack:
                            # The real array acknowledges playout, not the early
                            # arrival of the final block in its reorder buffer.
                            finish_at = started + .04 + (seq + 1) * 320 / self.rate
                else:
                    raise AssertionError("Unknown packet")
        except Exception as exc:
            self.error = exc

    @contextmanager
    def connect(self, channel=0, *, resident=False):
        key = os.urandom(32)
        if resident:
            rx = UdpAudioReceiver(host="127.0.0.1", port=0, pair_key=key, timeout_s=.25)
        else:
            rx = WiFiVoice(host="127.0.0.1", port=0, pair_key=key, channel=channel)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.settimeout(.002)
            thread = threading.Thread(target=self.serve, args=(sock, rx, key), daemon=True)
            thread.start()
            try:
                with rx:
                    yield rx
            finally:
                self.power.set()
                thread.join(1)
                if self.error:
                    raise self.error


def loopback():
    for rate in (16000, 48000):
        array = Array(rate)
        with array.connect() as rx:
            test_output(rx, report=False)
        if not array.blocks or len(array.blocks) != max(array.blocks) + 1 or not any(
                any(chunk) for chunk in array.blocks.values()):
            raise RuntimeError("本机回环未收到完整语音")
        print(f"{rate} Hz 本机加密回环通过。模拟上行 {array.frames} 包，收到 {len(array.blocks)} 个回答音频块。")
