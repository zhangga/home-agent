"""Exercise guided enrollment and recognition using only synthetic embeddings."""

import datetime as dt
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from home_agent.speaker_match import Thresholds
from home_agent.speaker_setup import _CALIBRATION, _PASSAGE
from home_agent.speakers import Profiles, SpeakerGate, load_profiles, save_profiles
from home_agent.speech_stream import UtteranceJob
from home_agent.voice_session import VoiceSession


class VoiceSessionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "voiceprints" / "profiles.json"
        self.names = {"A": "小舟", "B": "阿禾"}
        self.vectors = dict(zip("ABCD", np.eye(4, 192)))
        self.engine = Mock()
        self.session = VoiceSession(path=self.path, engine=self.engine)
        self.enterContext(patch("home_agent.speaker_models.load_engine", side_effect=AssertionError("unexpected model")))

    def send(self, person, seconds=2, drops=0, *, invalidated=None):
        self.engine.embed.return_value = self.vectors[person]
        audio = np.zeros(16000 * seconds, dtype=np.float32)
        job = UtteranceJob(audio, dt.datetime.now(), seconds, drops, seconds, invalidated=invalidated)
        self.session.feed(job)
        self.assertEqual(job.audio_16k.size, 0)

    def complete(self, person, *, voice=None, recalibrate_only=False):
        voice = voice or person
        state = self.session.snapshot()
        self.assertEqual((state["phase"], state["member"]), ("consent", person))
        self.session.advance()
        if not recalibrate_only:
            for n in range(6):
                state = self.session.snapshot()
                self.assertEqual(state["phase"], "recording")
                self.assertEqual(state["count"], n)
                self.assertEqual(state["seconds"], n * 10)
                self.assertEqual(state["prompt"], _PASSAGE[n])
                self.send(voice, 10)
        for n, sentence in enumerate(_CALIBRATION):
            state = self.session.snapshot()
            self.assertEqual(state["phase"], "calibration_ready")
            self.assertEqual(state["prompt"], sentence)
            self.assertEqual(state["calibration"], n)
            self.session.advance()
            self.assertEqual(self.session.phase, "calibrating")
            self.send(voice)

    def enroll(self):
        self.session.start(self.names)
        for label in self.names:
            self.complete(label)
        self.session.save()

    def test_no_disk_or_model_access_on_init_or_trial(self):
        with (
            patch("home_agent.voice_session.load_profiles", side_effect=AssertionError("unexpected profile read")),
            patch("home_agent.voice_session.save_profiles", side_effect=AssertionError("unexpected profile write")),
        ):
            self.assertEqual(VoiceSession(path=self.path).snapshot()["phase"], "idle")
            self.session.start(self.names, trial=True)
            for label in self.names:
                self.complete(label)
            self.assertFalse(self.session.snapshot()["canSave"])
            self.session.advance()
            self.send("B")
            self.assertEqual(self.session.snapshot()["result"]["name"], self.names["B"])
            with self.assertRaises(ValueError):
                self.session.save()
            self.session.cancel()
        self.assertFalse(list(self.root.iterdir()))
        self.assertFalse(self.session.snapshot()["members"])
        self.assertIsNone(self.session.snapshot()["result"])

    def test_ignore_early_dropped_and_cancelled_audio(self):
        self.session.start(self.names)
        self.send("A")  # No consent yet.
        self.session.advance()
        self.send("A", drops=1)
        self.assertTrue(self.session.snapshot()["notice"])
        invalidated = threading.Event()
        invalidated.set()
        self.send("A", invalidated=invalidated)
        self.engine.embed.assert_not_called()
        invalidated.clear()
        self.engine.embed.side_effect = lambda audio: (invalidated.set(), self.vectors["A"])[1]
        self.send("A", invalidated=invalidated)
        self.assertEqual(self.session.snapshot()["count"], 0)
        with self.assertRaises(ValueError):
            self.session.advance()
        with self.assertRaises(ValueError):
            self.session.save()

    def test_seconds_segments_and_calibration_are_separate(self):
        self.session.start(self.names)
        self.session.advance()
        for _ in range(5):
            self.send("A", 12)
        self.assertEqual(self.session.phase, "recording")
        self.send("A", 2)
        self.assertEqual(self.session.phase, "calibration_ready")
        self.send("A")  # Cannot auto-count a segment before the prompt is accepted.
        self.assertEqual(self.session.snapshot()["calibration"], 0)
        self.session.advance()
        self.send("A", drops=1)
        self.assertEqual(self.session.snapshot()["calibration"], 0)
        self.send("A")
        self.assertEqual(self.session.snapshot()["calibration"], 1)

    def test_full_roster_requires_all_four_consents_and_twelve_trials(self):
        self.session.start({label: label for label in "ABCD"})
        for label in "ABCD":
            self.assertFalse(self.session.can_save)
            self.complete(label)
        self.assertEqual(self.session.snapshot()["hits"], dict.fromkeys("ABCD", 3))
        self.session.save()
        self.assertEqual(len(self.session.roster()["members"]), 4)

    def test_trial_scores_each_valid_probe_once_for_the_actual_speaker(self):
        self.session.start(self.names, trial=True)
        for label in self.names:
            self.complete(label)
        self.session.advance(expected="B")
        empty = {"correct": 0, "wrong": 0, "unknown": 0}
        initial = self.session.snapshot()
        self.assertEqual(initial["stats"], {"A": empty, "B": empty})
        self.assertEqual(initial["expected"], "B")
        self.send("A", drops=1)
        cancelled = threading.Event()
        cancelled.set()
        self.send("B", invalidated=cancelled)
        self.assertEqual(self.session.snapshot()["stats"], initial["stats"])

        self.send("A")
        self.send("A")  # Late audio before another test starts.
        first = self.session.snapshot()
        self.assertEqual(first["expected"], "B")
        self.assertEqual(first["result"]["speaker"], "A")
        self.assertEqual(first["stats"]["B"], {**empty, "wrong": 1})
        for person in ("B", "B", "C"):
            self.session.advance(expected="B")
            self.send(person)
        self.session.advance(expected="A")
        self.send("A")
        self.session.advance()  # Unscored quick test.
        self.send("B")
        state = self.session.snapshot()
        self.assertIsNone(state["expected"])
        self.assertEqual(state["stats"]["A"], {**empty, "correct": 1})
        self.assertEqual(state["stats"]["B"], {"correct": 2, "wrong": 1, "unknown": 1})
        self.assertEqual(first["stats"]["B"], {**empty, "wrong": 1})
        self.session.cancel()
        self.assertEqual(self.session.snapshot()["stats"], {})
        self.assertFalse(list(self.root.iterdir()))

    def test_invalid_expected_member_does_not_start_or_replace_a_probe(self):
        self.enroll()
        for invalid in ("C", "", ["A"]):
            with self.subTest(expected=invalid), self.assertRaises(ValueError):
                self.session.start_test(expected=invalid)
            self.assertEqual(self.session.phase, "idle")
        self.session.start_test(expected="A")
        self.send("A")
        before = self.session.snapshot()
        with self.assertRaises(ValueError):
            self.session.advance(expected="C")
        self.assertEqual(self.session.snapshot(), before)

    def test_review_test_and_save_are_distinct(self):
        self.assertFalse(self.session.roster()["required"])
        self.session.start(self.names)
        for label in self.names:
            self.complete(label)
        review = self.session.snapshot()
        self.assertEqual(review["phase"], "review")
        self.assertEqual(review["hits"], {"A": 3, "B": 3})
        self.assertTrue(review["canSave"])
        self.assertNotIn("templates", json.dumps(review))
        self.session.advance()
        self.send("C")
        self.assertEqual(self.session.phase, "result")
        self.assertIsNone(self.session.snapshot()["result"]["speaker"])
        self.session.advance()
        self.send("A")
        self.assertEqual(self.session.snapshot()["result"]["speaker"], "A")
        self.assertFalse(self.path.exists())
        self.session.save()
        self.assertEqual(self.session.phase, "idle")
        self.assertTrue(self.session.roster()["calibrated"])
        self.assertEqual(load_profiles(self.path).names, self.names)
        self.session.start_test()
        self.assertEqual(self.session.phase, "testing")
        self.send("B")
        state = self.session.snapshot()
        self.assertTrue(state["saved"])
        self.assertFalse(state["canSave"])
        self.assertEqual(state["result"]["name"], "阿禾")
        with self.assertRaises(ValueError):
            self.session.save()

    def test_redo_keeps_other_templates_and_requires_everyones_calibration(self):
        self.enroll()
        before = self.path.read_bytes()
        self.session.start({}, redo="B")
        self.complete("B", voice="C")
        with self.assertRaises(ValueError):
            self.session.save()
        self.complete("A", recalibrate_only=True)
        self.assertEqual(self.path.read_bytes(), before)
        self.session.save()
        updated = load_profiles(self.path)
        self.assertEqual(updated.names, self.names)
        np.testing.assert_array_equal(updated.templates["A"], self.vectors["A"])
        np.testing.assert_array_equal(updated.templates["B"], self.vectors["C"])

    def test_duplicate_voices_restart_instead_of_overwriting_previous_group(self):
        self.enroll()
        before = self.path.read_bytes()
        self.session.start(self.names)
        self.complete("A")
        self.complete("B", voice="A")
        state = self.session.snapshot()
        self.assertEqual((state["phase"], state["member"]), ("consent", "A"))
        self.assertTrue(state["notice"])
        self.assertFalse(state["canSave"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_legacy_names_rename_and_withdrawal(self):
        save_profiles(Profiles(self.vectors, Thresholds(), 0), self.path)
        self.assertNotIn("names", json.loads(self.path.read_text()))
        self.assertEqual(self.session.roster()["members"][0], {"id": "A", "name": "A"})
        self.session.rename("A", "小舟")
        self.assertEqual(load_profiles(self.path).names["A"], "小舟")
        with self.assertRaises(ValueError):
            self.session.rename("B", "小舟")
        self.session.forget("A")
        self.assertNotIn("A", json.loads(self.path.read_text())["names"])
        self.assertFalse(self.session.roster()["calibrated"])
        with self.assertRaises(ValueError):
            self.session.start_test()
        self.session.forget("all")
        self.assertTrue(SpeakerGate(0, self.path).required)
        self.assertFalse(load_profiles(self.path).names)

    def test_external_withdrawal_invalidates_unsaved_changes(self):
        self.enroll()
        self.session.start({}, redo="A")
        self.complete("A")
        self.complete("B", recalibrate_only=True)
        VoiceSession(path=self.path).forget("B")
        with self.assertRaises(ValueError):
            self.session.save()
        self.assertNotIn("B", load_profiles(self.path).templates)
        self.assertEqual(self.session.phase, "idle")

    def test_withdrawal_during_probe_discards_late_identity(self):
        self.enroll()
        self.session.start_test()

        def withdraw(audio):
            VoiceSession(path=self.path).forget("B")
            return self.vectors["B"]

        self.engine.embed.side_effect = withdraw
        self.send("B")
        self.assertIsNone(self.session.snapshot()["result"])
        self.assertEqual(self.session.phase, "idle")

    def test_invalid_members_and_corrupt_profiles(self):
        for members in ({"A": "A"}, {"A": "A", "E": "E"}, {"A": "A", "B": "a"},
                        {"A": " ", "B": "B"}, {"A": "x" * 25, "B": "B"}, {"A": "a\nb", "B": "B"}):
            with self.subTest(members=members), self.assertRaises(ValueError):
                self.session.start(members)
        self.enroll()
        self.path.write_text("broken")
        state = self.session.roster()
        self.assertTrue(state["required"])
        self.assertFalse(state["calibrated"])
        self.assertTrue(state["error"])
        self.assertFalse(state["members"])


    def register_one(self, label, *, voice=None):
        self.session.start({label: self.names.get(label, label)}, individual=True)
        self.assertTrue(self.session.snapshot()["individual"])
        self.complete(label, voice=voice)
        self.assertEqual(self.session.phase, "review")
        with self.assertRaisesRegex(ValueError, "先保存"):
            self.session.advance()
        self.session.save()

    def test_independent_sessions_first_person_test_second_activates_third_and_redo_reuse_probes(self):
        self.register_one("A")
        self.assertIsNone(SpeakerGate(0, self.path).prepare())
        self.session = VoiceSession(path=self.path, engine=self.engine)
        s = self.session
        self.assertEqual(s.roster()["pending"], ["A"])
        self.assertFalse(s.roster()["calibrated"])
        s.start_test("A")
        self.send("A")
        result = s.snapshot()
        self.assertIsNone(result["thresholds"]["margin"])
        self.assertIsNone(result["result"]["margin"])
        self.assertEqual(result["result"]["speaker"], "A")
        s.advance("A")
        self.send("C")
        self.assertIsNone(s.snapshot()["result"]["speaker"])
        s.cancel()
        self.register_one("B")
        self.assertTrue(s.roster()["calibrated"])
        self.register_one("C")
        self.register_one("A", voice="D")
        self.assertEqual(self.engine.embed.call_count, 4 * 9 + 2)
        profile = load_profiles(self.path)
        self.assertTrue(profile.calibrated)
        self.assertFalse(profile.pending)
        self.assertEqual(set(profile.probes), set("ABC"))
        for label, voice in zip("ABC", "DBC"):
            np.testing.assert_array_equal(profile.templates[label], self.vectors[voice])
            self.assertEqual(len(profile.probes[label]), 3)

    def test_partial_legacy_upgrade_preserves_daily_templates_until_both_are_ready(self):
        before = {"A": self.vectors["C"], "B": self.vectors["B"]}
        save_profiles(Profiles(before, Thresholds(.75, .25), 0, names=self.names), self.path)
        initial = load_profiles(self.path).registrations
        self.register_one("A")
        old = load_profiles(self.path)
        self.assertNotEqual(old.registrations["A"], initial["A"])
        self.assertEqual(old.registrations["B"], initial["B"])
        self.assertTrue(old.calibrated)
        self.assertEqual(old.thresholds, Thresholds(.75, .25))
        np.testing.assert_array_equal(old.templates["A"], before["A"])
        np.testing.assert_array_equal(old.pending["A"], self.vectors["A"])
        self.session.start_test()
        self.assertEqual(self.session.names, {"A": self.names["A"]})
        self.send("A")
        self.assertEqual(self.session.snapshot()["result"]["speaker"], "A")
        self.session.cancel()
        self.register_one("B")
        activated = load_profiles(self.path)
        self.assertEqual(activated.pending, {})
        self.assertEqual(activated.registrations["A"], old.registrations["A"])
        self.assertTrue(self.session.roster()["calibrated"])
        np.testing.assert_array_equal(activated.templates["A"], self.vectors["A"])

    def test_individual_failure_retry_cancel_and_external_revocation(self):
        self.register_one("A")
        s = self.session
        original = self.path.read_bytes()
        s.start({"B": "乙"}, individual=True)
        self.complete("B", voice="A")
        self.assertEqual((s.phase, s.member), ("consent", "B"))
        self.assertFalse(s.can_save)
        self.complete("B")
        self.assertTrue(s.can_save)
        s.cancel()
        self.assertEqual(self.path.read_bytes(), original)
        s.start({"B": "乙"}, individual=True)
        self.complete("B")
        VoiceSession(path=self.path).forget("A")
        with self.assertRaisesRegex(ValueError, "变更"):
            s.save()
        self.assertFalse(load_profiles(self.path).combined)
        self.assertFalse(load_profiles(self.path).probes)

    def test_solo_trial_is_memory_only_and_cannot_overwrite_an_existing_roster(self):
        s = self.session
        self.enroll()
        original = self.path.read_bytes()
        with patch("home_agent.individual.read_existing", side_effect=AssertionError("profile read")):
            s.start({"C": "丙"}, trial=True)
            self.complete("C")
            self.assertFalse(s.can_save)
            s.advance("C")
            self.send("C")
        self.assertEqual(s.snapshot()["result"]["speaker"], "C")
        s.cancel()
        self.assertEqual(self.path.read_bytes(), original)

    def test_individual_validation_does_not_clobber_incompatible_or_invalid_profiles(self):
        s = self.session
        for members, kwargs in (({}, {}), (self.names, {}), ({"A": "甲"}, {"trial": True}),
                                ({"A": "甲"}, {"redo": "A"})):
            with self.assertRaises(ValueError):
                s.start(members, individual=True, **kwargs)
        self.register_one("A")
        with self.assertRaisesRegex(ValueError, "不同的显示名"):
            s.start({"B": self.names["A"]}, individual=True)
        with self.assertRaisesRegex(ValueError, "声道"):
            VoiceSession(1, path=self.path).start({"B": "乙"}, individual=True)
        self.path.write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "不能追加"):
            s.start({"B": "乙"}, individual=True)
        self.assertEqual(self.path.read_text(), "corrupt")


if __name__ == "__main__":
    unittest.main()
