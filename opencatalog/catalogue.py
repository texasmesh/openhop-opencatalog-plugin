"""Catalogue model, schema-2 validation and the caching client (reqs C1-C3, N1, N3)."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from packaging.version import InvalidVersion, Version

from . import net
from .constants import (
    CATALOGUE_RAW_TEMPLATE,
    COMMIT_LIKE_REF_RE,
    DEFAULT_CATALOGUE_REF,
    DEFAULT_CATALOGUE_REPO,
    DEFAULT_CATALOGUE_URL,
    DISTRIBUTION_RE,
    GITHUB_ORIGIN,
    ID_RE,
    LEGACY_DEFAULT_CATALOGUE_REPO,
    LEGACY_DEFAULT_CATALOGUE_URL,
    MAX_CATALOGUE_WARNINGS,
    MAX_CATEGORY,
    MAX_DESCRIPTION,
    MAX_DISTRIBUTION,
    MAX_NAME,
    MAX_REPOSITORY,
    MAX_TAG,
    MAX_TAGS,
    MAX_URL,
    MAX_VERSION,
    MOVED_OWNERS,
    PLUGIN_ID,
    REF_RE,
    RELEASE_TAG_RE,
    REPO_RE,
    SELF_REPOSITORIES,
    SHA256_RE,
    SOURCE_REVISION_RE,
    SUPPORTED_SCHEMA,
    WHEEL_NAME_RE,
)
from .errors import CatalogueError, DownloadError
from .net import Opener

logger = logging.getLogger("opencatalog.catalogue")

# Note: every regex here is applied with fullmatch; "$" alone would accept a trailing "\n".


@dataclass(frozen=True)
class CatalogueEntry:
    id: str
    name: str
    description: str
    repository: str
    version: str
    wheel_url: str
    sha256: str
    category: str = ""
    logo: str = ""
    homepage: str = ""
    tags: tuple[str, ...] = ()
    distribution: str = ""
    source_revision: str = ""
    min_repeater_version: str = ""

    @property
    def wheel_filename(self) -> str:
        """Basename of wheel_url's path, as-is (no URL-decoding)."""
        return urlsplit(self.wheel_url).path.rsplit("/", 1)[-1]

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready dict. Optional fields are left out when empty; tags is a list."""
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "repository": self.repository,
            "version": self.version,
            "wheel_url": self.wheel_url,
            "sha256": self.sha256,
        }
        for key in ("category", "logo", "homepage", "distribution", "source_revision",
                    "min_repeater_version"):
            value = getattr(self, key)
            if value:
                out[key] = value
        if self.tags:
            out["tags"] = list(self.tags)
        return out


def same_source(installed_repo: object, catalogue_repo: object) -> bool:
    """Whether a catalogue entry's repository is the one a managed plugin was installed
    from: equal (exactly, as before), or the same repo name moved from an old owner to its
    new one (MOVED_OWNERS: zfouts/x -> texasmesh/x only, never the reverse)."""
    if not isinstance(installed_repo, str) or not isinstance(catalogue_repo, str):
        return False
    if installed_repo == catalogue_repo:
        return True
    old = installed_repo.split("/")
    new = catalogue_repo.split("/")
    if len(old) != 2 or len(new) != 2 or not all(old + new):
        return False
    return old[1] == new[1] and MOVED_OWNERS.get(old[0]) == new[0]


@dataclass(frozen=True)
class Catalogue:
    schema: int
    plugins: tuple[CatalogueEntry, ...]
    warnings: tuple[str, ...] = field(default=())

    def get(self, plugin_id: str) -> Optional[CatalogueEntry]:
        for entry in self.plugins:
            if entry.id == plugin_id:
                return entry
        return None


def validate_wheel_url(repository: str, version: str, wheel_url: str) -> None:
    """openHop's _validate_approved_wheel_url rule; raises CatalogueError."""
    if not all(isinstance(v, str) for v in (repository, version, wheel_url)):
        raise CatalogueError("wheel_url, repository and version must be strings")
    error = CatalogueError(
        "wheel_url must be a version-matched GitHub Release wheel in the entry's repository"
    )
    if (not REPO_RE.fullmatch(repository) or ".." in repository.split("/")
            or "." in repository.split("/") or not version):
        raise error
    try:
        parsed = urlsplit(wheel_url)
    except ValueError:
        raise error from None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    prefix = f"/{repository}/releases/download/"
    tail = parsed.path[len(prefix):] if parsed.path.startswith(prefix) else ""
    parts = tail.split("/")
    tag = parts[0] if len(parts) == 2 else ""
    filename = parts[-1]
    if (
        origin != GITHUB_ORIGIN
        or len(parts) != 2
        or not tag
        or tag in (".", "..")
        or not RELEASE_TAG_RE.fullmatch(tag)
        or not filename.endswith(".whl")
        or not WHEEL_NAME_RE.fullmatch(filename)
        or f"-{version}-" not in filename
        or parsed.query
        or parsed.fragment
        or "?" in wheel_url
        or "#" in wheel_url
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in wheel_url)
    ):
        raise error


# --- entry validation ---------------------------------------------------------------


class _Drop(Exception):
    """One entry failed validation; the message is a fixed reason (no entry data)."""


def _has_control(value: str, *, multiline: bool = False) -> bool:
    allowed = "\n\r\t" if multiline else ""
    return any((ord(c) < 32 or ord(c) == 127) and c not in allowed for c in value)


def _string(item: dict, key: str, *, required: bool, cap: Optional[int],
            multiline: bool = False) -> str:
    value = item.get(key)
    if value is None:
        if required:
            raise _Drop(f"{key} is required")
        return ""
    if not isinstance(value, str):
        raise _Drop(f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise _Drop(f"{key} is required")
    if cap is not None and len(value) > cap:
        raise _Drop(f"{key} is longer than {cap} characters")
    if _has_control(value, multiline=multiline):
        raise _Drop(f"{key} contains control characters")
    return value


def _https_url(item: dict, key: str) -> str:
    value = _string(item, key, required=False, cap=MAX_URL)
    if not value:
        return ""
    if any(c.isspace() for c in value):
        raise _Drop(f"{key} must be an https:// URL")
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        raise _Drop(f"{key} must be an https:// URL") from None
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise _Drop(f"{key} must be an https:// URL")
    return value


def _pep440(item: dict, key: str, *, required: bool) -> str:
    value = _string(item, key, required=required, cap=MAX_VERSION)
    if value:
        try:
            Version(value)
        except InvalidVersion:
            raise _Drop(f"{key} must be a PEP 440 version") from None
    return value


def _parse_entry(item: dict, plugin_id: str) -> CatalogueEntry:
    name = _string(item, "name", required=True, cap=MAX_NAME)
    # DESIGN lists description as required but allows ""; openHop defaults a missing
    # one to "", and so do we.
    description = _string(item, "description", required=False, cap=MAX_DESCRIPTION,
                           multiline=True)
    repository = _string(item, "repository", required=True, cap=MAX_REPOSITORY)
    if not REPO_RE.fullmatch(repository) or set(repository.split("/")) & {".", ".."}:
        raise _Drop("repository must be owner/repo")
    if plugin_id == PLUGIN_ID and repository not in SELF_REPOSITORIES:
        raise _Drop(f"{PLUGIN_ID} must come from {' or '.join(SELF_REPOSITORIES)}")
    category = _string(item, "category", required=False, cap=MAX_CATEGORY)
    logo = _https_url(item, "logo")
    homepage = _https_url(item, "homepage")

    raw_tags = item.get("tags")
    tags: tuple[str, ...] = ()
    if raw_tags is not None:
        if not isinstance(raw_tags, list):
            raise _Drop("tags must be a list of strings")
        if len(raw_tags) > MAX_TAGS:
            raise _Drop(f"tags has more than {MAX_TAGS} items")
        cleaned = []
        for tag in raw_tags:
            if not isinstance(tag, str) or not tag.strip():
                raise _Drop("tags must be a list of non-empty strings")
            tag = tag.strip()
            if len(tag) > MAX_TAG:
                raise _Drop(f"a tag is longer than {MAX_TAG} characters")
            if _has_control(tag):
                raise _Drop("tags contain control characters")
            cleaned.append(tag)
        tags = tuple(cleaned)

    distribution = _string(item, "distribution", required=False, cap=MAX_DISTRIBUTION)
    if distribution and not DISTRIBUTION_RE.fullmatch(distribution):
        raise _Drop("distribution must be a Python distribution name")
    source_revision = _string(item, "source_revision", required=False, cap=None)
    if source_revision and not SOURCE_REVISION_RE.fullmatch(source_revision):
        raise _Drop("source_revision must be a 40-character lowercase hex commit")
    min_repeater_version = _pep440(item, "min_repeater_version", required=False)

    version = _pep440(item, "version", required=True)
    wheel_url = _string(item, "wheel_url", required=True, cap=MAX_URL)
    sha256 = item.get("sha256")
    if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
        raise _Drop("sha256 must be a lowercase SHA-256 digest")
    try:
        validate_wheel_url(repository, version, wheel_url)
    except CatalogueError as exc:
        raise _Drop(str(exc)) from None

    return CatalogueEntry(
        id=plugin_id,
        name=name,
        description=description,
        repository=repository,
        version=version,
        wheel_url=wheel_url,
        sha256=sha256,
        category=category,
        logo=logo,
        homepage=homepage,
        tags=tags,
        distribution=distribution,
        source_revision=source_revision,
        min_repeater_version=min_repeater_version,
    )


def parse_catalogue(data: Any) -> Catalogue:
    """Validate a decoded catalogue.json.

    Whole-catalogue errors (not an object, schema != 2, plugins not a list) raise
    CatalogueError. A bad entry (any C1/C2/C3 failure, or a duplicate id, repository or
    wheel_url after the first) is dropped, with a warning like
    ``"plugins[3] (foo.bar) dropped: sha256 must be a lowercase SHA-256 digest"``.
    """
    if not isinstance(data, dict):
        raise CatalogueError("catalogue must be a JSON object")
    schema = data.get("schema")
    # type() check: True == 1 and 2.0 == 2 must not pass.
    if type(schema) is not int or schema != SUPPORTED_SCHEMA:
        raise CatalogueError(f"unsupported catalogue schema; expected {SUPPORTED_SCHEMA}")
    raw_plugins = data.get("plugins")
    if not isinstance(raw_plugins, list):
        raise CatalogueError("catalogue plugins must be a list")

    entries: list[CatalogueEntry] = []
    warnings: list[str] = []
    dropped = 0
    seen_ids: set[str] = set()
    seen_repos: set[str] = set()  # lowercased: GitHub owner/repo is case-insensitive
    seen_wheels: set[str] = set()  # lowercased for the same reason

    for idx, item in enumerate(raw_plugins):
        label = f"plugins[{idx}]"
        try:
            if not isinstance(item, dict):
                raise _Drop("entry must be an object")
            raw_id = item.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise _Drop("id is required")
            plugin_id = raw_id.strip()
            if not ID_RE.fullmatch(plugin_id) or len(plugin_id) > MAX_NAME:
                raise _Drop("id is invalid")
            label = f"plugins[{idx}] ({plugin_id})"
            entry = _parse_entry(item, plugin_id)
            if entry.id in seen_ids:
                raise _Drop("duplicate id")
            if entry.repository.lower() in seen_repos:
                raise _Drop("duplicate repository")
            if entry.wheel_url.lower() in seen_wheels:
                raise _Drop("duplicate wheel_url")
        except _Drop as exc:
            dropped += 1
            if len(warnings) < MAX_CATALOGUE_WARNINGS:
                warnings.append(f"{label} dropped: {exc}")
            continue
        seen_ids.add(entry.id)
        seen_repos.add(entry.repository.lower())
        seen_wheels.add(entry.wheel_url.lower())
        entries.append(entry)

    if dropped > len(warnings):
        warnings.append(f"{dropped - len(warnings)} more entries dropped")
    for warning in warnings:
        logger.warning("catalogue: %s", warning)
    return Catalogue(schema=schema, plugins=tuple(entries), warnings=tuple(warnings))


# --- client -------------------------------------------------------------------------


_NOT_HTTPS = "catalogue URL must use https"
_URL_EXTRAS = "catalogue URL must not contain credentials, a query or a fragment"


def _check_https_url(url: Any) -> None:
    """https with a host, no whitespace or control characters, no userinfo, query or
    fragment (O1: nothing secret ends up in runtime.json or the UI); never rewritten."""
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or ord(c) == 127
                                       for c in url):
        raise CatalogueError(_NOT_HTTPS)
    try:
        parts = urlsplit(url)
        parts.port
    except ValueError:
        raise CatalogueError(_NOT_HTTPS) from None
    if parts.scheme != "https" or not parts.hostname:
        raise CatalogueError(_NOT_HTTPS)
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise CatalogueError(_URL_EXTRAS)


@dataclass(frozen=True)
class CatalogueSource:
    url: str      # the URL to fetch
    source: str   # "owner/repo@ref", or the override URL
    kind: str     # "default" | "repo" | "url"


def _config_str(config: Mapping[str, Any], key: str) -> str:
    value = config.get(key)
    return value.strip() if isinstance(value, str) else ""


def resolve_catalogue_source(config: Mapping[str, Any]) -> CatalogueSource:
    """Reads config keys catalogue_url, catalogue_repo, catalogue_ref (missing/None/non-str
    → treated as empty; values stripped).
    - catalogue_url non-empty → must be https:// with a host, no userinfo, query or
      fragment, and ≤ MAX_URL, else
      CatalogueError; kind "url", source = the URL. Never rewritten.
    - else repo = catalogue_repo or DEFAULT_CATALOGUE_REPO (REPO_RE, ≤ MAX_REPOSITORY),
      ref = catalogue_ref or DEFAULT_CATALOGUE_REF (REF_RE, plus no '..' segment, no
      leading/trailing '/', no '//'; not a refs/ or pull/ path and not 7-40 hex chars,
      which GitHub also resolves to fork content); invalid → CatalogueError with a short
      operator-facing message naming the field.
      The old default (LEGACY_DEFAULT_CATALOGUE_REPO, DEFAULT_CATALOGUE_REF), exactly, is
      the default: repo becomes DEFAULT_CATALOGUE_REPO (the same repo, moved).
      url = CATALOGUE_RAW_TEMPLATE.format(repo=repo, ref=ref); source = f"{repo}@{ref}";
      kind = "default" if (repo, ref) == (DEFAULT_CATALOGUE_REPO, DEFAULT_CATALOGUE_REF)
      else "repo"."""
    if not isinstance(config, Mapping):
        config = {}
    url = _config_str(config, "catalogue_url")
    if url:
        if len(url) > MAX_URL:
            raise CatalogueError(f"catalogue_url is longer than {MAX_URL} characters")
        try:
            _check_https_url(url)
        except CatalogueError as exc:
            if str(exc) != _NOT_HTTPS:
                raise
            raise CatalogueError("catalogue_url must be an https:// URL with a host") from None
        return CatalogueSource(url=url, source=url, kind="url")

    repo = _config_str(config, "catalogue_repo") or DEFAULT_CATALOGUE_REPO
    if (len(repo) > MAX_REPOSITORY or not REPO_RE.fullmatch(repo)
            or set(repo.split("/")) & {".", ".."}):
        raise CatalogueError("catalogue_repo must be a GitHub owner/repo")
    ref = _config_str(config, "catalogue_ref") or DEFAULT_CATALOGUE_REF
    segments = ref.split("/")
    if (not REF_RE.fullmatch(ref) or ".." in segments or "." in segments
            or ref.startswith("/") or ref.endswith("/") or "//" in ref):
        raise CatalogueError("catalogue_ref must be a branch or tag name")
    if (segments[0].lower() in ("refs", "pull") or COMMIT_LIKE_REF_RE.fullmatch(ref)):
        raise CatalogueError(
            "catalogue_ref must be a branch or tag of catalogue_repo, not a commit or a "
            "refs/ path (GitHub serves those from forks too); for anything else use the "
            "catalogue URL override in Advanced"
        )
    if (repo, ref) == (LEGACY_DEFAULT_CATALOGUE_REPO, DEFAULT_CATALOGUE_REF):
        repo = DEFAULT_CATALOGUE_REPO   # saved by 1.2.2 and older: the default, moved
    kind = "default" if (repo, ref) == (DEFAULT_CATALOGUE_REPO, DEFAULT_CATALOGUE_REF) \
        else "repo"
    return CatalogueSource(
        url=CATALOGUE_RAW_TEMPLATE.format(repo=repo, ref=ref),
        source=f"{repo}@{ref}",
        kind=kind,
    )


def same_catalogue_url(bound: object, url: Optional[str]) -> bool:
    """Whether automatic plugin updates allowed for catalogue URL ``bound`` (S5) still
    apply to the resolved ``url``: equal, or ``bound`` is exactly the old default URL and
    ``url`` the default (the same catalogue, moved). Never the reverse, never another URL."""
    if not isinstance(bound, str) or not bound or url is None:
        return False
    return bound == url or (bound == LEGACY_DEFAULT_CATALOGUE_URL
                            and url == DEFAULT_CATALOGUE_URL)


class CatalogueClient:
    """Fetches and caches one catalogue URL. Thread-safe; blocking (call from a thread)."""

    def __init__(self, url: str, *, cache_ttl: float = 600.0, opener: Optional[Opener] = None,
                 clock=None):
        """``url`` must be https with a host, else CatalogueError (never rewritten).
        ``clock`` defaults to time.monotonic (injectable for tests)."""
        _check_https_url(url)
        if isinstance(cache_ttl, bool) or not isinstance(cache_ttl, (int, float)) \
                or not cache_ttl >= 0:
            raise CatalogueError("cache_ttl must be a non-negative number")
        self._url = url
        self._cache_ttl = float(cache_ttl)
        self._opener = opener
        self._clock = clock or time.monotonic
        # _fetch_lock serialises downloads; _state_lock guards the cache fields so that
        # readers never wait on a network fetch.
        self._fetch_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cached: Optional[Catalogue] = None
        self._cached_at: Optional[float] = None  # clock() time
        self._fetched_at: Optional[float] = None  # time.time()

    @property
    def url(self) -> str:
        return self._url

    @property
    def cached(self) -> Optional[Catalogue]:
        """The last good catalogue, or None."""
        with self._state_lock:
            return self._cached

    @property
    def fetched_at(self) -> Optional[float]:
        """time.time() of the last good fetch, or None."""
        with self._state_lock:
            return self._fetched_at

    def _fresh(self) -> Optional[Catalogue]:
        with self._state_lock:
            if self._cached is None or self._cached_at is None:
                return None
            age = self._clock() - self._cached_at
            if 0 <= age < self._cache_ttl:
                return self._cached
            return None

    def fetch(self, *, force: bool = False) -> Catalogue:
        """Return the cached catalogue if younger than cache_ttl and not ``force``,
        else download (net.fetch_json_bytes), decode UTF-8 JSON, parse_catalogue,
        cache. Raises CatalogueError (wrapping DownloadError / JSON errors). A failed
        fetch keeps the previous good catalogue cached."""
        if not force:
            fresh = self._fresh()
            if fresh is not None:
                return fresh
        with self._fetch_lock:
            if not force:
                # Another thread may have refreshed while we waited for the lock.
                fresh = self._fresh()
                if fresh is not None:
                    return fresh
            try:
                body = net.fetch_json_bytes(self._url, opener=self._opener)
            except DownloadError as exc:
                raise CatalogueError(f"catalogue fetch failed: {exc}") from None
            try:
                data = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise CatalogueError("catalogue is not valid UTF-8 JSON") from None
            catalogue = parse_catalogue(data)
            with self._state_lock:
                self._cached = catalogue
                self._cached_at = self._clock()
                self._fetched_at = time.time()
            return catalogue
