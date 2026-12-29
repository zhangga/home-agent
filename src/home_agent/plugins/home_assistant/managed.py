"""Lifecycle for one locally provisioned HA. Never adopt, replace or delete a container."""

import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from .. import PluginError

COMPOSE = Path(__file__).resolve().parents[4] / "deploy" / "home-assistant" / "compose.yaml"
CONTEXT = "orbstack" if sys.platform == "darwin" else "default"
IMAGE = "ghcr.io/home-assistant/home-assistant:2026.12.4"
_UNSAFE = "无法确认专用容器的归属或端口，已拒绝操作。"
_INSPECT = "\n".join((
    "{{.State.Status}}", '{{index .Config.Labels "io.home-agent.owner"}}',
    '{{index .Config.Labels "com.docker.compose.project"}}',
    '{{index .Config.Labels "com.docker.compose.service"}}',
    "{{.Config.Image}}", "{{json .HostConfig.PortBindings}}", "{{json .Mounts}}",
))


def local_url(port: int) -> str:
    if type(port) is not int or not 1024 <= port <= 65535 or port in (8765, 8766, 12345):
        raise PluginError("请使用 1024 到 65535 的空闲端口，避开 8765、8766 和 12345。")
    return f"http://127.0.0.1:{port}"


def select(previous: dict, port: int) -> dict:
    return {"mode": "managed", "url": local_url(port), "port": port,
            "owner": previous.get("owner") or secrets.token_hex(16)}


class ManagedHA:
    def __init__(self, directory: Path, config: dict):
        if config.get("mode") != "managed":
            raise PluginError("已有 HA 由其管理员维护，不能在这里操作容器。")
        self.owner = config.get("owner", "")
        self.port = config.get("port")
        if (not re.fullmatch("[0-9a-f]{32}", self.owner) or config.get("url") != local_url(self.port)):
            raise PluginError(_UNSAFE)
        self.project = "home-agent-ha-" + self.owner[:16]
        self.volume = directory / f"config-{self.owner}"
        if self.volume.is_symlink():
            raise PluginError(_UNSAFE)

    def _docker(self, *args: str, timeout: int = 6) -> str:
        env = {key: os.environ[key] for key in ("HOME", "PATH", "USER", "TMPDIR") if key in os.environ}
        env.update(HOME_AGENT_HA_CONFIG=str(self.volume), HOME_AGENT_HA_PORT=str(self.port),
                   HOME_AGENT_HA_OWNER=self.owner, COMPOSE_DISABLE_ENV_FILE="1")
        docker = shutil.which("docker", path=env.get("PATH"))
        if not docker:
            raise PluginError("未找到 Docker 命令。请先安装本地容器引擎和 Compose。")
        try:
            result = subprocess.run(
                [docker, "--context", CONTEXT, *args], env=env, cwd=COMPOSE.parent,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            raise PluginError("容器操作超时，结果未知。请先刷新状态，不要重复提交。") from None
        except OSError:
            raise PluginError("无法运行 Docker，请检查安装和权限。") from None
        if result.returncode:
            if args[0] in ("context", "ps"):
                raise PluginError(f"无法连接本机 Docker 上下文 {CONTEXT}，请确认引擎已运行。")
            raise PluginError("容器操作未完成，请检查 Compose、镜像、端口和运行状态。")
        return result.stdout.strip()

    def inspect(self) -> tuple[str, str]:
        endpoint = self._docker("context", "inspect", CONTEXT, "--format", "{{.Endpoints.docker.Host}}")
        if not endpoint.startswith("unix:///"):
            raise PluginError("只支持本机 Unix 套接字，已拒绝访问远程引擎。")
        cid = self._docker("ps", "-aq", "--no-trunc", "--filter",
                           f"label=com.docker.compose.project={self.project}")
        if not cid:
            return "absent", ""
        if not re.fullmatch(r"[a-f0-9]{64}", cid):
            raise PluginError(_UNSAFE)
        info = self._docker("container", "inspect", "--format", _INSPECT, cid).splitlines()
        if len(info) != 7 or info[1:5] != [self.owner, self.project, "homeassistant", IMAGE]:
            raise PluginError(_UNSAFE)
        try:
            ports, mounts = json.loads(info[5]), json.loads(info[6])
            bound = ports == {"8123/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.port)}]}
            volume = any(m["Type"] == "bind" and m["Destination"] == "/config"
                         and m["Source"] == str(self.volume) for m in mounts)
            if not bound or not volume:
                raise PluginError(_UNSAFE)
        except (ValueError, TypeError, KeyError):
            raise PluginError(_UNSAFE) from None
        if info[0] not in ("running", "exited", "created", "restarting", "paused", "dead", "removing"):
            raise PluginError(_UNSAFE)
        return info[0], cid

    def _start_new(self) -> None:
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", self.port))
        except OSError:
            raise PluginError("本机端口已被占用或不可用。请换一个端口，原服务未改动。") from None
        self.volume.mkdir(mode=0o700, exist_ok=True)
        self._docker("compose", "--env-file", os.devnull, "-p", self.project, "-f", str(COMPOSE),
                     "up", "-d", "--no-recreate", "homeassistant", timeout=240)

    def operate(self, action: str, confirm: bool = False) -> dict:
        if action in ("stop", "restart") and confirm is not True:
            raise PluginError("请确认将中断此 HA 上的所有设备连接和自动化。")
        status, cid = self.inspect()
        if action == "inspect":
            return {"container": status}
        if action == "start" and status == "absent":
            self._start_new()
        elif action == "start" and status in ("created", "exited"):
            self._docker("container", "start", cid, timeout=60)
        elif action in ("stop", "restart") and status in ("running", "restarting"):
            self._docker("container", action, "--time", "60", cid, timeout=90)
        elif action == "start" and status == "running" or action == "stop" and status in ("exited", "absent", "created"):
            return {"container": status}
        else:
            raise PluginError("当前容器状态不支持此操作，请刷新状态。")
        status, _ = self.inspect()
        return {"container": status}
