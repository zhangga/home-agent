"""Named stdio MCP entries. Never replace an entry a user has edited or owns."""

import json
import os
import tempfile
import tomllib
from pathlib import Path


def atomic_write(path: Path, text: str) -> None:
    """Publish a complete owner-only file in the target directory."""
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def config_path(workspace: Path, runtime: str) -> Path:
    if runtime == "codex":
        return workspace / ".codex" / "config.toml"
    if runtime == "agy":
        return workspace / ".agents" / "mcp_config.json"
    raise ValueError("只支持 Codex 和 Antigravity。")


def _unique(pairs: list[tuple]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("MCP 配置包含重复的键。")
    return obj


def _parse(text: str, runtime: str) -> tuple[dict, dict]:
    if runtime == "codex":
        data = tomllib.loads(text)
        key = "mcp_servers"
    else:
        data = json.loads(text, object_pairs_hook=_unique) if text.strip() else {}
        key = "mcpServers"
    if not isinstance(data, dict) or not isinstance(data.setdefault(key, {}), dict):
        raise ValueError("MCP 配置格式错误。")
    return data, data[key]


def _read(path: Path) -> str:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("不能自动修改链接的 MCP 配置。")
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def entry(workspace: Path, runtime: str, name: str) -> dict | None:
    _, servers = _parse(_read(config_path(workspace, runtime)), runtime)
    return servers.get(name)


def mounted(workspace: Path, runtime: str, name: str) -> bool:
    try:
        spec = entry(workspace, runtime, name)
        return bool(isinstance(spec, dict) and isinstance(spec.get("command"), str)
                    and spec["command"].strip() and spec.get("enabled", True) is True
                    and spec.get("disabled", False) is False)
    except (OSError, ValueError, RecursionError):
        return False


def change_entry(workspace: Path, runtime: str, name: str, spec: dict, *, remove: bool) -> None:
    """Install or remove only our exact entry, keeping TOML comments and unrelated sections."""
    path = config_path(workspace, runtime)
    original = _read(path)
    data, servers = _parse(original, runtime)
    if name in servers and servers[name] != spec:
        raise ValueError("同名 MCP 已存在或已被修改，未覆盖。")
    if (name in servers) != remove:
        return
    if remove:
        del servers[name]
    else:
        servers[name] = spec
    if runtime == "codex":
        block = (f"[mcp_servers.{name}]\n"
                 f"command = {json.dumps(spec['command'], ensure_ascii=False)}\n"
                 f"args = {json.dumps(spec['args'], ensure_ascii=False)}\n")
        if remove:
            if original.count(block) != 1:
                raise ValueError("MCP 配置段已被编辑，未删除。")
            updated = original.replace(block, "")
        else:
            newline = "\n" if original and not original.endswith("\n") else ""
            updated = original + newline + block
    else:
        updated = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if _parse(updated, runtime)[0] != data:
        raise ValueError("修改会影响其他 MCP 配置，已取消。")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _read(path) != original:
        raise ValueError("MCP 配置已变化，请刷新后重试。")
    atomic_write(path, updated)
