"""Offline ASR catalog, warm-up, rollback and persistence."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from home_agent import model_manager as mm


class ModelManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ".local/asr-model.json"
        self.old = SimpleNamespace(backend_name="mlx", model_name=mm.DEFAULT_MLX_MODEL)
        self.manager = mm.ModelManager(self.old, path=self.path)

    @staticmethod
    def _files(folder: Path, *names: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in names:
            (folder / name).write_text("{}")

    def test_catalog_checks_tokenizers_weights_and_optional_punctuation(self) -> None:
        qwen, nano = self.root / "qwen", self.root / "nano"
        self._files(qwen, "tokenizer_config.json", "preprocessor_config.json", "merges.txt", "vocab.json")
        self._files(nano / "Qwen3-0.6B", "tokenizer_config.json", "tokenizer.json")
        for folder, kind in [(qwen, "qwen3_asr"), (nano, "fun_asr_nano")]:
            (folder / "config.json").write_text(json.dumps({"model_type": kind}))
        asr = self.root / "hub/models/iic" / mm._PARAFORMER
        punc = self.root / "hub/models/iic" / mm._PUNCTUATION
        base = ("model.pt", "configuration.json", "config.yaml", "tokens.json")
        self._files(asr, *base, "am.mvn", "seg_dict")
        self._files(punc, *base)

        def cached(repo, name):
            return str((qwen if repo == mm.DEFAULT_MLX_MODEL else nano) / name)

        def available():
            return [row["available"] for row in self.manager.catalog()]

        with patch.dict(os.environ, MODELSCOPE_CACHE=str(self.root)), patch(
            "huggingface_hub.try_to_load_from_cache", side_effect=cached
        ), patch("socket.socket.connect", side_effect=AssertionError("unexpected network access")):
            self.assertEqual(available(), [False, False, False])
            self.manager.use_punc = False
            self.assertEqual(available(), [False, False, True])
            self.manager.use_punc = True
            self._files(punc, "jieba_usr_dict")
            self._files(qwen, "model.safetensors")
            self._files(nano, "model.safetensors")
            self.assertEqual(available(), [True, True, True])
            (qwen / "preprocessor_config.json").unlink()
            (nano / "config.json").write_text("invalid JSON")
            self.assertEqual(available(), [False, False, True])

    def test_invalid_ids_and_unknown_preferences_cannot_trigger_model_loading(self) -> None:
        self.assertIsNone(mm.preferred_model(self.path))
        self.path.parent.mkdir()
        for raw in ("[", "[]", '{"model":[]}', '{"model":"../anything"}'):
            self.path.write_text(raw)
            self.assertIsNone(mm.preferred_model(self.path))
        with patch.object(mm, "load_local_model") as load:
            for value in ("../anything", "some-hub/other-model", None, []):
                with self.assertRaises(ValueError):
                    self.manager.switch(value)
            load.assert_not_called()
        self.assertIs(self.manager.engine, self.old)

    def test_switch_only_publishes_after_warmup_and_persistence(self) -> None:
        def warmup(wave):
            self.assertIs(self.manager.engine, self.old)
            self.assertIsNone(mm.preferred_model(self.path))
            self.assertEqual((wave.shape, wave.dtype), ((16000,), np.float32))
            return ""

        with patch.object(mm, "_paths", return_value=(self.root, None)), patch.object(mm, "MlxAsrEngine") as load:
            model = load.return_value
            model.transcribe.side_effect = warmup
            self.manager.switch(mm.NANO_MODEL)
            load.assert_called_once_with(mm.NANO_MODEL, language="zh", warmup=False, local_path=self.root)
            model.transcribe.assert_called_once()
            self.assertIs(self.manager.engine, model)
        self.assertEqual(mm.preferred_model(self.path), mm.NANO_MODEL)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_missing_weights_load_and_warmup_errors_keep_previous_choice(self) -> None:
        self.manager.switch(mm.DEFAULT_MLX_MODEL)
        with patch.object(mm, "_paths", return_value=None):
            with self.assertRaises(RuntimeError):
                self.manager.switch(mm.NANO_MODEL)
        with patch.object(mm, "_paths", return_value=(self.root, self.root)), patch.object(mm, "FunAsrEngine") as load:
            load.side_effect = OSError("broken model")
            with self.assertRaises(RuntimeError):
                self.manager.switch(mm.DEFAULT_FUNASR_MODEL)
            load.side_effect = None
            load.return_value.transcribe.side_effect = ValueError("inference failed")
            with self.assertRaises(RuntimeError):
                self.manager.switch(mm.DEFAULT_FUNASR_MODEL)
            load.assert_called_with(mm.DEFAULT_FUNASR_MODEL, use_punc=True, local_path=self.root, punc_path=self.root)
        self.assertIs(self.manager.engine, self.old)
        self.assertEqual(mm.preferred_model(self.path), mm.DEFAULT_MLX_MODEL)

    def test_atomic_write_failure_does_not_replace_live_or_saved_model(self) -> None:
        self.manager.switch(mm.DEFAULT_MLX_MODEL)
        with patch.object(mm, "load_local_model"), patch.object(os, "replace", side_effect=PermissionError):
            with self.assertRaises(RuntimeError):
                self.manager.switch(mm.NANO_MODEL)
        self.assertIs(self.manager.engine, self.old)
        self.assertEqual(mm.preferred_model(self.path), mm.DEFAULT_MLX_MODEL)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
