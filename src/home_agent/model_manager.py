"""Offline ASR model catalog and transactional switching on the ASR worker."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import numpy as np

from .asr_engines import (
    DEFAULT_FUNASR_MODEL,
    DEFAULT_MLX_MODEL,
    AsrEngine,
    FunAsrEngine,
    MlxAsrEngine,
)

PREFERENCE_PATH = Path(".local/asr-model.json")
NANO_MODEL = "mlx-community/Fun-ASR-Nano-2512"
_MODELS = {
    DEFAULT_MLX_MODEL: ("Qwen3-ASR-1.7B-4bit", "mlx"),
    NANO_MODEL: ("Fun-ASR-Nano-2512", "mlx"),
    DEFAULT_FUNASR_MODEL: ("SeACo-Paraformer", "funasr"),
}
_PARAFORMER = "speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
_PUNCTUATION = "punc_ct-transformer_cn-en-common-vocab471067-large"


def _has_files(folder: Path, *names: str) -> bool:
    return all((folder / name).is_file() and (folder / name).stat().st_size > 0 for name in names)


def _mlx_snapshot(model_id: str) -> Path | None:
    from huggingface_hub import try_to_load_from_cache

    cached = try_to_load_from_cache(model_id, "config.json")
    if not isinstance(cached, str):
        return None
    folder = Path(cached).parent
    config = json.loads(Path(cached).read_text())
    if not isinstance(config, dict) or config.get("auto_map"):
        return None
    if model_id == DEFAULT_MLX_MODEL:
        if config.get("model_type") != "qwen3_asr" or not _has_files(folder, "preprocessor_config.json"):
            return None
        tokenizer = folder
    else:
        subdir = config.get("qwen_tokenizer_path", "Qwen3-0.6B")
        if config.get("model_type") != "fun_asr_nano" or subdir != "Qwen3-0.6B":
            return None
        tokenizer = folder / subdir
    if not _has_files(tokenizer, "tokenizer_config.json") or not (
        _has_files(tokenizer, "tokenizer.json") or _has_files(tokenizer, "vocab.json", "merges.txt")
    ):
        return None
    # The installed MLX tokenizer loader trusts custom code. Only accept native tokenizers.
    tokenizer_config = json.loads((tokenizer / "tokenizer_config.json").read_text())
    if not isinstance(tokenizer_config, dict) or tokenizer_config.get("auto_map"):
        return None
    return folder if _has_files(folder, "model.safetensors") else None


def _modelscope_snapshot(name: str, *extra_files: str) -> Path | None:
    root = Path(os.environ.get("MODELSCOPE_CACHE", "~/.cache/modelscope")).expanduser()
    for folder in (
        root / "models" / f"iic--{name}" / "snapshots/master",
        root / "hub/models/iic" / name,
        root / "models/iic" / name,
    ):
        if _has_files(folder, "configuration.json", "config.yaml", "model.pt", "tokens.json", *extra_files):
            return folder
    return None


def _paths(model_id: str, use_punc: bool) -> tuple[Path, Path | None] | None:
    if not isinstance(model_id, str) or model_id not in _MODELS:
        raise ValueError("请选择列表内的语音转写模型")
    try:
        if model_id == DEFAULT_FUNASR_MODEL:
            model = _modelscope_snapshot(_PARAFORMER, "am.mvn", "seg_dict")
            punc = _modelscope_snapshot(_PUNCTUATION, "jieba_usr_dict") if use_punc else None
            if model is not None and (not use_punc or punc is not None):
                return model, punc
        else:
            model = _mlx_snapshot(model_id)
            if model is not None:
                return model, None
    except (ImportError, OSError, ValueError):
        pass
    return None


def load_local_model(model_id: str, *, language: str | None = "zh", use_punc: bool = True) -> AsrEngine:
    """Only load known cache paths. Require one successful inference before publishing."""
    paths = _paths(model_id, use_punc)
    if paths is None:
        raise RuntimeError("本机缺少完整模型文件，未下载或切换模型")
    folder, punc = paths
    try:
        engine: AsrEngine
        if model_id == DEFAULT_FUNASR_MODEL:
            engine = FunAsrEngine(model_id, use_punc=use_punc, local_path=folder, punc_path=punc)
        else:
            engine = MlxAsrEngine(model_id, language=language, warmup=False, local_path=folder)
        # The CLI tolerates warmup failures. A live switch must reject them.
        result = engine.transcribe(np.zeros(16000, dtype=np.float32))
        if not isinstance(result, str):
            raise TypeError("Invalid ASR response")
    except Exception as exc:
        raise RuntimeError("模型加载或预热失败，未切换模型") from exc
    return engine


def preferred_model(path: Path = PREFERENCE_PATH) -> str | None:
    """Treat absent, corrupt or unsupported preferences like an unset preference."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    return model if isinstance(model, str) and model in _MODELS else None


def save_model_preference(path: Path, model_id: str) -> None:
    """Atomically replace one local ASR or speaker model selection."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump({"model": model_id}, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class ModelManager:
    """The ASR worker calls switch between utterances. Readers see the old engine until success."""

    def __init__(
        self,
        engine: AsrEngine,
        *,
        language: str | None = "zh",
        use_punc: bool = True,
        path: Path = PREFERENCE_PATH,
    ) -> None:
        self.engine = engine
        self.language = language
        self.use_punc = use_punc
        self.path = path

    def catalog(self) -> list[dict]:
        return [
            {"id": key, "name": name, "backend": backend, "available": _paths(key, self.use_punc) is not None}
            for key, (name, backend) in _MODELS.items()
        ]

    def switch(self, model_id: str) -> None:
        if not isinstance(model_id, str) or model_id not in _MODELS:
            raise ValueError("请选择列表内的语音转写模型")
        candidate = self.engine
        if (candidate.model_name, candidate.backend_name) != (model_id, _MODELS[model_id][1]):
            candidate = load_local_model(model_id, language=self.language, use_punc=self.use_punc)
        try:
            save_model_preference(self.path, model_id)
        except OSError as exc:
            raise RuntimeError("模型偏好保存失败，未切换模型") from exc
        self.engine = candidate
