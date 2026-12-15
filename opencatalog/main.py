"""Console entry point: ``openhop-opencatalog``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# After SIGTERM/SIGINT the process exits within this many seconds even if shutting down
# stalls (DESIGN rev 2: within 1 s; openHop SIGKILLs a plugin 5 s after SIGTERM).
EXIT_DEADLINE_S = 0.9


async def _run(data_dir: Path) -> None:
    from .service import Service

    service = Service(data_dir)
    loop = asyncio.get_running_loop()
    watchdog: list[threading.Timer] = []

    def on_signal() -> None:
        service.stop()
        if not watchdog:
            timer = threading.Timer(EXIT_DEADLINE_S, _exit, args=(0,))
            timer.daemon = True
            watchdog.append(timer)
            timer.start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, on_signal)
    await service.run()


def _exit(code: int) -> None:
    """Flush logging and leave now, without joining worker threads: one may be blocked in a
    manager call for minutes. State files are written before this (atomically)."""
    for handler in logging.getLogger().handlers:
        with contextlib.suppress(Exception):
            handler.flush()
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    os._exit(code)


def main() -> None:
    """Configure logging (INFO, to stderr; openHop captures it), build
    Service(data_dir from $OPENHOP_PLUGIN_DATA or "."), wire SIGINT/SIGTERM to stop(),
    run it, then exit at once. Not asyncio.run(): that waits for the default executor,
    i.e. for any worker thread blocked in a socket call."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    code = 0
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run(Path(os.environ.get("OPENHOP_PLUGIN_DATA") or ".")))
    except BaseException:
        logger.exception("openCatalog stopped on an error")
        code = 1
    _exit(code)


if __name__ == "__main__":
    main()
