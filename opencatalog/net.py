"""Bounded HTTPS downloads (security reqs N1, N2). Stdlib only."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

# An opener takes (urllib.request.Request, timeout=float) and returns a response
# context manager (like urllib's). Tests inject fakes through this.
Opener = Callable[..., object]


def fetch_json_bytes(url: str, *, opener: Optional[Opener] = None) -> bytes:
    """GET ``url`` (must be https) and return the body.

    Redirects only to the same origin. At most MAX_JSON_BYTES, within
    JSON_DEADLINE_S overall (read1-based bounded reads, socket timeout reset to
    the remaining budget, shutdown watchdog). Raises DownloadError.
    """
    raise NotImplementedError


def download_to(
    url: str,
    dest_dir: Path,
    filename: str,
    *,
    expected_sha256: str,
    opener: Optional[Opener] = None,
) -> Path:
    """Stream ``url`` into ``dest_dir/filename`` and return the path.

    ``dest_dir`` already exists, is private (0700), and was created by the caller.
    The file is opened O_CREAT|O_EXCL|O_NOFOLLOW|O_WRONLY, mode 0600. Redirects only to
    the same origin or https://release-assets.githubusercontent.com (no port).
    The final response URL is checked against the same rule. At most MAX_WHEEL_BYTES,
    within WHEEL_DEADLINE_S. The body is hashed while streaming. An empty body, a sha256
    mismatch, or any failure removes the partial file and raises DownloadError.
    """
    raise NotImplementedError


def sha256_file(path: Path) -> str:
    """Lowercase hex sha256 of a file, read in chunks."""
    raise NotImplementedError
