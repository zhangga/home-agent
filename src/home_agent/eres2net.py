"""Offline ERes2NetV2 (w24s4ep4) embeddings using a pinned Chinese checkpoint."""

from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path

import numpy as np

_REPO = "iic/speech_eres2netv2w24s4ep4_sv_zh-cn_16k-common"
_REVISION = "ada665189702d9f8cea080da2dfa28d037e7f08b"
_WEIGHTS = "pretrained_eres2netv2w24s4ep4.ckpt"
_SHA256 = "740bb6584a99ee4cf910101536acba38c15a8017ea6a3a2813ec668fb62981f1"
_PREPARE = "PYTHONPATH=src .venv/bin/python -m home_agent.eres2net --prepare"


def _checkpoint_path() -> Path:
    root = os.environ.get("MODELSCOPE_CACHE") or os.environ.get("MS_CACHE_HOME") or "~/.cache/modelscope"
    return Path(root).expanduser() / "models" / _REPO.replace("/", "--") / "snapshots" / _REVISION / _WEIGHTS


def _cached_checkpoint() -> Path:
    path = _checkpoint_path()
    if not path.is_file():
        raise FileNotFoundError(f"ERes2NetV2 加强版权重尚未准备，请先运行 {_PREPARE}")
    return path


class ERes2Net:
    """One 192-dimensional embedding per single-speaker 16 kHz utterance."""

    model_id = f"{_REPO}@{_REVISION}"

    def __init__(self) -> None:
        with _cached_checkpoint().open("rb") as weights:
            if hashlib.file_digest(weights, "sha256").hexdigest() != _SHA256:
                raise ValueError("ERes2NetV2 加强版权重校验失败，请清理该模型缓存后重新准备")
            weights.seek(0)

            import torch
            from funasr.models.eres2net.eres2netv2 import ERes2NetV2

            # The enhanced checkpoint uses different widths from FunASR's defaults.
            self._model = ERes2NetV2(feat_dim=80, embedding_size=192, baseWidth=24, scale=4, expansion=4)
            self._model.load_state_dict(torch.load(weights, map_location="cpu", weights_only=True), strict=True)
            self._model.eval()

    def embed(self, audio_16k: np.ndarray) -> np.ndarray:
        """Match the model's 80-bin, utterance-mean-normalized Kaldi frontend."""
        if not isinstance(audio_16k, np.ndarray) or audio_16k.ndim != 1 or audio_16k.dtype != np.float32:
            raise ValueError("ERes2NetV2 需要 16 kHz 单声道 float32 波形")
        if audio_16k.size < 5600 or not np.isfinite(audio_16k).all() or np.ptp(audio_16k) < 1e-5:
            raise ValueError("ERes2NetV2 样本过短（至少 350 ms）、静音或包含无效值")

        import torch
        from torchaudio.compliance.kaldi import fbank

        with torch.inference_mode():
            wave = torch.from_numpy(np.ascontiguousarray(audio_16k)).unsqueeze(0)
            features = fbank(wave, num_mel_bins=80, sample_frequency=16000)
            features = features - features.mean(dim=0, keepdim=True)
            embedding = self._model(features.unsqueeze(0)).numpy()
        if embedding.shape != (1, 192) or not np.isfinite(embedding).all() or np.linalg.norm(embedding) < 1e-8:
            raise ValueError("ERes2NetV2 返回了无效声纹")
        return embedding[0].copy()


def main() -> None:
    parser = argparse.ArgumentParser(description="检查本地 ERes2NetV2 加强版（仅使用合成信号）")
    parser.add_argument("--prepare", action="store_true", help="从 ModelScope 下载固定版本权重并检查")
    args = parser.parse_args()
    try:
        if args.prepare and not _checkpoint_path().is_file():
            from modelscope.hub.file_download import model_file_download

            model_file_download(_REPO, _WEIGHTS, revision=_REVISION, local_dir=str(_checkpoint_path().parent))
        engine = ERes2Net()
        signal = np.random.default_rng(0).normal(0, 0.05, 16000).astype(np.float32)
        vector = engine.embed(signal)
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        parser.error(str(exc))
    print(f"ERes2NetV2 加强版就绪，{engine.model_id}，离线推理输出 {vector.size} 维")


if __name__ == "__main__":
    main()
