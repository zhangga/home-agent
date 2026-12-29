"""One family HA connection. Only local management can discover devices or operate HA."""

from pathlib import Path

from .. import PluginError
from . import client, managed

TOOLS = [{
    "name": "ha_status",
    "description": "仅检查 Home Assistant 连接和核心是否就绪。不能查询或控制设备。",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}]


def summary(config: dict) -> dict:
    mode = config.get("mode", "existing")
    return dict(mode=mode, url=client.origin(config["url"]) if config.get("url") else "",
                hasToken=bool(config.get("token")), port=config.get("port", 8123),
                image=managed.IMAGE, context=managed.CONTEXT)


def configure(directory: Path, current: dict, data: dict, *, forget: bool, authorized: bool) -> dict:
    if forget:
        return {k: v for k, v in current.items() if k != "token"}
    mode = data.get("mode")
    if mode == "managed":
        config = managed.select(current, data.get("port", 8123))
    elif mode == "existing":
        config = {"mode": mode, "url": client.origin(data.get("url"))}
    else:
        raise PluginError("请选择接入方式。")
    same = mode == current.get("mode") and config["url"] == current.get("url")
    if not same and authorized:
        raise PluginError("更换连接前请先撤销所有助手授权。")
    if "owner" in current:
        previous = managed.ManagedHA(directory, managed.select(current, current["port"]))
        if previous.volume.exists():
            # Keep the reference when switching away from an actual installation.
            # A busy port before the first start must not prevent connecting to existing HA.
            if mode == "existing":
                if config["url"] == managed.local_url(current["port"]):
                    raise PluginError("这个地址已留给专用容器，请选择本机托管。")
                config.update(owner=current["owner"], port=current["port"])
            if mode == "managed" and current["port"] != config["port"]:
                raise PluginError("专用容器已创建，请继续使用原端口。")
            if not same and current["mode"] == "managed" and previous.inspect()[0] not in ("absent", "exited", "created"):
                raise PluginError("请先单独停止专用容器，再切换连接。")
    token = data.get("token", "")
    if token != "":
        config["token"] = client.token_value(token)
    elif same and current.get("token"):
        config["token"] = current["token"]
    return config


def check_connection(manager, config: dict, session=None, *, authorize=None) -> None:
    if not config.get("url"):
        raise client.Problem("unconfigured")
    if not config.get("token"):
        raise client.Problem("no_token")
    if config["mode"] == "managed":
        if managed.ManagedHA(manager.directory, config).inspect()[0] != "running":
            raise PluginError("专用容器没有运行，请先启动并完成初始化。")
    elif config["mode"] != "existing":
        raise PluginError("接入方式无效。")
    client.check(config["url"], config["token"], authorize or (lambda: manager.require_current(config, session)))


def perform(manager, config: dict, action: str, data: dict) -> dict:
    if action in ("start", "stop", "restart", "inspect"):
        return managed.ManagedHA(manager.directory, config).operate(action, data.get("confirm", False))
    if action not in ("check", "discover"):
        raise PluginError("未知插件操作。")
    try:
        check_connection(manager, config)
        result = {"code": "ready", "message": "Home Assistant 已就绪。"}
        if action == "discover":
            manager.require_current(config)
            result["inventory"] = client.discover(config["url"], config["token"],
                                                  lambda: manager.require_current(config))
        return result
    except client.Problem as error:
        return {"code": error.code, "message": str(error)}


def call(manager, config: dict, name: str, session: tuple[str, str], arguments: dict) -> str:
    if name != "ha_status" or arguments:
        raise PluginError("未开放该工具或参数。")
    try:
        check_connection(manager, config, session)
    except PluginError:
        raise PluginError("Home Assistant 尚未就绪，请在本机管理页检查连接。") from None
    return "Home Assistant 已就绪。"
