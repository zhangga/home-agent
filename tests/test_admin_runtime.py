"""Exercise the management state machine without the network, models or actual profiles."""

import datetime as dt
import io
import json
import queue
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from home_agent.admin_runtime import AdminRuntime
from home_agent.asr_pipeline import _asr_and_sync_worker
from home_agent.speaker_match import Thresholds
from home_agent.speakers import Profiles, save_profiles
from home_agent.speech_stream import UtteranceJob
from home_agent.voice_session import VoiceSession


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paused = root / "paused"
        self.profile = root / "voices" / "profiles.json"
        self.clock = self.enterContext(patch("home_agent.admin_runtime.time")).monotonic
        self.clock.return_value = 120.0
        self.manager = Mock()
        self.manager.engine.model_name = "current"
        self.manager.engine.transcribe.return_value = "仅本次可见"
        self.manager.catalog.return_value = [
            {"id": "current", "available": True},
            {"id": "candidate", "available": True},
            {"id": "missing", "available": False},
        ]
        self.encoder = Mock()
        self.vectors = dict(zip("AB", np.eye(2, 192)))
        self.members = {"A": "成员甲", "B": "成员乙"}
        self.frame = SimpleNamespace(sample_rate=16000, channels=2, samples=np.full((320, 2), 0.1, np.float32))
        self.stats = SimpleNamespace(packets_received=98, packets_lost=2)
        self.rt = self.new_runtime()

    def new_runtime(self):
        return AdminRuntime(
            self.manager, paused_path=self.paused,
            voice_factory=lambda channel: VoiceSession(channel, path=self.profile, engine=self.encoder),
        )

    def test_manual_announcement_only_reports_success_if_accepted(self):
        resident = self.rt.resident = Mock(enabled=True)
        resident.player.ready = True
        resident.player.mode = "array"
        resident.enqueue_announcement.return_value = False
        with self.assertRaisesRegex(RuntimeError, "未加入播报队列"):
            self.rt.speak_test_announcement("模拟晨报")
        resident.enqueue_announcement.assert_called_once_with("模拟晨报", ignore_quiet_hours=True)
        resident.enqueue_announcement.return_value = True
        self.assertTrue(self.rt.speak_test_announcement("模拟晨报")["ok"])

    def observe(self):
        self.clock.return_value += 0.05
        return self.rt.observe(self.frame, self.stats)

    def job(self, seconds=2):
        epoch = self.observe()
        self.assertIsNotNone(epoch)
        return UtteranceJob(np.zeros(16000 * seconds, np.float32), dt.datetime.now(), seconds, 0,
                            seconds, invalidated=epoch)

    def command(self, action, **payload):
        self.rt.command("first", action, payload)

    def state(self, client="first"):
        return self.rt.snapshot(client)

    def test_pause_persists_and_cancels_pending_audio(self):
        live = self.job()
        self.assertFalse(self.rt.handle(live))
        self.assertEqual(self.state()["mic"]["loss"], 2.0)
        self.command("pause")
        self.assertTrue(self.paused.is_file())
        self.assertTrue(live.cancelled())
        self.assertTrue(self.rt.handle(live))
        self.assertIsNone(self.observe())
        self.rt = self.new_runtime()
        self.assertTrue(self.state()["paused"])
        self.assertIsNone(self.observe())
        self.command("resume")
        self.assertFalse(self.paused.exists())
        self.assertFalse(self.state()["paused"])
        self.assertTrue(self.observe().wait_for_silence)

    def test_temporary_transcription_is_exclusive_and_not_a_production_job(self):
        with self.assertRaises(ValueError):
            self.command("transcribe.start")
        previous = self.job()
        self.command("transcribe.start")
        self.assertTrue(self.rt.handle(previous))
        self.manager.engine.transcribe.assert_not_called()
        for action in ("transcribe.start", "model.switch", "cancel", "resume", "voice.advance"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.rt.command("other", action, {})
        self.assertTrue(self.rt.handle(self.job()))
        self.assertEqual(self.state()["entries"][0]["text"], "仅本次可见")
        self.assertTrue(self.state()["mic"]["levels"])
        self.assertEqual(self.state("other")["entries"], [])
        self.assertEqual(self.state("other")["mic"]["levels"], [])
        self.rt.disconnect("other")
        self.assertTrue(self.state()["mine"])
        self.rt.disconnect("first")
        self.assertEqual(self.state()["entries"], [])
        self.assertEqual(self.state()["mode"], "normal")
        self.assertTrue(self.observe().wait_for_silence)

    def test_late_result_after_close_or_pause_is_discarded(self):
        self.observe()
        self.command("transcribe.start")

        def close_during_inference(audio):
            self.assertTrue(self.state()["processing"])
            self.rt.disconnect("first")
            self.rt.command("other", "transcribe.start", {})
            return "已过期"

        self.manager.engine.transcribe.side_effect = close_during_inference
        self.assertTrue(self.rt.handle(self.job()))
        self.assertTrue(self.state("other")["mine"])
        self.assertFalse(self.state("other")["processing"])
        self.assertEqual(self.state("other")["entries"], [])
        queued = self.job()
        self.command("pause")
        self.assertTrue(queued.cancelled())
        self.assertTrue(self.rt.handle(queued))
        self.manager.engine.transcribe.assert_called_once()
        self.assertTrue(self.state("other")["paused"])

    def test_worker_keeps_test_speech_out_of_hotwords_logs_and_memory(self):
        self.observe()
        self.command("transcribe.start")
        tasks = queue.Queue()
        job = self.job()
        tasks.put(job)
        tasks.put(None)
        ov, words, gate = Mock(), Mock(), Mock()
        logs = io.StringIO()
        with redirect_stdout(logs), redirect_stderr(logs):
            _asr_and_sync_worker(tasks, self.manager.engine, ov, words, "家人", gate, self.rt)
        self.assertEqual(self.state()["entries"][0]["text"], "仅本次可见")
        self.assertNotIn("仅本次可见", logs.getvalue())
        self.assertEqual(job.audio_16k.size, 0)
        gate.revision.assert_not_called()
        words.get_terms.assert_not_called()
        words.get_funasr_arg.assert_not_called()
        ov.add_utterance.assert_not_called()
        ov.commit_session.assert_not_called()

    def test_storage_outage_only_reports_a_count_and_never_replays_speech(self):
        save_profiles(Profiles(self.vectors, Thresholds(), 0), self.profile)
        self.rt.gate.engine = self.encoder
        self.encoder.embed.return_value = self.vectors["A"]
        jobs = queue.Queue()
        first, second = self.job(), self.job()
        for job in (first, second, None):
            jobs.put(job)
        ov = Mock()
        ov.add_utterance.side_effect = [TimeoutError("私人内容"), {}]
        self.manager.engine.transcribe.side_effect = ["第一次虚构发言", "第二次虚构发言"]
        logs = io.StringIO()
        with redirect_stdout(logs), redirect_stderr(logs):
            _asr_and_sync_worker(jobs, None, ov, None, "家人", self.rt.gate, self.rt)
        self.assertEqual([args.args[0] for args in ov.add_utterance.call_args_list],
                         ["第一次虚构发言", "第二次虚构发言"])
        self.assertTrue(self.state()["ov"])
        self.assertIn("1 条", self.state()["memoryWarning"])
        self.assertNotIn("虚构发言", logs.getvalue() + str(self.state()))
        self.assertNotIn("私人内容", logs.getvalue() + str(self.state()))
        ov.commit_session.assert_not_called()

    def test_unusable_side_speech_does_not_stop_an_answer(self):
        resident = Mock(enabled=True)
        resident.observe.return_value = None
        self.rt.attach_wake(resident)
        tasks = queue.Queue()
        dropped, truncated, failed, valid = [self.job() for _ in range(4)]
        dropped.dropped_packets = 1
        truncated.truncated = True
        for item in (dropped, truncated, failed, valid, None):
            tasks.put(item)
        self.manager.engine.transcribe.side_effect = [ValueError("坏音频"), "停"]
        gate = Mock()
        gate.revision.return_value = None
        with redirect_stderr(io.StringIO()):
            _asr_and_sync_worker(tasks, None, None, None, "家人", gate, self.rt)
        resident.cancel_turn.assert_not_called()
        resident.consume.assert_called_once()
        self.assertEqual(resident.consume.call_args.args[:2], (valid, "停"))
        self.assertTrue(all(job.audio_16k.size == 0 for job in (dropped, truncated, failed, valid)))

    def test_stream_loss_during_inference_suppresses_stale_result(self):
        self.observe()
        self.command("transcribe.start")

        def lose_stream(audio):
            self.rt.lost_stream()
            return "先前的声音"

        self.manager.engine.transcribe.side_effect = lose_stream
        self.assertTrue(self.rt.handle(self.job()))
        self.assertFalse(self.state()["mic"]["online"])
        self.assertEqual(self.state()["entries"], [])
        self.assertFalse(self.state()["processing"])
        self.assertTrue(self.observe().wait_for_silence)

    def test_timeout_releases_ownership_and_clears_entries(self):
        self.observe()
        self.command("transcribe.start")
        self.rt.handle(self.job())
        self.assertTrue(self.state()["entries"])
        late = self.job()
        self.clock.return_value += 61
        self.rt.observe(None, self.stats)
        self.assertFalse(self.state()["mic"]["online"])
        self.assertFalse(self.state()["mine"])
        self.assertIn("超时", self.state()["notice"])
        self.assertEqual(self.state("other")["notice"], "")
        self.assertTrue(late.cancelled())
        self.assertEqual(self.state()["entries"], [])
        self.assertTrue(self.rt.handle(late))

    def test_trial_enrollment_requires_consent_and_stays_private(self):
        self.observe()
        self.command("voice.start", members=self.members, trial=True)
        self.assertEqual(self.state()["voice"]["phase"], "consent")
        self.assertIsNone(self.observe())
        self.assertIsNone(self.state("other")["voice"])
        self.assertNotIn("成员甲", json.dumps(self.state("other"), ensure_ascii=False))
        self.encoder.embed.assert_not_called()
        self.command("voice.advance")
        self.encoder.embed.return_value = self.vectors["A"]
        self.assertTrue(self.rt.handle(self.job()))
        self.assertEqual(self.state()["voice"]["count"], 1)
        with self.assertRaises(ValueError):
            self.command("voice.save")
        self.rt.disconnect("first")
        self.assertFalse(self.profile.exists())
        self.assertIsNone(self.state()["voice"])
        self.manager.engine.transcribe.assert_not_called()

    def test_formal_enrollment_requires_save_and_rechecks_after_revocation(self):
        self.observe()
        self.command("voice.start", members=self.members, trial=False)
        for member in "AB":
            self.assertEqual(self.state()["voice"]["member"], member)
            self.encoder.embed.return_value = self.vectors[member]
            self.command("voice.advance")
            for _ in range(6):
                self.assertTrue(self.rt.handle(self.job(10)))
            for _ in range(3):
                self.assertEqual(self.state()["voice"]["phase"], "calibration_ready")
                self.assertIsNone(self.observe())
                self.command("voice.advance")
                self.assertTrue(self.rt.handle(self.job()))
        self.assertTrue(self.state()["voice"]["canSave"])
        self.assertFalse(self.profile.exists())
        self.command("voice.save")
        self.assertTrue(self.state()["roster"]["calibrated"])
        self.command("voice.rename", id="A", name="新代号")
        self.command("voice.test")
        self.encoder.embed.return_value = self.vectors["A"]
        self.rt.handle(self.job())
        self.assertEqual(self.state()["voice"]["result"]["name"], "新代号")
        self.assertIsNone(self.state("other")["voice"])
        self.command("cancel")
        self.command("voice.forget", id="A")
        self.assertFalse(self.state()["roster"]["calibrated"])
        self.assertNotIn("新代号", self.profile.read_text())
        with self.assertRaises(ValueError):
            self.command("voice.test")

    def test_voice_scores_are_private_and_expire_with_the_session(self):
        save_profiles(Profiles(self.vectors, Thresholds(), 0, names=self.members), self.profile)
        before = self.profile.read_bytes()
        self.rt = self.new_runtime()
        self.observe()
        self.encoder.embed.return_value = self.vectors["A"]
        self.command("voice.test", prepare=True)
        self.assertEqual(self.state()["voice"]["phase"], "test_ready")
        self.assertIsNone(self.observe())  # No audio reaches the matcher while choosing a speaker.
        self.command("voice.advance", expected="B")
        self.rt.handle(self.job())
        self.command("voice.advance", expected="A")
        self.rt.handle(self.job())
        stats = self.state()["voice"]["stats"]
        self.assertEqual(stats["B"]["wrong"], 1)
        self.assertEqual(stats["A"]["correct"], 1)
        self.assertIsNone(self.state("other")["voice"])
        self.assertNotIn("stats", self.state("other")["roster"])

        self.rt.disconnect("first")
        self.command("voice.test", expected="B")
        self.assertEqual(self.state()["voice"]["stats"]["B"]["wrong"], 0)
        self.assertEqual(self.profile.read_bytes(), before)

    def test_model_switch_only_publishes_after_success(self):
        self.observe()
        with self.assertRaises(ValueError):
            self.command("model.switch", id="missing")
        self.command("model.switch", id="candidate")
        self.manager.switch.assert_not_called()
        self.assertEqual(self.state()["switching"], "candidate")
        self.assertEqual(self.state()["model"], "current")
        self.assertIsNone(self.observe())
        with self.assertRaises(ValueError):
            self.command("transcribe.start")
        self.manager.switch.side_effect = RuntimeError("internal-error")
        self.rt.apply_pending()
        self.assertEqual(self.state()["model"], "current")
        self.assertNotIn("internal-error", self.state()["modelError"])
        self.assertIsNone(self.state()["switching"])
        self.manager.switch.side_effect = lambda target: setattr(self.manager.engine, "model_name", target)
        self.command("model.switch", id="candidate")
        self.rt.apply_pending()
        self.assertEqual(self.state()["model"], "candidate")
        self.assertIsNone(self.state()["modelError"])
        self.assertTrue(self.observe().wait_for_silence)

    def test_single_encoder_and_no_legacy_controls_on_either_client(self):
        self.observe()
        state = self.state()
        self.assertEqual(state["speakerModel"], "eres2netv2")
        for field in ("speakerModels", "dualAvailable", "dualReady", "dualTestMembers", "speakerSuggestions"):
            self.assertNotIn(field, state)
        with self.assertRaises(ValueError):
            self.command("speaker.switch", id="other")
        with self.assertRaises(ValueError):
            self.command("voice.start", members=self.members, trial=False, dual=True)
        with self.assertRaises(ValueError):
            self.command("voice.start", members=self.members, trial=False, speakerModel="other")
        self.command("voice.start", members={"A": "甲"}, individual=True, trial=False)
        self.encoder.embed.return_value = self.vectors["A"]
        self.command("voice.advance")
        for _ in range(6):
            self.rt.handle(self.job(10))
        for _ in range(3):
            self.command("voice.advance")
            self.rt.handle(self.job())
        self.command("voice.save")
        state = self.state()
        self.assertEqual(state["individualMembers"], [{"id": "A", "name": "甲", "ready": True}])
        self.assertNotIn("probes", json.dumps(state))
        self.assertFalse(state["roster"]["calibrated"])
        self.assertTrue(state["testReady"])
        self.command("voice.test", expected="A")
        self.rt.handle(self.job())
        report = self.state()["voice"]
        self.assertNotIn("reports", report)
        self.assertNotIn("dual", report)
        self.assertEqual(report["stats"]["A"]["correct"], 1)
        self.assertIsNone(self.state("other")["voice"])

    def test_failed_startup_retries_only_the_fixed_encoder_on_worker(self):
        save_profiles(Profiles(self.vectors, Thresholds(), 0), self.profile)
        self.rt.gate.load_error = True
        self.rt._refresh_speakers()
        self.assertTrue(self.state()["speakerNeedsRetry"])
        with patch("home_agent.speaker_models.load_engine", side_effect=ValueError("private")) as load:
            self.command("speaker.retry")
            load.assert_not_called()
            self.assertIsNone(self.observe())
            self.rt.apply_pending()
            load.assert_called_once_with()
        self.assertTrue(self.state()["speakerNeedsRetry"])
        self.assertNotIn("private", self.state()["speakerError"])
        with patch("home_agent.speaker_models.load_engine", return_value=self.encoder):
            self.command("speaker.retry")
            self.rt.apply_pending()
        self.assertIsNone(self.state()["speakerError"])
        self.assertFalse(self.state()["speakerNeedsRetry"])
        self.assertTrue(self.state()["roster"]["calibrated"])
        self.assertIs(self.rt.gate.engine, self.encoder)
        self.assertIs(self.rt.voice.engine, self.encoder)

    def test_auto_capture_defaults_off_and_reports_explicit_state(self):
        self.assertFalse(self.state()["autoCapture"])
        enabled = AdminRuntime(
            self.manager, paused_path=self.paused,
            voice_factory=lambda channel: VoiceSession(channel, path=self.profile, engine=self.encoder),
            auto_capture=True,
        )
        self.assertTrue(enabled.snapshot("first")["autoCapture"])
