"""Local availability and startup checks for the speaker encoder."""

from __future__ import annotations

import numpy as np

from .eres2net import ERes2Net as Encoder, _cached_checkpoint

ERES = "eres2netv2"
NAME = "ERes2NetV2 加强版"


def available() -> bool:
    try:
        return _cached_checkpoint().stat().st_size == 214_688_240
    except OSError:
        return False


def load_engine() -> Encoder:
    """Verify the checkpoint and run a forward pass before accepting live audio."""
    engine = Encoder()
    signal = np.random.default_rng(0).normal(0, 0.05, 16000).astype(np.float32)
    vector = engine.embed(signal)
    if vector.shape != (192,) or not np.isfinite(vector).all() or not np.linalg.norm(vector):
        raise ValueError("声纹模型自检失败")
    return engine
