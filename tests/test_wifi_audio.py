"""Wi-Fi provisioning and authenticated UDP sessions, without hardware or live keys."""

import errno
import os
import secrets
import stat
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from home_agent.udp_audio import UdpAudioReceiver
from home_agent.wifi_audio import (
    HELLO, MIC, OPEN, PING, PLAY, STOP, Cipher, PairedLink, create_pair, load_pair,
)


class PairFileTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "audio_pair.h"

    def test_one_private_header_for_both_peers_and_no_overwrite(self):
        self.assertIsNone(load_pair(self.path))
        sample = bytes(range(32))
        with patch("home_agent.wifi_audio.secrets.token_bytes", return_value=sample):
            create_pair(self.path)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(load_pair(self.path), sample)
        declaration = self.path.read_text().split("{", 1)[1].split("}", 1)[0]
        self.assertEqual(bytes(int(v, 16) for v in declaration.split(",")), sample)
        with self.assertRaises(RuntimeError):
            create_pair(self.path)
        self.assertEqual(load_pair(self.path), sample)

    def test_refuse_link_exposed_and_malformed_pair_files(self):
        create_pair(self.path)
        link = self.path.with_suffix(".link")
        link.symlink_to(self.path)
        with self.assertRaises(RuntimeError):
            load_pair(link)
        self.path.chmod(0o640)
        with self.assertRaises(RuntimeError):
            load_pair(self.path)
        self.path.chmod(0o600)
        self.path.write_text("static constexpr uint8_t AUDIO_PAIR_KEY[32] = {0x00};\n")
        with self.assertRaises(RuntimeError):
            load_pair(self.path)


class DatagramTests(unittest.TestCase):
    def test_packet_matches_standard_aesgcm_for_each_direction(self):
        key = AESGCM.generate_key(bit_length=256)
        cipher = Cipher(key)
        official = AESGCM(key)
        for kind in (HELLO, OPEN, MIC, PING, PLAY, STOP):
            with self.subTest(kind=kind):
                body = os.urandom(1332 if kind == MIC else 32)
                nonce = os.urandom(12)
                header = b"HAV1" + bytes([kind])
                expected = header + nonce + official.encrypt(nonce, body, header)
                with patch("home_agent.wifi_audio.secrets.token_bytes", return_value=nonce):
                    self.assertEqual(cipher.seal(kind, body), expected)
                self.assertEqual(cipher.open(expected), (kind, body))
                self.assertEqual(len(expected), len(body) + 33)

    def test_unknown_peer_invalid_kind_tag_or_length_yields_no_payload(self):
        receiver = Cipher(os.urandom(32))
        packet = receiver.seal(HELLO, os.urandom(12))
        self.assertIsNone(Cipher(os.urandom(32)).open(packet))
        for invalid in (b"", packet[:17], packet[:-1], b"HAAU" + packet[4:],
                        b"HAV1" + bytes([MIC]) + packet[5:], packet[:-1] + bytes([packet[-1] ^ 1]),
                        receiver.seal(MIC, bytes(1461 - 33))):
            self.assertIsNone(receiver.open(invalid))


class LinkTests(unittest.TestCase):
    peer = ("192.0.2.17", 12346)
    other = ("192.0.2.18", 12346)

    def setUp(self):
        key = secrets.token_bytes(32)
        self.device = Cipher(key)
        self.link = PairedLink(key)
        self.sock = Mock(spec=["sendto"])

    def receive(self, packet, now, peer=None):
        return self.link.receive(self.sock, packet, peer or self.peer, now)

    def hello(self, now=10.0, peer=None, challenge=None):
        challenge = challenge or os.urandom(12)
        self.sock.reset_mock()
        self.assertIsNone(self.receive(self.device.seal(HELLO, challenge), now, peer))
        self.sock.sendto.assert_called_once()
        packet, address = self.sock.sendto.call_args.args
        self.assertEqual(address, peer or self.peer)
        kind, session = self.device.open(packet)
        self.assertEqual((kind, len(session), session[:12]), (OPEN, 24, challenge))
        return session

    def mic(self, session, seq, rate=16000, uptime=1000, finished=1, missing=2):
        frame = struct.pack("<4sBBBBIII", b"HAAU", 1, 2, 16, 3, seq, rate, uptime) + bytes(1280)
        return self.device.seal(MIC, session + struct.pack("<II", finished, missing) + frame), frame

    def test_handshake_retry_mic_heartbeat_and_downlink(self):
        session = self.hello()
        self.assertEqual(self.hello(10.12, challenge=session[:12]), session)
        with self.assertRaises(ConnectionError):
            self.link.send(self.sock, session, PLAY, b"not ready")
        packet, frame = self.mic(session, 42, rate=48000)
        self.assertEqual(self.receive(packet, 10.14), frame)
        self.assertEqual((self.link.finished, self.link.missing), (1, 2))
        ping, addr = self.sock.sendto.call_args.args
        self.assertEqual(addr, self.peer)
        self.assertEqual(self.device.open(ping), (PING, session + struct.pack("<I", 1000)))
        with patch("home_agent.wifi_audio.time.monotonic", return_value=10.15):
            for kind in (PLAY, STOP):
                self.link.send(self.sock, session, kind, b"trial")
                reply, addr = self.sock.sendto.call_args.args
                self.assertEqual(addr, self.peer)
                self.assertEqual(self.device.open(reply), (kind, session + struct.pack("<I", 1000) + b"trial"))

    def test_no_fallback_to_plaintext_or_unrelated_sessions(self):
        self.assertIsNone(self.receive(Cipher(os.urandom(32)).seal(HELLO, bytes(12)), 9))
        self.sock.sendto.assert_not_called()
        session = self.hello()
        packet, frame = self.mic(session, 1)
        self.sock.reset_mock()
        self.assertIsNone(self.receive(packet, 10.1, self.other))
        for invalid in (frame, packet[:-1], self.mic(os.urandom(24), 1)[0],
                        self.mic(session, 2, rate=44100)[0], self.device.seal(MIC, session + b"short"),
                        self.device.seal(MIC, session + bytes(1308)), self.device.seal(PLAY, session)):
            self.assertIsNone(self.receive(invalid, 10.12))
        self.assertIsNone(self.link.seq)
        self.sock.sendto.assert_not_called()
        self.assertEqual(self.receive(packet, 10.2), frame)

    def test_duplicate_out_of_order_and_wraparound(self):
        session = self.hello()
        last, frame = self.mic(session, 0xffffffff)
        self.assertEqual(self.receive(last, 10.01), frame)
        self.assertIsNone(self.receive(last, 10.02))
        next_packet, next_frame = self.mic(session, 0, finished=2, missing=0)
        self.assertEqual(self.receive(next_packet, 10.03), next_frame)
        self.assertIsNone(self.receive(last, 10.04))
        self.assertEqual((self.link.seq, self.link.last_rx, self.link.finished, self.link.missing),
                         (0, 10.03, 2, 0))

    def test_disconnect_reconnect_drops_old_requests_and_late_audio(self):
        old = self.hello()
        self.receive(self.mic(old, 9)[0], 10.01)
        self.sock.reset_mock()
        self.assertIsNone(self.receive(self.device.seal(HELLO, os.urandom(12)), 10.02, self.other))
        self.sock.sendto.assert_not_called()
        with patch("home_agent.wifi_audio.time.monotonic", return_value=10.4):
            with self.assertRaises(ConnectionError):
                self.link.send(self.sock, old, PLAY, b"stale")
        late, _ = self.mic(old, 10)
        self.assertIsNone(self.receive(late, 11.0))
        new = self.hello(11.01, self.other, old[:12])
        self.assertNotEqual(new, old)
        self.assertEqual((self.link.finished, self.link.missing), (0, 0))
        self.assertIsNone(self.receive(late, 11.02, self.other))
        fresh, frame = self.mic(new, 0)
        self.assertEqual(self.receive(fresh, 11.03, self.other), frame)
        with patch("home_agent.wifi_audio.time.monotonic", return_value=11.04):
            with self.assertRaises(ConnectionError):
                self.link.send(self.sock, old, STOP, b"old")

    def test_transient_sendto_oserror_does_not_abort_receive_or_skip_ping_retry(self):
        challenge = os.urandom(12)
        self.sock.sendto.side_effect = OSError(errno.EHOSTUNREACH, "No route to host")
        self.assertIsNone(self.receive(self.device.seal(HELLO, challenge), 10.0))

        # Once the route recovers, the retry completes the handshake cleanly.
        self.sock.sendto.side_effect = None
        session = self.hello(10.2, challenge=challenge)

        # Transient ENOBUFS during PING must neither crash receive() nor advance last_ping.
        self.sock.sendto.side_effect = OSError(errno.ENOBUFS, "No buffer space available")
        pkt1, frame1 = self.mic(session, 1, uptime=1000)
        self.assertEqual(self.receive(pkt1, 10.25), frame1)
        self.assertEqual(self.link.last_ping, 0.0)

        # Next audio frame immediately retries PING once sendto recovers.
        self.sock.sendto.side_effect = None
        self.sock.reset_mock()
        pkt2, frame2 = self.mic(session, 2, uptime=1020)
        self.assertEqual(self.receive(pkt2, 10.27), frame2)
        self.sock.sendto.assert_called_once()
        self.assertEqual(self.link.last_ping, 10.27)

    def test_udp_receiver_survives_transient_recvfrom_oserror_and_exits_on_ebadf(self):
        rx = UdpAudioReceiver(pair_key=None)
        rx.link = None
        raw = struct.pack("<4sBBBBIII", b"HAAU", 1, 2, 16, 3, 7, 16000, 1000) + bytes(1280)
        sock = Mock()
        sock.recvfrom.side_effect = [
            OSError(errno.ENETDOWN, "Network is down"),
            (raw, ("192.0.2.17", 12346)),
            OSError(errno.EBADF, "Bad file descriptor"),
        ]
        rx.sock = sock
        with patch("home_agent.udp_audio.time.sleep"):
            frames = list(rx.frames())
        self.assertEqual(len(frames), 2)
        self.assertIsNone(frames[0])
        self.assertIsNotNone(frames[1])
        self.assertEqual(frames[1].seq, 7)
