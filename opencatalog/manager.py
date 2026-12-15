"""Client for openHop's plugin-manager socket (newline-delimited JSON over AF_UNIX)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

IPC_TIMEOUT_S = 30.0
IPC_INSTALL_TIMEOUT_S = 900.0


def manager_socket(data_dir: Path) -> Path:
    """$OPENHOP_PLUGIN_SOCKET if set, else <data_dir resolved>.parents[2]/plugin-manager.sock
    (a plugin's data dir is <state>/plugins/<id>/data)."""
    raise NotImplementedError


class PluginManager:
    """Blocking; call from a thread. Every method raises ManagerError on failure."""

    def __init__(self, socket_path: Path):
        raise NotImplementedError

    def available(self) -> bool:
        """True when the socket path exists."""
        raise NotImplementedError

    def call(self, op: str, **params: Any) -> Any:
        """Send {"id": n, "op": op, **params} + "\\n" and return resp["result"].

        For op in {"install", "update", "catalogue_install"} add "completion_protocol": 1;
        while a response line has "processing": true, keep reading with the
        IPC_INSTALL_TIMEOUT_S timeout. resp["ok"] false → ManagerError(resp["error"]).
        Lines may arrive split across recv() calls; responses are capped at 8 MiB.
        """
        raise NotImplementedError

    def list(self) -> list[dict[str, Any]]:
        """op "list". Each item has at least id, name, version, enabled, state, source,
        repository (openHop runtime.status_dict). Non-list result → ManagerError."""
        raise NotImplementedError

    def status(self, plugin_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def install(self, wheel_path: Path) -> dict[str, Any]:
        raise NotImplementedError

    def enable(self, plugin_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def disable(self, plugin_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def restart(self, plugin_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def uninstall(self, plugin_id: str, *, delete_data: bool = False) -> dict[str, Any]:
        raise NotImplementedError
