"""Bounded HTTPS downloads (security reqs N1, N2). Stdlib only."""

from __future__ import annotations

import functools
import hashlib
import http.client
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterator, Optional
from urllib.parse import urlsplit

from .constants import (
    GITHUB_API_ORIGIN,
    GITHUB_ASSET_HOST,
    GITHUB_ORIGIN,
    JSON_DEADLINE_S,
    MAX_JSON_BYTES,
    MAX_RELEASES_JSON_BYTES,
    MAX_SHA_FILE_BYTES,
    MAX_WHEEL_BYTES,
    SHA256_RE,
    USER_AGENT,
    WHEEL_DEADLINE_S,
)
from .errors import DownloadError

# An opener takes (urllib.request.Request, timeout=float) and returns a response
# context manager (like urllib's). Tests inject fakes through this.
Opener = Callable[..., object]

_CHUNK = 64 * 1024
_MAX_REDIRECTS = 5
_now = time.monotonic  # module-level so tests can drive the deadline with a fake clock
_ssl_ctx: Optional[ssl.SSLContext] = None


def _ssl_context() -> ssl.SSLContext:
    """The default verifying context (certificate and hostname checks on)."""
    global _ssl_ctx
    if _ssl_ctx is None:
        _ssl_ctx = ssl.create_default_context()
    return _ssl_ctx


# --- URL rules ----------------------------------------------------------------------


def _split(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError on a malformed port
    except ValueError:
        return None
    return parts


def _require_https(url: str) -> None:
    parts = _split(url)
    if parts is None or parts.scheme != "https" or not parts.hostname:
        raise DownloadError("URL must be https with a host")


def _same_origin(origin_url: str, target_url: str) -> bool:
    origin, target = _split(origin_url), _split(target_url)
    return (
        origin is not None
        and target is not None
        and origin.scheme == "https"
        and target.scheme == "https"
        and bool(target.netloc)
        and origin.netloc == target.netloc
    )


def _is_asset_host(target_url: str) -> bool:
    # netloc compared exactly: no userinfo, no port, lowercase host.
    target = _split(target_url)
    return target is not None and target.scheme == "https" and target.netloc == GITHUB_ASSET_HOST


def _host_of(url: str) -> str:
    parts = _split(url)
    return (parts.hostname or "?") if parts is not None else "?"


class _Rule:
    """Which hops a download may follow, judged against the URL it started from.

    Checking every hop against the start URL (not the previous hop) keeps the whole
    chain inside {start origin} or {start origin, GitHub's release-asset host}.
    """

    def __init__(self, origin_url: str, *, allow_asset_host: bool):
        self.origin_url = origin_url
        self.allow_asset_host = allow_asset_host

    def check(self, target_url: str) -> None:
        if _same_origin(self.origin_url, target_url):
            return
        if self.allow_asset_host and _is_asset_host(target_url):
            return
        raise DownloadError(f"redirect not allowed (to {_host_of(target_url)})")


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforces the rule at every hop (urllib has already made ``newurl`` absolute)."""

    def __init__(self, rule: _Rule):
        super().__init__()
        self._rule = rule

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._rule.check(newurl)
        # urllib's own limit counts distinct URLs; count every hop instead.
        hops = getattr(req, "_opencatalog_hops", 0) + 1
        if hops > _MAX_REDIRECTS:
            raise DownloadError("too many redirects")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new._opencatalog_hops = hops
            # Every hop runs under the first request's deadline.
            new._opencatalog_guard = getattr(req, "_opencatalog_guard", None)
        return new


# --- one deadline for the whole request ---------------------------------------------


class _Guard:
    """The total deadline of one download, redirects included (N1, N2).

    Every socket the request opens is attached here. A watchdog armed before the opener
    runs shuts all of them down at the deadline, so a peer that trickles bytes during
    the TLS handshake, the response headers or the body cannot hold the call past it.
    Each socket operation is also capped at the remaining budget. DNS runs in a worker
    thread that is waited on for the remaining budget only (see _resolve).
    """

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.fired = False
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._timer: Optional[threading.Timer] = None

    def remaining(self) -> float:
        budget = self.deadline - _now()
        if budget <= 0:
            raise TimeoutError("download deadline exceeded")
        return budget

    def start(self) -> None:
        self._timer = threading.Timer(max(self.deadline - _now(), 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()
            self._timer = None
        with self._lock:
            self._socks.clear()

    def attach(self, sock: socket.socket) -> None:
        """Track ``sock``; shut it down at once if the deadline has already passed."""
        with self._lock:
            if not self.fired:
                if not any(s is sock for s in self._socks):
                    self._socks.append(sock)
                return
        _interrupt(sock)
        raise TimeoutError("download deadline exceeded")

    def _fire(self) -> None:
        with self._lock:
            self.fired = True
            socks = list(self._socks)
        for sock in socks:
            _interrupt(sock)


def _interrupt(sock: socket.socket) -> None:
    # The plain-socket shutdown, even on an SSLSocket: SSLSocket.shutdown also drops its
    # SSL object, which another thread may be using mid-handshake or mid-read.
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass  # closed, detached (wrapped in TLS) or not connected yet


_DNS_WORKERS = threading.BoundedSemaphore(4)


def _resolve(host, port, budget: float):
    """getaddrinfo in a daemon thread, waited on for ``budget`` seconds.

    getaddrinfo cannot be interrupted portably, so a lookup that overruns the budget is
    abandoned (the thread ends when the system resolver gives up). At most four can be
    pending at once; past that a lookup fails straight away instead of piling up threads.
    """
    slots = _DNS_WORKERS  # released by the worker even if the global is swapped meanwhile
    if not slots.acquire(blocking=False):
        raise OSError("too many DNS lookups pending")
    done = threading.Event()
    result: dict = {}

    def work():
        try:
            result["addrs"] = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        except Exception as exc:
            result["error"] = exc
        finally:
            slots.release()
            done.set()

    try:
        threading.Thread(target=work, name="opencatalog-dns", daemon=True).start()
    except BaseException:
        slots.release()
        raise
    if not done.wait(budget):
        raise TimeoutError("DNS lookup timed out")
    if "error" in result:
        error = result["error"]
        raise error if isinstance(error, OSError) else OSError("DNS lookup failed")
    return result["addrs"]


def _guarded_connect(address, timeout=None, source_address=None, *, guard: _Guard):
    """socket.create_connection under the guard (``timeout`` is ignored: the remaining
    budget is used for each step instead)."""
    host, port = address
    error: Optional[OSError] = None
    for family, socktype, proto, _canon, sockaddr in _resolve(host, port, guard.remaining()):
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            guard.attach(sock)
            sock.settimeout(guard.remaining())
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            error = exc
            if sock is not None:
                sock.close()
    if error is not None:
        raise error
    raise OSError("no addresses")


class _GuardedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, guard: _Guard, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = functools.partial(_guarded_connect, guard=guard)


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, guard: _Guard, **kwargs):
        super().__init__(*args, **kwargs)
        self._guard = guard
        self._create_connection = functools.partial(_guarded_connect, guard=guard)

    def connect(self):
        # As http.client.HTTPSConnection.connect, but the handshake runs on a socket the
        # watchdog already knows about, with its timeout capped at the remaining budget.
        http.client.HTTPConnection.connect(self)
        server_hostname = self._tunnel_host or self.host
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=server_hostname, do_handshake_on_connect=False
        )
        self._guard.attach(self.sock)
        self.sock.settimeout(self._guard.remaining())
        self.sock.do_handshake()


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        guard = getattr(req, "_opencatalog_guard", None)
        if guard is None:
            return super().http_open(req)
        return self.do_open(functools.partial(_GuardedHTTPConnection, guard=guard), req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        guard = getattr(req, "_opencatalog_guard", None)
        if guard is None:
            return super().https_open(req)
        return self.do_open(functools.partial(_GuardedHTTPSConnection, guard=guard), req,
                            context=self._context)


def _build_opener(rule: _Rule, *handlers) -> Opener:
    """The default opener: verifying TLS plus the redirect rule. ``handlers`` lets
    tests swap the HTTPS transport while keeping the real redirect machinery.

    Its connections run under the request's _Guard (set by _stream), so DNS, connect,
    TLS and the response headers all count against the one deadline."""
    director = urllib.request.build_opener(
        _GuardedHTTPHandler(),
        _GuardedHTTPSHandler(context=_ssl_context()),
        *handlers,
        _RedirectHandler(rule),
    )

    def open_(request, timeout: float):
        return director.open(request, timeout=timeout)  # nosec B310 - https checked

    return open_


# --- bounded reading ----------------------------------------------------------------


def _bounded_chunks(response, *, max_bytes: int, guard: _Guard) -> Iterator[bytes]:
    """Yield the body in chunks, at most ``max_bytes``, finishing before the deadline.

    ``read(n)`` can wait for n bytes from a trickling peer; ``read1`` returns after one
    buffered/socket read. The socket timeout is reset to the remaining budget before
    each read, and the guard's watchdog shuts the socket down at the deadline (which
    also breaks read1's internal chunked-encoding readline loops). The default opener
    attached the socket to the guard when it connected; a socket behind an injected
    opener's response is attached here. Injected non-socket responses must bound their
    own reads.
    """
    raw = getattr(getattr(response, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    if not isinstance(sock, socket.socket):
        sock = None
    if sock is not None:
        guard.attach(sock)
    read = getattr(response, "read1", None) or response.read
    total = 0
    while True:
        budget = guard.remaining()
        if sock is not None and sock.fileno() >= 0:
            sock.settimeout(budget)
        chunk = read(min(_CHUNK, max_bytes - total + 1))
        guard.remaining()
        if not chunk:
            if getattr(response, "length", None):
                raise ValueError("download ended early")
            return
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"download exceeds {max_bytes} bytes")
        yield chunk


def _final_url(response) -> Optional[str]:
    geturl = getattr(response, "geturl", None)
    url = geturl() if callable(geturl) else None
    return url if url is not None else getattr(response, "url", None)


def _stream(url: str, *, rule: _Rule, max_bytes: int, deadline_s: float, accept: str,
            opener: Optional[Opener], sink: Callable[[bytes], None]) -> None:
    """Open ``url``, check status, final URL and length, feed the body to ``sink``.

    Every failure becomes a DownloadError with a short message (O1: no URLs beyond a
    host name, no exception text from the network stack).
    """
    open_ = opener or _build_opener(rule)
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": accept}, method="GET"
    )
    guard = _Guard(_now() + deadline_s)
    request._opencatalog_guard = guard
    guard.start()  # armed before the opener: DNS, connect, TLS and headers count too
    try:
        with open_(request, timeout=deadline_s) as response:
            guard.remaining()
            status = getattr(response, "status", None)
            if status is None:
                status = getattr(response, "code", None)
            if status is not None and status != 200:
                raise DownloadError(f"unexpected HTTP status {status}")
            final_url = _final_url(response)
            if final_url and final_url != url:
                rule.check(final_url)
            length = getattr(response, "length", None)
            if isinstance(length, int) and length > max_bytes:
                raise DownloadError(f"download exceeds {max_bytes} bytes")
            for chunk in _bounded_chunks(response, max_bytes=max_bytes, guard=guard):
                sink(chunk)
    except DownloadError:
        raise
    except Exception as exc:
        if guard.fired:
            # Whatever the shut-down socket surfaced as (EOF, reset, bad status line).
            raise DownloadError("download timed out") from None
        raise _download_error(exc) from None
    finally:
        guard.stop()


def _download_error(exc: Exception) -> DownloadError:
    """A short message for ``exc`` (O1: no URLs beyond a host name, no exception text
    from the network stack)."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        exc.close()
        return DownloadError(f"HTTP {code}")
    if isinstance(exc, TimeoutError):
        # socket.timeout is TimeoutError; checked before OSError on purpose.
        return DownloadError("download timed out")
    if isinstance(exc, ValueError):
        # Only _bounded_chunks' own messages are worth showing.
        msg = str(exc)
        return DownloadError(msg if msg.startswith("download ") else "download failed")
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, ssl.SSLError):
            return DownloadError("TLS verification failed")
        if isinstance(exc.reason, TimeoutError):
            return DownloadError("download timed out")
        return DownloadError("network error")
    if isinstance(exc, ssl.SSLError):
        return DownloadError("TLS error")
    if isinstance(exc, OSError):
        return DownloadError("network error")
    return DownloadError("download failed")


# --- public API ---------------------------------------------------------------------


def fetch_json_bytes(url: str, *, opener: Optional[Opener] = None) -> bytes:
    """GET ``url`` (must be https) and return the body.

    Redirects only to the same origin. At most MAX_JSON_BYTES, within
    JSON_DEADLINE_S overall (read1-based bounded reads, socket timeout reset to
    the remaining budget, shutdown watchdog). Raises DownloadError.
    """
    _require_https(url)
    body = bytearray()
    _stream(
        url,
        rule=_Rule(url, allow_asset_host=False),
        max_bytes=MAX_JSON_BYTES,
        deadline_s=JSON_DEADLINE_S,
        accept="application/json",
        opener=opener,
        sink=body.extend,
    )
    return bytes(body)


def _require_origin(url: str, origin: str) -> None:
    """https, and exactly ``origin`` (no userinfo, no port, no other host)."""
    _require_https(url)
    parts = _split(url)
    if parts is None or f"{parts.scheme}://{parts.netloc}" != origin:
        raise DownloadError(f"URL must be on {origin}")


def fetch_github_api_json(url: str, *, opener: Optional[Opener] = None) -> bytes:
    """GET a GitHub REST API URL (origin exactly https://api.github.com; S2) and return
    the body.

    Redirects only to the same origin. At most MAX_RELEASES_JSON_BYTES, within
    JSON_DEADLINE_S overall. Raises DownloadError.
    """
    _require_origin(url, GITHUB_API_ORIGIN)
    body = bytearray()
    _stream(
        url,
        rule=_Rule(url, allow_asset_host=False),
        max_bytes=MAX_RELEASES_JSON_BYTES,
        deadline_s=JSON_DEADLINE_S,
        accept="application/vnd.github+json",
        opener=opener,
        sink=body.extend,
    )
    return bytes(body)


def fetch_release_text(url: str, *, opener: Optional[Opener] = None) -> bytes:
    """GET a small GitHub release asset (a ``.sha256`` file; S3) and return the body.

    The URL must be on https://github.com; redirects only to the same origin or
    https://release-assets.githubusercontent.com, as for wheels (N2). At most
    MAX_SHA_FILE_BYTES, within JSON_DEADLINE_S. Raises DownloadError.
    """
    _require_origin(url, GITHUB_ORIGIN)
    body = bytearray()
    _stream(
        url,
        rule=_Rule(url, allow_asset_host=True),
        max_bytes=MAX_SHA_FILE_BYTES,
        deadline_s=JSON_DEADLINE_S,
        accept="application/octet-stream",
        opener=opener,
        sink=body.extend,
    )
    return bytes(body)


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
    _require_https(url)
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256):
        raise DownloadError("expected sha256 must be a lowercase SHA-256 digest")
    if (not isinstance(filename, str) or filename in ("", ".", "..")
            or "/" in filename or "\\" in filename or "\x00" in filename):
        raise DownloadError("invalid download file name")
    path = Path(dest_dir) / filename
    flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        # Never touch a file (or symlink) we did not create.
        raise DownloadError("download file already exists") from None
    except OSError:
        raise DownloadError("could not create the download file") from None
    # From here on the file is ours: every failure path removes it.
    try:
        digest = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "wb") as out:

            def sink(chunk: bytes) -> None:
                nonlocal total
                digest.update(chunk)
                try:
                    out.write(chunk)
                except OSError:
                    raise DownloadError("could not write the download file") from None
                total += len(chunk)

            _stream(
                url,
                rule=_Rule(url, allow_asset_host=True),
                max_bytes=MAX_WHEEL_BYTES,
                deadline_s=WHEEL_DEADLINE_S,
                accept="application/octet-stream",
                opener=opener,
                sink=sink,
            )
            try:
                out.flush()
                os.fsync(out.fileno())
            except OSError:
                raise DownloadError("could not write the download file") from None
        if total == 0:
            raise DownloadError("download is empty")
        actual = digest.hexdigest()
        if actual != expected_sha256:
            raise DownloadError(f"sha256 mismatch: expected {expected_sha256}, got {actual}")
        return path
    except BaseException as exc:
        try:
            path.unlink()
        except OSError:
            pass  # the caller deletes the whole private dir in its finally (W3)
        if isinstance(exc, DownloadError) or not isinstance(exc, Exception):
            raise
        raise DownloadError("could not write the download file") from None


def sha256_file(path: Path) -> str:
    """Lowercase hex sha256 of a file, read in chunks."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
