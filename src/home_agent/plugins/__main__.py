"""Local CLI and per-instance stdio entry point. Never accept credentials via argv."""

import argparse
import getpass
import json
import os
import sys
from contextlib import closing
from pathlib import Path

from ..home_delivery import DEFAULT_OVSA_DIR
from ..home_store import DEFAULT_DB_PATH
from . import CATALOG, PluginError
from .manager import PluginManager


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="管理 Home Agent 可选插件")
    parser.add_argument("--db", type=Path, default=os.getenv("HOME_AGENT_DB", str(DEFAULT_DB_PATH)))
    parser.add_argument("--ovsa-dir", type=Path, default=os.getenv("HOME_AGENT_OVSA_DIR", str(DEFAULT_OVSA_DIR)))
    parser.add_argument("plugin", choices=CATALOG)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("status", "enable", "disable", "check", "discover", "inspect", "start", "forget"):
        commands.add_parser(action)
    for action in ("stop", "restart"):
        commands.add_parser(action).add_argument("--confirm", action="store_true", help="确认中断此实例的所有自动化")
    for action in ("grant", "revoke", "mcp"):
        command = commands.add_parser(action)
        command.add_argument("instance")
        if action == "mcp":
            command.add_argument("grant_id")
    bind = commands.add_parser("bind", help="绑定已发现的理想 i6")
    bind.add_argument("--vehicle", required=True, help="本机发现结果中的车辆标识")
    bind.add_argument("--control-disabled", action="store_true", required=True,
                      help="确认已在 HA 的理想集成中关闭车控")
    climate = commands.add_parser("enable-climate", help="单独授权指定助手控制已绑定 i6 的前排空调")
    climate.add_argument("instances", nargs="+", help="一个或多个已获查车授权的助手实例")
    climate.add_argument("--vehicle", required=True)
    climate.add_argument("--confirm", action="store_true", required=True, help="确认车辆、助手及独立控制权限")
    disable_climate = commands.add_parser("disable-climate", help="撤销空调控制并保留查车授权")
    disable_climate.add_argument("instance", nargs="?", help="仅撤销指定助手的空调控制；省略则全部撤销")
    settings = commands.add_parser("configure")
    target = settings.add_mutually_exclusive_group(required=True)
    target.add_argument("--url", help="已有 Home Assistant 的根地址")
    target.add_argument("--managed", action="store_true", help="使用项目专用容器")
    settings.add_argument("--port", type=int, default=8123, help="专用容器回环端口")
    for command in (settings, climate):
        secret = command.add_mutually_exclusive_group(required=command is climate)
        secret.add_argument("--token-stdin", action="store_true", help="从标准输入读取长期访问令牌")
        secret.add_argument("--prompt-token", action="store_true", help="隐藏输入长期访问令牌")
    args = parser.parse_args(argv)
    manager = PluginManager(args.plugin, args.db, args.ovsa_dir)
    if args.action == "mcp":
        from ..home_mcp import serve_stdio
        from .mcp import PluginService

        with closing(PluginService(manager, args.instance, args.grant_id)) as service:
            serve_stdio(service)
        return 0
    data = {}
    try:
        if args.action in ("enable-climate", "disable-climate") and args.plugin != "home_car":
            raise PluginError("空调授权仅适用于理想 i6。")
        if args.action in ("configure", "enable-climate"):
            if args.action == "enable-climate":
                data.update(instances=args.instances, vehicle=args.vehicle, confirm=args.confirm)
            elif args.plugin != "home_assistant":
                raise PluginError("连接与令牌只在 home_assistant 中配置。")
            else:
                data.update(mode="managed" if args.managed else "existing", port=args.port, url=args.url)
            if args.token_stdin or args.prompt_token:
                token = (sys.stdin.readline(4098).rstrip("\r\n") if args.token_stdin
                         else getpass.getpass("Home Assistant 长期访问令牌："))
                if not token:
                    raise PluginError("令牌不能为空。")
                data["token"] = token
        elif args.action == "disable-climate" and args.instance:
            data["instance"] = args.instance
        elif args.action == "bind":
            data.update(vehicle=args.vehicle, controlDisabled=args.control_disabled)
        elif args.action in ("grant", "revoke"):
            data["instance"] = args.instance
        elif args.action in ("restart", "stop"):
            data["confirm"] = args.confirm
        result = manager.status() if args.action == "status" else manager.perform(args.action, data)
    except PluginError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, EOFError):
        print("无法完成插件操作，请检查本机配置及文件权限。", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(result.get("code", "ready") != "ready"
               or any(i["cleanup"] for i in result.get("instances", [])))


if __name__ == "__main__":
    raise SystemExit(main())
