"""The single authenticated OpenViking connection used by household tools."""

from __future__ import annotations

import json
import os
import re
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .home_delivery import DEFAULT_OVSA_DIR
from .ovsa_status import read_ovsa_agents

_UNAVAILABLE = "无法访问家庭 OpenViking，请核对麦克的连接配置和服务状态。"


class Missing(RuntimeError):
    pass


class Conflict(RuntimeError):
    pass


def family_directory(ovsa_dir: str | Path | None = None) -> Path:
    return Path(ovsa_dir or os.getenv("HOME_AGENT_OVSA_DIR") or DEFAULT_OVSA_DIR).expanduser()


def _identity(config: dict) -> tuple:
    url = urlsplit(config["url"])
    host = url.hostname
    if host in ("localhost", "127.0.0.1", "::1"):
        host = "localhost"
    elif url.scheme != "https":
        raise ValueError
    if (url.scheme not in ("http", "https") or not host or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError
    port = url.port or (443 if url.scheme == "https" else 80)
    return host, port, url.path.rstrip("/"), config.get("account", "default"), config.get("user", "default")


def validate_family_config(ovsa_dir: Path, path: Path, agents: dict[str, dict]) -> dict:
    """Check the configured namespace, including copies of a member's connection."""
    try:
        # Older homeagent registrations have no channel. An explicitly personal
        # channel cannot become the family connection by reusing the same ID.
        channel = agents.get("homeagent", {}).get("channel")
        if channel and channel != "home-voice":
            raise ValueError
        path = (ovsa_dir / path.expanduser()).resolve()
        config = json.loads(path.read_text(encoding="utf-8"))
        identity = _identity(config)
        for key in ("account", "user"):
            if not re.fullmatch(r"[a-zA-Z0-9_@.-]+", config[key]) or config[key] in (".", ".."):
                raise ValueError
        shared_path = (ovsa_dir / "ov-connection.json").resolve()
        if path == shared_path:
            raise ValueError
        for name, agent in agents.items():
            if name == "homeagent" or agent.get("channel") == "home-voice":
                continue
            other = agent.get("ovConfig")
            personal = (ovsa_dir / Path(other).expanduser()).resolve() if other else shared_path
            if personal == path:
                raise ValueError
            if personal.is_file() and _identity(json.loads(personal.read_text(encoding="utf-8"))) == identity:
                raise ValueError
        return config
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        raise ValueError("请核对家庭 OpenViking 连接文件及账号，家庭身份不能与个人助手共用。") from None


class FamilyOpenViking:
    """Only Mike's explicit connection is eligible. Check the actual user before accessing any files."""

    def __init__(self, ovsa_dir: Path):
        try:
            agents = read_ovsa_agents(ovsa_dir)
            config = validate_family_config(ovsa_dir, Path(agents["homeagent"]["ovConfig"]), agents)
            url = urlsplit(config["url"])
            self.host, self.port = url.hostname, url.port
            self.connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
            self.prefix = url.path.rstrip("/") + "/api/v1/"
            self.headers = {"Accept": "application/json", "Content-Type": "application/json"}
            for key, header in (("api_key", "X-API-Key"), ("account", "X-OpenViking-Account"),
                                ("user", "X-OpenViking-User"), ("agent", "X-OpenViking-Agent")):
                if config.get(key):
                    self.headers[header] = config[key].strip()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise RuntimeError("请核对家庭 OpenViking 的 ovConfig，须与个人助手使用独立身份。") from None
        status = self.request("GET", "system/status")["result"]
        if not isinstance(status, dict) or status.get("initialized") is False:
            raise RuntimeError(_UNAVAILABLE)
        if status.get("user") != config["user"]:
            raise RuntimeError("家庭 OpenViking 返回的用户身份与配置不符，已停止操作。")
        self.user_root = f'viking://user/{config["user"]}'

    def delete_and_confirm(self, uri: str) -> bool:
        """Delete one validated household URI; only a missing file proves withdrawal."""
        if not uri.startswith(self.user_root + "/"):
            raise ValueError("无法撤回家庭空间以外的记录。")
        try:
            result = self.request("DELETE", "fs", uri=uri, recursive="false", wait="true")["result"]
        except Missing:
            pass  # A previous attempt may have already removed the file.
        else:
            if not isinstance(result, dict) or result.get("uri") != uri:
                raise RuntimeError("家庭 OpenViking 撤回结果与请求不符。")
        try:
            self.request("GET", "content/read", uri=uri, raw="true")
        except Missing:
            return True
        raise RuntimeError("家庭 OpenViking 撤回未确认，请重新查询后再试。")

    def request(self, method: str, route: str, body: dict | None = None, **params) -> dict:
        # Direct connections prevent ambient proxy config or redirects forwarding a family key.
        conn = self.connection(self.host, self.port, timeout=10)
        try:
            path = self.prefix + route + ("?" + urlencode(params) if params else "")
            data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
            conn.request(method, path, body=data, headers=self.headers)
            response = conn.getresponse()
            payload = json.loads(response.read())
            if not isinstance(payload, dict):
                raise RuntimeError(_UNAVAILABLE)
            if response.status == 404 and (payload.get("error") or {}).get("code") == "NOT_FOUND":
                raise Missing("未找到该家庭资料。")
            if response.status == 409:
                raise Conflict("家庭资料同时发生了变化，请重新查询后再试。")
            if response.status != 200 or payload.get("status") != "ok" or payload.get("result") is None:
                raise RuntimeError(_UNAVAILABLE)
            return payload
        except (HTTPException, OSError, ValueError, TypeError, AttributeError):
            raise RuntimeError(_UNAVAILABLE) from None
        finally:
            conn.close()
