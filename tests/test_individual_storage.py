"""Individual enrollment storage on synthetic vectors in private temp directories."""

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from home_agent import speaker_models as models
from home_agent.speaker_match import Thresholds
from home_agent.speakers import PROFILE_PATH, Profiles, load_profiles, save_profiles


class IndividualStorageTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = root / "voiceprints" / PROFILE_PATH.name
        a, b, c, d = np.eye(4, 192)
        self.profile = Profiles(
            {"A": a, "B": b}, Thresholds(), 0, names={"A": "甲", "B": "乙", "C": "丙"},
            probes={"A": [c] * 3, "C": [d] * 3}, pending={"A": c, "C": d},
        )

    def test_pending_replacement_blocks_both_voices_but_preserves_other_members(self):
        save_profiles(self.profile, self.base)
        loaded = load_profiles(self.base)
        self.assertEqual(loaded.names, self.profile.names)
        np.testing.assert_array_equal(loaded.probes["C"], self.profile.probes["C"])
        np.testing.assert_array_equal(loaded.templates["A"], self.profile.templates["A"])
        np.testing.assert_array_equal(loaded.combined["A"], self.profile.pending["A"])
        self.assertEqual(set(loaded.combined), {"A", "B", "C"})
        job = SimpleNamespace(truncated=False, dropped_packets=0, voiced_s=2, duration_s=2,
                              audio_16k=np.zeros(32000, np.float32))
        engine = Mock(model_id=models.Encoder.model_id)
        for vec, expected in ((loaded.templates["A"], None), (loaded.pending["A"], None),
                              (loaded.pending["C"], None), (loaded.templates["B"], "B")):
            engine.embed.return_value = vec
            match = loaded.match(engine, job)
            self.assertEqual(match.speaker, expected)
            self.assertEqual(match.registration, loaded.registrations.get(expected))
            self.assertNotIn(loaded.registrations["B"], repr(match))
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o600)

    def test_legacy_format_and_dangling_names(self):
        legacy = replace(self.profile, pending={}, probes={})
        save_profiles(legacy, self.base)
        data = json.loads(self.base.read_text())
        self.assertNotIn("pending", data)
        self.assertNotIn("probes", data)
        self.assertNotIn("C", data["names"])
        data["names"]["C"] = "已撤销"
        self.base.write_text(json.dumps(data))
        restored = load_profiles(self.base)
        self.assertEqual(restored.names, {"A": "甲", "B": "乙"})
        self.assertEqual(restored.probes, {})
        self.assertEqual(restored.pending, {})
        self.assertEqual(restored.combined.keys(), legacy.templates.keys())

    def test_forget_clears_active_and_pending_vectors_and_aliases(self):
        self.profile.forget("A")
        self.assertFalse(self.profile.calibrated)
        save_profiles(self.profile, self.base)
        restored = load_profiles(self.base)
        for field in (restored.names, restored.templates, restored.probes, restored.pending):
            self.assertNotIn("A", field)
        self.assertEqual(set(restored.combined), {"B", "C"})
        restored.forget("C")
        self.assertFalse(restored.pending or restored.probes)
        with self.assertRaises(ValueError):
            restored.forget("C")
        self.profile.forget("all")
        save_profiles(self.profile, self.base)
        empty = load_profiles(self.base)
        self.assertFalse(empty.names or empty.combined or empty.probes or empty.calibrated)

    def test_invalid_samples_cannot_be_saved_or_loaded(self):
        save_profiles(self.profile, self.base)
        old = self.base.read_bytes()
        for wrong in (np.ones(2), np.ones(192), np.full(192, np.nan), np.full(192, np.inf)):
            for field in ("pending", "probes"):
                bad = {**getattr(self.profile, field), "C": wrong if field == "pending" else [wrong] * 3}
                with self.assertRaises(ValueError):
                    save_profiles(replace(self.profile, **{field: bad}), self.base)
                self.assertEqual(self.base.read_bytes(), old)
                data = json.loads(old)
                data[field]["C"] = wrong.tolist() if field == "pending" else [wrong.tolist()] * 3
                self.base.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    load_profiles(self.base)
                self.base.write_bytes(old)
        for samples in (
            {}, {"C": self.profile.probes["C"]},
            {**self.profile.probes, "D": self.profile.probes["A"]},
            {**self.profile.probes, "C": self.profile.probes["C"][:2]},
        ):
            with self.assertRaises(ValueError):
                save_profiles(replace(self.profile, probes=samples), self.base)
        self.assertEqual(self.base.read_bytes(), old)

    def test_failed_write_keeps_previous_profile_and_cleans_tempfile(self):
        save_profiles(self.profile, self.base)
        previous = self.base.read_bytes()
        self.profile.forget("C")
        for operation in ("os.fsync", "os.replace"):
            with patch(operation, side_effect=OSError("disk full")), self.assertRaises(OSError):
                save_profiles(self.profile, self.base)
            self.assertEqual(self.base.read_bytes(), previous)
            self.assertEqual(list(self.base.parent.iterdir()), [self.base])

    def test_partial_write_never_supersedes_confirmed_enrollment(self):
        save_profiles(self.profile, self.base)
        pending = self.base.with_name(f".{self.base.name}.tmp")
        pending.write_text("unfinished")
        self.assertEqual(load_profiles(self.base).names, self.profile.names)
        self.assertFalse(pending.exists())


if __name__ == "__main__":
    unittest.main()
