"""The openCatalog service: config/_cmd polling, jobs, runtime.json. See docs/DESIGN.md."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from .catalogue import CatalogueClient
from .manager import PluginManager


class Service:
    """One asyncio service. Blocking work (HTTP, socket, zip) runs via asyncio.to_thread.

    Files in ``data_dir``: config.json (read), runtime.json (written atomically),
    installed.json and mailbox.json (written atomically; see DESIGN.md), downloads/.
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        manager: Optional[PluginManager] = None,
        client_factory: Optional[Callable[[str], CatalogueClient]] = None,
        clock: Callable[[], float] = ...,  # time.time; injectable for tests
    ):
        raise NotImplementedError

    async def run(self) -> None:
        """Run until stop(): clear downloads/, load state, then loop: poll config every
        CONFIG_POLL_S (handle catalogue_url/refresh_hours changes and _cmd), refresh the
        catalogue on schedule, refresh the installed list, write runtime.json at least every
        RUNTIME_HEARTBEAT_S and on change. Writes runtime.json on exit."""
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    async def handle_command(self, cmd: Any) -> Optional[dict[str, Any]]:
        """Validate and run one _cmd (M1-M5). Returns the mailbox result
        ({"ok": True, "result": ...} / {"ok": False, "error": "..."}), or None when the id
        was already processed. Exposed for tests."""
        raise NotImplementedError

    def runtime_payload(self) -> dict[str, Any]:
        """The runtime.json document (DESIGN.md § runtime.json)."""
        raise NotImplementedError
