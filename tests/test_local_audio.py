"""Tests for ephemeral Mac audio input/output routing, speech_stream compatibility and /api/audio."""

from __future__ import annotations

import errno
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import tempfile

from fastapi.testclient import TestClient
import numpy as np

from home_agent.admin_runtime import AdminRuntime
from home_agent.admin_web import create_app, phone_app
from home_agent.local_audio import (
    MAC_MIC_SOURCE,
    AudioInputMux,
    AudioRouter,
    MacPlayer,
    OutputRouter,
    list_audio_devices,
)
from home_agent.speech_stream import utterances
from home_agent.udp_audio import AudioFrame, StreamStats

ORIGIN = "http://127.0.0.1:8765"


class FakeStream:
    def __init__(self, *, device, channels, samplerate, blocksize, dtype, callback, finished_callback=None):
        self.device = device
        self.channels = channels
        self.samplerate = samplerate
        self.blocksize = blocksize
        self.dtype = dtype
        self.callback = callback
        self.finished_callback = finished_callback
        self.started = False
        self.stopped = False
        self.aborted = False
        self.closed = False
        self._thread = None

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def abort(self):
        self.aborted = True

    def close(self):
        self.closed = True


class FakeSoundDevice:
    def __init__(self, *, fail_input=False):
        self.fail_input = fail_input
        self.default = SimpleNamespace(device=(1, 2))
        self.devices = [
            dict(name="MacBook Pro麦克风", max_input_channels=1, max_output_channels=0, default_samplerate=48000.0),
            dict(name="HUAWEI FreeClip 2", max_input_channels=1, max_output_channels=0, default_samplerate=16000.0),
            dict(name="HUAWEI FreeClip 2", max_input_channels=0, max_output_channels=2, default_samplerate=44100.0),
            dict(name="MacBook Pro扬声器", max_input_channels=0, max_output_channels=2, default_samplerate=48000.0),
        ]
        self.input_streams: list[FakeStream] = []
        self.output_streams: list[FakeStream] = []

    def query_devices(self):
        return list(self.devices)

    def InputStream(self, **kwargs):
        if self.fail_input:
            raise RuntimeError("permission denied")
        stream = FakeStream(**kwargs)
        self.input_streams.append(stream)
        return stream

    def OutputStream(self, **kwargs):
        stream = FakeStream(**kwargs)
        self.output_streams.append(stream)
        # Drive callback asynchronously like PortAudio does.
        def pump():
            buf = np.zeros((kwargs["blocksize"], kwargs["channels"]), dtype=np.float32)
            while not stream.closed and not stream.aborted and not stream.stopped:
                kwargs["callback"](buf, kwargs["blocksize"], None, 0)
                if not hasattr(stream, "first_block"):
                    stream.first_block = buf.copy()
                time.sleep(0.002)

        orig_start = stream.start

        def start():
            orig_start()
            stream._thread = threading.Thread(target=pump, daemon=True)
            stream._thread.start()

        stream.start = start
        return stream


class FakeArrayRx:
    def __init__(self):
        self.stats = StreamStats()
        self._stop = threading.Event()
        self._seq = 0

    def frames(self):
        while not self._stop.is_set():
            now = time.monotonic()
            self._seq += 1
            self.stats.update(self._seq, now)
            yield AudioFrame(self._seq, 16000, 2, 4, self._seq * 20, now, "192.168.1.9",
                             np.full((320, 2), 0.05, np.float32))
            time.sleep(0.01)

    def stop(self):
        self._stop.set()


class LocalAudioTests(unittest.TestCase):
    def test_mac_gain_is_applied_once_to_each_clip_without_modifying_the_source(self):
        sd = FakeSoundDevice()
        source = np.full(320, 0.4, np.float32)
        gain = Mock(side_effect=[0.5, 0.25, 0.2])
        player = MacPlayer(synth=lambda *_: source, sd_mod=sd, gain=gain)
        self.assertTrue(player.speak("测试", threading.Event()))
        self.assertTrue(player.play_pcm(source, 44100, threading.Event()))
        self.assertTrue(player.acknowledge(threading.Event()))
        self.assertTrue(player.play_pcm(source, 44100, threading.Event(), gain=.85))
        np.testing.assert_allclose(sd.output_streams[0].first_block[:320], 0.2)
        np.testing.assert_allclose(sd.output_streams[1].first_block[:320], 0.1)
        self.assertLessEqual(np.abs(sd.output_streams[2].first_block).max(), 0.02)
        np.testing.assert_allclose(sd.output_streams[3].first_block[:320], 0.34)
        np.testing.assert_allclose(source, 0.4)
        self.assertEqual(gain.call_count, 3)

    def test_device_enumeration_includes_default_and_named_devices(self):
        sd = FakeSoundDevice()
        inputs, outputs = list_audio_devices(sd)
        self.assertEqual(inputs[0]["id"], "")
        self.assertIn("HUAWEI FreeClip 2", inputs[0]["name"])
        self.assertEqual([d["id"] for d in inputs[1:]], ["MacBook Pro麦克风", "HUAWEI FreeClip 2"])
        self.assertEqual(outputs[0]["id"], "")
        self.assertEqual([d["id"] for d in outputs[1:]], ["HUAWEI FreeClip 2", "MacBook Pro扬声器"])

    def test_input_mux_hot_switches_and_releases_mac_mic_while_keeping_array_heartbeat(self):
        sd = FakeSoundDevice()
        array_rx = FakeArrayRx()
        observed_array = []
        mux = AudioInputMux(array_rx, on_array_frame=observed_array.append, sd_mod=sd)
        it = mux.frames()
        try:
            first = next(it)
            self.assertEqual(first.source_ip, "192.168.1.9")
            self.assertEqual(mux.source, "array")
            self.assertEqual(len(sd.input_streams), 0)

            mux.switch("mac", "MacBook Pro麦克风")
            self.assertEqual(mux.source, "mac")
            self.assertEqual(mux.active_device_name, "MacBook Pro麦克风")
            self.assertEqual(len(sd.input_streams), 1)
            mac_stream = sd.input_streams[0]
            self.assertEqual(mac_stream.samplerate, 48000)

            # Switch injects a None sentinel to flush VAD, then forwards Mac mic frames.
            sentinel = next(it)
            self.assertIsNone(sentinel)
            count_before = len(observed_array)
            mac_stream.callback(np.full((960, 1), 0.2, np.float32), 960, None, 0)
            mac_frame = next(it)
            self.assertEqual(mac_frame.source_ip, MAC_MIC_SOURCE)
            self.assertEqual((mac_frame.sample_rate, mac_frame.channels), (48000, 1))
            time.sleep(0.03)
            # Array UDP heartbeat keeps running in the background while Mac mic is active.
            self.assertGreater(len(observed_array), count_before)

            # Switching back immediately closes the Mac input stream.
            mux.switch("array")
            self.assertTrue(mac_stream.closed)
            self.assertEqual(mux.source, "array")
            self.assertIsNone(next(it))
            resumed = next(it)
            self.assertEqual(resumed.source_ip, "192.168.1.9")
        finally:
            array_rx.stop()
            mux.close()

    def test_recovery_reopens_only_the_selected_device_and_respects_switches(self):
        sd = FakeSoundDevice()
        mux = AudioInputMux(FakeArrayRx(), sd_mod=sd)
        self.addCleanup(mux.close)
        self.assertFalse(mux.recover())
        mux.switch("mac", "MacBook Pro麦克风")
        first = sd.input_streams[0]
        self.assertTrue(mux.recover())
        self.assertTrue(first.closed)
        self.assertEqual(mux.active_device_name, "MacBook Pro麦克风")
        factory = mux._input_factory

        def switch_first(*args, **kwargs):
            mux.switch("array")
            return factory(*args, **kwargs)
        mux._input_factory = switch_first
        self.assertFalse(mux.recover())
        self.assertEqual(mux.source, "array")
        self.assertTrue(all(stream.closed for stream in sd.input_streams))

    def test_failed_mac_mic_open_preserves_existing_array_input(self):
        sd = FakeSoundDevice(fail_input=True)
        mux = AudioInputMux(FakeArrayRx(), sd_mod=sd)
        try:
            with self.assertRaisesRegex(RuntimeError, "麦克风权限"):
                mux.switch("mac")
            self.assertEqual(mux.source, "array")
        finally:
            mux.close()

    def test_input_mux_recovers_after_transient_oserror_and_exits_on_ebadf(self):
        class FlakyArrayRx:
            def __init__(self):
                self.stats = StreamStats()
                self.calls = 0

            def frames(self):
                self.calls += 1
                now = time.monotonic()
                if self.calls == 1:
                    yield AudioFrame(1, 16000, 2, 4, 20, now, "192.168.1.9",
                                     np.full((320, 2), 0.05, np.float32))
                    raise OSError(errno.EHOSTUNREACH, "temporary wifi blip")
                if self.calls == 2:
                    yield AudioFrame(2, 16000, 2, 4, 40, now, "192.168.1.9",
                                     np.full((320, 2), 0.05, np.float32))
                    raise OSError(errno.EBADF, "socket closed")

        rx = FlakyArrayRx()
        observed = []
        mux = AudioInputMux(rx, on_array_frame=observed.append, sd_mod=FakeSoundDevice())
        it = mux.frames()
        try:
            first = next(it)
            self.assertIsNotNone(first)
            self.assertEqual(first.seq, 1)
            gap = next(it)
            self.assertIsNone(gap)
            recovered = next(it)
            while recovered is None:
                recovered = next(it)
            self.assertEqual(recovered.seq, 2)
            # After EBADF, pump thread terminates cleanly without spinning.
            mux._pump.join(timeout=2.0)
            self.assertFalse(mux._pump.is_alive())
            self.assertEqual(rx.calls, 2)
        finally:
            mux.close()

    def test_mac_player_and_output_router_timing_and_cancellation(self):
        sd = FakeSoundDevice()
        array_player = Mock(ready=False, generation=3, first_output_at=None)
        mac_player = MacPlayer(
            synth=lambda text, rate, cancelled: np.full(rate // 10, 0.25, dtype=np.float32),
            sd_mod=sd,
        )
        router = OutputRouter(array_player, mac_player, array_observed_externally=True)
        self.assertFalse(router.ready)

        router.set_output("mac", "MacBook Pro扬声器")
        self.assertTrue(router.ready)
        self.assertEqual(router.mode, "mac")
        self.assertEqual(router.device, "MacBook Pro扬声器")
        gen = router.generation
        self.assertGreater(gen, 3)

        # Cue and speech succeed and record first_output_at on Mac output.
        self.assertTrue(router.acknowledge(threading.Event(), generation=gen))
        self.assertIsNotNone(router.first_output_at)
        self.assertTrue(router.speak("测试回答", threading.Event(), generation=gen))
        self.assertIsNotNone(router.first_output_at)
        self.assertEqual(sd.output_streams[-1].samplerate, 48000)

        # Changing output device bumps generation and stops playback.
        router.set_output("mac", "")
        self.assertGreater(router.generation, gen)
        self.assertFalse(router.speak("旧轮次", threading.Event(), generation=gen))

        # Cancelling mid-speech returns False and aborts the output stream.
        cancel = threading.Event()
        long_player = MacPlayer(
            synth=lambda text, rate, cancelled: np.full(rate * 2, 0.2, dtype=np.float32),
            sd_mod=sd,
        )
        threading.Timer(0.03, cancel.set).start()
        self.assertFalse(long_player.speak("很长的回答", cancel))
        self.assertTrue(sd.output_streams[-1].aborted)

    def test_speech_stream_accepts_mac_mono_44k_on_channel_1_and_rejects_bad_array_rate(self):
        now = time.monotonic()
        mac_frames = [
            AudioFrame(i, 44100, 1, 0, i * 20, now + i * 0.02, MAC_MIC_SOURCE,
                       np.full((882, 1), 0.1, np.float32))
            for i in range(45)
        ] + [
            AudioFrame(45 + i, 44100, 1, 0, (45 + i) * 20, now + (45 + i) * 0.02, MAC_MIC_SOURCE,
                       np.zeros((882, 1), np.float32))
            for i in range(45)
        ]
        bad_array_frames = [
            AudioFrame(i, 44100, 2, 0, i * 20, now + i * 0.02, "192.168.1.9",
                       np.full((882, 2), 0.1, np.float32))
            for i in range(40)
        ]

        class StubVad:
            def reset_states(self):
                pass

            def __call__(self, chunk, sr):
                energy = float(chunk.abs().mean().item())
                return SimpleNamespace(item=lambda: 0.9 if energy > 0.01 else 0.0)

        rx_mac = SimpleNamespace(frames=lambda: iter(mac_frames), stats=StreamStats())
        jobs = list(utterances(rx_mac, StubVad(), channel=1, silence_sec=0.2, min_speech_sec=0.2))
        self.assertEqual(len(jobs), 1)
        self.assertGreater(jobs[0].audio_16k.size, 3200)

        rx_bad = SimpleNamespace(frames=lambda: iter(bad_array_frames), stats=StreamStats())
        self.assertEqual(list(utterances(rx_bad, StubVad(), channel=1, silence_sec=0.2, min_speech_sec=0.2)), [])

    def test_audio_api_restrictions_and_runtime_guards(self):
        sd = FakeSoundDevice()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = SimpleNamespace(engine=Mock(model_name="m1"), catalog=lambda: [])
        rt = AdminRuntime(manager, paused_path=root / "paused")
        mux = AudioInputMux(FakeArrayRx(), sd_mod=sd)
        self.addCleanup(mux.close)
        output_router = OutputRouter(Mock(ready=True, generation=1), MacPlayer(sd_mod=sd),
                                     array_observed_externally=True)
        rt.attach_audio(AudioRouter(mux, output_router, sd_mod=sd, on_change=rt.on_audio_change))

        client = self.enterContext(TestClient(create_app(rt), base_url=ORIGIN, headers={"Origin": ORIGIN}))
        initial = client.get("/api/audio").json()
        self.assertEqual((initial["input"], initial["output"], initial["ephemeral"]), ("array", "array", True))
        self.assertEqual(len(initial["macInputs"]), 3)
        self.assertEqual(len(initial["macOutputs"]), 3)

        updated = client.put("/api/audio", json={"input": "mac", "inputDevice": "MacBook Pro麦克风",
                                                 "output": "mac", "outputDevice": ""}).json()
        self.assertEqual((updated["input"], updated["inputDevice"], updated["output"]),
                         ("mac", "MacBook Pro麦克风", "mac"))
        self.assertEqual(rt.snapshot("c1")["mic"]["source"], "mac")
        self.assertEqual(rt.snapshot("c1")["mic"]["device"], "MacBook Pro麦克风")
        self.assertEqual(rt.snapshot("c1")["mic"]["output"], "mac")

        # Reject invalid payloads and cross-origin requests.
        for bad in ({}, {"input": "usb"}, {"extra": 1}, {"inputDevice": "\x00"}):
            self.assertEqual(client.put("/api/audio", json=bad).status_code, 400)
        self.assertEqual(client.put("/api/audio", json={"output": "array"},
                                    headers={"Origin": "http://example.invalid"}).status_code, 403)

        # Reject input switch while an interactive test owns the mic.
        rt.owner = "tab1"
        self.assertEqual(client.put("/api/audio", json={"input": "array"}).status_code, 400)
        # Output switch is still allowed or reset once owner clears.
        rt.owner = None
        restored = client.put("/api/audio", json={"input": "array", "output": "array"}).json()
        self.assertEqual((restored["input"], restored["output"]), ("array", "array"))

        # Paired phone app must not expose /api/audio.
        session = Mock()
        session.closed.is_set.return_value = False
        session.network.address = "192.0.2.1"
        phone_origin = "https://192.0.2.1:8766"
        with TestClient(phone_app(session, 8766), base_url=phone_origin, headers={"origin": phone_origin}) as phone:
            self.assertEqual(phone.get("/api/audio").status_code, 404)
            self.assertEqual(phone.put("/api/audio", json={"output": "mac"}).status_code, 404)


if __name__ == "__main__":
    unittest.main()
