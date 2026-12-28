"""One short-lived phone login. Only the loopback UI can start the Wi-Fi listener."""

from __future__ import annotations

import math
import re
import secrets
import threading
import time
from contextlib import contextmanager

from .wifi_tls import WifiNetwork, discover_wifi, ensure_certificate

PAIR_SECONDS = 300
SESSION_SECONDS = 7200
TAB_TIMEOUT = 10
MAX_ATTEMPTS = 5
NETWORK_CHECK_SECONDS = 5
PORT = 8766
COOKIE = "__Host-home-agent"


class Pairing:
    """A fresh instance for each invitation. Never persist credentials or tab IDs."""

    def __init__(self, runtime, network: WifiNetwork, fingerprint: str, *, clock=time.monotonic):
        self.runtime = runtime
        self.network = network
        self.fingerprint = fingerprint
        self.clock = clock
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.deadline = clock() + PAIR_SECONDS
        self.token = secrets.token_urlsafe(32)
        self.code = f"{secrets.randbelow(1_000_000):06d}"
        self.attempts = 0
        self.cookie = None
        self.tabs: dict[str, float] = {}
        self.error = ""

    def revoke(self, error=""):
        with self.lock:
            if self.closed.is_set():
                return
            self.error = error
            self.cookie = self.code = self.token = None
            self.closed.set()
            for tab in self.tabs:
                self.runtime.disconnect(tab)
            self.tabs.clear()

    def expire(self):
        with self.lock:
            now = self.clock()
            if now >= self.deadline:
                self.revoke("手机访问已到期，请重新配对。")
            for tab, last in list(self.tabs.items()):
                if now - last >= TAB_TIMEOUT:
                    self.runtime.disconnect(tab)
                    del self.tabs[tab]

    def status(self):
        with self.lock:
            self.expire()
            if self.closed.is_set():
                return {"status": "off", "error": self.error}
            result = {"status": "paired" if self.cookie else "pairing",
                      "remaining": math.ceil(self.deadline - self.clock()), "fingerprint": self.fingerprint}
            if not self.cookie:
                result.update(code=self.code, token=self.token)
            return result

    def pair(self, supplied):
        with self.lock:
            self.expire()
            if self.closed.is_set() or self.cookie is not None:
                return None
            if (not isinstance(supplied, str) or not supplied.isascii() or
                    not (secrets.compare_digest(supplied, self.code) or secrets.compare_digest(supplied, self.token))):
                self.attempts += 1
                if self.attempts >= MAX_ATTEMPTS:
                    self.revoke("配对错误次数过多，手机访问已关闭。请重新开启。")
                return None
            self.cookie = secrets.token_urlsafe(32)
            self.code = self.token = None
            self.deadline = self.clock() + SESSION_SECONDS
            return self.cookie

    @contextmanager
    def authorized(self, cookie, tab):
        # Serialize a command and its snapshot with logout, timeout and local revocation.
        with self.lock:
            self.expire()
            if (not self.cookie or not cookie or not cookie.isascii() or
                    not secrets.compare_digest(self.cookie, cookie) or not isinstance(tab, str)
                    or not re.fullmatch(r"[a-f0-9]{32}", tab)):
                yield None
                return
            client = "phone-" + tab
            if client not in self.tabs and len(self.tabs) >= 12:
                yield None
                return
            self.tabs[client] = self.clock()
            yield client


class PhoneAccess:
    """The separate HTTPS server is bound only while an invitation or login is valid."""

    def __init__(self, runtime, serve, *, discover=discover_wifi, port=PORT):
        self.runtime = runtime
        self.serve = serve
        self.discover = discover
        self.port = port
        self.lock = threading.RLock()
        self.session = self.server = None
        self.error = ""

    @property
    def indicator(self):
        session = self.session
        if not session or session.closed.is_set():
            return "off"
        return "paired" if session.cookie else "pairing"

    def status(self):
        with self.lock:
            if self.session is None:
                return {"status": "off", "error": self.error}
            result = self.session.status()
            if result["status"] != "off":
                result["url"] = f"https://{self.session.network.address}:{self.server.port}/"
            return result

    def start(self):
        with self.lock:
            if self.session is not None:
                if not self.session.closed.is_set():
                    return self.status()
                self.stop()
            self.error = ""
            try:
                network = self.discover()
                cert = ensure_certificate(network.address)
                session = Pairing(self.runtime, network, cert.fingerprint)
                self.server = self.serve(session, cert, self.port)
            except RuntimeError as exc:
                self.error = str(exc)
            except (ValueError, OSError):
                self.error = "无法开启手机访问，请检查 Wi-Fi、证书目录和管理端口。"
            else:
                self.session = session
                threading.Thread(target=self._watch, args=(session,), name="admin-wifi", daemon=True).start()
            return self.status()

    def _watch(self, session):
        next_check = time.monotonic() + NETWORK_CHECK_SECONDS
        try:
            while not session.closed.wait(.5):
                session.expire()
                if time.monotonic() >= next_check:
                    if self.discover() != session.network:
                        break
                    next_check = time.monotonic() + NETWORK_CHECK_SECONDS
        except (OSError, RuntimeError):
            pass
        finally:
            session.revoke("Wi-Fi 连接已改变，请检查家庭网络后重新配对。")
            with self.lock:
                if session is self.session:
                    self.stop()

    def stop(self):
        with self.lock:
            if self.session:
                self.session.revoke()
                self.error = self.session.error
                self.server.stop()
                self.session = self.server = None
            return self.status()
