"""Exercise the fixed speaker encoder without downloads or household data."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from home_agent import speaker_models as models
from home_agent.speaker_match import Thresholds
from home_agent.speakers import PROFILE_PATH, Profiles, SpeakerGate, load_profiles, save_profiles


class SpeakerModelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "voiceprints" / PROFILE_PATH.name
        self.profile = Profiles(dict(zip("AB", np.eye(2, 192))), Thresholds(), 0)

    def test_only_pinned_advanced_checkpoint_is_accepted(self):
        self.assertEqual(PROFILE_PATH, Path(".local/voiceprints/profiles-eres2netv2.json"))
        save_profiles(self.profile, self.path)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["model"], models.Encoder.model_id)
        self.assertIn("eres2netv2w24s4ep4", data["model"])
        self.path.write_text(json.dumps({**data, "model": "other-encoder@revision"}))
        with patch.object(models, "load_engine") as load:
            with self.assertRaisesRegex(ValueError, "不匹配"):
                SpeakerGate(0, self.path).prepare()
            load.assert_not_called()

    def test_legacy_artifacts_block_recording_without_selecting_or_loading_them(self):
        with patch.object(models, "load_engine") as load:
            legacy = self.path.parent.parent / "speaker-model.json"
            legacy.write_text("unreadable")
            gate = SpeakerGate(0, self.path)
            self.assertTrue(gate.required)
            self.assertIsNone(gate.prepare())
            legacy.unlink()
            self.path.parent.mkdir(mode=0o700)
            other = self.path.with_name("profiles.json")
            other.write_text("unreadable")
            gate = SpeakerGate(0, self.path)
            self.assertTrue(gate.required)
            self.assertIsNotNone(gate.revision())
            self.assertIsNone(gate.prepare())
            self.assertEqual(other.read_text(), "unreadable")
            load.assert_not_called()

    def test_startup_failure_blocks_matching_until_retry(self):
        save_profiles(self.profile, self.path)
        gate = SpeakerGate(0, self.path)
        with patch.object(models, "load_engine", side_effect=ValueError("bad checksum")) as load:
            with self.assertRaises(ValueError):
                gate.prepare()
            self.assertTrue(gate.needs_retry)
            self.assertIsNone(gate.prepare())
            load.assert_called_once_with()
        gate.engine = Mock(model_id=models.Encoder.model_id)
        gate.load_error = False
        self.assertEqual(gate.prepare().templates.keys(), self.profile.templates.keys())

    def test_bad_permissions_and_symlinks_are_rejected(self):
        save_profiles(self.profile, self.path)
        self.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            load_profiles(self.path)
        self.path.parent.chmod(0o700)
        link = self.path.with_name("link.json")
        link.symlink_to(self.path)
        with self.assertRaises(PermissionError):
            load_profiles(link)

    def test_unfinished_legacy_transaction_cannot_publish_a_partial_enrollment(self):
        save_profiles(self.profile, self.path)
        (self.path.parent / ".profiles-pending").mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            load_profiles(self.path)
        with self.assertRaises(ValueError):
            save_profiles(self.profile, self.path)

    def test_availability_does_not_load_or_download_weights(self):
        with patch.object(models, "_cached_checkpoint", side_effect=FileNotFoundError), patch.object(
            models, "Encoder"
        ) as factory:
            self.assertFalse(models.available())
            factory.assert_not_called()
        with patch.object(models, "_cached_checkpoint") as checkpoint:
            checkpoint.return_value.stat.return_value.st_size = 64
            self.assertFalse(models.available())
            checkpoint.return_value.stat.return_value.st_size = 214_688_240
            self.assertTrue(models.available())

    def test_warmup_checks_a_real_forward_pass_and_rejects_bad_vectors(self):
        with patch.object(models, "Encoder") as factory:
            engine = factory.return_value
            for vector in (np.ones(12), np.zeros(192), np.full(192, np.nan)):
                engine.embed.return_value = vector
                with self.assertRaises(ValueError):
                    models.load_engine()
            engine.embed.return_value = np.ones(192)
            self.assertIs(models.load_engine(), engine)
            signal = engine.embed.call_args.args[0]
            self.assertEqual(signal.shape, (16000,))
            self.assertEqual(signal.dtype, np.float32)


if __name__ == "__main__":
    unittest.main()
