"""Manage this checkout's macOS ASR agent, with optional loopback administration."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import plistlib
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LABEL = "com.home-agent.asr"
# The paired speaker needs a block every 20 ms at 16 kHz. Standard launchd
# jobs can have their timers coalesced beyond the 80 ms playback deadline.
AUDIO_PROCESS_TYPE = "Interactive"
PORT = 8765
URL = f"http://127.0.0.1:{PORT}/"
ROOT = Path(__file__).resolve().parents[2]
DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/{LABEL}"


def _install_config(root: Path, home: Path) -> dict:
    options = {
        "--port": ("UDP_PORT", "12345"),
        "--hotwords": ("HOTWORDS", str(root / ".local/hotwords.txt")),
        "--backend": ("ASR_BACKEND", "auto"),
        "--model": ("ASR_MODEL", "mlx-community/Qwen3-ASR-1.7B-4bit"),
        "--language": ("ASR_LANGUAGE", "zh"),
    }
    args = [str(root / ".venv/bin/python"), "-m", "home_agent.asr_pipeline"]
    for flag, (key, default) in options.items():
        args.extend([flag, os.environ.get("HOME_AGENT_" + key) or default])
    return {
        "Label": LABEL, "ProgramArguments": args, "WorkingDirectory": str(root),
        "EnvironmentVariables": {
            "PYTHONPATH": str(root / "src"), "PYTHONUNBUFFERED": "1", "HOME": str(home),
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
        "ProcessType": AUDIO_PROCESS_TYPE,
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
        "StandardOutPath": str(root / "logs/asr.out.log"),
        "StandardErrorPath": str(root / "logs/asr.err.log"),
    }


def _preflight(root: Path) -> None:
    dist = root / "web/dist"
    page = dist / "index.html"
    if not page.is_file() or page.is_symlink() or not page.stat().st_size:
        raise RuntimeError("管理界面尚未构建，请在 web 目录执行 npm run build")
    assets = re.findall(r'(?:src|href)=["\']/assets/([^"\']+)["\']', page.read_text())
    if not assets or any(not (dist / "assets" / name).is_file() for name in assets):
        raise RuntimeError("管理界面资源缺失，请在 web 目录重新执行 npm run build")
    try:
        import websockets  # noqa: F401
        from . import admin_web  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("管理依赖缺失，请执行 .venv/bin/python -m pip install -r requirements-admin.txt") from exc


def _ensure_port_free() -> None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", PORT))
    except OSError as exc:
        raise RuntimeError(f"本机管理端口 {PORT} 已占用或不可用") from exc


def _health() -> bool:
    # Direct loopback only. Never honor a proxy or follow redirects.
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=1)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        result = json.loads(response.read(1024))
        return response.status == 200 and isinstance(result, dict) and result.get("ok") is True
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def _launchctl(*args: str) -> str | None:
    result = subprocess.run(["launchctl", *args], text=True, capture_output=True, timeout=30)
    if args[0] == "print" and (result.returncode == 113 or "Could not find service" in (result.stderr or "")):
        return None
    if result.returncode:
        raise RuntimeError(f"launchctl {args[0]} 失败，退出码 {result.returncode}")
    return result.stdout


def _owns_port(info: str, *, admin: bool, udp_port: str = "12345") -> bool:
    pid = re.search(r"^\s*pid = (\d+)$", info, re.M)
    if not pid:
        return False
    probe = ["-iTCP:" + str(PORT), "-sTCP:LISTEN"] if admin else ["-iUDP:" + udp_port]
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", pid[1], "-t", *probe], capture_output=True, timeout=5,
    )
    return result.returncode == 0


def _wait_ready(config: dict, admin: bool, timeout: float = 120) -> None:
    args = config["ProgramArguments"]
    udp = args[args.index("--port") + 1] if "--port" in args else "12345"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _launchctl("print", TARGET)
        if state and _owns_port(state, admin=admin, udp_port=udp) and (not admin or _health()):
            return
        time.sleep(0.5)
    raise RuntimeError("管理界面健康检查超时" if admin else "转写服务未恢复 UDP 监听")


def _stop() -> None:
    _launchctl("bootout", TARGET)
    for _ in range(150):
        if _launchctl("print", TARGET) is None:
            return
        time.sleep(0.2)
    raise RuntimeError("原服务未能及时停止")


def _verify_owner(state: str, path: Path, root: Path) -> None:
    lines = {line.strip() for line in state.splitlines()}
    if not {f"path = {path}", f"working directory = {root}"} <= lines:
        raise RuntimeError("已加载的服务不属于当前项目，未进行修改")


def _write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".home-agent-")
    try:
        with os.fdopen(fd, "wb") as file:
            if path.is_file():
                os.fchmod(file.fileno(), path.stat().st_mode & 0o777)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _reload(path: Path, old: bytes | None, loaded: bool, config: dict, admin: bool) -> None:
    updated = plistlib.dumps(config, sort_keys=False)
    replaced = False
    try:
        if loaded:
            _stop()
        _write(path, updated)
        replaced = True
        _launchctl("bootstrap", DOMAIN, str(path))
        _wait_ready(config, admin)
    except (Exception, KeyboardInterrupt) as exc:
        try:
            if replaced:
                # Restore the file first so a second failure cannot leave a
                # broken job installed at the next login.
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    _write(path, old)
                current = _launchctl("print", TARGET)
                if current is not None:
                    _verify_owner(current, path, Path(config["WorkingDirectory"]))
                    _stop()
            if loaded and _launchctl("print", TARGET) is None:
                _launchctl("bootstrap", DOMAIN, str(path))
                _wait_ready(plistlib.loads(old), admin=False)
        except (Exception, KeyboardInterrupt) as rollback:
            raise RuntimeError(f"切换失败（{exc}），恢复失败（{rollback}），请检查 {path}") from rollback
        raise RuntimeError(f"切换失败（{exc}），已恢复原配置和服务状态") from exc


def manage(action: str, *, root: Path = ROOT, home: Path | None = None) -> str:
    if action not in ("install", "admin", "no-admin"):
        raise ValueError("未知的服务操作")
    home = home or Path.home()
    path = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    state = _launchctl("print", TARGET)
    if action != "install" and (state is None or not path.is_file()):
        raise RuntimeError("常驻服务尚未安装或载入，请先运行 ./scripts/service.sh install")
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_uid != os.getuid())):
        raise RuntimeError("拒绝修改非当前用户持有的常规服务配置文件")
    old = path.read_bytes() if path.is_file() else None
    config = plistlib.loads(old) if old else {}
    if not isinstance(config, dict):
        raise RuntimeError("服务配置格式无效")
    args = config.get("ProgramArguments", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise RuntimeError("服务参数格式无效")
    if old is not None or state is not None:
        if (config.get("Label") != LABEL or config.get("WorkingDirectory") != str(root)
                or args[:3] != [str(root / ".venv/bin/python"), "-m", "home_agent.asr_pipeline"]
                or config.get("Program", args[0]) != args[0]):
            raise RuntimeError("服务配置不属于当前项目，未进行修改")
    if state is not None:
        _verify_owner(state, path, root)

    enabled = "--admin-port" in args
    if enabled:
        pos = args.index("--admin-port")
        if args.count("--admin-port") != 1 or args[pos + 1:pos + 2] != [str(PORT)]:
            raise RuntimeError("服务配置含自定义管理端口，未进行修改")
    if any(arg.startswith("--admin-port=") for arg in args):
        raise RuntimeError("服务配置含自定义管理端口，未进行修改")
    admin = action != "no-admin"
    if admin:
        try:
            _preflight(root)
        except RuntimeError as exc:
            if action != "install":
                raise
            print(f"{exc}。本次仅安装转写服务。", file=sys.stderr)
            admin = False
    if action == "install":
        config = _install_config(root, home)
        (root / "logs").mkdir(exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
    elif enabled == admin and (not admin or "ProcessType" in config):
        if admin:
            _wait_ready(config, admin=True, timeout=5)
        return URL if admin else "管理界面已关闭"
    elif enabled and not admin:
        del args[pos:pos + 2]
    if admin:
        # Older agents may already serve the dashboard. Keep their exact
        # argument list and any explicitly chosen launch policy.
        config.setdefault("ProcessType", AUDIO_PROCESS_TYPE)
        if not (enabled and state and _owns_port(state, admin=True)):
            _ensure_port_free()
        if action == "install" or not enabled:
            config["ProgramArguments"].extend(["--admin-port", str(PORT)])
    _reload(path, old, state is not None, config, admin)
    return f"转写服务已启动，管理界面 {URL}" if admin else "转写服务已启动，管理界面已关闭"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "admin", "no-admin"))
    try:
        print(manage(parser.parse_args().action))
    except (OSError, ValueError, RuntimeError, plistlib.InvalidFileException, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
