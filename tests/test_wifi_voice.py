"""Double-ended UDP on loopback only. Never pause the service or open hardware."""

import struct
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from fixtures.wifi_array import Array
from home_agent.wifi_audio import PLAY
from home_agent.wifi_voice import ResidentPlayer, WiFiVoice, test_output as play_fixed


class ResidentPlayerTests(unittest.TestCase):
    def test_output_gain_for_synthesized_and_pipelined_audio_on_the_wire(self):
        samples = np.full(320, 0.8, dtype=np.float32)
        for direct, gain in ((True, None), (False, None), (False, .75)):
            peer = Array(16000)
            with self.subTest(direct=direct), peer.connect(resident=True) as rx, ThreadPoolExecutor(1) as pool:
                player = ResidentPlayer(rx, synth=lambda *_: samples, gain=lambda: 0.25)
                frames = rx.frames()
                self.assertTrue(player.observe(next(frames)))
                task = (pool.submit(player.speak, "测试", threading.Event()) if direct else
                        pool.submit(player.play_pcm, samples, 16000, threading.Event(), gain=gain))
                while not task.done():
                    player.observe(next(frames))
                self.assertTrue(task.result())
                pcm = np.frombuffer(peer.blocks[0], dtype="<i2")
                np.testing.assert_array_equal(pcm, round((0.6 if gain else 0.2) * 32767))
                np.testing.assert_allclose(samples, 0.8)

    def test_burst_during_speech_or_at_the_tail_does_not_erase_a_block(self):
        # Measure actual send times on a virtual clock. Like the firmware,
        # discard late frames, keep only the first copy, and limit the queue.
        for rate, capacity in ((16000, 7), (48000, 22)):
            with self.subTest(rate=rate), patch("home_agent.wifi_voice.time") as clock:
                now = 0.0
                clock.monotonic.side_effect = lambda: now
                step = 320 / rate
                count = rate // 320
                received = {}
                sends = [0] * count
                cancel = threading.Event()

                def wait(seconds):
                    nonlocal now
                    now += seconds
                    link.last_rx = player._last_frame = now
                    return False

                def send(sock, session, kind, data):
                    if kind != PLAY:
                        return
                    turn, seq, last = struct.unpack_from("<IIB", data)
                    sends[seq] += 1
                    # Two 80 ms gaps. With the old 60 ms copy spacing the
                    # array lost two blocks at 16 kHz, including one near EOF.
                    if .40 <= now < .48 or .92 <= now < 1.0:
                        return
                    if not .04 + (seq - capacity) * step < now < .04 + seq * step:
                        return
                    received.setdefault(seq, data[9:])
                    if last:
                        link.finished = turn

                link = SimpleNamespace(send=send, session=b"fixture", finished=0, missing=0, seq=1, last_rx=now)
                sock = SimpleNamespace(setsockopt=lambda *args: None)
                player = ResidentPlayer(SimpleNamespace(link=link, sock=sock))
                frame = SimpleNamespace(flags=4, sample_rate=rate, seq=1, received_at=now)
                self.assertTrue(player.observe(frame))
                pcm = np.repeat(np.arange(1, count + 1, dtype="<i2"), 320)
                with patch.object(cancel, "wait", wait), patch("home_agent.wifi_voice._synthesize",
                                                              return_value=pcm / 32767):
                    self.assertTrue(player.speak("测试", cancel))
                self.assertEqual(sends, [2] * count)
                self.assertEqual(sorted(received), list(range(count)))
                self.assertEqual(b"".join(received[i] for i in range(count)), pcm.tobytes())

    def test_shared_socket_keeps_capture_stereo_through_cue_and_reply(self):
        for rate in (16000, 48000):
            peer = Array(rate)
            with self.subTest(rate=rate), peer.connect(resident=True) as rx, \
                    patch("home_agent.wifi_voice._synthesize", return_value=np.ones(320)) as synth, \
                    ThreadPoolExecutor(max_workers=1) as pool:
                sock, frames = rx.sock, rx.frames()
                player = ResidentPlayer(rx)
                self.assertFalse(player.ready)
                self.assertTrue(player.observe(next(frames)))
                gen = player.generation
                for fn, args in ((player.acknowledge, ()), (player.speak, ("回答",))):
                    task = pool.submit(fn, *args, threading.Event(), generation=gen)
                    while not task.done():
                        frame = next(frames)
                        self.assertTrue(player.observe(frame))
                        self.assertEqual(frame.samples.shape, (320, 2))
                        self.assertTrue((frame.samples[:, 1] == 2 / 32768).all())
                    self.assertTrue(task.result())
                    self.assertIsNotNone(player.first_output_at)
                    self.assertIs(rx.sock, sock)
                    self.assertEqual(gen, player.generation)
                self.assertEqual(synth.call_args.args[1], rate)
                self.assertEqual(peer.finished, 2)

    def test_unpaired_or_capture_only_cannot_play_or_even_render(self):
        with Array(16000, tx=False).connect(resident=True) as rx, \
                patch("home_agent.wifi_voice._synthesize") as synth:
            frame = next(rx.frames())
            for player in (ResidentPlayer(rx), ResidentPlayer(SimpleNamespace(link=None, sock=rx.sock))):
                self.assertFalse(player.observe(frame))
                self.assertFalse(player.ready)
                self.assertFalse(player.acknowledge(threading.Event()))
                self.assertFalse(player.speak("回答", threading.Event()))
                frame.flags |= 4
            synth.assert_not_called()

    def test_loss_stops_old_turn_then_only_a_fresh_question_can_play(self):
        peer = Array(16000)
        with peer.connect(resident=True) as rx, ThreadPoolExecutor(max_workers=1) as pool, \
                patch("home_agent.wifi_voice._synthesize", return_value=np.ones(32000)) as synth:
            frames = rx.frames()
            player = ResidentPlayer(rx)
            self.assertTrue(player.observe(next(frames)))
            old, cancel = player.generation, threading.Event()
            task = pool.submit(player.speak, "旧回答", cancel, generation=old)
            self.assertTrue(peer.first.wait(1))
            self.assertFalse(player.observe(None))
            self.assertTrue(cancel.is_set())
            self.assertTrue(peer.stopped.wait(1))
            self.assertFalse(task.result(1))
            self.assertTrue(player.observe(next(frames)))
            self.assertGreater(player.generation, old)
            self.assertFalse(player.speak("迟到", threading.Event(), generation=old))
            synth.assert_called_once()
            task = pool.submit(player.acknowledge, threading.Event(), generation=player.generation)
            while not task.done():
                self.assertTrue(player.observe(next(frames)))
            self.assertTrue(task.result())
            self.assertEqual(peer.finished, 2)

    def test_reconfiguration_during_render_invalidates_already_queued_reply(self):
        for change in ("rate", "session", "tx"):
            peer = Array(16000)
            entered, release = threading.Event(), threading.Event()

            def synth(*_):
                entered.set()
                release.wait(1)
                return np.ones(320)

            with self.subTest(change=change), peer.connect(resident=True) as rx, \
                    ThreadPoolExecutor(max_workers=1) as pool, \
                    patch("home_agent.wifi_voice._synthesize", side_effect=synth):
                player = ResidentPlayer(rx)
                frame = next(rx.frames())
                self.assertTrue(player.observe(frame))
                old, cancel = player.generation, threading.Event()
                task = pool.submit(player.speak, "旧回答", cancel, generation=old)
                self.assertTrue(entered.wait(1))
                if change == "tx":
                    frame.flags &= ~4
                elif change == "rate":
                    frame.sample_rate = 48000
                else:
                    rx.link.session = b"x" * 24
                self.assertEqual(player.observe(frame), change != "tx")
                self.assertGreater(player.generation, old)
                self.assertTrue(cancel.is_set())
                release.set()
                self.assertFalse(task.result(1))
                self.assertFalse(peer.first.is_set())
                self.assertFalse(player.acknowledge(threading.Event(), generation=old))

    def test_short_outage_even_without_socket_timeout_invalidates_old_generation(self):
        with Array(16000).connect(resident=True) as rx, patch("home_agent.wifi_voice.time") as clock:
            player = ResidentPlayer(rx)
            frame = next(rx.frames())
            clock.monotonic.return_value = frame.received_at
            self.assertTrue(player.observe(frame))
            old = player.generation
            def stall(text, rate, cancelled):
                clock.monotonic.return_value += .25
                self.assertTrue(cancelled())

            cancel = threading.Event()
            with patch("home_agent.wifi_voice._synthesize", side_effect=stall):
                self.assertFalse(player.speak("回答", cancel, generation=old))
            self.assertTrue(cancel.is_set())
            self.assertFalse(player.ready)
            self.assertFalse(player.acknowledge(threading.Event(), generation=old))
            frame.received_at = rx.link.last_rx = clock.monotonic.return_value
            self.assertTrue(player.observe(frame))
            self.assertGreater(player.generation, old)
            self.assertFalse(player.acknowledge(threading.Event(), generation=old))


class WiFiVoiceTest(unittest.TestCase):
    def test_exact_duplex_audio_both_rates_and_tail(self):
        for rate in (16000, 48000):
            peer = Array(rate)
            samples = np.linspace(-1., 1., 320 * 10 + 8, dtype=np.float32)
            with self.subTest(rate=rate), peer.connect(channel=1) as rx:
                with patch("home_agent.wifi_voice._synthesize", return_value=samples) as tts, \
                        patch("builtins.print"):
                    play_fixed(rx)
                self.assertEqual(tts.call_args.args[1], rate)
                self.assertTrue(rx.first_output_at)
            self.assertGreater(peer.pings, 0)
            self.assertGreater(peer.frames, 4)
            self.assertEqual(list(peer.blocks), list(range(11)))
            self.assertEqual(b"".join(peer.blocks.values()),
                             np.rint(samples * 32767).astype("<i2").tobytes() + bytes(624))

    def test_channel_selected_on_input(self):
        with Array(16000).connect(channel=1) as rx:
            frame = next(rx.frames())
            self.assertEqual(frame.samples.shape, (320, 1))
            self.assertTrue((frame.samples == 2 / 32768).all())

    def test_short_cue_uses_same_encrypted_socket_and_no_tts(self):
        for rate in (16000, 48000):
            peer = Array(rate)
            with peer.connect() as rx, patch("home_agent.wifi_voice._synthesize") as tts, \
                    ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(rx.acknowledge, threading.Event())
                for frame in rx.frames():
                    if frame is None or task.done():
                        break
                self.assertTrue(task.result(1))
                tts.assert_not_called()
                self.assertEqual(len(peer.blocks) * 320, rate // 10)
                self.assertTrue(any(any(block) for block in peer.blocks.values()))

    def test_missing_pair_and_capture_only_never_play(self):
        with patch("home_agent.wifi_voice.load_pair", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "配对"):
                WiFiVoice()
        with self.assertRaisesRegex(RuntimeError, "未启用"):
            with Array(16000, tx=False).connect():
                self.fail("unexpected duplex session")

    def test_cancel_and_loss_of_microphone_stop_playback(self):
        for disconnect in (False, True):
            peer = Array(16000)
            with self.subTest(disconnect=disconnect), peer.connect() as rx, \
                    patch("home_agent.wifi_voice._synthesize", return_value=np.ones(32000)), \
                    ThreadPoolExecutor(max_workers=1) as pool:
                task = pool.submit(play_fixed, rx)
                self.assertTrue(peer.first.wait(1))
                if disconnect:
                    peer.power.set()
                else:
                    rx.stop_playback()
                    self.assertTrue(peer.stopped.wait(1))
                with self.assertRaises((RuntimeError, ConnectionError)):
                    task.result(2)
                self.assertLess(len(peer.blocks), 40)

    def test_no_false_ack_or_replay_after_missing_last_packet(self):
        peer = Array(16000, acknowledge=False)
        with peer.connect() as rx, patch("home_agent.wifi_voice._synthesize", return_value=np.ones(320)):
            with self.assertRaisesRegex(RuntimeError, "末帧"):
                play_fixed(rx)
            self.assertTrue(peer.stopped.wait(1))

    def test_report_packet_loss(self):
        peer = Array(16000)
        peer.missing = 1
        with peer.connect() as rx, patch("home_agent.wifi_voice._synthesize", return_value=np.ones(640)):
            with self.assertRaisesRegex(RuntimeError, "丢失"):
                play_fixed(rx)

    def test_cancel_before_synthesis(self):
        with Array(16000).connect() as rx, patch("home_agent.wifi_voice._synthesize") as tts:
            cancelled = threading.Event()
            cancelled.set()
            self.assertFalse(rx.speak("测试", cancelled))
            tts.assert_not_called()
