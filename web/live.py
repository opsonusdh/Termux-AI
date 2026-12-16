"""Small WebSocket broker for shared terminal/browser state.

HTTP remains the transport for actions and SSE remains the transport for one
reply stream.  This module only pushes snapshots when shared state changes;
its watcher performs local filesystem checks, never network polling.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from simple_websocket import ConnectionClosed


_LOGGER = logging.getLogger(__name__)


@dataclass(eq=False)
class _Client:
    socket: object
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    connected: bool = True

    def send(self, payload: dict) -> bool:
        if not self.connected:
            return False
        try:
            with self.send_lock:
                if self.connected:
                    self.socket.send(json.dumps(payload, ensure_ascii=False, default=str))
            return True
        except (ConnectionClosed, OSError, RuntimeError):
            self.connected = False
            return False


class LiveBroker:
    """Fan out revisioned snapshots and detect changes made by the terminal."""

    def __init__(
        self,
        snapshot: Callable[[], dict],
        fingerprint: Callable[[], object],
        *,
        watch_interval: float = 1.0,
    ) -> None:
        self._snapshot = snapshot
        self._fingerprint = fingerprint
        self._watch_interval = max(0.05, float(watch_interval))
        self._clients: set[_Client] = set()
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._watcher: threading.Thread | None = None
        self._revision = 0
        self._last_fingerprint: object = None
        self._dirty = False

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def notify(self) -> None:
        """Schedule a push after a web action; never block the action response."""
        with self._lock:
            self._revision += 1
            self._dirty = True
        self._wake.set()

    def publish(self, payload: dict) -> None:
        """Broadcast one turn event without replacing the live snapshot."""
        with self._lock:
            self._revision += 1
        self._broadcast(payload)

    def _message(self, kind: str = "snapshot") -> dict:
        payload = dict(self._snapshot())
        payload.update({"type": kind, "revision": self._revision})
        return payload

    def _broadcast(self, payload: dict) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            if not client.send(payload):
                self._discard(client)

    def _watch(self) -> None:
        while True:
            with self._lock:
                if not self._clients:
                    self._watcher = None
                    self._last_fingerprint = None
                    return
            self._wake.wait(self._watch_interval)
            self._wake.clear()
            with self._lock:
                dirty = self._dirty
                self._dirty = False
            try:
                current = self._fingerprint()
                changed = current != self._last_fingerprint
                self._last_fingerprint = current
                if dirty or changed:
                    self._broadcast(self._message())
            except Exception as exc:  # keep later filesystem changes observable
                _LOGGER.warning("Live-state refresh failed: %s", exc)
                with self._lock:
                    self._dirty = self._dirty or dirty
                self._wake.wait(2.0)

    def _ensure_watcher(self) -> None:
        with self._lock:
            if self._watcher is not None and self._watcher.is_alive():
                return
            self._watcher = threading.Thread(
                target=self._watch,
                name="orion-web-live-state",
                daemon=True,
            )
            self._watcher.start()

    def _discard(self, client: _Client) -> None:
        client.connected = False
        with self._lock:
            self._clients.discard(client)
        self._wake.set()

    def serve(self, socket: object) -> None:
        """Serve one authenticated socket until the peer or server closes it."""
        client = _Client(socket)
        with self._lock:
            self._clients.add(client)
        self._ensure_watcher()
        if not client.send(self._message("snapshot")):
            self._discard(client)
            return
        self._wake.set()
        last_ping = time.monotonic()
        received_count = 0
        window_started = last_ping
        try:
            while client.connected:
                try:
                    raw = socket.receive(timeout=0.5)
                except ConnectionClosed:
                    break
                now = time.monotonic()
                if raw is not None:
                    if len(raw) > 2048:
                        client.send({"type": "error", "error": "Live message is too large"})
                        break
                    received_count += 1
                    if now - window_started >= 60:
                        received_count = 1
                        window_started = now
                    elif received_count > 120:
                        break
                    try:
                        message = json.loads(raw) if isinstance(raw, str) else {}
                    except (TypeError, ValueError):
                        message = {}
                    if not isinstance(message, dict):
                        continue
                    kind = message.get("type")
                    if kind == "ping":
                        client.send({"type": "pong", "time": time.time()})
                    elif kind == "resync":
                        client.send(self._message("snapshot"))
                if now - last_ping >= 20:
                    if not client.send({"type": "ping", "time": time.time()}):
                        break
                    last_ping = now
        except (ConnectionClosed, OSError, RuntimeError):
            pass
        finally:
            self._discard(client)
            try:
                socket.close()
            except (ConnectionClosed, OSError, RuntimeError):
                pass
