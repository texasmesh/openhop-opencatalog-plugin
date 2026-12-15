"""Catalogue model, schema-2 validation and the caching client (reqs C1-C3, N1, N3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .net import Opener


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
        raise NotImplementedError

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready dict. Optional fields are left out when empty; tags is a list."""
        raise NotImplementedError


@dataclass(frozen=True)
class Catalogue:
    schema: int
    plugins: tuple[CatalogueEntry, ...]
    warnings: tuple[str, ...] = field(default=())

    def get(self, plugin_id: str) -> Optional[CatalogueEntry]:
        raise NotImplementedError


def validate_wheel_url(repository: str, version: str, wheel_url: str) -> None:
    """openHop's _validate_approved_wheel_url rule; raises CatalogueError."""
    raise NotImplementedError


def parse_catalogue(data: Any) -> Catalogue:
    """Validate a decoded catalogue.json.

    Whole-catalogue errors (not an object, schema != 2, plugins not a list) raise
    CatalogueError. A bad entry (any C1/C2/C3 failure, or a duplicate id, repository or
    wheel_url after the first) is dropped, with a warning like
    ``"plugins[3] (foo.bar) dropped: sha256 must be a lowercase SHA-256 digest"``.
    """
    raise NotImplementedError


class CatalogueClient:
    """Fetches and caches one catalogue URL. Thread-safe; blocking (call from a thread)."""

    def __init__(self, url: str, *, cache_ttl: float = 600.0, opener: Optional[Opener] = None,
                 clock=None):
        """``url`` must be https with a host, else CatalogueError (never rewritten).
        ``clock`` defaults to time.monotonic (injectable for tests)."""
        raise NotImplementedError

    @property
    def url(self) -> str:
        raise NotImplementedError

    @property
    def cached(self) -> Optional[Catalogue]:
        """The last good catalogue, or None."""
        raise NotImplementedError

    @property
    def fetched_at(self) -> Optional[float]:
        """time.time() of the last good fetch, or None."""
        raise NotImplementedError

    def fetch(self, *, force: bool = False) -> Catalogue:
        """Return the cached catalogue if younger than cache_ttl and not ``force``,
        else download (net.fetch_json_bytes), decode UTF-8 JSON, parse_catalogue,
        cache. Raises CatalogueError (wrapping DownloadError / JSON errors). A failed
        fetch keeps the previous good catalogue cached."""
        raise NotImplementedError
