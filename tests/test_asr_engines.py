"""Unit tests for ASR engine backend resolution and MLX engine dispatch."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import numpy as np

from home_agent.asr_engines import (
    DEFAULT_MLX_MODEL,
    MlxAsrEngine,
    _compute_max_tokens,
    _is_hotword_echo,
    resolve_backend,
)


class _FakeMlxModel:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def generate(
        self,
        audio: np.ndarray,
        *,
        language: str | None = None,
        hotwords: list[str] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 512,
        verbose: bool = False,
    ) -> SimpleNamespace:
        self.calls.append(
            {
                "len": len(audio),
                "dtype": audio.dtype,
                "language": language,
                "hotwords": hotwords,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "verbose": verbose,
            }
        )
        return SimpleNamespace(text="  明天下午五点去东门取快递。 ")


class AsrEngineTests(unittest.TestCase):
    def test_resolve_backend_auto(self) -> None:
        self.assertEqual(resolve_backend("auto", DEFAULT_MLX_MODEL), "mlx")
        self.assertEqual(resolve_backend("auto", "mlx-community/Fun-ASR-Nano-2512"), "mlx")
        self.assertEqual(resolve_backend("auto", "paraformer-zh"), "funasr")
        self.assertEqual(resolve_backend("auto", "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"), "funasr")
        self.assertEqual(resolve_backend("mlx", "paraformer-zh"), "mlx")
        self.assertEqual(resolve_backend("funasr", DEFAULT_MLX_MODEL), "funasr")

    def test_resolve_backend_invalid(self) -> None:
        with self.assertRaises(ValueError):
            resolve_backend("unknown", DEFAULT_MLX_MODEL)

    def test_compute_max_tokens_bounds(self) -> None:
        self.assertEqual(_compute_max_tokens(0.5), 64)
        self.assertEqual(_compute_max_tokens(5.0), 122)
        self.assertEqual(_compute_max_tokens(30.0), 384)

    def test_mlx_engine_passes_hotwords_and_normalizes_language(self) -> None:
        fake = _FakeMlxModel()
        engine = MlxAsrEngine(model_name=DEFAULT_MLX_MODEL, language="zh", warmup=False, _model=fake)
        audio = np.zeros(32000, dtype=np.float32)  # 2.0s

        text = engine.transcribe(audio, hotwords=["OpenViking", "东门"])
        self.assertEqual(text, "明天下午五点去东门取快递。")
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["language"], "zh")
        self.assertEqual(call["hotwords"], ["OpenViking", "东门"])
        self.assertEqual(call["temperature"], 0.0)
        self.assertEqual(call["max_tokens"], 68)

    def test_mlx_engine_auto_language_omits_language_kwarg(self) -> None:
        fake = _FakeMlxModel()
        engine = MlxAsrEngine(model_name=DEFAULT_MLX_MODEL, language="auto", warmup=False, _model=fake)
        audio = np.zeros(16000, dtype=np.float32)

        engine.transcribe(audio, hotwords=None)
        self.assertIsNone(fake.calls[0]["language"])
        self.assertIsNone(fake.calls[0]["hotwords"])

    def test_hotword_echo_guard_filters_regurgitation_but_keeps_real_speech(self) -> None:
        hw = ["东门", "取快递", "家庭助手", "写作业", "看牙", "bot", "wifi", "ipad", "open viking"]
        self.assertTrue(_is_hotword_echo("东门，取快递，家庭助手，写作业，看牙，bot，wifi，ipad，open viking。", hw))
        self.assertTrue(_is_hotword_echo("东门，取快递，家庭助手，写作业。", hw))
        self.assertFalse(_is_hotword_echo("明天下午五点去东门取快递，顺便用 OpenViking 查一下记录。", hw))
        self.assertFalse(_is_hotword_echo("去东门取快递", hw))
        self.assertFalse(_is_hotword_echo("open viking家庭应用", hw))


if __name__ == "__main__":
    unittest.main()
