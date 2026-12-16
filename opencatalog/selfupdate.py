"""openCatalog's own updates, from its GitHub releases (DESIGN.md rev 3, reqs S1-S6).

The catalogue's ``opencatalog`` entry is for fresh installs only. A running openCatalog
asks GitHub for SELF_REPOSITORY's releases (a constant: no setting or catalogue can
change it; once the repo moves to texasmesh GitHub redirects it), picks the newest stable
one that carries exactly one openCatalog wheel, under either of SELF_REPOSITORIES, and
that wheel's ``.sha256`` file, and turns it into a CatalogueEntry so the service's
normal pipeline (download, sha256, wheel checks, install, W4, hand-off) installs it.
Blocking; the service calls it from a thread.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

from packaging.version import InvalidVersion, Version

from . import net
from .catalogue import CatalogueEntry, validate_wheel_url
from .constants import (
    MAX_URL,
    MAX_VERSION,
    PLUGIN_ID,
    SELF_RELEASES_URL,
    SELF_REPOSITORIES,
    SELF_WHEEL_PREFIX,
)
from .errors import CatalogueError, DownloadError, ReleaseError
from .net import Opener

SELF_NAME = "openCatalog"

# `sha256sum` output for one file: the digest, optionally followed by one or two spaces,
# an optional "*" (binary mode) and the file name. Lowercase hex only (S3).
_SHA_LINE_RE = re.compile(r"([0-9a-f]{64})(?: {1,2}\*?([^\s]+))?")


@dataclass(frozen=True)
class Release:
    """One usable GitHub release of openCatalog (S1)."""

    version: str
    tag: str
    wheel_url: str
    sha256_url: str
    # S7: the latest of the release's published_at and its two assets' updated_at (GitHub
    # lets the owner replace an asset after publishing), epoch seconds; None if any is
    # missing or unparsable.
    released_at: Optional[float] = None
    # The one of SELF_REPOSITORIES the wheel URL is under (GitHub reports the repo's
    # current name, so texasmesh/ once the repo has moved).
    repository: str = SELF_REPOSITORIES[0]

    @property
    def wheel_filename(self) -> str:
        return urlsplit(self.wheel_url).path.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class SelfCheck:
    """The answer of one check. ``latest`` is the newest usable release's version (None
    when GitHub lists none); ``entry`` is set only when it is strictly newer than the
    running version, with its sha256 read from the release's ``.sha256`` asset."""

    latest: Optional[str]
    entry: Optional[CatalogueEntry]
    released_at: Optional[float] = None   # of ``latest`` (Release.released_at)


def _asset_name(asset: Any) -> str:
    name = asset.get("name") if isinstance(asset, dict) else None
    return name if isinstance(name, str) else ""


def _asset_url(asset: dict) -> str:
    url = asset.get("browser_download_url")
    return url if isinstance(url, str) else ""


def parse_github_time(value: Any) -> Optional[float]:
    """A GitHub timestamp (ISO 8601 with a zone, e.g. 2026-12-15T10:00:00Z) as epoch
    seconds, or None when missing or unparsable (S7: then never installed automatically)."""
    if not isinstance(value, str) or not 0 < len(value) <= 40:
        return None
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    return stamp.timestamp()


def _self_repository(version: str, wheel_url: str) -> Optional[str]:
    """The one of SELF_REPOSITORIES whose release the wheel URL is in, or None."""
    for repository in SELF_REPOSITORIES:
        try:
            validate_wheel_url(repository, version, wheel_url)
        except CatalogueError:
            continue
        return repository
    return None


def _candidate(item: Any) -> Optional[tuple[Version, Release]]:
    """The release as (version, Release), or None when it is not one to install (S1)."""
    if not isinstance(item, dict):
        return None
    # Both flags must be present and false: a draft, a prerelease (the rolling `edge`
    # build) or anything odd is skipped.
    if item.get("draft") is not False or item.get("prerelease") is not False:
        return None
    tag = item.get("tag_name")
    if not isinstance(tag, str) or not tag or len(tag) > MAX_VERSION or tag == "edge":
        return None
    version = tag[1:] if tag[:1] == "v" else tag
    try:
        parsed = Version(version)
    except InvalidVersion:
        return None
    if parsed.is_prerelease or parsed.local is not None:
        return None   # 1.2.0rc1, 1.2.0.dev3, 1.2.0+edge.7: never a stable release
    assets = item.get("assets")
    if not isinstance(assets, list):
        return None
    wheels = [a for a in assets if _asset_name(a).startswith(SELF_WHEEL_PREFIX)
              and _asset_name(a).endswith(".whl")]
    if len(wheels) != 1:
        return None
    wheel_name = _asset_name(wheels[0])
    sums = [a for a in assets if _asset_name(a) == wheel_name + ".sha256"]
    if len(sums) != 1:
        return None
    wheel_url, sha_url = _asset_url(wheels[0]), _asset_url(sums[0])
    if len(wheel_url) > MAX_URL or len(sha_url) > MAX_URL:
        return None
    repository = _self_repository(version, wheel_url)
    if repository is None:
        return None
    path = urlsplit(wheel_url).path
    if path.rsplit("/", 1)[-1] != wheel_name or path.split("/")[-2] != tag:
        return None
    if sha_url != wheel_url + ".sha256":
        return None
    times = [parse_github_time(item.get("published_at")),
             parse_github_time(wheels[0].get("updated_at")),
             parse_github_time(sums[0].get("updated_at"))]
    released_at = None if any(t is None for t in times) else max(times)
    return parsed, Release(version=version, tag=tag, wheel_url=wheel_url, sha256_url=sha_url,
                           released_at=released_at, repository=repository)


def pick_release(data: Any) -> Optional[Release]:
    """The newest (PEP 440) usable release in GitHub's release list, or None. A list that
    is not a JSON array raises ReleaseError."""
    if not isinstance(data, list):
        raise ReleaseError("GitHub's release list is not a list")
    best: Optional[tuple[Version, Release]] = None
    for item in data:
        found = _candidate(item)
        if found is not None and (best is None or found[0] > best[0]):
            best = found
    return best[1] if best is not None else None


def parse_sha_file(body: bytes, wheel_name: str) -> str:
    """The digest in a ``<wheel>.sha256`` asset (S3): one line, 64 lowercase hex,
    optionally followed by the wheel's file name; one trailing newline allowed.
    Anything else raises ReleaseError."""
    error = ReleaseError("the release's .sha256 file is not a SHA-256 line for its wheel")
    try:
        text = body.decode("ascii")
    except (UnicodeDecodeError, AttributeError):
        raise error from None
    if text.endswith("\n"):
        text = text[:-1]
    m = _SHA_LINE_RE.fullmatch(text)
    if m is None or (m.group(2) is not None and m.group(2) != wheel_name):
        raise error
    return m.group(1)


def _newer(candidate: str, current: str) -> bool:
    try:
        return Version(candidate) > Version(current)
    except InvalidVersion:
        return False   # can't compare: never install


def check(current: str, *, opener: Optional[Opener] = None) -> SelfCheck:
    """Ask GitHub for openCatalog's releases. Reads the sha256 file only when the newest
    release is strictly newer than ``current``. Raises ReleaseError (short, O1)."""
    try:
        body = net.fetch_github_api_json(SELF_RELEASES_URL, opener=opener)
    except DownloadError as exc:
        raise ReleaseError(f"GitHub release check failed: {exc}") from None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReleaseError("GitHub's release list is not valid JSON") from None
    release = pick_release(data)
    if release is None:
        return SelfCheck(None, None)
    if not _newer(release.version, current):
        return SelfCheck(release.version, None, release.released_at)
    try:
        sha = parse_sha_file(net.fetch_release_text(release.sha256_url, opener=opener),
                             release.wheel_filename)
    except DownloadError as exc:
        raise ReleaseError(f"could not read the release's .sha256 file: {exc}") from None
    entry = CatalogueEntry(id=PLUGIN_ID, name=SELF_NAME, description="",
                           repository=release.repository, version=release.version,
                           wheel_url=release.wheel_url, sha256=sha)
    return SelfCheck(release.version, entry, release.released_at)
