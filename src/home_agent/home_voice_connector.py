"""Stock SuperAgent 0.6.0 external connector (`home-voice`) over protocol 0.2.

Spawned by the standard `ovsa` `homeagent` daemon. Listens on a local Unix
domain socket (`~/.home-agent/home-voice.sock`, mode 0600) so the Mac voice
pipeline (`asr_pipeline.py`) can connect, disconnect, or restart independently
without ever disrupting the SuperAgent daemon.

Supports:
- SuperAgent native `interim: true` replies on `message.reply` (for spoken
  transitions like "好，我查下天气...") followed by the final reply.
- Proactive `message.send` room announcements.
- Silent automatic living-room session resets (via stock SuperAgent `/new`) to
  prevent single-session input token bloat while preserving SQLite household
  facts and letting SuperAgent finalize/archive retired epochs to OpenViking.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

CHANNEL = "home-voice"
PROTOCOL_VERSION = "0.2"
DEFAULT_SOCKET_PATH = Path.home() / ".home-agent" / "home-voice.sock"
DEFAULT_OVSA_DIR = Path.home() / ".ov-superagent"
DEFAULT_TURN_TTL_S = 120.0

DEFAULT_RESET_HOUR = 4
DEFAULT_DAILY_IDLE_S = 180.0
DEFAULT_IDLE_RESET_S = 1800.0
DEFAULT_MAX_TURNS = 20
DEFAULT_MAX_TOKENS = 80_000
DEFAULT_HARD_MAX_TURNS = 40
DEFAULT_HARD_MAX_TOKENS = 150_000
DEFAULT_DAILY_TOKEN_FLOOR = 25_000
DEFAULT_CHECK_INTERVAL_S = 30.0
DEFAULT_STARTUP_GRACE_S = 15.0
DEFAULT_RETRY_COOLDOWN_S = 300.0
SILENT_RESET_TTL_S = 60.0

MANIFEST: dict[str, Any] = {
    "name": CHANNEL,
    "version": "2.2.0",
    "capabilities": ["events", "actions"],
    "actions": {
        "message.reply": {"content": ["markdown"], "interim": True},
        "message.send": {
            "content": ["markdown"],
            "interim": True,
            "conversations": {"p2p": {"interim": True}, "group": None},
        },
    },
}


def _core_db_path() -> Path | None:
    try:
        cfg = json.loads(os.environ.get("PERSONAL_AGENT_CONNECTOR_CONFIG", "{}"))
        if not isinstance(cfg, dict) or cfg.get("instance") != CHANNEL:
            return None
        data_dir = str(cfg.get("dataDir") or "").strip()
        if not data_dir:
            return None
        return Path(data_dir) / "superagent.sqlite3"
    except (TypeError, ValueError):
        return None


def _is_interim(payload: dict[str, Any], *, db_path: Path | None = None) -> bool:
    """Recover the delivery flag, never infer it from the words in an answer."""
    inp = payload["input"]
    for source in (inp, payload, payload.get("metadata")):
        if isinstance(source, dict) and isinstance(source.get("interim"), bool):
            return source["interim"]

    # SuperAgent 0.6 reserves the journal entry before invoking us, but only
    # forwards the delivery key. Read just this flag from the spawning instance.
    key = inp.get("idempotency_key")
    if not isinstance(key, str) or not key:
        return False
    path = db_path or _core_db_path()
    if path is None or not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
            row = db.execute("""
                SELECT json_type(j.detail_json, '$.interim')
                FROM outbox AS o JOIN cognition_journal AS j ON j.dedupe_key = 'outbox:' || o.id
                WHERE o.connector = ? AND o.action = ? AND o.idempotency_key = ?
            """, (CHANNEL, payload["name"], key)).fetchone()
        return row == ("true",)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        # An incompatible or unavailable journal must never hide a real answer.
        return False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def session_day_key(now: dt.datetime, reset_hour: int) -> str:
    """Logical living-room day key that rolls over at local `reset_hour:00`."""
    hour = max(0, min(23, int(reset_hour)))
    shifted = now - dt.timedelta(hours=hour)
    return shifted.date().isoformat()


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_local_now().tzinfo)
    return parsed


def discover_activity_url(ovsa_dir: Path = DEFAULT_OVSA_DIR, instance_id: str = "homeagent") -> str | None:
    """Discover the loopback `/api/activity` URL for `homeagent` from `~/.ov-superagent/config.json`."""
    env_url = (os.environ.get("HOME_VOICE_ACTIVITY_URL") or "").strip()
    if env_url:
        return None if env_url.lower() in ("0", "none", "off", "disabled") else env_url
    cfg_file = Path(ovsa_dir).expanduser() / "config.json"
    if not cfg_file.is_file():
        return None
    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        for agent in data.get("agents") or []:
            if isinstance(agent, dict) and agent.get("id") == instance_id:
                port = agent.get("port")
                if isinstance(port, int) and 1024 <= port <= 65535:
                    return f"http://127.0.0.1:{port}/api/activity"
    except (OSError, ValueError, TypeError):
        return None
    return None


def probe_activity(url: str, *, timeout: float = 1.5) -> dict[str, Any] | None:
    """Query local SuperAgent `/api/activity` for active turns, current epoch, and latest inputTokens."""
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, urllib.error.URLError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    service = payload.get("service") or {}
    active_turns = int(service.get("activeTurns") or 0)
    sessions = payload.get("sessions") or []
    current = next((s for s in sessions if isinstance(s, dict) and s.get("current")), None)
    if current is None and sessions and isinstance(sessions[-1], dict):
        current = sessions[-1]
    epoch = current.get("epoch") if isinstance(current, dict) else None
    start_ms = current.get("startMs") if isinstance(current, dict) else None

    latest_tokens: int | None = None
    session_turns = 0
    for item in payload.get("activities") or []:
        if not isinstance(item, dict) or item.get("kind") != "agent.turn_completed":
            continue
        created_ms = item.get("createdAtMs")
        if isinstance(start_ms, (int, float)) and isinstance(created_ms, (int, float)) and created_ms < start_ms:
            continue
        session_turns += 1
        if latest_tokens is None:
            meta = item.get("metadata") or {}
            raw_tokens = meta.get("inputTokens")
            if isinstance(raw_tokens, (int, float)) and raw_tokens >= 0:
                latest_tokens = int(raw_tokens)

    return {
        "active_turns": active_turns,
        "epoch": int(epoch) if isinstance(epoch, int) else None,
        "session_start_ms": int(start_ms) if isinstance(start_ms, (int, float)) else None,
        "input_tokens": latest_tokens,
        "session_turns": session_turns,
    }


@dataclass
class SessionResetPolicy:
    """Automatic living-room session rotation policy to prevent token bloat."""

    enabled: bool = True
    reset_hour: int = DEFAULT_RESET_HOUR
    daily_idle_s: float = DEFAULT_DAILY_IDLE_S
    idle_reset_s: float = DEFAULT_IDLE_RESET_S
    max_turns: int = DEFAULT_MAX_TURNS
    max_tokens: int = DEFAULT_MAX_TOKENS
    hard_max_turns: int = DEFAULT_HARD_MAX_TURNS
    hard_max_tokens: int = DEFAULT_HARD_MAX_TOKENS
    daily_token_floor: int = DEFAULT_DAILY_TOKEN_FLOOR
    check_interval_s: float = DEFAULT_CHECK_INTERVAL_S
    startup_grace_s: float = DEFAULT_STARTUP_GRACE_S
    retry_cooldown_s: float = DEFAULT_RETRY_COOLDOWN_S

    def to_summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "reset_hour": self.reset_hour,
            "daily_idle_s": int(self.daily_idle_s),
            "idle_reset_minutes": round(self.idle_reset_s / 60.0, 1),
            "max_turns": self.max_turns,
            "max_tokens": self.max_tokens,
            "hard_max_turns": self.hard_max_turns,
            "hard_max_tokens": self.hard_max_tokens,
        }


class VoiceConnectorBridge:
    """Bidirectional NDJSON bridge between SuperAgent stdio and the Unix voice socket."""

    def __init__(
        self,
        socket_path: Path,
        *,
        stdout=None,
        state_path: Path | None = None,
        reset_policy: SessionResetPolicy | None = None,
        activity_probe: Callable[[], dict[str, Any] | None] | None = None,
        now_fn: Callable[[], dt.datetime] = _local_now,
        monotonic_fn: Callable[[], float] = time.monotonic,
        respect_saved_auto_reset: bool = True,
        core_db_path: Path | None = None,
        decision_poll_interval_s: float = 0.15,
    ):
        self.socket_path = Path(socket_path).expanduser()
        self.state_path = Path(state_path).expanduser() if state_path else self.socket_path.with_name("home-voice-session.json")
        self.reset_policy = reset_policy or SessionResetPolicy()
        self._respect_saved_auto_reset = bool(respect_saved_auto_reset)
        self._activity_probe = activity_probe
        self._now = now_fn
        self._monotonic = monotonic_fn
        self._core_db_path_override = Path(core_db_path).expanduser() if core_db_path else None
        self._decision_poll_interval_s = max(0.02, float(decision_poll_interval_s))

        self._stdout = stdout or sys.stdout
        self._stdout_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._started = False
        self._started_mono = 0.0
        self._stopping = False
        self._stop_event = threading.Event()
        self._decision_wake = threading.Event()
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._maintenance_thread: threading.Thread | None = None
        self._decision_thread: threading.Thread | None = None
        self._clients: set[socket.socket] = set()
        # Active voice turns keyed by message_id: {id, event_id, conversation_id, expires, reply_seq, final_replied}
        self._turns: dict[str, dict[str, Any]] = {}
        self._active_turn_id: str | None = None
        self._cancelled_ids: set[str] = set()
        self._action_seq = 0
        # In-flight silent `/new` control commands keyed by synthetic message_id
        self._silent_resets: dict[str, dict[str, Any]] = {}
        self._last_voice_mono: float | None = None
        self._next_retry_mono = 0.0
        self._last_probe_mono = 0.0
        self._telemetry: dict[str, Any] = {}
        self._session_state = self._load_session_state()

    # ------------------------------------------------------------------
    # Persistent session state & telemetry
    # ------------------------------------------------------------------
    def _default_session_state(self) -> dict[str, Any]:
        return {
            "auto_reset_enabled": None,
            "session_day": session_day_key(self._now(), self.reset_policy.reset_hour),
            "turns_since_reset": 0,
            "last_activity_at": None,
            "last_reset_at": None,
            "last_reset_reason": None,
            "last_thread_id": None,
            "reset_count": 0,
            "last_seen_epoch": None,
        }

    def _load_session_state(self) -> dict[str, Any]:
        base = self._default_session_state()
        if not self.state_path.is_file():
            return base
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return base
        if not isinstance(raw, dict):
            return base
        merged = {**base, **{k: raw[k] for k in base if k in raw}}
        if not isinstance(merged.get("session_day"), str) or not merged["session_day"]:
            merged["session_day"] = base["session_day"]
        merged["turns_since_reset"] = max(0, int(merged.get("turns_since_reset") or 0))
        merged["reset_count"] = max(0, int(merged.get("reset_count") or 0))
        saved_enabled = merged.get("auto_reset_enabled")
        if self._respect_saved_auto_reset and isinstance(saved_enabled, bool):
            self.reset_policy.enabled = saved_enabled
        elif not isinstance(saved_enabled, bool):
            merged["auto_reset_enabled"] = None
        return merged

    def set_auto_reset(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable automatic living-room session resets at runtime and persist."""
        value = bool(enabled)
        with self._state_lock:
            self.reset_policy.enabled = value
            self._session_state["auto_reset_enabled"] = value
            self._save_session_state_locked()
            snap = self._session_snapshot_locked()
            started = self._started
        if value and started:
            self._ensure_maintenance_thread()
        self._broadcast_clients({"type": "session_updated", "session": snap})
        return snap

    def _save_session_state_locked(self) -> None:
        snapshot = dict(self._session_state)
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = self.state_path.with_name(f".{self.state_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _session_snapshot_locked(self) -> dict[str, Any]:
        st = self._session_state
        tel = self._telemetry
        turns = max(int(st.get("turns_since_reset") or 0), int(tel.get("session_turns") or 0))
        return {
            "auto_reset": self.reset_policy.to_summary(),
            "session_day": st.get("session_day"),
            "turns_since_reset": turns,
            "last_activity_at": st.get("last_activity_at"),
            "last_reset_at": st.get("last_reset_at"),
            "last_reset_reason": st.get("last_reset_reason"),
            "last_thread_id": st.get("last_thread_id"),
            "reset_count": int(st.get("reset_count") or 0),
            "current_epoch": tel.get("epoch") if tel.get("epoch") is not None else st.get("last_seen_epoch"),
            "last_input_tokens": tel.get("input_tokens"),
        }

    def session_snapshot(self, *, refresh_telemetry: bool = False) -> dict[str, Any]:
        if refresh_telemetry and self._activity_probe is not None:
            self._refresh_telemetry()
        with self._state_lock:
            return self._session_snapshot_locked()

    def _refresh_telemetry(self) -> dict[str, Any] | None:
        probe = self._activity_probe
        if probe is None:
            return None
        try:
            info = probe()
        except Exception:
            return None
        now_mono = self._monotonic()
        if not isinstance(info, dict):
            return None
        with self._state_lock:
            self._last_probe_mono = now_mono
            self._telemetry = dict(info)
            epoch = info.get("epoch")
            prev_epoch = self._session_state.get("last_seen_epoch")
            if isinstance(epoch, int):
                if isinstance(prev_epoch, int) and epoch > prev_epoch:
                    # External /new or restart rotated the epoch: align local counter.
                    self._session_state["turns_since_reset"] = int(info.get("session_turns") or 0)
                    self._session_state["last_seen_epoch"] = epoch
                    self._save_session_state_locked()
                elif prev_epoch is None:
                    self._session_state["last_seen_epoch"] = epoch
                    self._save_session_state_locked()
            return dict(info)

    def _idle_seconds_locked(self, now_dt: dt.datetime, now_mono: float) -> float:
        if self._last_voice_mono is not None:
            return max(0.0, now_mono - self._last_voice_mono)
        last_dt = _parse_iso(self._session_state.get("last_activity_at"))
        if last_dt is not None:
            return max(0.0, (now_dt - last_dt).total_seconds())
        if self._started_mono > 0:
            return max(0.0, now_mono - self._started_mono)
        return 0.0

    # ------------------------------------------------------------------
    # Transport helpers
    # ------------------------------------------------------------------
    def _emit_core(self, frame: dict[str, Any]) -> None:
        raw = json.dumps(frame, ensure_ascii=False) + "\n"
        with self._stdout_lock:
            self._stdout.write(raw)
            self._stdout.flush()

    def _broadcast_clients(self, frame: dict[str, Any]) -> None:
        payload = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._state_lock:
            targets = list(self._clients)
        dead: list[socket.socket] = []
        for conn in targets:
            try:
                conn.sendall(payload)
            except OSError:
                dead.append(conn)
        if dead:
            with self._state_lock:
                for conn in dead:
                    self._clients.discard(conn)
                    try:
                        conn.close()
                    except OSError:
                        pass

    def _ensure_maintenance_thread(self) -> None:
        with self._state_lock:
            if self._stopping:
                return
            if self._maintenance_thread is not None and self._maintenance_thread.is_alive():
                return
            self._maintenance_thread = threading.Thread(
                target=self._maintenance_loop,
                name="home-voice-reset",
                daemon=True,
            )
            self._maintenance_thread.start()

    def _ensure_decision_thread(self) -> None:
        with self._state_lock:
            if self._stopping:
                return
            if self._decision_thread is not None and self._decision_thread.is_alive():
                return
            self._decision_thread = threading.Thread(
                target=self._decision_watch_loop,
                name="home-voice-decisions",
                daemon=True,
            )
            self._decision_thread.start()

    def _decision_watch_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._state_lock:
                has_pending = any(not info.get("final_replied") for info in self._turns.values())
                if not has_pending:
                    self._decision_wake.clear()
            if not has_pending:
                self._decision_wake.wait()
                continue
            try:
                self.poll_silent_decisions()
            except Exception:
                pass
            self._stop_event.wait(self._decision_poll_interval_s)

    def poll_silent_decisions(self) -> list[str]:
        """Propagate SuperAgent `stay_silent` outcomes so voice turns close instead of timing out."""
        now = self._monotonic()
        with self._state_lock:
            self._prune_turns_locked(now)
            pending = [
                (tid, str(info.get("event_id") or f"voice-{tid}"), int(info.get("reply_seq") or 0))
                for tid, info in self._turns.items()
                if not info.get("final_replied")
            ]
        if not pending:
            return []
        db_path = self._core_db_path_override or _core_db_path()
        if db_path is None or not db_path.is_file():
            return []

        placeholders = ",".join("?" for _ in pending)
        params = [CHANNEL, *(ev_id for _, ev_id, _ in pending)]
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
                rows = db.execute(
                    f"SELECT event_id, outcome, covered_by FROM decisions "
                    f"WHERE connector_instance = ? AND event_id IN ({placeholders})",
                    params,
                ).fetchall()
        except (sqlite3.Error, OSError, ValueError):
            return []
        if not rows:
            return []

        by_event = {str(ev_id): (str(outcome or ""), covered_by) for ev_id, outcome, covered_by in rows}
        silenced: list[str] = []
        with self._state_lock:
            for tid, ev_id, _ in pending:
                info = self._turns.get(tid)
                if info is None or info.get("final_replied"):
                    continue
                record = by_event.get(ev_id)
                if record is None:
                    continue
                outcome, covered_by = record
                is_silent = outcome == "silent"
                is_covered_without_reply = (
                    outcome == "delivered"
                    and isinstance(covered_by, str)
                    and bool(covered_by)
                    and covered_by != ev_id
                    and int(info.get("reply_seq") or 0) == 0
                )
                if is_silent or is_covered_without_reply:
                    self._turns.pop(tid, None)
                    if self._active_turn_id == tid:
                        self._active_turn_id = None
                    silenced.append(tid)
        for tid in silenced:
            self._broadcast_clients({"type": "silent", "id": tid})
        return silenced

    def _maintenance_loop(self) -> None:
        interval = max(1.0, float(self.reset_policy.check_interval_s))
        if self._activity_probe is not None and not self._stop_event.wait(2.0):
            try:
                if self._refresh_telemetry() is not None:
                    self._broadcast_clients({"type": "session_updated", "session": self.session_snapshot()})
            except Exception:
                pass
        while not self._stop_event.wait(interval):
            try:
                self.maybe_auto_reset()
            except Exception:
                pass

    def start_socket_server(self) -> None:
        with self._state_lock:
            if self._server_sock is not None:
                return
            self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                self.socket_path.unlink()
            except FileNotFoundError:
                pass
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            srv.listen(8)
            srv.settimeout(0.5)
            self._server_sock = srv
            self._accept_thread = threading.Thread(target=self._accept_loop, name="home-voice-sock", daemon=True)
            self._accept_thread.start()

    def stop_socket_server(self) -> None:
        self._stop_event.set()
        self._decision_wake.set()
        with self._state_lock:
            self._stopping = True
            self._started = False
            srv, self._server_sock = self._server_sock, None
            clients = list(self._clients)
            self._clients.clear()
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        for conn in clients:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self.socket_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while True:
            with self._state_lock:
                if self._stopping or self._server_sock is None:
                    return
                srv = self._server_sock
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._state_lock:
                self._clients.add(conn)
                started = self._started
                session_snap = self._session_snapshot_locked()
            try:
                conn.sendall(
                    (json.dumps({"type": "ready", "started": started, "session": session_snap}, ensure_ascii=False) + "\n")
                    .encode("utf-8")
                )
            except OSError:
                pass
            t = threading.Thread(target=self._client_loop, args=(conn,), name="home-voice-client", daemon=True)
            t.start()

    def _client_loop(self, conn: socket.socket) -> None:
        try:
            with conn.makefile("r", encoding="utf-8", errors="replace") as reader:
                for raw in reader:
                    line = raw.strip()
                    if not line:
                        continue
                    self._handle_client_line(conn, line)
        except OSError:
            pass
        finally:
            with self._state_lock:
                self._clients.discard(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _send_one(self, conn: socket.socket, frame: dict[str, Any]) -> None:
        try:
            conn.sendall((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _prune_turns_locked(self, now: float) -> None:
        expired = [tid for tid, info in self._turns.items() if info["expires"] <= now]
        for tid in expired:
            self._turns.pop(tid, None)
            if self._active_turn_id == tid:
                self._active_turn_id = None
        stale_resets = [
            tid for tid, info in self._silent_resets.items()
            if now - info["created_mono"] >= SILENT_RESET_TTL_S
        ]
        for tid in stale_resets:
            self._silent_resets.pop(tid, None)

    # ------------------------------------------------------------------
    # Silent `/new` session reset (automatic & manual)
    # ------------------------------------------------------------------
    def _trigger_silent_reset(
        self,
        reason: str,
        *,
        req_id: str | None = None,
        client_conn: socket.socket | None = None,
        force: bool = False,
    ) -> tuple[bool, str]:
        now_dt = self._now()
        now_mono = self._monotonic()
        current_day = session_day_key(now_dt, self.reset_policy.reset_hour)
        with self._state_lock:
            self._prune_turns_locked(now_mono)
            if not self._started or self._stopping:
                return False, "not_started"
            if self._turns and not force:
                return False, "turn_in_progress"
            if self._silent_resets:
                return False, "reset_in_progress"
            turn_id = f"sys-reset-{secrets.token_hex(8)}"
            self._silent_resets[turn_id] = {
                "reason": reason,
                "req_id": req_id,
                "conn": client_conn,
                "created_mono": now_mono,
                "session_day": current_day,
            }

        self._emit_core({
            "protocol_version": PROTOCOL_VERSION,
            "type": "EVENT",
            "connector": CHANNEL,
            "instance": CHANNEL,
            "kind": "message.created",
            "id": f"voice-{turn_id}",
            "occurred_at": int(now_dt.timestamp() * 1000),
            "subject": {"type": "conversation", "id": "room"},
            "conversation": {"type": "p2p", "id": "room"},
            "actor": {"type": "user", "id": "room", "name": "系统维护"},
            "message": {"type": "text", "id": turn_id},
            "content": {"text": "/new"},
            "reply_route": {"action": "message.reply", "input": {"message_id": turn_id}},
        })
        return True, turn_id

    def maybe_auto_reset(self) -> str | None:
        """Evaluate daily & idle turn/token policies and emit silent `/new` when due."""
        policy = self.reset_policy
        if not policy.enabled:
            return None

        now_dt = self._now()
        now_mono = self._monotonic()
        current_day = session_day_key(now_dt, policy.reset_hour)

        with self._state_lock:
            self._prune_turns_locked(now_mono)
            if not self._started or self._stopping:
                return None
            if self._turns or self._silent_resets:
                return None
            if now_mono < self._next_retry_mono:
                return None
            if self._started_mono > 0 and (now_mono - self._started_mono) < policy.startup_grace_s:
                return None
            idle_s = self._idle_seconds_locked(now_dt, now_mono)
            stored_day = str(self._session_state.get("session_day") or current_day)
            stored_turns = int(self._session_state.get("turns_since_reset") or 0)
            need_probe = self._activity_probe is not None and (
                idle_s >= min(policy.daily_idle_s, policy.idle_reset_s)
                and (stored_turns > 0 or current_day > stored_day or (now_mono - self._last_probe_mono) >= 60.0)
            )

        telemetry: dict[str, Any] | None = None
        if need_probe:
            telemetry = self._refresh_telemetry()
            if telemetry and int(telemetry.get("active_turns") or 0) > 0:
                return None

        reason: str | None = None
        advance_empty_day = False
        with self._state_lock:
            self._prune_turns_locked(now_mono)
            if not self._started or self._stopping or self._turns or self._silent_resets:
                return None
            idle_s = self._idle_seconds_locked(now_dt, now_mono)
            stored_day = str(self._session_state.get("session_day") or current_day)
            tel = telemetry if telemetry is not None else self._telemetry
            turns = max(int(self._session_state.get("turns_since_reset") or 0), int(tel.get("session_turns") or 0))
            tokens = tel.get("input_tokens")
            if not isinstance(tokens, int):
                tokens = None

            # 1. Daily rollover at/after reset_hour (skip creating empty epochs if untouched)
            if current_day > stored_day and idle_s >= policy.daily_idle_s:
                has_context = turns > 0 or (tokens is not None and tokens >= policy.daily_token_floor)
                if has_context:
                    reason = "daily"
                else:
                    advance_empty_day = True

            # 2. Hard turn/token ceiling after a short quiet gap (never interrupts active turn)
            if reason is None and idle_s >= policy.daily_idle_s:
                if policy.hard_max_tokens > 0 and tokens is not None and tokens >= policy.hard_max_tokens:
                    reason = "hard_tokens"
                elif policy.hard_max_turns > 0 and turns >= policy.hard_max_turns:
                    reason = "hard_turns"

            # 3. Same-day idle threshold (e.g. 30 min quiet after >= 20 turns or >= 80k tokens)
            if reason is None and idle_s >= policy.idle_reset_s:
                if policy.max_tokens > 0 and tokens is not None and tokens >= policy.max_tokens:
                    reason = "idle_tokens"
                elif policy.max_turns > 0 and turns >= policy.max_turns:
                    reason = "idle_turns"

            if advance_empty_day and reason is None:
                self._session_state["session_day"] = current_day
                self._save_session_state_locked()
                return None

        if reason is None:
            return None
        ok, _ = self._trigger_silent_reset(reason)
        return reason if ok else None

    # ------------------------------------------------------------------
    # Client socket commands
    # ------------------------------------------------------------------
    def _handle_client_line(self, conn: socket.socket, line: str) -> None:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            self._send_one(conn, {"type": "rejected", "error": "invalid_json"})
            return
        if not isinstance(frame, dict):
            self._send_one(conn, {"type": "rejected", "error": "invalid_frame"})
            return

        ftype = frame.get("type")
        if ftype == "ping":
            with self._state_lock:
                started = self._started
                session_snap = self._session_snapshot_locked()
            self._send_one(conn, {"type": "pong", "started": started, "session": session_snap})
            return

        req_id = str(frame.get("id") or "").strip()
        if ftype == "session_status":
            snap = self.session_snapshot(refresh_telemetry=True)
            self._send_one(conn, {"type": "session_status", "id": req_id or None, "session": snap})
            return

        if ftype == "set_auto_reset":
            raw_enabled = frame.get("enabled")
            if type(raw_enabled) is not bool:
                self._send_one(conn, {
                    "type": "auto_reset_updated",
                    "id": req_id or None,
                    "ok": False,
                    "error": "invalid_enabled",
                    "session": self.session_snapshot(),
                })
                return
            snap = self.set_auto_reset(raw_enabled)
            self._send_one(conn, {
                "type": "auto_reset_updated",
                "id": req_id or None,
                "ok": True,
                "enabled": raw_enabled,
                "session": snap,
            })
            return

        if ftype == "reset_session":
            reason = str(frame.get("reason") or "manual").strip() or "manual"
            force = bool(frame.get("force", False))
            ok, detail = self._trigger_silent_reset(
                reason,
                req_id=req_id or None,
                client_conn=conn,
                force=force,
            )
            if not ok:
                self._send_one(conn, {
                    "type": "session_reset",
                    "id": req_id or None,
                    "ok": False,
                    "error": detail,
                    "session": self.session_snapshot(),
                })
            return

        turn_id = req_id
        if ftype == "cancel" and turn_id:
            with self._state_lock:
                self._cancelled_ids.add(turn_id)
                self._turns.pop(turn_id, None)
                if self._active_turn_id == turn_id:
                    self._active_turn_id = None
            self._send_one(conn, {"type": "cancelled", "id": turn_id})
            return

        if ftype != "ask":
            self._send_one(conn, {"type": "rejected", "id": turn_id or None, "error": "unknown_type"})
            return

        text = str(frame.get("text") or "").strip()
        if not turn_id or not text:
            self._send_one(conn, {"type": "rejected", "id": turn_id or None, "error": "missing_fields"})
            return

        now = self._monotonic()
        now_dt = self._now()
        with self._state_lock:
            if not self._started:
                self._send_one(conn, {"type": "rejected", "id": turn_id, "error": "not_started"})
                return
            self._prune_turns_locked(now)
            ttl = max(10.0, min(180.0, float(frame.get("ttl_s") or DEFAULT_TURN_TTL_S)))
            conv_id = str(frame.get("conversation_id") or "room").strip() or "room"
            speaker_name = str(frame.get("speaker_name") or "家人").strip() or "家人"
            speaker_role = str(frame.get("speaker_role") or "adult").strip() or "adult"
            guest_mode = bool(frame.get("guest_mode", False))
            self._cancelled_ids.discard(turn_id)
            self._turns[turn_id] = {
                "id": turn_id,
                "event_id": f"voice-{turn_id}",
                "conversation_id": conv_id,
                "expires": now + ttl,
                "reply_seq": 0,
                "final_replied": False,
            }
            self._active_turn_id = turn_id
            self._last_voice_mono = now
            self._session_state["turns_since_reset"] = int(self._session_state.get("turns_since_reset") or 0) + 1
            self._session_state["last_activity_at"] = now_dt.isoformat(timespec="seconds")
            if not self._session_state.get("session_day"):
                self._session_state["session_day"] = session_day_key(now_dt, self.reset_policy.reset_hour)
            self._save_session_state_locked()
            session_snap = self._session_snapshot_locked()
        self._ensure_decision_thread()
        self._decision_wake.set()

        role_zh = {"parent": "家长", "adult": "成人", "child": "儿童"}.get(speaker_role, speaker_role)
        tags = [f"说话人: {speaker_name}({role_zh})"]
        if guest_mode:
            tags.append("访客模式")
        enriched_text = f"[{' | '.join(tags)}] {text}"

        self._emit_core({
            "protocol_version": PROTOCOL_VERSION,
            "type": "EVENT",
            "connector": CHANNEL,
            "instance": CHANNEL,
            "kind": "message.created",
            "id": f"voice-{turn_id}",
            "occurred_at": int(now_dt.timestamp() * 1000),
            "subject": {"type": "conversation", "id": conv_id},
            "conversation": {"type": "p2p", "id": conv_id},
            "actor": {"type": "user", "id": "room", "name": speaker_name},
            "message": {"type": "text", "id": turn_id},
            "content": {"text": enriched_text},
            "reply_route": {"action": "message.reply", "input": {"message_id": turn_id}},
        })
        self._send_one(conn, {"type": "accepted", "id": turn_id, "session": session_snap})

    # ------------------------------------------------------------------
    # SuperAgent stdio protocol 0.2 request handler
    # ------------------------------------------------------------------
    def handle_core_request(self, request: dict[str, Any]) -> dict[str, Any]:
        req_id = request.get("id")
        if request.get("protocol_version") != PROTOCOL_VERSION or request.get("type") != "REQUEST":
            return {
                "protocol_version": PROTOCOL_VERSION,
                "type": "RESULT",
                "request_id": req_id,
                "ok": False,
                "error": "invalid request frame",
            }
        op = request.get("operation")
        payload = request.get("payload") or {}
        try:
            result = self._dispatch_core_op(op, payload)
            return {
                "protocol_version": PROTOCOL_VERSION,
                "type": "RESULT",
                "request_id": req_id,
                "ok": True,
                "result": result,
            }
        except Exception as exc:
            return {
                "protocol_version": PROTOCOL_VERSION,
                "type": "RESULT",
                "request_id": req_id,
                "ok": False,
                "error": str(exc) or "home-voice error",
            }

    def _dispatch_core_op(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        if op == "spec":
            return {"manifest": MANIFEST}
        if op == "check":
            self.start_socket_server()
            return {"owner": {"id": "room", "target": {"chat_id": "room"}}}
        if op == "start":
            self.start_socket_server()
            with self._state_lock:
                self._started = True
                self._started_mono = self._monotonic()
                session_snap = self._session_snapshot_locked()
            self._ensure_maintenance_thread()
            self._ensure_decision_thread()
            self._broadcast_clients({"type": "ready", "started": True, "session": session_snap})
            return {}
        if op == "pause":
            with self._state_lock:
                self._started = False
            return {}
        if op == "stop":
            self.stop_socket_server()
            return {}
        if op == "action":
            return self._handle_action(payload)
        raise ValueError(f"unsupported operation: {op}")

    def _complete_silent_reset(self, turn_id: str, meta: dict[str, Any], text: str) -> dict[str, Any]:
        ok = ("已开启新会话" in text) or ("已清除会话" in text)
        thread_id = ""
        if "已开启新会话：" in text:
            thread_id = text.split("已开启新会话：", 1)[1].strip().splitlines()[0].strip()

        now_dt = self._now()
        now_mono = self._monotonic()
        with self._state_lock:
            if ok:
                self._session_state["turns_since_reset"] = 0
                self._session_state["session_day"] = meta["session_day"]
                self._session_state["last_reset_at"] = now_dt.isoformat(timespec="seconds")
                self._session_state["last_reset_reason"] = meta["reason"]
                self._session_state["last_thread_id"] = thread_id or None
                self._session_state["reset_count"] = int(self._session_state.get("reset_count") or 0) + 1
                if isinstance(self._telemetry.get("epoch"), int):
                    next_epoch = self._telemetry["epoch"] + 1
                    self._telemetry["epoch"] = next_epoch
                    self._session_state["last_seen_epoch"] = next_epoch
                self._telemetry["input_tokens"] = None
                self._telemetry["session_turns"] = 0
                self._next_retry_mono = 0.0
                self._save_session_state_locked()
            else:
                self._next_retry_mono = now_mono + self.reset_policy.retry_cooldown_s
            session_snap = self._session_snapshot_locked()

        client_conn = meta.get("conn")
        if client_conn is not None:
            self._send_one(client_conn, {
                "type": "session_reset",
                "id": meta.get("req_id"),
                "ok": ok,
                "reason": meta.get("reason"),
                "thread_id": thread_id,
                "text": text,
                "session": session_snap,
            })
        if ok:
            self._broadcast_clients({"type": "session_updated", "session": session_snap})
        return {"message_id": f"silent-reset-{turn_id}", "silent": True}

    def _handle_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = payload.get("name")
        inp = payload.get("input") or {}
        content = inp.get("content") or {}
        text = str(content.get("text") or "").strip()
        if not text:
            raise ValueError("empty content text")

        now = self._monotonic()
        is_interim = (
            _is_interim(payload, db_path=self._core_db_path_override)
            if name in ("message.reply", "message.send")
            else False
        )
        silent_meta: dict[str, Any] | None = None
        silent_tid = ""
        with self._state_lock:
            self._prune_turns_locked(now)
            self._action_seq += 1
            msg_seq = self._action_seq

            if name == "message.reply":
                turn_id = str(inp.get("message_id") or "").strip()
                if turn_id in self._silent_resets:
                    silent_meta = self._silent_resets.pop(turn_id)
                    silent_tid = turn_id
                elif turn_id in self._cancelled_ids:
                    return {"message_id": f"dropped-{turn_id}-{msg_seq}", "dropped": True}
                else:
                    turn = self._turns.get(turn_id)
                    if turn is None:
                        # Late reply after expiry or reconnect: still acknowledge Core cleanly
                        return {"message_id": f"expired-{turn_id or msg_seq}", "dropped": True}
                    turn["reply_seq"] += 1
                    if not is_interim:
                        turn["final_replied"] = True
                    reply_seq = turn["reply_seq"]
                    # Keep turn alive so an interim reply can be followed by the final reply!
                    turn["expires"] = max(turn["expires"], now + 60.0)
                    self._last_voice_mono = now
                    frame = {"type": "reply", "id": turn_id, "seq": reply_seq, "text": text}
                    mid = f"spoken-{turn_id}-{reply_seq}"
            elif name == "message.send":
                chat_id = str(inp.get("chat_id") or "room").strip()
                # Drop SuperAgent's own operational restart/upgrade/reset notices so they don't speak aloud.
                if (
                    "已重启" in text
                    or "升级完成" in text
                    or "已就绪（" in text
                    or "已开启新会话" in text
                    or "restart" in str(inp.get("idempotency_key", "")).lower()
                ) and self._active_turn_id is None:
                    return {"message_id": f"ignored-op-{msg_seq}", "ignored": True}
                active = self._turns.get(self._active_turn_id) if self._active_turn_id else None
                if active is not None and active["conversation_id"] == chat_id:
                    active["reply_seq"] += 1
                    if not is_interim:
                        active["final_replied"] = True
                    self._last_voice_mono = now
                    frame = {"type": "reply", "id": active["id"], "seq": active["reply_seq"], "text": text}
                    mid = f"spoken-{active['id']}-{active['reply_seq']}"
                else:
                    frame = {"type": "announce", "chat_id": chat_id, "text": text}
                    mid = f"announce-{msg_seq}"
            else:
                raise ValueError(f"unsupported action: {name}")

        if silent_meta is not None:
            return self._complete_silent_reset(silent_tid, silent_meta, text)

        if is_interim:
            if frame["type"] == "announce":
                return {"message_id": f"dropped-{msg_seq}", "dropped": True}
            frame["interim"] = True
        self._broadcast_clients(frame)
        return {"message_id": mid}

    def serve_stdio(self, *, stdin=None) -> None:
        inp = stdin or sys.stdin
        try:
            for raw in inp:
                line = raw.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError:
                    continue
                reply = self.handle_core_request(req)
                self._emit_core(reply)
                if req.get("operation") == "stop":
                    return
        except KeyboardInterrupt:
            return
        finally:
            self.stop_socket_server()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SuperAgent external connector for Home Agent voice")
    parser.add_argument("--socket", default=os.environ.get("HOME_VOICE_SOCKET", str(DEFAULT_SOCKET_PATH)))
    parser.add_argument("--no-auto-reset", action="store_true", help="Disable automatic silent /new session resets")
    parser.add_argument("--reset-hour", type=int, default=_env_int("HOME_VOICE_RESET_HOUR", DEFAULT_RESET_HOUR))
    parser.add_argument("--idle-reset-minutes", type=float, default=_env_float("HOME_VOICE_IDLE_RESET_MIN", DEFAULT_IDLE_RESET_S / 60.0))
    parser.add_argument("--max-turns", type=int, default=_env_int("HOME_VOICE_MAX_TURNS", DEFAULT_MAX_TURNS))
    parser.add_argument("--max-tokens", type=int, default=_env_int("HOME_VOICE_MAX_TOKENS", DEFAULT_MAX_TOKENS))
    parser.add_argument("--hard-max-turns", type=int, default=_env_int("HOME_VOICE_HARD_MAX_TURNS", DEFAULT_HARD_MAX_TURNS))
    parser.add_argument("--hard-max-tokens", type=int, default=_env_int("HOME_VOICE_HARD_MAX_TOKENS", DEFAULT_HARD_MAX_TOKENS))
    parser.add_argument("--activity-url", default=None, help="Optional loopback SuperAgent /api/activity URL")
    args = parser.parse_args(argv)

    explicit_disable = args.no_auto_reset or not _env_bool("HOME_VOICE_AUTO_RESET", True)
    policy = SessionResetPolicy(
        enabled=not explicit_disable,
        reset_hour=max(0, min(23, args.reset_hour)),
        daily_idle_s=_env_float("HOME_VOICE_DAILY_IDLE_S", DEFAULT_DAILY_IDLE_S),
        idle_reset_s=max(60.0, args.idle_reset_minutes * 60.0),
        max_turns=max(0, args.max_turns),
        max_tokens=max(0, args.max_tokens),
        hard_max_turns=max(0, args.hard_max_turns),
        hard_max_tokens=max(0, args.hard_max_tokens),
    )
    activity_url = args.activity_url if args.activity_url is not None else discover_activity_url()
    probe = (lambda: probe_activity(activity_url)) if activity_url else None
    bridge = VoiceConnectorBridge(
        Path(args.socket),
        reset_policy=policy,
        activity_probe=probe,
        respect_saved_auto_reset=not explicit_disable,
    )
    bridge.serve_stdio()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
