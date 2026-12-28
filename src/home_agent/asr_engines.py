"""Local ASR engine backends (Apple Silicon MLX and FunASR CPU fallback)."""

from __future__ import annotations

import inspect
import re
import sys
import time
from pathlib import Path
from typing import Literal, Protocol

import numpy as np

DEFAULT_MLX_MODEL = "mlx-community/Qwen3-ASR-1.7B-4bit"
DEFAULT_FUNASR_MODEL = "paraformer-zh"

BackendName = Literal["mlx", "funasr"]

_FUNASR_PREFIXES = ("iic/", "damo/", "paraformer", "sensevoice")
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)


def resolve_backend(backend: str, model_name: str) -> BackendName:
    """Resolve explicit or auto-detected ASR backend from CLI flags."""
    norm_backend = backend.strip().lower()
    if norm_backend in ("mlx", "funasr"):
        return norm_backend  # type: ignore[return-value]
    if norm_backend != "auto":
        raise ValueError(f"Unsupported ASR backend: {backend!r} (expected auto, mlx, or funasr)")

    norm_model = model_name.strip().lower()
    if norm_model.startswith("mlx-community/") or "mlx" in norm_model:
        return "mlx"
    if norm_model.startswith(_FUNASR_PREFIXES):
        return "funasr"
    return "mlx"


def _resolve_local_hf_snapshot(model_name: str) -> str:
    """Prefer already-cached local HuggingFace snapshot so offline restarts never block."""
    candidate = Path(model_name).expanduser()
    if candidate.exists():
        return str(candidate)
    try:
        from huggingface_hub import snapshot_download

        local_dir = Path(snapshot_download(model_name, local_files_only=True))
        if (local_dir / "config.json").is_file() and any(local_dir.glob("*.safetensors")):
            return str(local_dir)
    except Exception:
        pass
    return model_name


def _normalize_language(language: str | None) -> str | None:
    if language is None:
        return None
    cleaned = language.strip()
    if not cleaned or cleaned.lower() == "auto":
        return None
    return cleaned


def _compute_max_tokens(duration_s: float) -> int:
    """Bound decoder output length to utterance duration to guard against repetition loops."""
    return max(64, min(384, int(round(duration_s * 18.0)) + 32))


def _is_hotword_echo(text: str, hotwords: list[str] | None) -> bool:
    """Detect LLM-ASR hallucinations that verbatim regurgitate the prompt hotword list on noise."""
    if not text or not hotwords:
        return False
    norm_text = _NON_WORD_RE.sub("", text).lower()
    if not norm_text:
        return False

    norm_terms = sorted(
        {t for raw in hotwords if (t := _NON_WORD_RE.sub("", raw).lower())},
        key=len,
        reverse=True,
    )
    if len(norm_terms) < 3:
        return False

    remaining = norm_text
    matched_terms = 0
    for term in norm_terms:
        if term in remaining:
            matched_terms += 1
            remaining = remaining.replace(term, "")

    if matched_terms < 3:
        return False
    covered_ratio = 1.0 - (len(remaining) / len(norm_text))
    return covered_ratio >= 0.80 or len(remaining) <= 2


class AsrEngine(Protocol):
    backend_name: BackendName
    model_name: str

    def transcribe(
        self,
        audio_16k: np.ndarray,
        *,
        hotwords: list[str] | None = None,
        hotword_arg: str | None = None,
    ) -> str: ...


class FunAsrEngine:
    """Wraps FunASR SeACo-Paraformer (+ optional CT-Transformer punctuation) on CPU."""

    backend_name: BackendName = "funasr"

    def __init__(
        self,
        model_name: str = DEFAULT_FUNASR_MODEL,
        use_punc: bool = True,
        device: str = "cpu",
        *,
        local_path: Path | None = None,
        punc_path: Path | None = None,
    ) -> None:
        import torch
        from funasr import AutoModel

        self.model_name = model_name

        # Work around PyTorch MKL-DNN/oneDNN BLSTM primitive error on Apple Silicon CPU
        if hasattr(torch.backends, "mkldnn"):
            torch.backends.mkldnn.enabled = False

        kwargs: dict[str, object] = {
            "model": model_name,
            "device": device,
            "disable_update": True,
            "disable_pbar": True,
        }
        if use_punc:
            kwargs["punc_model"] = "ct-punc"
        if local_path is not None:
            # Explicit model_path bypasses ModelScope resolution, including
            # its latest-revision check, for both local components.
            kwargs["model_path"] = str(local_path)
            if use_punc:
                if punc_path is None:
                    raise ValueError("Local punctuation weights are required")
                kwargs["punc_kwargs"] = {"model_path": str(punc_path)}
        print(f"[ASR] Loading FunASR model={model_name} punc={use_punc} device={device}...", flush=True)
        self._model = AutoModel(**kwargs)
        print("[ASR] Model ready.", flush=True)

    def transcribe(
        self,
        audio_16k: np.ndarray,
        *,
        hotwords: list[str] | None = None,
        hotword_arg: str | None = None,
    ) -> str:
        del hotwords
        gen_kwargs: dict[str, object] = {"input": audio_16k, "batch_size_s": 300}
        if hotword_arg:
            gen_kwargs["hotword"] = hotword_arg
        res = self._model.generate(**gen_kwargs)
        if not res:
            return ""
        first = res[0]
        if isinstance(first, dict):
            return str(first.get("text", "")).strip()
        return str(first).strip()


class MlxAsrEngine:
    """Wraps Apple Silicon MLX STT models (Qwen3-ASR, Fun-ASR-Nano, etc.) via mlx-audio."""

    backend_name: BackendName = "mlx"

    def __init__(
        self,
        model_name: str = DEFAULT_MLX_MODEL,
        *,
        language: str | None = "zh",
        warmup: bool = True,
        local_path: Path | None = None,
        _model: object | None = None,
    ) -> None:
        self.model_name = model_name
        self.language = _normalize_language(language)

        if _model is not None:
            self._model = _model
        else:
            from mlx_audio.stt import load as load_stt_model

            # A Path, unlike a repo-name string, cannot trigger a hub lookup.
            resolved = local_path if local_path is not None else _resolve_local_hf_snapshot(model_name)
            source_note = "local-cache" if resolved != model_name else "hf-hub"
            print(
                f"[ASR] Loading MLX model={model_name} lang={self.language or 'auto'} ({source_note})...",
                flush=True,
            )
            t0 = time.perf_counter()
            self._model = load_stt_model(resolved)
            load_s = time.perf_counter() - t0
            print(f"[ASR] MLX model loaded in {load_s:.1f}s.", flush=True)

        gen_params = inspect.signature(self._model.generate).parameters
        self._accepts_hotwords = "hotwords" in gen_params
        self._accepts_language = "language" in gen_params
        self._accepts_temperature = "temperature" in gen_params
        self._accepts_max_tokens = "max_tokens" in gen_params
        self._accepts_verbose = "verbose" in gen_params

        if warmup and _model is None:
            t0 = time.perf_counter()
            try:
                self.transcribe(np.zeros(16000, dtype=np.float32))
            except Exception as exc:
                print(f"[ASR] Warmup skipped ({exc})", flush=True)
            else:
                print(f"[ASR] MLX Metal warmup done in {(time.perf_counter() - t0) * 1000:.0f}ms.", flush=True)

        print("[ASR] Model ready.", flush=True)

    def transcribe(
        self,
        audio_16k: np.ndarray,
        *,
        hotwords: list[str] | None = None,
        hotword_arg: str | None = None,
    ) -> str:
        del hotword_arg
        wav = np.asarray(audio_16k, dtype=np.float32)
        if wav.size == 0:
            return ""

        duration_s = float(wav.shape[0]) / 16000.0
        gen_kwargs: dict[str, object] = {}
        if self._accepts_language and self.language is not None:
            gen_kwargs["language"] = self.language
        if self._accepts_hotwords and hotwords:
            gen_kwargs["hotwords"] = list(hotwords)
        if self._accepts_temperature:
            gen_kwargs["temperature"] = 0.0
        if self._accepts_max_tokens:
            gen_kwargs["max_tokens"] = _compute_max_tokens(duration_s)
        if self._accepts_verbose:
            gen_kwargs["verbose"] = False

        result = self._model.generate(wav, **gen_kwargs)
        text = getattr(result, "text", None)
        if text is None:
            text = str(result)
        cleaned = str(text).strip()
        if _is_hotword_echo(cleaned, hotwords):
            print("[ASR] Filtered hotword-echo hallucination on low-speech audio.", file=sys.stderr, flush=True)
            return ""
        return cleaned


def create_asr_engine(
    *,
    backend: str = "auto",
    model_name: str = DEFAULT_MLX_MODEL,
    use_punc: bool = True,
    language: str | None = "zh",
    device: str = "cpu",
    warmup: bool = True,
) -> AsrEngine:
    resolved_backend = resolve_backend(backend, model_name)
    if resolved_backend == "mlx":
        return MlxAsrEngine(model_name=model_name, language=language, warmup=warmup)
    return FunAsrEngine(model_name=model_name, use_punc=use_punc, device=device)
