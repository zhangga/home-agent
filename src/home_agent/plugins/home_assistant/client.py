"""Bounded, read-only HA requests. No redirects, proxy environment or raw error bodies."""

import ipaddress
import json
import logging
import re
import socket
import ssl
from collections import Counter
from collections.abc import Callable
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import urlsplit

from .. import PluginError

TIMEOUT = 3
_LOCAL = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_MESSAGES = {
    "ready": "Home Assistant 已就绪。",
    "unconfigured": "请先保存连接设置。",
    "no_token": "请在 Home Assistant 个人资料中创建长期访问令牌，回到这里保存。",
    "unauthorized": "令牌无效或已撤销，请更新长期访问令牌。",
    "forbidden": "此账号无权访问，请在 Home Assistant 核对权限。",
    "offline": "无法连接，请检查地址、网络及 Home Assistant 是否运行。",
    "timeout": "连接超时，请稍后重试。",
    "tls": "无法验证 HTTPS 连接，请检查证书和地址。",
    "invalid": "响应与 Home Assistant API 不符，请检查地址和反向代理。",
    "starting": "接口可用，Home Assistant 核心尚未就绪。",
    "migrating": "Home Assistant 正在迁移数据，请稍后重试。",
    "registry": "接口可用，但无法读取实体注册表，请检查 WebSocket 和账号权限。",
}


class Problem(PluginError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES[code])


def origin(value: str) -> str:
    invalid = PluginError("请填写完整的 HA 根地址，不含账号、路径、参数或片段。")
    if (not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isascii()
            or any(c.isspace() or c in "@?#\\%" or not c.isprintable() for c in value)):
        raise invalid
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise invalid from None
    if not host or url.scheme not in ("http", "https") or url.path not in ("", "/") or port == 0:
        raise invalid
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if (len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                  for part in host.split("."))):
            raise invalid
        local = host == "localhost" or host.endswith(".local")
    else:
        local = ip.is_loopback or any(ip in net for net in _LOCAL)
        if ip.version == 6:
            host = f"[{host}]"
    if url.scheme == "http" and not local:
        raise PluginError("远程地址请使用 HTTPS。本地 HTTP 仅支持回环地址、私网 IP 或 .local 域名。")
    authority = host if port is None else f"{host}:{port}"
    if authority != url.netloc.lower():
        raise invalid
    return f"{url.scheme}://{authority}"


def token_value(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", value):
        raise PluginError("请检查长期访问令牌，不要包含空格、换行或 Bearer 前缀。")
    return value


def _get(base: str, token: str, path: str) -> dict | None:
    url = urlsplit(base)
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    conn = connection(url.hostname, url.port, timeout=TIMEOUT)
    try:
        conn.request("GET", path, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status == 404 and (path == "/api/core/state" or path.startswith("/api/states/")):
                return None
            if response.status == 401:
                raise Problem("unauthorized")
            if response.status == 403:
                raise Problem("forbidden")
            if response.status != 200:
                raise Problem("offline" if response.status >= 500 else "invalid")
            payload = response.read(256 * 1024 + 1)
            if len(payload) > 256 * 1024:
                raise Problem("invalid")
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise Problem("invalid")
            return data
    except TimeoutError:
        raise Problem("timeout") from None
    except ssl.SSLError:
        raise Problem("tls") from None
    except (OSError, HTTPException):
        raise Problem("offline") from None
    except (ValueError, RecursionError):
        raise Problem("invalid") from None
    finally:
        conn.close()


def check(base: str, token: str, authorize: Callable[[], None]) -> None:
    base, token = origin(base), token_value(token)
    authorize()
    if _get(base, token, "/api/").get("message") != "API running.":
        raise Problem("invalid")
    authorize()
    core = _get(base, token, "/api/core/state")
    if core is None:  # Older releases. Do not log or return the rest of /api/config.
        authorize()
        core = _get(base, token, "/api/config")
    state = core.get("state")
    recorder = core.get("recorder_state") or {}
    if not isinstance(state, str) or not isinstance(recorder, dict):
        raise Problem("invalid")
    if state.upper() != "RUNNING":
        raise Problem("starting")
    if recorder.get("migration_in_progress"):
        raise Problem("migrating")


def _registry(base: str, token: str, authorize: Callable[[], None]) -> list[dict]:
    # Lazy import: a missing WebSocket dependency cannot affect the voice service or REST checks.
    from websockets.sync.client import connect

    url = urlsplit(base)
    uri = ("wss" if url.scheme == "https" else "ws") + f"://{url.netloc}/api/websocket"
    port = url.port or (443 if url.scheme == "https" else 80)
    log = logging.Logger("ha.registry")
    log.disabled = True  # debug frames would include the credential and full entity registry
    # A preconnected socket also forbids the library from following handshake redirects.
    with socket.create_connection((url.hostname, port), timeout=TIMEOUT) as sock, connect(
        uri, sock=sock, proxy=None, open_timeout=TIMEOUT, close_timeout=0.5,
        max_size=8 * 1024 * 1024, compression=None, logger=log,
    ) as ws:
        def receive() -> dict:
            message = json.loads(ws.recv(timeout=TIMEOUT))
            if not isinstance(message, dict):
                raise Problem("registry")
            return message

        if receive().get("type") != "auth_required":
            raise Problem("registry")
        authorize()
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        auth = receive().get("type")
        if auth != "auth_ok":
            raise Problem("unauthorized" if auth == "auth_invalid" else "registry")
        authorize()
        ws.send(json.dumps({"id": 1, "type": "config/entity_registry/list"}))
        reply = receive()
        if (reply.get("id") != 1 or reply.get("type") != "result" or reply.get("success") is not True
                or not isinstance(reply.get("result"), list)):
            raise Problem("registry")
        return reply["result"]


def registry(base: str, token: str, authorize: Callable[[], None]) -> list[dict]:
    """Private device metadata. Callers must filter it before returning any result."""
    base, token = origin(base), token_value(token)
    authorize()
    try:
        rows = _registry(base, token, authorize)
        if not all(isinstance(row, dict) for row in rows):
            raise Problem("registry")
        return rows
    except PluginError:
        raise
    except TimeoutError:
        raise Problem("timeout") from None
    except Exception:
        raise Problem("registry") from None


def sensor_state(base: str, token: str, entity: str, authorize: Callable[[], None]) -> dict | None:
    """Fetch exactly one sensor. Never follow an arbitrary path from the registry."""
    if not re.fullmatch(r"(?:binary_sensor|sensor)\.[a-z0-9_]{1,255}", entity):
        raise Problem("registry")
    authorize()
    state = _get(origin(base), token_value(token), "/api/states/" + entity)
    if state is not None and state.get("entity_id") != entity:
        raise Problem("invalid")
    return state


def discover(base: str, token: str, authorize: Callable[[], None]) -> dict:
    """Count registered entities and distinct linked devices. No names, IDs or states escape."""
    try:
        rows = registry(base, token, authorize)
        devices, domains, platforms = set(), Counter(), Counter()
        disabled = 0
        for row in rows:
            if row.get("disabled_by") is not None:
                disabled += 1
                continue
            domain, sep, _ = row["entity_id"].partition(".")
            if not sep or not re.fullmatch(r"[a-z0-9_]{1,64}", domain):
                raise Problem("registry")
            domains[domain] += 1
            platform = row.get("platform", "")
            if isinstance(platform, str) and re.fullmatch(r"[a-z0-9_]{1,64}", platform):
                platforms[platform] += 1
            if row.get("device_id"):
                devices.add(row["device_id"])
        return dict(devices=len(devices), entities=sum(domains.values()), disabled=disabled,
                    automations=domains["automation"],
                    domains=dict(domains.most_common(20)), platforms=dict(platforms.most_common(20)))
    except PluginError:
        raise
    except TimeoutError:
        raise Problem("timeout") from None
    except Exception:
        raise Problem("registry") from None
