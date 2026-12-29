"""Read the living-room Router without exposing the daemon's other state."""

import json
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .home_delivery import DEFAULT_OVSA_DIR


def read_ovsa_agents(ovsa_dir: Path) -> dict[str, dict]:
    cfg_file = ovsa_dir / "config.json"
    if not cfg_file.is_file():
        return {}
    data = json.loads(cfg_file.read_text(encoding="utf-8"))
    return {a["id"]: a for a in data.get("agents", []) if isinstance(a, dict) and a.get("id")}


def admin_agents(ovsa_dir: Path) -> dict[str, dict]:
    try:
        return read_ovsa_agents(ovsa_dir)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        # A missing or partially rewritten manifest must not break wake controls.
        return {}


def _read_ready(port: int) -> dict:
    # Use only the configured local port. Do not forward requests to proxies or redirects.
    conn = HTTPConnection("127.0.0.1", port, timeout=0.4)
    try:
        conn.request("GET", "/ready")
        response = conn.getresponse()
        if response.status != 200:
            return {}
        payload = json.loads(response.read(65536))
    except (OSError, HTTPException, ValueError, RecursionError):
        return {}
    finally:
        conn.close()
    if not isinstance(payload, dict):
        return {}
    return payload


def connector_ready(agent: dict, channel: str) -> bool:
    """Verify live connector state, never the presence of an instance in config."""
    port = agent.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        return False
    body = _read_ready(port)
    connectors = body.get("connectors")
    entry = connectors.get(channel) if isinstance(connectors, dict) else None
    return (body.get("status") in ("ready", "degraded") and isinstance(entry, dict)
            and entry.get("running") is True)


def _live_router(port: int) -> dict:
    payload = _read_ready(port)
    connectors = payload.get("connectors")
    if isinstance(connectors, dict) and "home-voice" not in connectors:
        return {}
    router = payload.get("router")
    return router if isinstance(router, dict) else {}


def _name(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def mike_router(agent: dict) -> dict[str, str]:
    port = agent.get("port")
    if isinstance(port, int) and 1024 <= port <= 65535:
        router = _live_router(port)
        if runtime := _name(router.get("runtime")):
            # The configured selector may be an alias, or even belong to another runtime.
            model = _name(router.get("resolvedModel")) or _name(router.get("model"))
            result = {"runtime": runtime, "model": model, "runtimeSource": "live"}
            if effort := _name(router.get("effort")):
                result["effort"] = effort
            return result

    runtime = _name(agent.get("primaryRuntime"))
    model = _name(agent.get("model"))
    return {"runtime": runtime, "model": model, "runtimeSource": "config" if runtime or model else "unknown"}


def current_mike_router(ovsa_dir: Path = DEFAULT_OVSA_DIR) -> dict[str, str]:
    return mike_router(admin_agents(ovsa_dir).get("homeagent", {}))
