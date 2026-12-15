"""Console entry point: ``openhop-opencatalog``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path


async def _run(data_dir: Path) -> None:
    from .service import Service

    service = Service(data_dir)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, service.stop)
    await service.run()


def main() -> None:
    """Configure logging (INFO, to stderr; openHop captures it), build
    Service(data_dir from $OPENHOP_PLUGIN_DATA or "."), wire SIGINT/SIGTERM to stop(),
    and asyncio.run(service.run())."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_run(Path(os.environ.get("OPENHOP_PLUGIN_DATA") or ".")))


if __name__ == "__main__":
    main()
