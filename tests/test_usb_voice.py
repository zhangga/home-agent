"""USB trial tests. No audio hardware, voices, or device permissions required."""

import io
import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import numpy as np

from home_agent.usb_voice import USBVoice, USBVoiceError, _SpeechRenderer, _synthesize, check_device, prepare_tts

NAME = "ReSpeaker XVF3800 USB"


def device(name=NAME, inputs=2, outputs=2, rate=16000):
    return dict(name=name, max_input_channels=inputs, max_output_channels=outputs,
                default_samplerate=rate)


class USBVoiceTests(unittest.TestCase):
    def setUp(self):
        self.sd = Mock(PortAudioError=RuntimeError)
        self.sd.query_devices.return_value = [device("Built-in"), device()]
        self.stream = self.sd.Stream.return_value
        mock_audio = patch("home_agent.usb_voice._audio", return_value=self.sd)
        mock_audio.start()
        self.addCleanup(mock_audio.stop)
        self.cancel = threading.Event()

    def callback(self, status=False):
        source = np.full((320, 2), [.25, .75], dtype=np.float32)
        output = np.full_like(source, np.nan)
        self.sd.Stream.call_args.kwargs["callback"](source, output, len(source), None, status)
        source.fill(0)  # PortAudio can immediately reuse the input buffer.
        return output

    def test_device_is_explicit_exact_unique_and_duplex(self):
        for name, devices in [
            ("Built-in", [device("Built-in")]), ("", []), ("ReSpeaker", [device()]),
            ("ReSpeaker Aggregate", [device("ReSpeaker Aggregate")]),
            (NAME, []), (NAME, [device(), device()]), (NAME, [device(inputs=0)]),
            (NAME, [device(outputs=0)]), (NAME, [device(rate=44100)]),
        ]:
            with self.subTest(name=name, devices=devices), self.assertRaises(USBVoiceError):
                self.sd.query_devices.return_value = devices
                with USBVoice(name):
                    self.fail("unexpected stream")
        self.sd.Stream.assert_not_called()

    def test_probe_does_not_open_the_device(self):
        self.assertEqual(check_device(NAME).index, 1)
        for channel in (-1, 2):
            with self.assertRaises(USBVoiceError):
                check_device(NAME, channel=channel)
        self.sd.Stream.assert_not_called()

    def test_explicit_indices_and_mono_input(self):
        with USBVoice(NAME, channel=1) as rx:
            self.assertEqual(self.sd.Stream.call_args.kwargs["device"], (1, 1))
            self.assertEqual(self.sd.Stream.call_args.kwargs["channels"], (2, 2))
            self.assertFalse(self.callback().any())
            frame = next(rx.frames())
            self.assertEqual((frame.seq, frame.sample_rate, frame.channels), (0, 16000, 1))
            self.assertEqual(frame.samples.shape, (320, 1))
            self.assertTrue((frame.samples == .75).all())
        self.stream.close.assert_called_once()

    def test_start_failure_no_retry_on_default_device(self):
        self.stream.start.side_effect = RuntimeError
        with self.assertRaises(USBVoiceError):
            with USBVoice(NAME):
                self.fail("unexpected stream")
        self.stream.close.assert_called_once()
        self.sd.Stream.assert_called_once()

    def test_stream_loss_drops_queued_input_and_refuses_reopen(self):
        with USBVoice(NAME) as rx:
            self.callback()
            self.assertFalse(self.callback(status=True).any())
            self.assertEqual(list(rx.frames()), [None])
            self.assertTrue(rx.disconnected.is_set())
            self.assertFalse(rx.speak("不会播放", self.cancel))
        with self.assertRaises(USBVoiceError):
            rx.__enter__()
        self.sd.Stream.assert_called_once()

    def test_stall_or_backlog_ends_the_session(self):
        with USBVoice(NAME) as rx:
            with patch("home_agent.usb_voice.time.monotonic", side_effect=[0, 1.1]):
                self.assertEqual(list(rx.frames()), [None])
            self.assertTrue(rx.disconnected.is_set())
        with USBVoice(NAME) as rx:
            for _ in range(51):
                self.callback()
            self.assertTrue(rx.disconnected.is_set())
            self.assertEqual(list(rx.frames()), [None])

    def test_first_output_block_cancellation_and_finish(self):
        audio = np.full(360, .5, dtype=np.float32)
        for stop in ("cancel", "replace", "disconnect", "complete"):
            event = threading.Event()
            with self.subTest(stop=stop), patch("home_agent.usb_voice._synthesize", return_value=audio), \
                    ThreadPoolExecutor(max_workers=1) as pool, USBVoice(NAME) as rx:
                task = pool.submit(rx.speak, "测试", event)
                # Drive the duplex callback as a synthetic device clock.
                for _ in range(30):
                    block = self.callback()
                    if rx.playing.is_set():
                        break
                    event.wait(.005)
                self.assertTrue(rx.playing.is_set())
                self.assertTrue((block == .5).all())
                self.assertIsInstance(rx.first_output_at, float)
                if stop == "cancel":
                    event.set()
                elif stop == "replace":
                    rx.stop_playback()
                elif stop == "disconnect":
                    self.sd.Stream.call_args.kwargs["finished_callback"]()
                else:
                    last = self.callback()
                    self.assertTrue((last[:40] == .5).all())
                    self.assertFalse(last[40:].any())
                self.assertFalse(self.callback().any())
                self.assertEqual(task.result(timeout=1), stop == "complete")
                self.assertFalse(rx.playing.is_set())

    def test_first_output_time_excludes_silence(self):
        audio = np.repeat(np.array([0, .25], dtype=np.float32), 320)
        with patch("home_agent.usb_voice._synthesize", return_value=audio), \
                ThreadPoolExecutor(max_workers=1) as pool, USBVoice(NAME) as rx:
            result = pool.submit(rx.speak, "测试", self.cancel)
            for _ in range(30):
                if self.callback().any():
                    self.fail("first block should be silent")
                if rx.playing.is_set():
                    break
                self.cancel.wait(.005)
            self.assertIsNone(rx.first_output_at)
            self.assertTrue(self.callback().any())
            self.assertIsInstance(rx.first_output_at, float)
            self.callback()
            self.assertTrue(result.result(timeout=1))

    def test_cancelled_before_or_during_render_is_silent(self):
        with USBVoice(NAME) as rx, patch("home_agent.usb_voice._synthesize") as render:
            self.cancel.set()
            self.assertFalse(rx.speak("测试", self.cancel))
            render.assert_not_called()
            self.cancel.clear()

            def late(*_):
                rx.stop_playback()
                return np.ones(320)

            render.side_effect = late
            self.assertFalse(rx.speak("测试", self.cancel))
            self.assertFalse(self.callback().any())

    def renderer(self):
        worker = _SpeechRenderer()
        self.enterContext(patch("home_agent.usb_voice._speech", worker))
        self.addCleanup(worker.close)
        return self.enterContext(patch("home_agent.usb_voice.subprocess.Popen"))

    def process(self, wire):
        proc = Mock(stdin=io.BytesIO())
        proc.poll.return_value = None
        read, write = os.pipe()
        proc.stdout = os.fdopen(read, "rb", buffering=0)
        with os.fdopen(write, "wb") as pipe:
            pipe.write(wire)
        self.addCleanup(proc.stdout.close)
        return proc

    @staticmethod
    def frame(value):
        pcm = (16000).to_bytes(4, "little") + np.full(320, value, dtype="<f4").tobytes()
        return len(pcm).to_bytes(4, "little") + pcm

    def test_tts_warmup_reuses_process_and_text_only_travels_via_stdin(self):
        launch = self.renderer()
        proc = launch.return_value = self.process(self.frame(1) + self.frame(.25) + self.frame(.5))
        prepare_tts()
        text = '虚构测试\n"测试"'
        result = _synthesize(text, 48000, lambda: False)
        self.assertEqual(len(result), 960)
        self.assertAlmostEqual(result[300], .25, places=3)
        self.assertTrue((_synthesize("另一句", 16000, lambda: False) == .5).all())
        launch.assert_called_once()
        self.assertNotIn("虚构测试", str(launch.call_args))
        self.assertEqual([json.loads(line) for line in proc.stdin.getvalue().splitlines()],
                         ["好。", text, "另一句"])

    def test_tts_cancel_discards_pending_response_before_next_turn(self):
        launch = self.renderer()
        first, second = self.process(self.frame(.25)), self.process(self.frame(.75))
        launch.side_effect = (first, second)
        self.assertIsNone(_synthesize("取消", 16000, lambda: True))
        launch.assert_not_called()
        # Cancel after reading the length prefix.
        stop = Mock(side_effect=[False, False, True])
        self.assertIsNone(_synthesize("取消", 16000, stop))
        first.kill.assert_called_once()
        first.wait.assert_called_once()
        self.assertTrue((_synthesize("下一轮", 16000, lambda: False) == .75).all())
        self.assertEqual(launch.call_count, 2)

    def test_tts_malformed_or_truncated_frame_fails_closed(self):
        for wire in (b"", b"bad", bytes(4), b"\xff" * 4, self.frame(.25)[:-1],
                     self.frame(np.nan), (16).to_bytes(4, "little") + bytes(16)):
            with self.subTest(size=len(wire)):
                launch = self.renderer()
                launch.return_value = self.process(wire)
                with self.assertRaises(USBVoiceError):
                    _synthesize("虚构测试", 16000, lambda: False)

    def test_tts_timeout_and_missing_compiler_are_safe_errors(self):
        launch = self.renderer()
        launch.side_effect = FileNotFoundError("Swift")
        with self.assertRaisesRegex(USBVoiceError, "Swift"):
            prepare_tts()
        launch.side_effect = None
        proc = launch.return_value = self.process(self.frame(.25))
        with patch("home_agent.usb_voice.time.monotonic", side_effect=[1, 14]):
            with self.assertRaisesRegex(USBVoiceError, "超时"):
                prepare_tts()
        proc.kill.assert_called_once()
