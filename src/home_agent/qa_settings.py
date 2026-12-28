"""Local JSON preference helpers and wake-name validation."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .wake_turn import DEFAULT_WAKE_NAMES, reserved_wake_name, wake_name_forms


def _load(path: Path):
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError
    with path.open("rb") as f:
        data = f.read(8193)
    if len(data) > 8192:
        raise ValueError
    return json.loads(data)


def _save(path: Path, settings) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise OSError
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(dir=path.parent, prefix=".qa-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(settings, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(pending, path)
    finally:
        Path(pending).unlink(missing_ok=True)


def validate_wake_names(value) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise ValueError("请保留 1 到 8 个唤醒名字。")
    names = []
    for name in value:
        if (not isinstance(name, str) or not name.isprintable() or len(name.strip()) > 24
                or not any(c.isalnum() for c in name)):
            raise ValueError("每个名字需包含文字或数字，长度不超过 24 个字符。")
        names.append(name.strip())
    compact = {"".join(name.split()) for name in names}
    if len(compact) != len(names):
        raise ValueError("唤醒名字不能重复，识别时会忽略空格。")
    if any(map(reserved_wake_name, compact)):
        raise ValueError("请避开否定词和撤回指令，以免误触发语音操作。")
    unique = {}
    for name in names:
        unique.setdefault(wake_name_forms(name)[0].lower(), name)
    return tuple(unique.values())


def load_wake_names(path: Path) -> tuple[str, ...]:
    try:
        return validate_wake_names(_load(path))
    except FileNotFoundError:
        return DEFAULT_WAKE_NAMES
    except (OSError, ValueError, RecursionError):
        return ()


def save_wake_names(path: Path, names: tuple[str, ...]) -> None:
    _save(path, names)
