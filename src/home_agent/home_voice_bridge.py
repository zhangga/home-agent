"""Reconnecting Unix socket client talking to the `home-voice` SuperAgent connector."""

from __future__ import annotations

import json
import os
import queue
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .home_voice_connector import DEFAULT_SOCKET_PATH


@dataclass(frozen=True)
class VoiceReply:
    text: str
    interim: bool
    received_at: float = field(default_factory=time.monotonic)


class VoiceTurnStream:
    """Receives 1..N replies (e.g., interim transition + final answer) for one voice turn."""

    def __init__(self, turn_id: str, bridge: "HomeVoiceBridge"):
        self.turn_id = turn_id
        self._bridge = bridge
        self._queue: queue.Queue[VoiceReply | None] = queue.Queue()
        self.accepted = threading.Event()
        self.rejected_error: str | None = None
        self.silent = threading.Event()
        self.closed = threading.Event()

    def _push(self, frame: dict[str, Any] | None) -> None:
        if frame is None:
            self._queue.put(None)
        elif text := str(frame.get("text") or "").strip():
            self._queue.put(VoiceReply(text, frame.get("interim") is True))

    def next_reply(self, timeout: float, cancel: threading.Event | None = None) -> str | None:
        """Text-only interface for clients that want all replies."""
        chunk = self.next_chunk(timeout, cancel)
        return chunk.text if chunk else None

    def next_chunk(
        self, timeout: float, cancel: threading.Event | None = None, *, skip_interim: bool = False,
    ) -> VoiceReply | None:
        """Wait within one deadline, even when skipping multiple progress messages."""
        deadline = time.monotonic() + max(0.0, timeout)
        while not self.closed.is_set():
            if cancel is not None and cancel.is_set():
                return None
            remaining = deadline - time.monotonic()
            try:
                # Prefer an answer already queued at the transition boundary.
                item = self._queue.get(timeout=max(0.0, min(0.05, remaining)))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    return None
                continue
            if item is None:
                # A disconnect follows any answer queued while audio was playing.
                self.closed.set()
                return None
            if not (skip_interim and item.interim):
                return item
        return None

    def close(self) -> None:
        self.closed.set()
        self._bridge._release_turn(self.turn_id)


class HomeVoiceBridge:
    """Persistent reconnecting client inside the Mac voice service."""

    def __init__(
        self,
        socket_path: str | Path | None = None,
        *,
        on_announce: Callable[[str], None] | None = None,
    ):
        env_sock = os.environ.get("HOME_VOICE_SOCKET")
        self.socket_path = Path(socket_path or env_sock or DEFAULT_SOCKET_PATH).expanduser()
        self.on_announce = on_announce
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._connected = False
        self._ready = False
        self._connection_id = 0
        self._failed_probe: int | None = None
        self._stopping = threading.Event()
        self._turns: dict[str, VoiceTurnStream] = {}
        self._control_waiters: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._session_info: dict[str, Any] = {}
        self._thread: threading.Thread | None = None

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected and self._ready

    def cached_session(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._session_info)

    def playback_session(self) -> tuple[int, bool, int | None]:
        """A completed reply cannot be replayed across disconnects or session resets."""
        with self._lock:
            return self._connection_id, self._connected and self._ready, self._session_info.get("reset_count")

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stopping.clear()
            self._thread = threading.Thread(target=self._run, name="home-voice-bridge", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stopping.set()
        with self._lock:
            sock, self._sock = self._sock, None
            self._connected = False
            self._ready = False
            turns = list(self._turns.values())
            self._turns.clear()
            waiters = list(self._control_waiters.values())
            self._control_waiters.clear()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for t in turns:
            t.closed.set()
            t._push(None)
        for ev, box in waiters:
            box.setdefault("ok", False)
            box.setdefault("error", "closed")
            ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stopping.is_set():
            sock: socket.socket | None = None
            try:
                if not self.socket_path.exists():
                    self._stopping.wait(0.5)
                    continue
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(str(self.socket_path))
                with self._lock:
                    self._sock = sock
                    self._connected = True
                    self._connection_id += 1
                with sock.makefile("r", encoding="utf-8", errors="replace") as reader:
                    for raw in reader:
                        if self._stopping.is_set():
                            break
                        line = raw.strip()
                        if not line:
                            continue
                        self._handle_line(line)
            except OSError:
                pass
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                    self._connected = False
                    self._ready = False
                    active_turns = list(self._turns.values())
                    waiters = list(self._control_waiters.values())
                    self._control_waiters.clear()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                for t in active_turns:
                    t._push(None)
                for ev, box in waiters:
                    box.setdefault("ok", False)
                    box.setdefault("error", "disconnected")
                    ev.set()
                if not self._stopping.is_set():
                    self._stopping.wait(0.5)

    def _send(self, frame: dict[str, Any]) -> bool:
        payload = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            sock = self._sock
        if sock is None:
            return False
        try:
            sock.sendall(payload)
            return True
        except OSError:
            return False

    def _handle_line(self, line: str) -> None:
        try:
            frame = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(frame, dict):
            return
        ftype = frame.get("type")
        if ftype in ("ready", "pong"):
            with self._lock:
                self._ready = bool(frame.get("started", True))
                if isinstance(frame.get("session"), dict):
                    self._session_info = dict(frame["session"])
            return
        if ftype == "session_updated":
            if isinstance(frame.get("session"), dict):
                with self._lock:
                    self._session_info = dict(frame["session"])
            return
        if ftype in ("session_status", "session_reset", "auto_reset_updated"):
            if isinstance(frame.get("session"), dict):
                with self._lock:
                    self._session_info = dict(frame["session"])
            cid = str(frame.get("id") or "")
            with self._lock:
                waiter = self._control_waiters.pop(cid, None)
            if waiter is not None:
                ev, box = waiter
                box.update(frame)
                ev.set()
            return
        if ftype == "announce":
            text = str(frame.get("text") or "").strip()
            if text and self.on_announce:
                try:
                    self.on_announce(text)
                except Exception:
                    pass
            return

        tid = str(frame.get("id") or "")
        with self._lock:
            if isinstance(frame.get("session"), dict):
                self._session_info = dict(frame["session"])
            turn = self._turns.get(tid)
        if turn is None:
            return
        if ftype == "accepted":
            turn.accepted.set()
        elif ftype == "rejected":
            turn.rejected_error = str(frame.get("error") or "rejected")
            turn.closed.set()
            turn._push(None)
        elif ftype == "cancelled":
            turn.closed.set()
            turn._push(None)
        elif ftype == "silent":
            turn.silent.set()
            turn.closed.set()
            turn._push(None)
        elif ftype == "reply":
            turn._push(frame)

    def _release_turn(self, turn_id: str) -> None:
        with self._lock:
            self._turns.pop(turn_id, None)

    def ask(
        self,
        text: str,
        *,
        conversation_id: str = "room",
        speaker_id: str = "family",
        speaker_name: str = "家人",
        speaker_role: str = "adult",
        guest_mode: bool = False,
        ttl_s: float = 120.0,
    ) -> VoiceTurnStream | None:
        """Submit a spoken utterance to standard `homeagent` and return a streaming turn handle."""
        turn_id = secrets.token_hex(12)
        turn = VoiceTurnStream(turn_id, self)
        with self._lock:
            if not (self._connected and self._ready):
                return None
            self._turns[turn_id] = turn
        sent = self._send({
            "type": "ask",
            "id": turn_id,
            "conversation_id": conversation_id,
            "text": text,
            "speaker_id": speaker_id,
            "speaker_name": speaker_name,
            "speaker_role": speaker_role,
            "guest_mode": guest_mode,
            "ttl_s": ttl_s,
        })
        if not sent:
            self._release_turn(turn_id)
            return None
        return turn

    def cancel(self, turn_id: str) -> None:
        with self._lock:
            turn = self._turns.pop(turn_id, None)
        if turn is not None:
            turn.closed.set()
            turn._push(None)
        self._send({"type": "cancel", "id": turn_id})

    def _request_session(self, timeout: float) -> dict[str, Any] | None:
        req_id = f"stat-{secrets.token_hex(6)}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if not (self._connected and self._ready):
                return None
            self._control_waiters[req_id] = (ev, box)
        if not self._send({"type": "session_status", "id": req_id}) or not ev.wait(timeout=max(0.1, timeout)):
            with self._lock:
                self._control_waiters.pop(req_id, None)
            return None
        session = box.get("session")
        return dict(session) if isinstance(session, dict) else None

    def get_session_status(self, *, timeout: float = 2.0) -> dict[str, Any]:
        """Request fresh session stats (including SuperAgent inputTokens/epoch) from the connector."""
        session = self._request_session(timeout)
        return session if session is not None else self.cached_session()

    def probe(self, *, timeout: float = .6) -> bool:
        """A cached session must never count as proof that a connection is alive."""
        with self._lock:
            generation = self._connection_id
        fresh = self._request_session(timeout) is not None
        with self._lock:
            if generation != self._connection_id:
                return False
            self._failed_probe = None if fresh else generation
            return fresh and self._connected and self._ready

    def recover(self) -> bool:
        """Wake the existing reconnect loop, without tearing down a new or busy socket."""
        with self._lock:
            if self._stopping.is_set():
                return False
            if self._thread and self._thread.is_alive():
                if (self._failed_probe != self._connection_id or self._sock is None
                        or self._turns or self._control_waiters):
                    return False
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                    return True
                except OSError:
                    return False
        self.start()
        return True

    def reset_session(
        self,
        reason: str = "manual",
        *,
        force: bool = False,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Trigger a silent `/new` session reset on `homeagent` without speaking aloud."""
        req_id = f"rst-{secrets.token_hex(6)}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if not (self._connected and self._ready):
                return {"ok": False, "error": "not_connected", "session": dict(self._session_info)}
            self._control_waiters[req_id] = (ev, box)
        if not self._send({"type": "reset_session", "id": req_id, "reason": reason, "force": force}):
            with self._lock:
                self._control_waiters.pop(req_id, None)
            return {"ok": False, "error": "send_failed", "session": self.cached_session()}
        if not ev.wait(timeout=max(0.5, timeout)):
            with self._lock:
                self._control_waiters.pop(req_id, None)
            return {"ok": False, "error": "timeout", "session": self.cached_session()}
        return box

    def set_auto_reset(self, enabled: bool, *, timeout: float = 5.0) -> dict[str, Any]:
        """Toggle automatic silent session resets on the `home-voice` connector."""
        req_id = f"cfg-{secrets.token_hex(6)}"
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._lock:
            if not (self._connected and self._ready):
                return {"ok": False, "error": "not_connected", "session": dict(self._session_info)}
            self._control_waiters[req_id] = (ev, box)
        if not self._send({"type": "set_auto_reset", "id": req_id, "enabled": bool(enabled)}):
            with self._lock:
                self._control_waiters.pop(req_id, None)
            return {"ok": False, "error": "send_failed", "session": self.cached_session()}
        if not ev.wait(timeout=max(0.5, timeout)):
            with self._lock:
                self._control_waiters.pop(req_id, None)
            return {"ok": False, "error": "timeout", "session": self.cached_session()}
        return box
