"""Kokoro settings, preview, cancellation and fallback without model downloads or audio I/O."""
import io
import json
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import wave

from fastapi.testclient import TestClient
import numpy as np

from home_agent.admin_web import create_app, phone_app
from home_agent.kokoro_worker import _normalize, _phrases
from home_agent.room_speech import LOCAL_TRANSITIONS, RoomSpeech, SAMPLE, VOICES, WAKE_ACKNOWLEDGEMENT, notice_chime
from home_agent.stream_tts import clean_for_speech, normalize_for_speech, split_sentences
from home_agent.usb_voice import USBVoiceError, UnsupportedSpeech, _speed_to_av_rate
from home_agent.wifi_voice import ResidentPlayer

ORIGIN = "http://127.0.0.1:8765"
API = "/api/tts"
PREVIEW = API + "/preview"
WARMED_PHRASES = (*LOCAL_TRANSITIONS, WAKE_ACKNOWLEDGEMENT)
B = {"voice": "zm_010", "speed": 1.09}
SYS_VOICES = (
    dict(id="com.apple.voice.compact.zh-CN.Tingting", label="普通话", name="Tingting", language="zh-CN", speed=1.0),
    dict(id="com.apple.voice.compact.zh-TW.Meijia", label="台湾普通话", name="Meijia", language="zh-TW", speed=1.0),
    dict(id="com.apple.voice.compact.zh-HK.Sinji", label="粤语", name="Sinji", language="zh-HK", speed=1.0),
)


def frame():
    # A quiet consonant starts at 300 ms and the loud vowel starts 10 ms later.
    return (16000).to_bytes(4, "little") + np.repeat([0, .002, .5], [4800, 160, 1600]).astype("<f4").tobytes()


class RoomSpeechTests(unittest.TestCase):
    def test_notice_chime_has_soft_edges_two_strikes_and_the_device_rate(self):
        for rate in (16000, 44100, 48000):
            clip = notice_chime(rate)
            self.assertEqual(clip.dtype, np.float32)
            self.assertEqual(len(clip), round(.35 * rate))
            self.assertEqual((clip[0], clip[-1]), (0, 0))
            self.assertLess(np.abs(clip).max(), .12)
            for start in (0, .14):
                self.assertGreater(np.abs(clip[round(start * rate):round((start + .04) * rate)]).max(), .06)

    def test_chinese_speech_normalization_preserves_unrelated_numbers_and_unrecognized_forms(self):
        pairs = (
            ("2026-12-29 07:40，08:00 出发。", "2026年12月29日 7点40分，8点整 出发。"),
            ("时间：09:30，气温 -3℃，湿度63%，路程18km。", "时间：9点30分，气温 零下3度，湿度百分之63，路程18公里。"),
            ("温度−2.5°C，风速12.3 km/h。", "温度零下2.5度，风速12.3公里每小时。"),
            ("早上07:40–08:15，气温3-5℃。", "早上7点40分到8点15分，气温3到5度。"),
            ("-5℃ ~ -1℃，-3.5到2°C。", "零下5到零下1度，零下3.5到2度。"),
            ("用 App 连 Wi-Fi，取件码是 0158，验证码：123456。", "用 应用 连 无线网络，取件码是 零、一、五、八，验证码：一、二、三、四、五、六。"),
            ("东门取件码 A-03-0012，取件码 00123456。", "东门取件码 A，零、三，零、零、一、二，取件码 零、零、一、二、三、四、五、六。"),
            ("自提码 2027-01-06，截止 2027-01-06。", "自提码 二、零、二、七，零、一，零、六，截止 2027年1月6日。"),
            ("2026年有1234件，Apple，验证码1234567，2026-02-30，25:99。", None),
        )
        for raw, spoken in pairs:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_for_speech(raw), spoken or raw)
                self.assertEqual(clean_for_speech(clean_for_speech(raw)), spoken or raw)
        self.assertEqual(clean_for_speech("**-3~5℃**，降雨概率 62.5％"), "零下3到5度，降雨概率 百分之62.5")
        self.assertEqual("".join(split_sentences("取件码 0123。" * 80)), "取件码 零、一、二、三。" * 80)

    def test_kokoro_system_and_preview_read_the_same_normalized_words(self):
        raw = "今天温度-3℃，降雨概率63%。"
        spoken = "今天温度零下3度，降雨概率百分之63。"
        self.tts.synthesize(raw, 16000, lambda: False)
        self.assertEqual(self.renderer.render.call_args.args[0]["text"], spoken)
        self.tts.settings(dict(engine="system", voice=SYS_VOICES[0]["id"], speed=1.0))
        self.fallback.return_value = np.ones(320, dtype=np.float32)
        self.tts.synthesize(raw, 16000, lambda: False)
        self.tts.preview_text(raw)
        self.assertEqual([c.args[0] for c in self.fallback.call_args_list], [spoken, spoken])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ".local" / "tts.json"
        (self.root / "deps").mkdir()
        (self.root / "voices").mkdir()
        for voice in VOICES:
            (self.root / "voices" / (voice["id"] + ".npy")).touch()
        for name in ("model.safetensors", "config.json"):
            (self.root / name).touch()
        self.tts = RoomSpeech(self.path, self.root, system_voices_fn=lambda: SYS_VOICES)
        self.addCleanup(self.tts.close)
        self.renderer = self.tts._renderer = Mock()
        self.renderer.is_running.return_value = False
        self.renderer.render.return_value = frame()
        self.fallback = self.enterContext(patch("home_agent.room_speech._synthesize"))
        self.system_warm = self.enterContext(patch("home_agent.room_speech.prepare_tts"))
        self.client = self.enterContext(TestClient(create_app(Mock(tts=self.tts)), base_url=ORIGIN,
                                                   headers={"Origin": ORIGIN}))

    def test_default_a_warmup_and_next_answer_apply_saved_choice_only(self):
        data = self.client.get(API).json()
        self.assertEqual((data["voice"], data["speed"], data["installed"]), ("zf_001", 1.20, True))
        self.assertEqual([v["label"] for v in data["voices"]], ["A", "B", "C"])
        self.assertFalse(self.path.exists())
        self.tts.prepare()
        self.assertEqual(self.renderer.render.call_args.args[0]["voice"], "zf_001")
        self.system_warm.assert_not_called()
        self.assertEqual(self.client.put(API, json=B).status_code, 200)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.path.read_bytes()), B)
        self.assertEqual(RoomSpeech(self.path, self.root).settings()["speed"], 1.09)
        output = self.tts.synthesize("下一句", 48000, lambda: False)
        self.assertEqual(self.renderer.render.call_args.args[0], {"text": "下一句", **B})
        self.assertTrue(np.isfinite(output).all())
        self.assertAlmostEqual(len(output) / 48000, .14, places=3)
        self.fallback.assert_not_called()

    def test_wake_ack_and_transitions_are_ready_for_array_and_mac_and_follow_voice_settings(self):
        self.assertEqual(WAKE_ACKNOWLEDGEMENT, "我在。")
        self.assertNotIn(WAKE_ACKNOWLEDGEMENT, LOCAL_TRANSITIONS)
        self.tts.prepare()
        self.renderer.render.reset_mock()
        for text in WARMED_PHRASES:
            for rate in (16000, 44100, 48000):
                samples = self.tts.synthesize(text, rate, lambda: False)
                self.assertAlmostEqual(len(samples) / rate, .14, places=3)
            self.assertIsNone(self.tts.synthesize(text, 16000, lambda: True))
        self.renderer.render.assert_not_called()

        self.fallback.side_effect = lambda text, rate, cancelled, **choice: np.full(
            rate // 5, choice["speed"] / 2, dtype=np.float32)
        for speed in (1.0, 1.2):
            self.tts.settings(dict(engine="system", voice=SYS_VOICES[0]["id"], speed=speed))
            self.fallback.reset_mock()
            for text in WARMED_PHRASES:
                output = self.tts.synthesize(text, 48000, lambda: False)
                self.assertAlmostEqual(len(output) / 48000, .2)
                self.assertAlmostEqual(output.mean(), speed / 2, places=3)
            self.fallback.assert_not_called()

    def test_failed_wake_ack_warmup_keeps_transitions_and_allows_retry(self):
        self.tts.settings(dict(engine="system", voice=SYS_VOICES[0]["id"], speed=1.0))

        def synthesize(text, rate, cancelled, **choice):
            if text == WAKE_ACKNOWLEDGEMENT:
                raise USBVoiceError()
            return np.ones(2400, dtype=np.float32)

        self.fallback.side_effect = synthesize
        self.tts.prepare()
        self.fallback.reset_mock()
        self.fallback.side_effect = None
        self.fallback.return_value = np.ones(320, dtype=np.float32)
        for text in LOCAL_TRANSITIONS:
            self.assertTrue(self.tts.synthesize(text, 16000, lambda: False).any())
        self.fallback.assert_not_called()
        self.assertTrue(self.tts.synthesize(WAKE_ACKNOWLEDGEMENT, 16000, lambda: False).any())
        self.fallback.assert_called_once()

    def test_failed_transition_warmup_does_not_block_answers(self):
        self.tts.settings(dict(engine="system", voice=SYS_VOICES[0]["id"], speed=1.0))
        self.fallback.side_effect = USBVoiceError()
        self.tts.prepare()
        self.fallback.side_effect = None
        self.fallback.return_value = np.ones(320, dtype=np.float32)
        self.assertTrue(self.tts.synthesize("下一句", 16000, lambda: False).any())

    def test_preview_only_generates_a_fixed_example_does_not_change_preferences(self):
        response = self.client.post(PREVIEW, json=B)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "audio/wav")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.renderer.render.call_args.args[0], {"text": SAMPLE, **B})
        with wave.open(io.BytesIO(response.content)) as f:
            self.assertEqual((f.getnchannels(), f.getsampwidth(), f.getframerate()), (1, 2, 16000))
            pcm = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2")
            self.assertEqual(len(pcm), 480 + 160 + 1600)
            self.assertEqual(np.flatnonzero(pcm)[0], 480)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.tts.settings()["voice"], "zf_001")
        self.fallback.assert_not_called()

    def test_invalid_controls_or_arbitrary_text_rejected_before_render_or_save(self):
        for update in (None, [], {}, dict(B, text="家庭内容"), dict(B, voice="../model"),
                       dict(B, voice=[]), dict(B, speed=True), dict(B, speed=1.011),
                       dict(B, speed=.79), dict(B, speed=1.51), dict(B, speed="1.2")):
            for method, path in (("PUT", API), ("POST", PREVIEW)):
                with self.subTest(update=update, path=path):
                    res = self.client.request(method, path, content=json.dumps(update),
                                              headers={"Content-Type": "application/json"})
                    self.assertEqual(res.status_code, 400)
        for speed in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.tts.settings(dict(B, speed=speed))
        self.assertFalse(self.path.exists())
        self.renderer.render.assert_not_called()

    def test_origin_and_phone_restrictions(self):
        for method, path in (("PUT", API), ("POST", PREVIEW)):
            self.assertEqual(self.client.request(method, path, json=B,
                                                 headers={"Origin": "http://example.org"}).status_code, 403)
        session = Mock()
        session.closed.is_set.return_value = False
        session.network.address = "192.0.2.1"
        origin = "https://192.0.2.1:8766"
        with TestClient(phone_app(session, 8766), base_url=origin, headers={"origin": origin}) as phone:
            self.assertEqual(phone.get(API).status_code, 404)
            self.assertEqual(phone.put(API, json=B).status_code, 404)
            self.assertEqual(phone.post(PREVIEW, json=B).status_code, 404)
        self.renderer.render.assert_not_called()

    def test_missing_model_preserves_system_voice_but_no_fake_preview_or_save(self):
        (self.root / "model.safetensors").unlink()
        self.fallback.return_value = np.ones(2400, dtype=np.float32)
        self.tts.prepare()
        self.system_warm.assert_called_once()
        self.assertEqual([c.args[0] for c in self.fallback.call_args_list], list(WARMED_PHRASES))
        self.fallback.reset_mock()
        self.assertFalse(self.client.get(API).json()["installed"])
        self.assertEqual(self.client.post(PREVIEW, json=B).status_code, 503)
        self.assertEqual(self.client.put(API, json=B).status_code, 503)
        self.assertFalse(self.path.exists())
        self.fallback.assert_not_called()
        self.tts.synthesize("回答", 16000, lambda: False)
        self.fallback.assert_called_once()
        self.renderer.render.assert_not_called()

    def test_failure_has_cooldown_and_preview_can_recover_early(self):
        self.renderer.render.side_effect = USBVoiceError("sensitive")
        result = self.client.post(PREVIEW, json=B)
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("sensitive", result.text)
        self.assertTrue(self.tts.settings()["degraded"])
        self.tts.synthesize("回答", 16000, lambda: False)
        self.fallback.assert_called_once()
        self.renderer.render.assert_called_once()
        self.renderer.render.side_effect = None
        self.assertEqual(self.client.post(PREVIEW, json=B).status_code, 200)
        self.assertFalse(self.tts.settings()["degraded"])

    def test_unsupported_run_uses_system_for_one_answer_without_disabling_kokoro(self):
        self.renderer.render.side_effect = [UnsupportedSpeech(), frame()]
        self.tts.synthesize("Wi-Fi", 16000, lambda: False)
        self.assertFalse(self.tts.settings()["degraded"])
        self.assertTrue(self.tts.synthesize("下一句", 16000, lambda: False).any())
        self.fallback.assert_called_once()

    def test_cancel_discards_answer_even_on_failure_never_speaks_via_fallback(self):
        cancelled = threading.Event()
        def fail(*args):
            cancelled.set()
            raise USBVoiceError()
        self.renderer.render.side_effect = fail
        self.assertIsNone(self.tts.synthesize("打断", 16000, cancelled.is_set))
        self.assertIsNone(self.tts.synthesize("过期", 16000, cancelled.is_set))
        self.renderer.render.assert_called_once()
        self.fallback.assert_not_called()

    def test_cancel_returns_before_worker_finishes_and_next_turn_only_gets_its_own_audio(self):
        entered, release, cancel = threading.Event(), threading.Event(), threading.Event()
        def render(request, cancelled):
            if request["text"] == "上一句":
                entered.set()
                release.wait(2)
                self.assertFalse(cancelled())
                return frame()
            return (16000).to_bytes(4, "little") + np.full(320, -.5, "<f4").tobytes()

        self.renderer.render.side_effect = render
        results = []
        thread = threading.Thread(target=lambda: results.append(
            self.tts.synthesize("上一句", 16000, cancel.is_set)))
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            cancel.set()
            thread.join(.5)
            self.assertEqual(results, [None])
        finally:
            release.set()
            thread.join(2)
        self.assertTrue((self.tts.synthesize("下一句", 16000, lambda: False) == -.5).all())
        self.renderer.close.assert_not_called()
        self.fallback.assert_not_called()

    def test_no_empty_silent_or_oversized_audio(self):
        for text in (" ", "字" * 241):
            with self.assertRaises(USBVoiceError):
                self.tts.synthesize(text, 16000, lambda: False)
        self.renderer.render.assert_not_called()
        self.renderer.render.return_value = (24000).to_bytes(4, "little") + bytes(400)
        self.assertEqual(self.client.post(PREVIEW, json=B).status_code, 503)
        self.fallback.assert_not_called()

    def test_old_or_unsafe_settings_never_read_through_symlinks(self):
        target = self.root / "untouched"
        target.write_text("{}")
        self.path.parent.mkdir()
        self.path.symlink_to(target)
        self.assertEqual(self.client.get(API).status_code, 503)
        self.assertEqual(self.client.put(API, json=B).status_code, 503)
        self.assertEqual(target.read_text(), "{}")
        self.tts.synthesize("下一句", 16000, lambda: False)
        self.fallback.assert_called_once()

    def test_injected_synth_only_handles_speech_not_the_cue(self):
        player = ResidentPlayer(Mock(), synth=self.tts.synthesize)
        def play(cancel, generation, render):
            return render(16000, cancel.is_set).any()
        with patch.object(player, "_play", side_effect=play):
            self.assertTrue(player.acknowledge(threading.Event()))
            self.renderer.render.assert_not_called()
            self.assertTrue(player.speak("回答", threading.Event()))
            self.renderer.render.assert_called_once()

    def test_long_text_and_normalization(self):
        self.assertEqual(_normalize("Mike，08:00，14:03，20℃。"), "麦克，8点整，14点03分，20摄氏度。")
        text = "第一句话。第二句话，第三句话。" * 6
        parts = list(_phrases(text, lambda s: (s,), 12))
        self.assertEqual("".join(parts), text)
        self.assertTrue(all(0 < len(part) <= 12 for part in parts))

    def test_system_engine_persists_closes_kokoro_and_supports_multivoice_preview(self):
        self.fallback.return_value = np.full(16000, 0.2, dtype=np.float32)
        sinji = {"engine": "system", "voice": SYS_VOICES[2]["id"], "speed": 1.15}

        # Previewing a system voice uses system synthesis without touching Kokoro or saving.
        preview = self.client.post(PREVIEW, json=sinji)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["content-type"], "audio/wav")
        self.renderer.render.assert_not_called()
        self.fallback.assert_called_once_with(SAMPLE, 16000, unittest.mock.ANY,
                                              voice=sinji["voice"], speed=1.15)
        self.assertFalse(self.path.exists())

        # Saving system engine persists choice and immediately closes the Kokoro worker.
        res = self.client.put(API, json=sinji)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual((body["engine"], body["voice"], body["speed"]), ("system", sinji["voice"], 1.15))
        self.assertEqual([v["label"] for v in body["systemVoices"]], ["普通话", "台湾普通话", "粤语"])
        self.renderer.close.assert_called()
        self.assertEqual(json.loads(self.path.read_bytes()), sinji)

        # Warmup and synthesis stay purely on system TTS and never launch Kokoro.
        self.renderer.render.reset_mock()
        self.fallback.reset_mock()
        self.tts.prepare()
        self.system_warm.assert_called_once_with(voice=sinji["voice"], speed=1.15)
        self.renderer.render.assert_not_called()
        self.assertEqual([c.args[0] for c in self.fallback.call_args_list], list(WARMED_PHRASES))
        self.fallback.reset_mock()

        self.tts.synthesize("粤语播报测试", 48000, lambda: False)
        self.fallback.assert_called_once_with("粤语播报测试", 48000, unittest.mock.ANY,
                                              voice=sinji["voice"], speed=1.15)
        self.renderer.render.assert_not_called()

        # Reloading from disk preserves system engine even when Kokoro weights are removed.
        (self.root / "model.safetensors").unlink()
        reloaded = RoomSpeech(self.path, self.root, system_voices_fn=lambda: SYS_VOICES)
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.settings()["engine"], "system")
        self.assertEqual(reloaded.settings()["voice"], sinji["voice"])

        # Speed mapping stays bounded and monotonic.
        self.assertLess(_speed_to_av_rate(0.8), _speed_to_av_rate(1.0))
        self.assertEqual(_speed_to_av_rate(1.0), 0.5)
        self.assertGreater(_speed_to_av_rate(1.5), _speed_to_av_rate(1.0))
