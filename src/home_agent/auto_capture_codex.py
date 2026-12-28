"""One disposable, schema-constrained Codex turn for an ambient batch."""

import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path


def _final_result(stdout: str) -> dict:
    result = None
    complete = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("type") in ("turn.failed", "error"):
            raise ValueError
        if event.get("type") == "turn.completed":
            complete = True
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") not in ("reasoning", "agent_message"):
            raise ValueError
        if item["type"] == "agent_message" and item.get("phase") in (None, "final_answer"):
            if result is not None or not isinstance(item.get("text"), str):
                raise ValueError
            result = json.loads(item["text"])
    if not complete or not isinstance(result, dict):
        raise ValueError
    return result


def _prepare_isolated_codex_home(target: Path, source: Path | None = None) -> Path:
    """Create a stripped CODEX_HOME without personal AGENTS.md, skills, or config.

    Symlinks auth.json instead of copying credentials; falls back to the source
    directory when auth.json is absent (e.g. OS keychain-only login).
    """
    src = source or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    auth_file = src / "auth.json"
    if not auth_file.is_file():
        return src
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.symlink(auth_file, target / "auth.json")
    return target


def _codex_env(binary: str, root: str) -> dict[str, str]:
    # Isolate personal AGENTS.md/skills/config via a stripped CODEX_HOME while
    # leaving credentials in place (symlinked auth.json, never copied).
    codex_home = _prepare_isolated_codex_home(Path(root) / "codex-home")
    env = {
        "HOME": root,
        "TMPDIR": root,
        "LANG": "en_US.UTF-8",
        "PATH": os.pathsep.join([str(Path(binary).parent), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]),
        "CODEX_HOME": str(codex_home),
    }
    for key, value in os.environ.items():
        if key.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
            env[key] = value
    # LaunchAgent processes omit shell proxy vars; inherit macOS system proxies.
    proxies = urllib.request.getproxies()
    if proxies.get("https") and not (env.get("HTTPS_PROXY") or env.get("https_proxy")):
        env["HTTPS_PROXY"] = env["https_proxy"] = proxies["https"]
    if proxies.get("http") and not (env.get("HTTP_PROXY") or env.get("http_proxy")):
        env["HTTP_PROXY"] = env["http_proxy"] = proxies["http"]
    if proxies.get("all") and not (env.get("ALL_PROXY") or env.get("all_proxy")):
        env["ALL_PROXY"] = env["all_proxy"] = proxies["all"]
    existing_no_proxy = env.get("NO_PROXY") or env.get("no_proxy") or ""
    existing_hosts = {part.strip() for part in existing_no_proxy.split(",") if part.strip()}
    missing_hosts = [host for host in ("127.0.0.1", "localhost") if host not in existing_hosts]
    if missing_hosts:
        merged = ",".join(part for part in (existing_no_proxy, *missing_hosts) if part)
        env["NO_PROXY"] = env["no_proxy"] = merged
    return env


def extract_codex(binary: str, prompt: str, schema: dict, *, model: str, effort: str, timeout_s: float) -> dict:
    with tempfile.TemporaryDirectory(prefix="home-agent-codex-") as root:
        schema_path = Path(root) / "schema.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        env = _codex_env(binary, root)
        cmd = [
            binary, "--no-daemon", "exec", "--ephemeral", "--json",
            "--output-schema", str(schema_path), "--model", model,
            "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--sandbox", "read-only", "--web-search", "disabled",
            "--no-read-memories", "--no-subagents",
            "-c", 'approval_policy="never"', "-c", f"log_dir={json.dumps(root)}",
        ]
        if effort:
            cmd.extend(["--effort", effort])
        for feature in ("plugins", "hooks", "apps", "shell_tool", "unified_exec", "shell_snapshot",
                        "computer_use", "browser_use", "image_generation", "multi_agent_v2"):
            cmd.extend(["--disable", feature])
        try:
            proc = subprocess.run(
                [*cmd, "-"], input=prompt, cwd=root, env=env, encoding="utf-8",
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout_s,
            )
            if proc.returncode:
                raise RuntimeError("Codex 整理失败，请检查本机登录、模型与网络")
            result = _final_result(proc.stdout)
            if any(not isinstance(result.get(k), list) for k in schema["required"]):
                raise ValueError
            return result
        except subprocess.TimeoutExpired:
            raise RuntimeError("Codex 整理超时") from None
        except (ValueError, RecursionError):
            raise RuntimeError("Codex 未返回完整的整理结果") from None
