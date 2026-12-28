"""ERes2NetV2 w24s4ep4 checks, without live audio or network requests."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from home_agent import eres2net
from home_agent.eres2net import ERes2Net


class ERes2NetTests(unittest.TestCase):
    def test_missing_model_never_downloads_even_if_another_revision_exists(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, MODELSCOPE_CACHE=root):
            path = eres2net._checkpoint_path()
            self.assertTrue(path.is_relative_to(Path(root)))
            other = path.parent.parent / "master" / path.name
            other.parent.mkdir(parents=True)
            other.write_bytes(b"other")
            with patch("socket.socket.connect", side_effect=AssertionError("unexpected network access")):
                with self.assertRaisesRegex(FileNotFoundError, "--prepare"):
                    ERes2Net()

    def test_rejects_corrupt_checkpoint_before_loading(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, MODELSCOPE_CACHE=root):
            path = eres2net._checkpoint_path()
            path.parent.mkdir(parents=True)
            path.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "校验失败"):
                ERes2Net()

    def test_rejects_bad_audio_before_inference(self):
        engine = ERes2Net.__new__(ERes2Net)
        for wave in (
            np.zeros(16000, np.float32),
            np.ones((16000, 2), np.float32),
            np.arange(16000, dtype=np.int16),
            np.arange(32, dtype=np.float32),
            np.full(16000, np.nan, np.float32),
        ):
            with self.subTest(shape=wave.shape, dtype=wave.dtype), self.assertRaises(ValueError):
                engine.embed(wave)

    def test_real_offline_inference_if_prepared(self):
        try:
            eres2net._cached_checkpoint()
        except FileNotFoundError:
            self.skipTest("ERes2NetV2 w24s4ep4 weights not cached")
        wave = np.random.default_rng(0).normal(0, 0.05, 16000).astype(np.float32)
        with patch("socket.socket.connect", side_effect=AssertionError("unexpected network access")):
            engine = ERes2Net()
            vector = engine.embed(wave)
            self.assertEqual((vector.shape, vector.dtype), ((192,), np.float32))
            self.assertGreater(np.linalg.norm(vector), 0)
            np.testing.assert_allclose(vector, engine.embed(wave), atol=1e-5)


if __name__ == "__main__":
    unittest.main()
