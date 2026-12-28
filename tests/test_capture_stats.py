"""Only synthetic jobs and temporary profile paths are used here."""

import datetime as dt
import json
import tempfile
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from home_agent.admin_runtime import AdminRuntime
from home_agent.capture_stats import CaptureStats
from home_agent.speaker_match import Match
from home_agent.speech_stream import UtteranceJob
from home_agent.voice_session import VoiceSession


def job(second=0, *, voiced=1.2, drops=0, truncated=False):
    at = dt.datetime(2025, 1, 1, 17, 0, second, tzinfo=dt.timezone(dt.timedelta(hours=8)))
    return UtteranceJob(np.zeros(32000, np.float32), at, 2, drops, voiced, truncated)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.stats = CaptureStats()

    def test_bad_audio_reasons_and_missing_measurements(self):
        for sample in (job(voiced=.9), job(drops=1), job(truncated=True), job()):
            self.stats.reject(sample, "bad_audio", Match(None, -1, 0, "bad_audio"))
        self.stats.reject(job(), "pending", Match(None, .7, .4, "pending"))
        self.stats.reject(job(), "no_templates", Match(None, -1, 0, "no_templates"))
        view = self.stats.snapshot()
        self.assertEqual(view["reasons"], {
            "too_short": 1, "dropped_packets": 1, "truncated": 1, "bad_audio": 1,
            "inactive": 1, "no_templates": 1,
        })
        self.assertTrue(all(e["score"] is None and e["margin"] is None for e in view["recent"]))

    def test_metadata_only_with_json_safe_metrics(self):
        sample = job()
        wave = weakref.ref(sample.audio_16k)
        self.stats.reject(sample, "low_score", Match("private", .41428, .102, "low_score", "secret"))
        del sample
        self.assertIsNone(wave())
        self.stats.reject(job(1), "ambiguous", Match(None, float("nan"), float("inf"), "ambiguous"))
        self.stats.reject(job(2), "private transcript")
        self.stats.set_separator("private failure")
        view = self.stats.snapshot()
        self.assertEqual(view["recent"][-1], {"at": "2025-01-01T17:00:00+08:00", "reason": "low_score",
                                             "score": .4143, "margin": .102})
        self.assertIsNone(view["recent"][1]["score"])
        self.assertIsNone(view["recent"][1]["margin"])
        self.assertEqual(view["reasons"]["asr_error"], 1)
        self.assertEqual(view["separator"], "error")
        encoded = json.dumps(view, allow_nan=False)
        self.assertNotIn("private", encoded)
        self.assertNotIn("secret", encoded)

    def test_recent_by_capture_time_and_totals_are_independent(self):
        for second in reversed(range(25)):
            self.stats.reject(job(second), "queue_full")
        self.stats.reject(job(0), "asr_empty")
        view = self.stats.snapshot()
        self.assertEqual(view["rejected"], 26)
        self.assertEqual(view["reasons"], {"queue_full": 25, "asr_empty": 1})
        self.assertEqual([dt.datetime.fromisoformat(e["at"]).second for e in view["recent"]],
                         list(range(24, 4, -1)))
        view["reasons"].clear()
        view["recent"][0]["reason"] = "edited"
        self.assertEqual(self.stats.snapshot()["reasons"]["queue_full"], 25)
        self.assertEqual(self.stats.snapshot()["recent"][0]["reason"], "queue_full")

    def test_concurrent_updates_and_snapshots(self):
        def update(reason):
            sample = job()
            for _ in range(100):
                self.stats.reject(sample, reason)
                self.stats.separated_pair()
                view = self.stats.snapshot()
                self.assertEqual(sum(view["reasons"].values()), view["rejected"])
                self.assertEqual(len(view["recent"]), min(view["rejected"], 20))

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(update, ["queue_full", "inconsistent", "separation_uncertain", "separation_error"]))
        self.assertEqual(self.stats.snapshot()["rejected"], 400)
        self.assertEqual(self.stats.snapshot()["separated"], 400)

    def test_admin_capture_survives_mode_changes_only_in_this_runtime(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = Mock()
        manager.catalog.return_value = []

        def runtime():
            return AdminRuntime(manager, paused_path=root / "paused", voice_factory=lambda ch:
                                VoiceSession(ch, path=root / "profiles.json", engine=Mock()))

        rt = runtime()
        rt.capture.set_separator("ready")
        rt.capture.separated_pair()
        rt.capture.reject(job(), "separation_uncertain")
        rt.command("first", "pause", {})
        rt.command("first", "resume", {})
        view = rt.snapshot("other")["capture"]
        self.assertEqual(view["separator"], "ready")
        self.assertEqual(view["separated"], 1)
        self.assertEqual(view["reasons"], {"separation_uncertain": 1})
        self.assertEqual(runtime().snapshot("first")["capture"], {
            "separator": "missing", "rejected": 0, "separated": 0,
            "processed": 0, "wakes": 0, "identified": 0, "unidentified": 0,
            "reasons": {}, "recent": [],
        })

    def test_disabled_separator_and_utterance_voiceprint_stats(self):
        self.stats.set_separator("disabled")
        self.stats.record_utterance(job(0), Match("A", .72, .25, "matched"), identified=True)
        self.stats.record_utterance(job(1), Match(None, .34123, .031, "low_score", "secret"), identified=False)
        self.stats.record_utterance(job(2), None, identified=False)
        self.stats.record_wake()
        view = self.stats.snapshot()
        self.assertEqual(view["separator"], "disabled")
        self.assertEqual(view["processed"], 3)
        self.assertEqual(view["wakes"], 1)
        self.assertEqual(view["identified"], 1)
        self.assertEqual(view["unidentified"], 1)
        self.assertEqual(view["rejected"], 1)
        self.assertEqual(view["reasons"], {"low_score": 1})
        self.assertEqual(view["recent"], [{
            "at": "2025-01-01T17:00:01+08:00",
            "reason": "low_score",
            "score": .3412,
            "margin": .031,
        }])
        self.assertNotIn("secret", json.dumps(view, allow_nan=False))
