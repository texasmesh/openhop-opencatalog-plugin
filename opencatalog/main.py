"""Console entry point: ``openhop-opencatalog``."""

from __future__ import annotations


def main() -> None:
    """Configure logging (INFO, to stderr; openHop captures it), build
    Service(data_dir from $OPENHOP_PLUGIN_DATA or "."), wire SIGINT/SIGTERM to stop(),
    and asyncio.run(service.run())."""
    raise NotImplementedError
