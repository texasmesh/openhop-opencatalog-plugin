"""Client for openHop's plugin-manager socket (newline-delimited JSON over AF_UNIX)."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import threading
from pathlib import Path
from typing import Any

from .errors import ManagerError

IPC_TIMEOUT_S = 30.0
IPC_INSTALL_TIMEOUT_S = 900.0
# openHop may rebuild a plugin's venv before starting it (pip, up to 300 s).
IPC_LIFECYCLE_TIMEOUT_S = 450.0  # openHop venv rebuild: venv 120 s + pip 300 s (runtime.py:26-27)
_LIFECYCLE_OPS = frozenset({"enable", "restart", "uninstall"})
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
_LONG_OPS = frozenset({"install", "update", "catalogue_install"})
_MAX_ERROR_CHARS = 300


_MAX_SOCKET_PATH_CHARS = 92


def manager_socket(data_dir: Path) -> Path:
    """Where openHop's plugin manager listens.

    - $OPENHOP_PLUGIN_SOCKET, when set, wins (used as given).
    - Else <state>/plugin-manager.sock, where <state> is <data_dir resolved>.parents[2]
      (a plugin's data dir is <state>/plugins/<id>/data).
    - When that path is longer than 92 characters, openHop binds
      <tempfile.gettempdir()>/openhop-plugin-<sha256(path)[:16]>.sock instead
      (openHop 1.1.5 storage.py resolve_plugin_socket_path). Plugins inherit openHop's
      environment, so gettempdir() (TMPDIR, normally /tmp) matches the manager's.
    """
    env = os.environ.get("OPENHOP_PLUGIN_SOCKET")
    if env:
        return Path(env)
    candidate = Path(data_dir).resolve().parents[2] / "plugin-manager.sock"
    if len(str(candidate)) <= _MAX_SOCKET_PATH_CHARS:
        return candidate
    digest = hashlib.sha256(candidate.as_posix().encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"openhop-plugin-{digest}.sock"


def op_timeout(op: str) -> float:
    """Seconds to wait for an answer: enable/restart/uninstall IPC_LIFECYCLE_TIMEOUT_S,
    everything else IPC_TIMEOUT_S (install switches to IPC_INSTALL_TIMEOUT_S once
    openHop says it is processing)."""
    return IPC_LIFECYCLE_TIMEOUT_S if op in _LIFECYCLE_OPS else IPC_TIMEOUT_S


class PluginManager:
    """Blocking; call from a thread. Every method raises ManagerError on failure."""

    def __init__(self, socket_path: Path):
        self.socket_path = Path(socket_path)
        self._lock = threading.Lock()
        self._next_id = 0

    def _new_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def available(self) -> bool:
        """True when the socket path exists."""
        return self.socket_path.exists()

    def call(self, op: str, **params: Any) -> Any:
        """Send {"id": n, "op": op, **params} + "\\n" and return resp["result"].

        For op in {"install", "update", "catalogue_install"} add "completion_protocol": 1;
        while a response line has "processing": true, keep reading with the
        IPC_INSTALL_TIMEOUT_S timeout. Before that, each read waits op_timeout(op).
        resp["ok"] false → ManagerError(resp["error"]).
        Lines may arrive split across recv() calls; responses are capped at 8 MiB.
        """
        req = {"id": self._new_id(), "op": op, **params}
        if op in _LONG_OPS:
            req["completion_protocol"] = 1
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(op_timeout(op))
            try:
                sock.connect(str(self.socket_path))
            except OSError as exc:
                # O1: no socket path in the message.
                raise ManagerError("openHop's plugin manager is not reachable (%s)"
                                   % _reason(exc)) from None
            try:
                sock.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode())
                return self._read_result(sock, op)
            except ManagerError:
                raise
            except socket.timeout:
                raise ManagerError("the plugin manager did not answer in time") from None
            except OSError as exc:
                raise ManagerError("talking to the plugin manager: %s" % _reason(exc)) from None
        finally:
            sock.close()

    @staticmethod
    def _read_result(sock: socket.socket, op: str) -> Any:
        buf = b""
        total = 0
        while True:
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    raise ManagerError("the plugin manager closed the connection")
                total += len(chunk)
                if total > MAX_RESPONSE_BYTES:
                    raise ManagerError("the plugin manager's answer is too large")
                buf += chunk
            line, buf = buf.split(b"\n", 1)
            try:
                resp = json.loads(line)
            except ValueError:
                raise ManagerError("unreadable answer from the plugin manager") from None
            if not isinstance(resp, dict):
                raise ManagerError("unexpected answer from the plugin manager")
            if not resp.get("ok"):
                raise ManagerError(_server_error(resp.get("error"), op))
            if resp.get("processing") is True:
                sock.settimeout(IPC_INSTALL_TIMEOUT_S)
                continue
            return resp.get("result")

    def list(self) -> list[dict[str, Any]]:
        """op "list". openHop answers {"plugins": [...]} (ipc.py _op_list); a bare list is
        accepted too. Each item has at least id, name, version, enabled, state, source,
        repository (openHop runtime.status_dict). Any other shape → ManagerError."""
        result = self.call("list")
        if isinstance(result, dict):
            result = result.get("plugins")
        if not isinstance(result, list):
            raise ManagerError("unexpected plugin list from the plugin manager")
        return result

    def status(self, plugin_id: str) -> dict[str, Any]:
        return self.call("status", plugin_id=plugin_id)

    def install(self, wheel_path: Path) -> dict[str, Any]:
        return self.call("install", wheel_path=str(wheel_path))

    def enable(self, plugin_id: str) -> dict[str, Any]:
        return self.call("enable", plugin_id=plugin_id)

    def disable(self, plugin_id: str) -> dict[str, Any]:
        return self.call("disable", plugin_id=plugin_id)

    def restart(self, plugin_id: str) -> dict[str, Any]:
        return self.call("restart", plugin_id=plugin_id)

    def uninstall(self, plugin_id: str, *, delete_data: bool = False) -> dict[str, Any]:
        return self.call("uninstall", plugin_id=plugin_id, delete_data=bool(delete_data))


def _reason(exc: OSError) -> str:
    """The strerror alone: an OSError's str() can carry paths."""
    if isinstance(exc, socket.timeout):
        return "timed out"
    return exc.strerror or type(exc).__name__


_PIP_PREFIXES = ("install failed", "pip install failed")
# openHop's fixed 503 texts (ipc.py); passed through although one has a "/".
_BUSY_ERRORS = frozenset({"plugin download/install busy; retry later",
                          "plugin IPC busy; retry later"})


def _server_error(error: Any, op: str) -> str:
    """The manager's error text when it is a short one-liner, else a generic message.

    O1: openHop's errors can carry absolute paths (wheel, venv, socket) and pip output,
    which can carry index URLs with credentials. Anything with a path separator or a
    line break, or a pip failure, is replaced; the detail stays in openHop's own logs.
    """
    msg = str(error or "plugin manager error").strip()
    if msg in _BUSY_ERRORS:
        return msg
    if (not msg or "/" in msg or "\\" in msg or "\n" in msg or "\r" in msg
            or msg.lower().startswith(_PIP_PREFIXES)):
        return "plugin manager: %s failed (see openHop's plugin logs)" % op
    return msg[:_MAX_ERROR_CHARS]
