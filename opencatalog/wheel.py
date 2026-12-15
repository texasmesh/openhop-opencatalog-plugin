"""Download and check a catalogue wheel (reqs N2, W1-W3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from .catalogue import CatalogueEntry
from .net import Opener


def make_private_dir(downloads_root: Path) -> Path:
    """mkdir -p downloads_root, then tempfile.mkdtemp(dir=downloads_root) (0700)."""
    raise NotImplementedError


def clear_downloads(downloads_root: Path) -> None:
    """Remove everything under downloads_root (startup cleanup, W3). Missing is fine."""
    raise NotImplementedError


def check_free_space(directory: Path, needed: int) -> None:
    """Raise DownloadError if shutil.disk_usage(directory).free < needed."""
    raise NotImplementedError


def download_wheel(entry: CatalogueEntry, private_dir: Path, *,
                   opener: Optional[Opener] = None) -> Path:
    """Validate entry.wheel_url (catalogue.validate_wheel_url) and the filename
    (WHEEL_NAME_RE), check free space ≥ 2 × MAX_WHEEL_BYTES, then
    net.download_to(..., expected_sha256=entry.sha256). Raises DownloadError."""
    raise NotImplementedError


def read_manifest(wheel_path: Path, expected_id: str) -> dict[str, Any]:
    """Return the decoded openhop-plugin.json, never extracting anything (W2).

    Rejects with WheelError: bad zip; > MAX_ZIP_MEMBERS; duplicate member names;
    a member with a '..' segment, a leading '/', or a '\\'; not exactly one member ending
    in openhop-plugin.json; that member not at
    '<x>.data/data/share/openhop/plugins/<expected_id>/openhop-plugin.json'
    (exactly one path segment before '.data/'); file_size > MAX_MANIFEST_BYTES (checked
    before reading, and the read itself bounded); invalid UTF-8/JSON; not an object.
    """
    raise NotImplementedError


def verify_manifest(manifest: dict[str, Any], entry: CatalogueEntry) -> None:
    """manifest['id'] == entry.id and manifest['version'] == entry.version
    (string compare after strip), else WheelError."""
    raise NotImplementedError
