"""Local plugin switches and per-instance MCP grants, independent of the voice service."""

from __future__ import annotations

import fcntl
import json
import re
import secrets
import sqlite3
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from ..mcp_config import atomic_write, change_entry, entry
from ..ovsa_status import admin_agents, mike_router
from . import CATALOG, PARENTS, PluginError, implementation

LAUNCHER = Path(__file__).resolve().parents[3] / "scripts" / "home-plugins.sh"
_INSTANCE = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}")
_CONFIG_ERRORS = (OSError, ValueError, TypeError, KeyError, RecursionError)


def _valid_grant(aid: str, grant: dict) -> bool:
    return bool(_INSTANCE.fullmatch(aid) and isinstance(grant, dict)
                and type(grant["active"]) is bool and type(grant["voice"]) is bool
                and re.fullmatch("[0-9a-f]{32}", grant["id"])
                and grant["runtime"] in ("codex", "agy")
                and Path(grant["workspace"]).is_absolute() and Path(grant["launcher"]).is_absolute())


def _workspace(ovsa: Path, aid: str, agent: dict) -> Path:
    raw = agent.get("workspace") or ovsa / "workspaces" / aid
    path = Path(raw).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("工作区必须使用独立的绝对路径。")
    return path.resolve()


def _voice(aid: str, agent: dict) -> bool:
    return aid == "homeagent" or agent.get("channel") == "home-voice"


def _runtime(aid: str, agent: dict) -> str:
    runtime = mike_router(agent)["runtime"] if _voice(aid, agent) else agent.get("primaryRuntime")
    if not runtime and isinstance(agent.get("model"), str):
        prefix, sep, _ = agent["model"].partition(":")
        runtime = prefix if sep else ""
    return runtime if runtime in ("agy", "codex") else ""


class PluginManager:
    def __init__(self, key: str, db: Path, ovsa_dir: Path):
        if key not in CATALOG:
            raise PluginError("未知插件。")
        self.key = key
        self.db = db.expanduser().resolve()
        self.ovsa = ovsa_dir.expanduser().resolve()
        self.directory = self.db.parent / "plugins" / key
        self.path = self.directory / "settings.json"
        self.parent = PluginManager(PARENTS[key], self.db, self.ovsa) if key in PARENTS else None

    @contextmanager
    def _edit(self, name: str = ".lock"):
        self.directory.mkdir(mode=0o700, exist_ok=True, parents=True)
        if self.directory.is_symlink():
            raise PluginError("插件目录不能是符号链接。")
        self.directory.chmod(0o700)
        with (self.directory / name).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PluginError("插件正在更新，请稍后重试。") from None
            yield self.read()

    def read(self) -> dict:
        try:
            if self.path.is_symlink() or self.directory.is_symlink():
                raise ValueError
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not (isinstance(raw, dict) and type(raw["enabled"]) is bool
                    and isinstance(raw["config"], dict) and isinstance(raw["grants"], dict)
                    and all(_valid_grant(aid, g) for aid, g in raw["grants"].items())):
                raise ValueError
            return raw
        except FileNotFoundError:
            return {"enabled": False, "config": {}, "grants": {}}
        except _CONFIG_ERRORS:
            raise PluginError("插件配置无法读取，已拒绝访问。请检查本机配置文件。") from None

    def _save(self, state: dict) -> None:
        atomic_write(self.path, json.dumps(state, indent=2, ensure_ascii=False) + "\n")

    def voice_allowed(self) -> bool:
        # Do not initialize a new household database, run migrations or assume missing means public.
        try:
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                return conn.execute("SELECT value FROM household_state WHERE key='guest_mode'").fetchone() == ("0",)
        except sqlite3.Error:
            return False

    def session_file(self, grant: dict) -> Path:
        return self.directory / (".session-" + grant["id"])

    def _connected(self, grant: dict) -> bool:
        # A stdio process holds a shared lock after the first authorized tool request.
        # The kernel releases it on exit, including crashes. No heartbeat or process scan.
        try:
            with self.session_file(grant).open("r+") as session:
                try:
                    fcntl.flock(session, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
        except OSError:
            pass
        return False

    def _spec(self, aid: str, grant: dict) -> dict:
        return {
            "command": grant["launcher"],
            "args": ["--db", str(self.db), "--ovsa-dir", str(self.ovsa),
                     self.key, "mcp", aid, grant["id"]],
        }

    def _targets(self) -> dict[str, dict]:
        targets = {}
        for aid, agent in admin_agents(self.ovsa).items():
            if not isinstance(aid, str) or not _INSTANCE.fullmatch(aid):
                continue
            try:
                label = agent.get("displayName")
                targets[aid] = dict(workspace=str(_workspace(self.ovsa, aid, agent)),
                                    runtime=_runtime(aid, agent), voice=_voice(aid, agent),
                                    label=label if isinstance(label, str) and label.strip() else aid)
            except _CONFIG_ERRORS:
                continue
        return targets

    @staticmethod
    def _unique(targets: dict, target: dict) -> bool:
        return sum(t["workspace"] == target["workspace"] for t in targets.values()) == 1

    def _matches(self, aid: str, grant: dict, targets: dict) -> bool:
        target = targets.get(aid)
        if not target or not self._unique(targets, target):
            return False
        if any(target[k] != grant[k] for k in ("workspace", "runtime", "voice")):
            return False
        return entry(Path(grant["workspace"]), grant["runtime"], self.key) == self._spec(aid, grant)

    def authorized(self, aid: str, grant_id: str) -> dict:
        """Check the current generation, instance and actual mount on every MCP call."""
        state = self.read()
        grant = state["grants"].get(aid)
        if (not state["enabled"] or not grant or not grant["active"]
                or grant.get("id") != grant_id or not self._matches(aid, grant, self._targets())):
            raise PluginError("本助手未获授权或挂载已失效。")
        if self.parent:
            implementation(self.key).require_access(self, state["config"], aid, grant["voice"])
        return state

    def require_current(self, config: dict, session: tuple[str, str] | None = None) -> None:
        """A slow Docker or network check may outlive a grant or a connection change."""
        state = self.read()
        if not state["enabled"] or state["config"] != config:
            raise PluginError("连接设置已更改，请重新检查。")
        if session:
            aid, grant_id = session
            grant = state["grants"].get(aid)
            if (not grant or not grant["active"] or grant["id"] != grant_id
                    or grant["voice"] and not self.voice_allowed()):
                raise PluginError("助手授权已失效或客厅查询已暂停。")
            if self.parent:
                implementation(self.key).require_access(self, config, aid, grant["voice"])

    def _grant(self, state: dict, aid: str) -> None:
        targets = self._targets()
        target = targets.get(aid)
        if not target or not target["runtime"] or not self._unique(targets, target):
            raise PluginError("请选择有独立工作区的 Codex 或 Antigravity 实例。")
        if self.parent:
            implementation(self.key).require_access(self, state["config"], aid, target["voice"])
        grants = state["grants"]
        if aid in grants:
            if grants[aid]["active"] and self._matches(aid, grants[aid], targets):
                return
            raise PluginError("请先移除原挂载，再重新授权。")
        grant = {k: target[k] for k in ("runtime", "workspace", "voice")}
        grant.update(id=secrets.token_hex(16), launcher=str(LAUNCHER), active=False)
        path = Path(grant["workspace"])
        try:
            if entry(path, grant["runtime"], self.key) is not None:
                raise ValueError
        except _CONFIG_ERRORS:
            raise PluginError("同名 MCP 已存在或配置无法读取，未覆盖。") from None
        # Record the pending mount first. A crash at either write cannot grant access.
        grants[aid] = grant
        self._save(state)
        try:
            change_entry(path, grant["runtime"], self.key, self._spec(aid, grant), remove=False)
        except _CONFIG_ERRORS:
            del grants[aid]
            self._save(state)
            raise PluginError("未能安全写入 MCP 配置，未授权。") from None
        grant["active"] = True
        self._save(state)

    def _revoke(self, state: dict, aids: list[str]) -> None:
        grants = state["grants"]
        if self.key == "home_car" and state["config"].get("climate") is not None:
            implementation(self.key).revoke_climate_instances(self, state["config"], aids)
        for aid in aids:
            grants[aid]["active"] = False
        self._save(state)  # revoke access even if cleanup fails or an old process is alive
        for aid in aids:
            grant = grants[aid]
            with suppress(OSError):
                self.session_file(grant).unlink(missing_ok=True)
            try:
                change_entry(Path(grant["workspace"]), grant["runtime"], self.key,
                             self._spec(aid, grant), remove=True)
            except _CONFIG_ERRORS:
                continue  # keep the inactive record for explicit cleanup/retry
            del grants[aid]
        self._save(state)

    def status(self) -> dict:
        state = self.read()
        enabled = state["enabled"]
        grants = state["grants"]
        targets = self._targets() if enabled else {}
        instances = []
        for aid in sorted(set(grants) | set(targets)):
            grant = grants.get(aid)
            target = targets.get(aid, {})
            try:
                mounted = bool(grant and self._matches(aid, grant, targets))
            except _CONFIG_ERRORS:
                mounted = False
            restriction = ""
            if self.parent and enabled and target:
                try:
                    implementation(self.key).require_access(self, state["config"], aid, target["voice"])
                except PluginError as error:
                    restriction = str(error)
            instances.append(dict(
                id=aid, name=target.get("label", aid), runtime=target.get("runtime", ""),
                supported=bool(not restriction and target.get("runtime") and self._unique(targets, target)),
                authorized=bool(grant and enabled and grant["active"]), mounted=mounted,
                connected=bool(mounted and grant["active"] and self._connected(grant)),
                blocked=bool(restriction or mounted and grant["voice"] and not self.voice_allowed()),
                restriction=restriction,
                cleanup=bool(grant and not grant["active"]),
            ))
            if self.key == "home_car" and grant and grant["active"] and mounted and not restriction:
                impl = implementation(self.key)
                instances[-1]["climateEligible"] = impl.eligible(self, state["config"], aid, grant)
                instances[-1]["climateAuthorized"] = impl.climate_authorized(self, state["config"], aid, grant)
        info = implementation(self.key).summary(state["config"]) if enabled or state["config"] else {}
        return dict(id=self.key, name=CATALOG[self.key], enabled=enabled, instances=instances,
                    background=False, settings=info)

    def perform(self, action: str, data: dict) -> dict:
        if self.parent:
            if action in ("configure", "forget", "start", "stop", "restart", "inspect"):
                raise PluginError("请在上级插件中管理连接与服务。")
            if action in ("enable", "grant"):
                # Parent -> child locking only for local changes. Reads from HA run outside both locks.
                with self.parent._edit():
                    implementation(self.key).connection(self)
                    return self._perform(action, data)
        # A long image pull serializes with configuration changes, never with revocation.
        if action in ("configure", "start", "restart", "stop"):
            with self._edit(".service.lock"):
                return self._perform(action, data)
        return self._perform(action, data)

    def _disable_dependents(self) -> None:
        for child, parent in PARENTS.items():
            if self.key != parent:
                continue
            manager = PluginManager(child, self.db, self.ovsa)
            if manager.path.exists():
                manager.perform("disable", {})

    def bind(self, previous: dict, connection: dict, binding: dict) -> dict:
        """Publish a verified binding only if both switches and the connection are still current."""
        if not self.parent:
            raise PluginError("当前插件不支持绑定。")
        with self.parent._edit(), self._edit() as state:
            self.parent.require_current(connection)
            self.require_current(previous)
            if state["config"] != binding and state["grants"]:
                raise PluginError("更换绑定前请先撤销此项能力的助手授权。")
            state["config"] = binding
            self._save(state)
        return self.status()

    def _perform(self, action: str, data: dict) -> dict:
        if action in ("enable", "disable", "grant", "revoke", "configure", "forget"):
            with self._edit() as state:
                grants = state["grants"]
                aid = data.get("instance")
                if action in ("grant", "revoke") and (not isinstance(aid, str) or not _INSTANCE.fullmatch(aid)):
                    raise PluginError("请选择有效的助手。")
                if action == "enable":
                    if not state["enabled"]:
                        self._disable_dependents()
                    state["enabled"] = True
                    self._save(state)
                elif action == "disable":
                    state["enabled"] = False
                    if self.parent:
                        state["config"] = {}
                    if self.key == "home_car":
                        with suppress(OSError):
                            (self.directory / "climate-pending.json").unlink(missing_ok=True)
                    self._revoke(state, list(grants))
                    self._disable_dependents()
                elif action == "revoke":
                    if aid in grants:
                        self._revoke(state, [aid])
                elif not state["enabled"]:
                    raise PluginError("请先启用插件。")
                elif action == "grant":
                    self._grant(state, aid)
                else:
                    updated = implementation(self.key).configure(
                        self.directory, state["config"], data, forget=action == "forget",
                        authorized=any(g["active"] for g in grants.values()),
                    )
                    if updated != state["config"]:
                        self._disable_dependents()
                    state["config"] = updated
                    self._save(state)
            return self.status()
        state = self.read()
        if not state["enabled"] and action not in ("inspect", "stop"):
            raise PluginError("请先启用插件。")
        return implementation(self.key).perform(self, state["config"], action, data)
