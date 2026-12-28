"""Offline MLX worker for Kokoro v1.1 Mandarin. Only stdin carries text."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import struct
import sys


def _normalize(text):
    # The Mandarin frontend otherwise drops Latin runs and reads 15:30 as two numbers.
    text = re.sub(r"(?<![a-z])mike(?![a-z])", "麦克", text, flags=re.I)
    text = text.replace("℃", "摄氏度").replace("°C", "摄氏度")
    return re.sub(r"(?<!\d)([01]?\d|2[0-3])[:：]([0-5]\d)(?!\d)",
                  lambda m: f"{int(m[1])}点" + ("整" if m[2] == "00" else f"{m[2]}分"), text)


def _phrases(text, frontend, limit):
    phones = frontend(text)[0]
    if len(phones) <= limit:
        yield phones
        return
    # Prefer a natural pause over splitting the word or number in the middle.
    mid = len(text) // 2
    if not mid:
        raise ValueError
    boundaries = [m.end() for m in re.finditer(r"[，。！？；、,.!?;]", text)
                  if mid // 2 < m.end() < len(text) - mid // 2]
    split = min(boundaries, key=lambda i: abs(i - mid), default=mid)
    yield from _phrases(text[:split], frontend, limit)
    yield from _phrases(text[split:], frontend, limit)


def _load(root):
    import mlx.core as mx
    import numpy as np
    from misaki.zh import ZHG2P
    from mlx_audio.tts.models.kokoro.kokoro import Model, ModelConfig

    mx.set_cache_limit(128 * 1024**2)
    model = Model(ModelConfig.from_dict(json.loads((root / "config.json").read_text())))
    model.load_weights(str(root / "model.safetensors"), strict=True)
    model.eval()
    mx.eval(model.parameters())
    frontend = ZHG2P(version="1.1")
    packs = {name: mx.array(np.load(root / "voices" / f"{name}.npy", allow_pickle=False)).reshape(-1, 1, 256)
             for name in ("zf_001", "zm_010", "zf_018")}

    def generate(text, voice, speed):
        pack = packs[voice]
        phrases = list(_phrases(_normalize(text), frontend, min(len(pack), model.context_length - 2)))
        if any(not p.strip() or any(c not in model.vocab for c in p) for p in phrases):
            return None  # Have the system voice read the entire message instead of losing words.
        result = []
        for phones in phrases:
            pcm = model(phones, pack[len(phones) - 1], speed=speed)
            mx.eval(pcm)
            result.append(np.asarray(pcm.astype(mx.float32)).tobytes())
        return b"".join(result)

    return generate


def main():
    # Keep stdout exclusively for framed audio, including during library imports.
    output = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    root = Path(sys.argv[1])
    sys.path.insert(0, str(root / "deps"))
    generate = _load(root)
    while line := sys.stdin.buffer.readline():
        try:
            pcm = generate(**json.loads(line))
        except (ValueError, AssertionError, KeyError, IndexError):
            pcm = None
        if pcm:
            output.write(struct.pack("<II", len(pcm) + 4, 24000))
            output.write(pcm)
        else:
            output.write(bytes(4))
        output.flush()
        del line, pcm


if __name__ == "__main__":
    main()
