"""Restricted stdio surface. Operations such as provisioning never reach the model."""

import fcntl

from . import PluginError, implementation
from .manager import PluginManager


class PluginService:
    server_version = "1.0"

    def __init__(self, manager: PluginManager, instance: str, grant_id: str, *, confirm_climate=None):
        self.manager = manager
        self.instance = instance
        self.grant_id = grant_id
        self.server_name = manager.key
        self.session = None
        self.confirm_climate = confirm_climate

    @property
    def instructions(self) -> str:
        if self.server_name == "home_car":
            try:
                state = self.manager.authorized(self.instance, self.grant_id)
                if any(tool["name"] == "car_climate" for tool in self._tools(state["config"])):
                    from .car_climate import INSTRUCTIONS
                    return INSTRUCTIONS
            except Exception:
                pass
        return "仅提供已获本机授权的查询。不能控制设备、修改配置或管理服务。"

    def close(self):
        if self.session:
            self.session.close()
            self.session = None

    def _config(self) -> dict:
        state = self.manager.authorized(self.instance, self.grant_id)
        grant = state["grants"][self.instance]
        if grant["voice"] and not self.manager.voice_allowed():
            raise PluginError("客厅处于访客模式或无法确认当前状态。")
        if not self.session:
            self.session = self.manager.session_file(grant).open("a")
            fcntl.flock(self.session, fcntl.LOCK_SH)
        return state["config"]

    def _tools(self, config: dict) -> list[dict]:
        plugin = implementation(self.server_name)
        if self.server_name == "home_car":
            tools = plugin.tools(self.manager, config, (self.instance, self.grant_id))
            if self.confirm_climate is None:
                return [tool for tool in tools if tool["name"] != "car_climate"]
            return tools
        return plugin.TOOLS

    def list_tools(self) -> list[dict]:
        try:
            return self._tools(self._config())
        except Exception:
            return []

    def call_tool(self, name: str, arguments: dict | None = None) -> str:
        try:
            config = self._config()
            plugin = implementation(self.server_name)
            if (name not in {tool["name"] for tool in self._tools(config)}
                    or (arguments is not None and not isinstance(arguments, dict))):
                raise PluginError("未开放该工具或参数。")
            args = (self.manager, config, name, (self.instance, self.grant_id), arguments or {})
            if self.server_name == "home_car":
                return plugin.call(*args, confirm=self.confirm_climate)
            return plugin.call(*args)
        except PluginError:
            raise
        except Exception:
            raise PluginError("插件暂不可用，请在本机管理页检查。") from None
