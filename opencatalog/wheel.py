"""Download and check a catalogue wheel (reqs N2, W1-W3)."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
import zlib
from pathlib import Path
from typing import Any, Optional

from . import net
from .catalogue import CatalogueEntry, validate_wheel_url
from .constants import (
    ID_RE,
    MANIFEST_FILENAME,
    MAX_MANIFEST_BYTES,
    MAX_WHEEL_BYTES,
    MAX_ZIP_MEMBERS,
    SHA256_RE,
    WHEEL_NAME_RE,
)
from .errors import CatalogueError, DownloadError, WheelError
from .net import Opener


def make_private_dir(downloads_root: Path) -> Path:
    """mkdir -p downloads_root, then tempfile.mkdtemp(dir=downloads_root) (0700)."""
    root = Path(downloads_root)
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="dl-", dir=root))
    except OSError:
        raise DownloadError("could not create a download directory") from None


def clear_downloads(downloads_root: Path) -> None:
    """Remove everything under downloads_root (startup cleanup, W3). Missing is fine."""
    root = Path(downloads_root)
    try:
        if root.is_symlink():
            # Never walk into a symlinked tree; removing the link is enough.
            root.unlink()
            return
        if not root.exists():
            return
        for child in root.iterdir():
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            else:
                shutil.rmtree(child)
    except OSError:
        raise DownloadError("could not clear the downloads directory") from None


def check_free_space(directory: Path, needed: int) -> None:
    """Raise DownloadError if shutil.disk_usage(directory).free < needed."""
    try:
        free = shutil.disk_usage(directory).free
    except OSError:
        raise DownloadError("could not check free disk space") from None
    if free < needed:
        raise DownloadError(
            f"not enough free disk space: need {needed // (1024 * 1024)} MiB, "
            f"have {free // (1024 * 1024)} MiB"
        )


def _check_private_dir(private_dir: Path) -> None:
    """The directory must be a real dir (not a symlink), ours, and closed to others."""
    try:
        st = os.lstat(private_dir)
    except OSError:
        raise DownloadError("download directory is missing") from None
    if not stat.S_ISDIR(st.st_mode):
        raise DownloadError("download directory is not a directory")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise DownloadError("download directory is not owned by this user")
    if st.st_mode & 0o077:
        raise DownloadError("download directory is not private")


def download_wheel(entry: CatalogueEntry, private_dir: Path, *,
                   opener: Optional[Opener] = None) -> Path:
    """Validate entry.wheel_url (catalogue.validate_wheel_url) and the filename
    (WHEEL_NAME_RE), check free space ≥ 2 × MAX_WHEEL_BYTES, then
    net.download_to(..., expected_sha256=entry.sha256). Raises DownloadError."""
    try:
        validate_wheel_url(entry.repository, entry.version, entry.wheel_url)
    except CatalogueError as exc:
        raise DownloadError(str(exc)) from None
    filename = entry.wheel_filename
    if not WHEEL_NAME_RE.fullmatch(filename):
        raise DownloadError("wheel file name is not allowed")
    if not isinstance(entry.sha256, str) or not SHA256_RE.fullmatch(entry.sha256):
        raise DownloadError("entry sha256 must be a lowercase SHA-256 digest")
    private_dir = Path(private_dir)
    _check_private_dir(private_dir)
    check_free_space(private_dir, 2 * MAX_WHEEL_BYTES)
    return net.download_to(
        entry.wheel_url, private_dir, filename, expected_sha256=entry.sha256, opener=opener
    )


def _check_member_name(name: str) -> None:
    if name.startswith("/") or "\\" in name or "\x00" in name:
        raise WheelError("wheel has a member with an unsafe path")
    if ".." in name.split("/"):
        raise WheelError("wheel has a member with an unsafe path")


def read_manifest(wheel_path: Path, expected_id: str) -> dict[str, Any]:
    """Return the decoded openhop-plugin.json, never extracting anything (W2).

    Rejects with WheelError: bad zip; > MAX_ZIP_MEMBERS; duplicate member names;
    a member with a '..' segment, a leading '/', or a '\\'; not exactly one member ending
    in openhop-plugin.json; that member not at
    '<x>.data/data/share/openhop/plugins/<expected_id>/openhop-plugin.json'
    (exactly one path segment before '.data/'); file_size > MAX_MANIFEST_BYTES (checked
    before reading, and the read itself bounded); invalid UTF-8/JSON; not an object.
    """
    if not isinstance(expected_id, str) or not ID_RE.fullmatch(expected_id):
        raise WheelError("invalid plugin id")
    expected_path = re.compile(
        r"[^/]+\.data/data/share/openhop/plugins/"
        + re.escape(expected_id)
        + "/"
        + re.escape(MANIFEST_FILENAME)
    )
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            members = zf.infolist()
            if len(members) > MAX_ZIP_MEMBERS:
                raise WheelError(f"wheel has more than {MAX_ZIP_MEMBERS} members")
            seen: set[str] = set()
            for info in members:
                if info.filename in seen:
                    raise WheelError("wheel has duplicate member names")
                seen.add(info.filename)
                _check_member_name(info.filename)
            candidates = [i for i in members if i.filename.endswith(MANIFEST_FILENAME)]
            if len(candidates) != 1:
                raise WheelError(f"wheel must contain exactly one {MANIFEST_FILENAME}")
            info = candidates[0]
            if not expected_path.fullmatch(info.filename):
                raise WheelError(
                    f"{MANIFEST_FILENAME} is not at share/openhop/plugins/{expected_id}/"
                )
            if info.is_dir() or info.file_size > MAX_MANIFEST_BYTES:
                raise WheelError(f"{MANIFEST_FILENAME} is larger than {MAX_MANIFEST_BYTES} bytes")
            with zf.open(info) as source:
                raw = source.read(MAX_MANIFEST_BYTES + 1)
            if len(raw) > MAX_MANIFEST_BYTES:
                raise WheelError(f"{MANIFEST_FILENAME} is larger than {MAX_MANIFEST_BYTES} bytes")
    except WheelError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, ValueError,
            RuntimeError, NotImplementedError):
        # Covers corrupt archives, CRC errors, encrypted members, unknown compression.
        raise WheelError("wheel is not a readable zip archive") from None
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WheelError(f"{MANIFEST_FILENAME} is not valid UTF-8 JSON") from None
    if not isinstance(manifest, dict):
        raise WheelError(f"{MANIFEST_FILENAME} must be a JSON object")
    return manifest


def verify_manifest(manifest: dict[str, Any], entry: CatalogueEntry) -> None:
    """manifest['id'] == entry.id and manifest['version'] == entry.version
    (string compare after strip), else WheelError."""
    if not isinstance(manifest, dict):
        raise WheelError("manifest must be a JSON object")
    got_id = manifest.get("id")
    got_version = manifest.get("version")
    if not isinstance(got_id, str) or got_id.strip() != entry.id.strip():
        raise WheelError(f"wheel manifest id does not match catalogue id {entry.id}")
    if not isinstance(got_version, str) or got_version.strip() != entry.version.strip():
        raise WheelError(
            f"wheel manifest version does not match catalogue version {entry.version}"
        )
