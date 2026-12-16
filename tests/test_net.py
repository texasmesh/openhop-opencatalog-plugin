"""Bounded HTTPS downloads (N1, N2, W1). No network: everything goes through fakes."""

from __future__ import annotations

import email.message
import hashlib
import io
import os
import socket
import ssl
import stat
import threading
import time
import urllib.error
import urllib.request
import urllib.response

import pytest

from opencatalog import net
from opencatalog.errors import DownloadError

JSON_URL = "https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json"
WHEEL_URL = (
    "https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
    "openhop_openbot_plugin-2.1.0-py3-none-any.whl"
)
ASSET_URL = "https://release-assets.githubusercontent.com/github-production-release-asset/1/x"
WHEEL_NAME = "openhop_openbot_plugin-2.1.0-py3-none-any.whl"


class FakeResponse:
    """Stands in for http.client.HTTPResponse: read1 hands out ``chunk`` bytes at a time."""

    def __init__(self, body=b"", *, url=None, status=200, length=None, chunk=1024,
                 on_read=None, fail_after=None):
        self._buf = io.BytesIO(body)
        self.url = url
        self.status = status
        self.length = length
        self._chunk = chunk
        self._on_read = on_read
        self._fail_after = fail_after
        self._reads = 0
        self.closed = False

    def geturl(self):
        return self.url

    def read1(self, n):
        self._reads += 1
        if self._fail_after is not None and self._reads > self._fail_after:
            raise ConnectionResetError("peer reset")
        if self._on_read:
            self._on_read()
        return self._buf.read(min(n, self._chunk))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


def opener_for(response=None, *, raises=None, calls=None):
    def opener(request, timeout):
        if calls is not None:
            calls.append((request, timeout))
        if raises is not None:
            raise raises
        if response.url is None:
            response.url = request.full_url
        return response

    return opener


# --- fetch_json_bytes -------------------------------------------------------------


def test_fetch_json_ok_sends_headers_and_timeout():
    calls = []
    body = b'{"schema": 2, "plugins": []}'
    assert net.fetch_json_bytes(JSON_URL, opener=opener_for(FakeResponse(body), calls=calls)) \
        == body
    request, timeout = calls[0]
    assert request.full_url == JSON_URL
    assert request.get_method() == "GET"
    assert request.get_header("User-agent") == "openhop-opencatalog"
    assert timeout == net.JSON_DEADLINE_S


@pytest.mark.parametrize("url", [
    "http://raw.githubusercontent.com/x.json",
    "ftp://example.com/x.json",
    "file:///etc/passwd",
    "https:///nohost.json",
    "https://host:badport/x.json",
    "",
    None,
])
def test_fetch_json_rejects_non_https(url):
    calls = []
    with pytest.raises(DownloadError):
        net.fetch_json_bytes(url, opener=opener_for(FakeResponse(b"{}"), calls=calls))
    assert calls == []


def test_fetch_json_over_cap():
    body = b"x" * (net.MAX_JSON_BYTES + 1)
    with pytest.raises(DownloadError, match="exceeds"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(FakeResponse(body, chunk=64 * 1024)))


def test_fetch_json_exactly_at_cap_is_ok():
    body = b"x" * net.MAX_JSON_BYTES
    out = net.fetch_json_bytes(JSON_URL, opener=opener_for(FakeResponse(body, chunk=64 * 1024)))
    assert len(out) == net.MAX_JSON_BYTES


def test_fetch_json_content_length_over_cap_rejected_before_reading():
    resp = FakeResponse(b"{}", length=net.MAX_JSON_BYTES + 1)
    with pytest.raises(DownloadError, match="exceeds"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(resp))
    assert resp._reads == 0


def test_fetch_json_truncated_body():
    # length still set at EOF means fewer bytes arrived than announced
    with pytest.raises(DownloadError, match="ended early"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(FakeResponse(b"{}", length=10)))


def test_fetch_json_non_200_status():
    with pytest.raises(DownloadError, match="206"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(FakeResponse(b"{}", status=206)))


def test_fetch_json_deadline_with_slow_reader(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(net, "_now", lambda: clock[0])

    def tick():
        clock[0] += 5.0  # each read takes 5 s; the 30 s budget runs out mid-body

    resp = FakeResponse(b"x" * 100, chunk=1, on_read=tick)
    with pytest.raises(DownloadError, match="timed out"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(resp))
    assert resp._reads <= 7


def test_fetch_json_deadline_spent_during_open(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(net, "_now", lambda: clock[0])

    def opener(request, timeout):
        clock[0] += net.JSON_DEADLINE_S + 1  # headers took the whole budget
        return FakeResponse(b"{}", url=request.full_url)

    with pytest.raises(DownloadError, match="timed out"):
        net.fetch_json_bytes(JSON_URL, opener=opener)


def test_deadline_on_real_trickling_socket(monkeypatch):
    """A peer that sends one byte every 50 ms never finishes inside the budget."""
    monkeypatch.setattr(net, "JSON_DEADLINE_S", 0.4)
    ours, peer = socket.socketpair()
    stop = threading.Event()

    def trickle():
        while not stop.is_set():
            try:
                peer.send(b"x")
            except OSError:
                return
            time.sleep(0.05)

    class SockResponse(FakeResponse):
        def __init__(self):
            super().__init__(url=JSON_URL)
            self.fp = type("FP", (), {"raw": type("Raw", (), {"_sock": ours})()})()

        def read1(self, n):
            return ours.recv(n)

    t = threading.Thread(target=trickle, daemon=True)
    t.start()
    started = time.monotonic()
    try:
        with pytest.raises(DownloadError, match="timed out"):
            net.fetch_json_bytes(JSON_URL, opener=lambda req, timeout: SockResponse())
    finally:
        stop.set()
        t.join()
        ours.close()
        peer.close()
    assert time.monotonic() - started < 2.0


def test_deadline_on_real_silent_socket(monkeypatch):
    """A peer that sends nothing: the socket timeout / watchdog ends the read."""
    monkeypatch.setattr(net, "JSON_DEADLINE_S", 0.3)
    ours, peer = socket.socketpair()

    class SockResponse(FakeResponse):
        def __init__(self):
            super().__init__(url=JSON_URL)
            self.fp = type("FP", (), {"raw": type("Raw", (), {"_sock": ours})()})()

        def read1(self, n):
            return ours.recv(n)

    started = time.monotonic()
    try:
        with pytest.raises(DownloadError, match="timed out"):
            net.fetch_json_bytes(JSON_URL, opener=lambda req, timeout: SockResponse())
    finally:
        ours.close()
        peer.close()
    assert time.monotonic() - started < 2.0


class _Dripper:
    """A local TCP server that reads the request, then sends ``payload`` one byte every
    ``gap`` seconds (headers or a TLS record that never completes in time)."""

    def __init__(self, payload, gap=0.2):
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.payload = payload
        self.gap = gap
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(0.5)
            try:
                conn.recv(4096)
            except OSError:
                pass
            for b in self.payload:
                if self.stop.is_set():
                    return
                try:
                    conn.send(bytes([b]))
                except OSError:
                    return
                time.sleep(self.gap)

    def close(self):
        self.stop.set()
        self.srv.close()
        self.thread.join(5)


def test_deadline_covers_slow_response_headers(monkeypatch):
    """N1: a server dripping header bytes is cut off at the total deadline, not after
    the per-recv timeout times the number of bytes (the reviewer's slow.py)."""
    monkeypatch.setattr(net, "JSON_DEADLINE_S", 1.0)
    server = _Dripper(b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * 200 + b"\r\n")
    url = f"http://127.0.0.1:{server.port}/"
    started = time.monotonic()
    try:
        with pytest.raises(DownloadError, match="timed out"):
            net._stream(url, rule=net._Rule(url, allow_asset_host=False), max_bytes=100,
                        deadline_s=net.JSON_DEADLINE_S, accept="x", opener=None,
                        sink=lambda chunk: None)
    finally:
        server.close()
    assert time.monotonic() - started < net.JSON_DEADLINE_S + 1.0


def test_deadline_covers_slow_tls_handshake(monkeypatch):
    """A server trickling a TLS record (a 16 KiB handshake record header, then one body
    byte at a time) never completes the handshake; it ends at the deadline (the
    handshake's socket timeout is the remaining budget, and the watchdog backs it up)."""
    monkeypatch.setattr(net, "JSON_DEADLINE_S", 1.0)
    server = _Dripper(b"\x16\x03\x03\x40\x00" + b"\x00" * 200)
    started = time.monotonic()
    try:
        with pytest.raises(DownloadError, match="timed out"):
            net.fetch_json_bytes(f"https://127.0.0.1:{server.port}/catalogue.json")
    finally:
        server.close()
    assert time.monotonic() - started < net.JSON_DEADLINE_S + 1.0


def test_deadline_covers_slow_dns(monkeypatch, tmp_path):
    """getaddrinfo cannot be interrupted; it runs in a worker that is only waited on for
    the remaining budget."""
    monkeypatch.setattr(net, "WHEEL_DEADLINE_S", 0.5)
    release = threading.Event()

    def slow_getaddrinfo(*args, **kwargs):
        release.wait(5)
        raise socket.gaierror("gave up")

    monkeypatch.setattr(net.socket, "getaddrinfo", slow_getaddrinfo)
    started = time.monotonic()
    try:
        with pytest.raises(DownloadError, match="timed out"):
            net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64)
    finally:
        release.set()
    assert time.monotonic() - started < net.WHEEL_DEADLINE_S + 1.0
    assert list(tmp_path.iterdir()) == []


def test_dns_lookups_pending_are_capped(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda *a, **k: release.wait(5) or [])
    monkeypatch.setattr(net, "_DNS_WORKERS", threading.BoundedSemaphore(1))
    try:
        with pytest.raises(TimeoutError):
            net._resolve("example.invalid", 443, 0.05)
        with pytest.raises(OSError, match="too many"):
            net._resolve("example.invalid", 443, 0.05)
    finally:
        release.set()


def test_redirect_hops_share_one_deadline():
    target = "https://raw.githubusercontent.com/zfouts/opencatalog/v2/catalogue.json"
    guards = []

    class Recording(FakeHTTPS):
        def https_open(self, req):
            guards.append(getattr(req, "_opencatalog_guard", None))
            return super().https_open(req)

    handler = Recording({JSON_URL: (302, target), target: (200, b"{}")})
    opener = net._build_opener(net._Rule(JSON_URL, allow_asset_host=False), handler)
    assert net.fetch_json_bytes(JSON_URL, opener=opener) == b"{}"
    assert len(guards) == 2 and guards[0] is not None and guards[0] is guards[1]


@pytest.mark.parametrize("exc, message", [
    (urllib.error.HTTPError(JSON_URL, 404, "nf", email.message.Message(), None), "HTTP 404"),
    (urllib.error.URLError(ssl.SSLCertVerificationError("bad cert")), "TLS verification"),
    (urllib.error.URLError(socket.timeout("t")), "timed out"),
    (urllib.error.URLError(ConnectionRefusedError("refused")), "network error"),
    (socket.timeout("t"), "timed out"),
    (ConnectionResetError("reset"), "network error"),
    (RuntimeError("/secret/path token=abc"), "download failed"),
])
def test_fetch_json_errors_are_short(exc, message):
    with pytest.raises(DownloadError, match=message) as info:
        net.fetch_json_bytes(JSON_URL, opener=opener_for(raises=exc))
    assert "/secret" not in str(info.value)
    assert "token" not in str(info.value)


def test_fetch_json_final_url_other_origin_rejected():
    resp = FakeResponse(b"{}", url="https://evil.example/catalogue.json")
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(resp))


def test_fetch_json_final_url_same_origin_ok():
    resp = FakeResponse(b"{}", url="https://raw.githubusercontent.com/other/path.json")
    assert net.fetch_json_bytes(JSON_URL, opener=opener_for(resp)) == b"{}"


def test_fetch_json_final_url_asset_host_rejected():
    # The asset-host exception is for wheels only.
    resp = FakeResponse(b"{}", url=ASSET_URL)
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_json_bytes(JSON_URL, opener=opener_for(resp))


# --- redirect handling through urllib's real machinery ----------------------------


class FakeHTTPS(urllib.request.HTTPSHandler):
    """Serves canned responses; runs before the real HTTPS handler so nothing hits the
    network. ``routes`` maps url -> (code, location_or_body)."""

    handler_order = 100

    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.seen = []

    def https_open(self, req):
        url = req.full_url
        self.seen.append(url)
        if url not in self.routes:
            raise AssertionError(f"unexpected request to {url}")
        code, payload = self.routes[url]
        headers = email.message.Message()
        if code in (301, 302, 303, 307, 308):
            headers["Location"] = payload
            body = b""
        else:
            body = payload
            headers["Content-Length"] = str(len(body))
        resp = urllib.response.addinfourl(io.BytesIO(body), headers, url, code)
        resp.msg = "fake"
        return resp


def json_opener(routes, start=JSON_URL):
    handler = FakeHTTPS(routes)
    return net._build_opener(net._Rule(start, allow_asset_host=False), handler), handler


def wheel_opener(routes, start=WHEEL_URL):
    handler = FakeHTTPS(routes)
    return net._build_opener(net._Rule(start, allow_asset_host=True), handler), handler


def test_default_opener_uses_verifying_tls():
    ctx = net._ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_default_opener_wires_json_rule(monkeypatch):
    """With no injected opener, fetch_json_bytes builds one whose rule is same-origin."""
    real_build = net._build_opener
    fake = FakeHTTPS({JSON_URL: (302, "https://evil.example/c.json")})
    monkeypatch.setattr(net, "_build_opener", lambda rule: real_build(rule, fake))
    with pytest.raises(DownloadError, match="evil.example"):
        net.fetch_json_bytes(JSON_URL)
    assert fake.seen == [JSON_URL]


def test_default_opener_wires_wheel_rule(monkeypatch, tmp_path):
    body = b"wheel bytes"
    real_build = net._build_opener
    fake = FakeHTTPS({WHEEL_URL: (302, ASSET_URL), ASSET_URL: (200, body)})
    monkeypatch.setattr(net, "_build_opener", lambda rule: real_build(rule, fake))
    path = net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                           expected_sha256=hashlib.sha256(body).hexdigest())
    assert path.read_bytes() == body
    assert fake.seen == [WHEEL_URL, ASSET_URL]


def test_json_same_origin_redirect_followed():
    target = "https://raw.githubusercontent.com/zfouts/opencatalog/v2/catalogue.json"
    opener, handler = json_opener({JSON_URL: (301, target), target: (200, b"{}")})
    assert net.fetch_json_bytes(JSON_URL, opener=opener) == b"{}"
    assert handler.seen == [JSON_URL, target]


def test_json_relative_redirect_followed():
    target = "https://raw.githubusercontent.com/moved.json"
    opener, handler = json_opener({JSON_URL: (302, "/moved.json"), target: (200, b"[]")})
    assert net.fetch_json_bytes(JSON_URL, opener=opener) == b"[]"


@pytest.mark.parametrize("location", [
    "https://evil.example/catalogue.json",
    "http://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json",
    "https://raw.githubusercontent.com:8443/catalogue.json",
    "https://user@raw.githubusercontent.com/catalogue.json",
    ASSET_URL,
])
def test_json_cross_origin_redirect_rejected(location):
    opener, handler = json_opener({JSON_URL: (302, location)})
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_json_bytes(JSON_URL, opener=opener)
    assert handler.seen == [JSON_URL]  # the bad hop was never requested


def test_json_second_hop_checked_too():
    hop1 = "https://raw.githubusercontent.com/hop1.json"
    opener, handler = json_opener({JSON_URL: (302, hop1), hop1: (307, "https://evil.example/")})
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_json_bytes(JSON_URL, opener=opener)
    assert handler.seen == [JSON_URL, hop1]


def test_redirect_loop_bounded():
    a = "https://raw.githubusercontent.com/a.json"
    b = "https://raw.githubusercontent.com/b.json"
    opener, handler = json_opener({JSON_URL: (302, a), a: (302, b), b: (302, a)})
    with pytest.raises(DownloadError, match="too many redirects"):
        net.fetch_json_bytes(JSON_URL, opener=opener)
    assert len(handler.seen) == net._MAX_REDIRECTS + 1


def test_wheel_redirect_to_asset_host_followed(tmp_path):
    body = b"PK wheel"
    opener, handler = wheel_opener({WHEEL_URL: (302, ASSET_URL), ASSET_URL: (200, body)})
    path = net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                           expected_sha256=hashlib.sha256(body).hexdigest(), opener=opener)
    assert path.read_bytes() == body


def test_wheel_asset_to_asset_redirect_followed(tmp_path):
    body = b"PK wheel"
    asset2 = "https://release-assets.githubusercontent.com/other"
    opener, _ = wheel_opener({WHEEL_URL: (302, ASSET_URL), ASSET_URL: (302, asset2),
                              asset2: (200, body)})
    net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                    expected_sha256=hashlib.sha256(body).hexdigest(), opener=opener)


@pytest.mark.parametrize("location", [
    "https://evil.example/x.whl",
    "http://release-assets.githubusercontent.com/x",
    "https://release-assets.githubusercontent.com:8443/x",
    "https://user@release-assets.githubusercontent.com/x",
    "https://release-assets.githubusercontent.com.evil.example/x",
    "https://objects.githubusercontent.com/x",
    "file:///etc/passwd",
])
def test_wheel_bad_redirect_rejected_and_file_removed(tmp_path, location):
    opener, handler = wheel_opener({WHEEL_URL: (302, location)})
    with pytest.raises(DownloadError):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="0" * 64,
                        opener=opener)
    assert handler.seen == [WHEEL_URL]
    assert list(tmp_path.iterdir()) == []


def test_wheel_asset_then_offsite_rejected(tmp_path):
    opener, handler = wheel_opener({WHEEL_URL: (302, ASSET_URL),
                                    ASSET_URL: (302, "https://evil.example/x.whl")})
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="0" * 64,
                        opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_wheel_final_url_checked(tmp_path):
    resp = FakeResponse(b"data", url="https://evil.example/x.whl")
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                        expected_sha256=hashlib.sha256(b"data").hexdigest(),
                        opener=opener_for(resp))
    assert list(tmp_path.iterdir()) == []


def test_wheel_final_url_asset_host_ok(tmp_path):
    resp = FakeResponse(b"data", url=ASSET_URL)
    net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                    expected_sha256=hashlib.sha256(b"data").hexdigest(),
                    opener=opener_for(resp))


# --- download_to --------------------------------------------------------------------


def test_download_ok(tmp_path):
    body = os.urandom(200_000)
    calls = []
    path = net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                           expected_sha256=hashlib.sha256(body).hexdigest(),
                           opener=opener_for(FakeResponse(body, chunk=7000), calls=calls))
    assert path == tmp_path / WHEEL_NAME
    assert path.read_bytes() == body
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert calls[0][1] == net.WHEEL_DEADLINE_S


def test_download_sha_mismatch_removes_file(tmp_path):
    with pytest.raises(DownloadError, match="sha256 mismatch"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(FakeResponse(b"something")))
    assert not (tmp_path / WHEEL_NAME).exists()


def test_download_empty_body_removes_file(tmp_path):
    with pytest.raises(DownloadError, match="empty"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                        expected_sha256=hashlib.sha256(b"").hexdigest(),
                        opener=opener_for(FakeResponse(b"")))
    assert list(tmp_path.iterdir()) == []


def test_download_over_cap_removes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "MAX_WHEEL_BYTES", 1000)
    with pytest.raises(DownloadError, match="exceeds 1000"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(FakeResponse(b"x" * 1001, chunk=100)))
    assert list(tmp_path.iterdir()) == []


def test_download_deadline_removes_file(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(net, "_now", lambda: clock[0])

    def tick():
        clock[0] += 50.0

    with pytest.raises(DownloadError, match="timed out"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(FakeResponse(b"x" * 100, chunk=10, on_read=tick)))
    assert list(tmp_path.iterdir()) == []


def test_download_connection_drop_removes_file(tmp_path):
    with pytest.raises(DownloadError, match="network error"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(FakeResponse(b"x" * 100, chunk=10, fail_after=3)))
    assert list(tmp_path.iterdir()) == []


def test_download_http_error_removes_file(tmp_path):
    exc = urllib.error.HTTPError(WHEEL_URL, 404, "nf", email.message.Message(), None)
    with pytest.raises(DownloadError, match="HTTP 404"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(raises=exc))
    assert list(tmp_path.iterdir()) == []


def test_download_interrupt_removes_file(tmp_path):
    with pytest.raises(KeyboardInterrupt):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256="a" * 64,
                        opener=opener_for(raises=KeyboardInterrupt()))
    assert list(tmp_path.iterdir()) == []


def test_download_existing_file_is_not_touched(tmp_path):
    existing = tmp_path / WHEEL_NAME
    existing.write_bytes(b"original")
    calls = []
    with pytest.raises(DownloadError, match="already exists"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME,
                        expected_sha256=hashlib.sha256(b"new").hexdigest(),
                        opener=opener_for(FakeResponse(b"new"), calls=calls))
    assert existing.read_bytes() == b"original"
    assert calls == []  # refused before any network traffic


def test_download_symlink_is_not_followed(tmp_path):
    target = tmp_path / "victim"
    target.write_bytes(b"victim")
    dest = tmp_path / "dl"
    dest.mkdir(mode=0o700)
    link = dest / WHEEL_NAME
    link.symlink_to(target)
    with pytest.raises(DownloadError, match="already exists"):
        net.download_to(WHEEL_URL, dest, WHEEL_NAME,
                        expected_sha256=hashlib.sha256(b"evil").hexdigest(),
                        opener=opener_for(FakeResponse(b"evil")))
    assert link.is_symlink()
    assert target.read_bytes() == b"victim"


def test_download_dangling_symlink_is_not_followed(tmp_path):
    target = tmp_path / "would-be-created"
    dest = tmp_path / "dl"
    dest.mkdir(mode=0o700)
    (dest / WHEEL_NAME).symlink_to(target)
    with pytest.raises(DownloadError):
        net.download_to(WHEEL_URL, dest, WHEEL_NAME,
                        expected_sha256=hashlib.sha256(b"evil").hexdigest(),
                        opener=opener_for(FakeResponse(b"evil")))
    assert not target.exists()


@pytest.mark.parametrize("name", ["", ".", "..", "../x.whl", "a/b.whl", "a\\b.whl", "a\x00.whl"])
def test_download_rejects_bad_filename(tmp_path, name):
    with pytest.raises(DownloadError, match="file name"):
        net.download_to(WHEEL_URL, tmp_path, name, expected_sha256="a" * 64,
                        opener=opener_for(FakeResponse(b"x")))


@pytest.mark.parametrize("sha", ["A" * 64, "a" * 63, "", None, "a" * 64 + "\n"])
def test_download_rejects_bad_expected_sha(tmp_path, sha):
    with pytest.raises(DownloadError, match="sha256"):
        net.download_to(WHEEL_URL, tmp_path, WHEEL_NAME, expected_sha256=sha,
                        opener=opener_for(FakeResponse(b"x")))
    assert list(tmp_path.iterdir()) == []


def test_download_rejects_http_url(tmp_path):
    with pytest.raises(DownloadError, match="https"):
        net.download_to(WHEEL_URL.replace("https:", "http:"), tmp_path, WHEEL_NAME,
                        expected_sha256="a" * 64, opener=opener_for(FakeResponse(b"x")))


def test_sha256_file(tmp_path):
    data = os.urandom(3 * 1024 * 1024 + 5)
    p = tmp_path / "f"
    p.write_bytes(data)
    assert net.sha256_file(p) == hashlib.sha256(data).hexdigest()


# --- GitHub release API and .sha256 assets (S2, S3) -----------------------------------

API_URL = "https://api.github.com/repos/texasmesh/openhop-opencatalog-plugin/releases?per_page=30"
SHA_URL = WHEEL_URL + ".sha256"


def test_api_json_ok_sends_github_accept():
    calls = []
    assert net.fetch_github_api_json(API_URL, opener=opener_for(FakeResponse(b"[]"),
                                                                calls=calls)) == b"[]"
    request, timeout = calls[0]
    assert request.get_header("Accept") == "application/vnd.github+json"
    assert request.get_header("User-agent") == "openhop-opencatalog"
    assert timeout == net.JSON_DEADLINE_S


@pytest.mark.parametrize("url", [
    JSON_URL,
    "http://api.github.com/repos/x/y/releases",
    "https://api.github.com:8443/repos/x/y/releases",
    "https://user@api.github.com/repos/x/y/releases",
    "https://api.github.com.evil.example/repos/x/y/releases",
    "https://github.com/repos/x/y/releases",
    None,
])
def test_api_json_only_api_github_com(url):
    calls = []
    with pytest.raises(DownloadError):
        net.fetch_github_api_json(url, opener=opener_for(FakeResponse(b"[]"), calls=calls))
    assert calls == []


def test_api_json_capped():
    body = b" " * (net.MAX_RELEASES_JSON_BYTES + 1)
    with pytest.raises(DownloadError, match="exceeds"):
        net.fetch_github_api_json(API_URL, opener=opener_for(FakeResponse(body,
                                                                          chunk=64 * 1024)))


@pytest.mark.parametrize("location", [
    "https://evil.example/releases",
    ASSET_URL,
    "https://github.com/texasmesh/openhop-opencatalog-plugin/releases",
])
def test_api_json_cross_origin_redirect_refused(location):
    opener, handler = json_opener({API_URL: (302, location)}, start=API_URL)
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_github_api_json(API_URL, opener=opener)
    assert handler.seen == [API_URL]


def test_api_json_same_origin_redirect_followed():
    moved = "https://api.github.com/repositories/1/releases?per_page=30"
    opener, handler = json_opener({API_URL: (301, moved), moved: (200, b"[]")}, start=API_URL)
    assert net.fetch_github_api_json(API_URL, opener=opener) == b"[]"


def test_default_opener_wires_api_rule(monkeypatch):
    real_build = net._build_opener
    fake = FakeHTTPS({API_URL: (302, "https://evil.example/r")})
    monkeypatch.setattr(net, "_build_opener", lambda rule: real_build(rule, fake))
    with pytest.raises(DownloadError, match="evil.example"):
        net.fetch_github_api_json(API_URL)


def test_release_text_follows_asset_redirect():
    opener, handler = wheel_opener({SHA_URL: (302, ASSET_URL), ASSET_URL: (200, b"ab\n")},
                                   start=SHA_URL)
    assert net.fetch_release_text(SHA_URL, opener=opener) == b"ab\n"
    assert handler.seen == [SHA_URL, ASSET_URL]


def test_release_text_offsite_redirect_refused():
    opener, handler = wheel_opener({SHA_URL: (302, "https://evil.example/x")}, start=SHA_URL)
    with pytest.raises(DownloadError, match="redirect not allowed"):
        net.fetch_release_text(SHA_URL, opener=opener)


@pytest.mark.parametrize("url", [
    "https://evil.example/x.sha256", ASSET_URL, "http://github.com/x.sha256", API_URL])
def test_release_text_only_github_com(url):
    calls = []
    with pytest.raises(DownloadError):
        net.fetch_release_text(url, opener=opener_for(FakeResponse(b"x"), calls=calls))
    assert calls == []


def test_release_text_capped():
    body = b"a" * (net.MAX_SHA_FILE_BYTES + 1)
    with pytest.raises(DownloadError, match="exceeds"):
        net.fetch_release_text(SHA_URL, opener=opener_for(FakeResponse(body)))
