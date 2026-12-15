"""Wheel download and inspection (N2, W1-W3). Test wheels are built with zipfile."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import warnings
import zipfile
from collections import namedtuple

import pytest

from opencatalog import wheel
from opencatalog.catalogue import CatalogueEntry
from opencatalog.constants import MAX_MANIFEST_BYTES, MAX_WHEEL_BYTES, MAX_ZIP_MEMBERS
from opencatalog.errors import DownloadError, WheelError

PID = "openhop.openbot"
DATA = "openhop_openbot_plugin-2.1.0.data/data"
MANIFEST_PATH = f"{DATA}/share/openhop/plugins/{PID}/openhop-plugin.json"
WHEEL_NAME = "openhop_openbot_plugin-2.1.0-py3-none-any.whl"
WHEEL_URL = ("https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
             + WHEEL_NAME)


def make_entry(**changes):
    base = dict(id=PID, name="OpenBot", description="", repository="zfouts/openhop-openbot-plugin",
                version="2.1.0", wheel_url=WHEEL_URL, sha256="a" * 64)
    base.update(changes)
    return CatalogueEntry(**base)


def build_wheel(path, members=None, *, manifest=None, manifest_path=MANIFEST_PATH):
    """members: list of (name, bytes). By default a minimal valid wheel."""
    if members is None:
        body = manifest if manifest is not None else {"id": PID, "version": "2.1.0"}
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        members = [
            ("openbot/__init__.py", b""),
            (manifest_path, body),
            ("openhop_openbot_plugin-2.1.0.dist-info/METADATA", b"Name: x\n"),
        ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns on duplicate names
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in members:
                zf.writestr(name, data)
    return path


# --- read_manifest ------------------------------------------------------------------


def test_read_manifest_ok(tmp_path):
    p = build_wheel(tmp_path / "w.whl", manifest={"id": PID, "version": "2.1.0", "x": [1]})
    assert wheel.read_manifest(p, PID) == {"id": PID, "version": "2.1.0", "x": [1]}


def test_read_manifest_never_extracts(tmp_path):
    p = build_wheel(tmp_path / "w.whl")
    before = sorted(os.listdir(tmp_path))
    wheel.read_manifest(p, PID)
    assert sorted(os.listdir(tmp_path)) == before


def test_read_manifest_exactly_at_size_cap(tmp_path):
    empty = json.dumps({"id": PID, "version": "2.1.0", "pad": ""})
    body = json.dumps({"id": PID, "version": "2.1.0",
                       "pad": "p" * (MAX_MANIFEST_BYTES - len(empty))})
    assert len(body) == MAX_MANIFEST_BYTES
    p = build_wheel(tmp_path / "w.whl", manifest=body)
    assert wheel.read_manifest(p, PID)["id"] == PID


@pytest.mark.parametrize("content", [b"", b"not a zip at all", b"PK\x03\x04garbage"])
def test_bad_zip(tmp_path, content):
    p = tmp_path / "w.whl"
    p.write_bytes(content)
    with pytest.raises(WheelError, match="not a readable zip"):
        wheel.read_manifest(p, PID)


def test_missing_file(tmp_path):
    with pytest.raises(WheelError):
        wheel.read_manifest(tmp_path / "nope.whl", PID)


def test_too_many_members(tmp_path):
    members = [(f"f{i}", b"") for i in range(MAX_ZIP_MEMBERS)]
    members.append((MANIFEST_PATH, json.dumps({"id": PID, "version": "2.1.0"})))
    p = build_wheel(tmp_path / "w.whl", members)
    with pytest.raises(WheelError, match="more than"):
        wheel.read_manifest(p, PID)


def test_member_count_at_limit_ok(tmp_path):
    members = [(f"f{i}", b"") for i in range(MAX_ZIP_MEMBERS - 1)]
    members.append((MANIFEST_PATH, json.dumps({"id": PID, "version": "2.1.0"})))
    p = build_wheel(tmp_path / "w.whl", members)
    assert wheel.read_manifest(p, PID)["id"] == PID


def test_duplicate_member_names(tmp_path):
    m = json.dumps({"id": PID, "version": "2.1.0"})
    p = build_wheel(tmp_path / "w.whl", [("a.py", b"1"), ("a.py", b"2"), (MANIFEST_PATH, m)])
    with pytest.raises(WheelError, match="duplicate"):
        wheel.read_manifest(p, PID)


def test_duplicate_manifest_member(tmp_path):
    m = json.dumps({"id": PID, "version": "2.1.0"})
    evil = json.dumps({"id": PID, "version": "9.9.9"})
    p = build_wheel(tmp_path / "w.whl", [(MANIFEST_PATH, m), (MANIFEST_PATH, evil)])
    with pytest.raises(WheelError, match="duplicate"):
        wheel.read_manifest(p, PID)


@pytest.mark.parametrize("name", [
    "../evil.py",
    "a/../../evil.py",
    "a/..",
    "/etc/passwd",
    "a\\..\\evil.py",
    "a\\b.py",
])
def test_unsafe_member_paths(tmp_path, name):
    m = json.dumps({"id": PID, "version": "2.1.0"})
    p = build_wheel(tmp_path / "w.whl", [(name, b"x"), (MANIFEST_PATH, m)])
    with pytest.raises(WheelError, match="unsafe path"):
        wheel.read_manifest(p, PID)


def test_dotdot_inside_a_name_is_fine(tmp_path):
    m = json.dumps({"id": PID, "version": "2.1.0"})
    p = build_wheel(tmp_path / "w.whl", [("a/b..c.py", b"x"), (MANIFEST_PATH, m)])
    assert wheel.read_manifest(p, PID)["id"] == PID


def test_no_manifest(tmp_path):
    p = build_wheel(tmp_path / "w.whl", [("a.py", b"")])
    with pytest.raises(WheelError, match="exactly one"):
        wheel.read_manifest(p, PID)


@pytest.mark.parametrize("second", [
    f"{DATA}/share/openhop/plugins/other/openhop-plugin.json",
    "openbot/openhop-plugin.json",
    "openhop-plugin.json",
    "openbot/evil-openhop-plugin.json",
])
def test_two_manifests(tmp_path, second):
    m = json.dumps({"id": PID, "version": "2.1.0"})
    p = build_wheel(tmp_path / "w.whl", [(MANIFEST_PATH, m), (second, m)])
    with pytest.raises(WheelError, match="exactly one"):
        wheel.read_manifest(p, PID)


@pytest.mark.parametrize("path", [
    "openhop-plugin.json",
    f"share/openhop/plugins/{PID}/openhop-plugin.json",
    f"{DATA}/share/openhop/plugins/other.plugin/openhop-plugin.json",
    f"{DATA}/share/openhop/plugins/{PID}/sub/openhop-plugin.json",
    f"x/{DATA}/share/openhop/plugins/{PID}/openhop-plugin.json",
    f"openhop_openbot_plugin-2.1.0.data/purelib/share/openhop/plugins/{PID}/openhop-plugin.json",
    f".data/data/share/openhop/plugins/{PID}/openhop-plugin.json",
    f"{DATA}/share/openhop/plugins/{PID}/xopenhop-plugin.json",
    f"{DATA}/share/openhop/plugins/{PID.replace('.', 'X')}/openhop-plugin.json",
])
def test_manifest_wrong_path(tmp_path, path):
    p = build_wheel(tmp_path / "w.whl", manifest_path=path)
    with pytest.raises(WheelError, match="is not at"):
        wheel.read_manifest(p, PID)


def test_manifest_path_must_match_expected_id(tmp_path):
    p = build_wheel(tmp_path / "w.whl")
    with pytest.raises(WheelError, match="is not at"):
        wheel.read_manifest(p, "openhop.other")


@pytest.mark.parametrize("bad_id", ["", "Bad", "../x", "a/b", None, f"{PID}\n"])
def test_invalid_expected_id(tmp_path, bad_id):
    p = build_wheel(tmp_path / "w.whl")
    with pytest.raises(WheelError, match="invalid plugin id"):
        wheel.read_manifest(p, bad_id)


def test_oversized_manifest(tmp_path):
    body = json.dumps({"id": PID, "version": "2.1.0", "pad": "p" * MAX_MANIFEST_BYTES})
    p = build_wheel(tmp_path / "w.whl", manifest=body)
    with pytest.raises(WheelError, match="larger than"):
        wheel.read_manifest(p, PID)


def test_oversized_manifest_lying_header_is_bounded(tmp_path):
    """file_size in the central directory says small, the stream is large: the bounded
    read still stops (zipfile also flags the mismatch)."""
    body = json.dumps({"id": PID, "version": "2.1.0", "pad": "p" * (2 * MAX_MANIFEST_BYTES)})
    p = build_wheel(tmp_path / "w.whl", manifest=body)
    raw = bytearray(p.read_bytes())
    with zipfile.ZipFile(p) as zf:
        info = zf.getinfo(MANIFEST_PATH)
    # Patch the uncompressed size in the central directory entry for the manifest.
    name = MANIFEST_PATH.encode()
    idx = raw.find(name, raw.find(b"PK\x01\x02"))
    cd = raw.rfind(b"PK\x01\x02", 0, idx)
    raw[cd + 24:cd + 28] = (100).to_bytes(4, "little")
    p.write_bytes(bytes(raw))
    assert info.file_size > MAX_MANIFEST_BYTES
    with pytest.raises(WheelError):
        wheel.read_manifest(p, PID)


@pytest.mark.parametrize("body, match", [
    (b"\xff\xfe\x00", "UTF-8 JSON"),
    (b"{not json", "UTF-8 JSON"),
    (b"[" * 20000 + b"]" * 20000, "UTF-8 JSON|object"),
    (b'["id", "version"]', "JSON object"),
    (b'"string"', "JSON object"),
])
def test_bad_manifest_content(tmp_path, body, match):
    p = build_wheel(tmp_path / "w.whl", manifest=body)
    with pytest.raises(WheelError, match=match):
        wheel.read_manifest(p, PID)


def test_corrupt_manifest_crc(tmp_path):
    p = tmp_path / "w.whl"
    # stored (uncompressed) so we can flip a byte of the data in place
    with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(MANIFEST_PATH, b'{"id": "openhop.openbot", "version": "2.1.0"}')
    raw = bytearray(p.read_bytes())
    i = raw.find(b'"version"')
    raw[i + 1] = ord("V")
    p.write_bytes(bytes(raw))
    with pytest.raises(WheelError, match="not a readable zip"):
        wheel.read_manifest(p, PID)


# --- verify_manifest ----------------------------------------------------------------


def test_verify_manifest_ok_with_whitespace():
    wheel.verify_manifest({"id": f" {PID} ", "version": "2.1.0\n"}, make_entry())


@pytest.mark.parametrize("manifest, match", [
    ({"id": "openhop.other", "version": "2.1.0"}, "id does not match"),
    ({"version": "2.1.0"}, "id does not match"),
    ({"id": 1, "version": "2.1.0"}, "id does not match"),
    ({"id": PID, "version": "2.1.1"}, "version does not match"),
    ({"id": PID, "version": "2.1"}, "version does not match"),  # no PEP 440 normalising
    ({"id": PID, "version": "v2.1.0"}, "version does not match"),
    ({"id": PID}, "version does not match"),
    ({"id": PID, "version": 2.1}, "version does not match"),
    ([], "JSON object"),
])
def test_verify_manifest_mismatch(manifest, match):
    with pytest.raises(WheelError, match=match):
        wheel.verify_manifest(manifest, make_entry())


def test_read_then_verify_mismatched_wheel(tmp_path):
    p = build_wheel(tmp_path / "w.whl", manifest={"id": PID, "version": "2.0.0"})
    with pytest.raises(WheelError, match="version"):
        wheel.verify_manifest(wheel.read_manifest(p, PID), make_entry())


# --- directories and disk space -----------------------------------------------------


def test_make_private_dir(tmp_path):
    root = tmp_path / "data" / "downloads"
    d1 = wheel.make_private_dir(root)
    d2 = wheel.make_private_dir(root)
    assert d1 != d2 and d1.parent == root and d2.parent == root
    for d in (d1, d2):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
        assert list(d.iterdir()) == []


def test_clear_downloads(tmp_path):
    root = tmp_path / "downloads"
    root.mkdir()
    keep = tmp_path / "outside"
    keep.mkdir()
    (keep / "precious").write_text("x")
    (root / "file.whl").write_text("x")
    sub = root / "dl-abc"
    sub.mkdir()
    (sub / "nested.whl").write_text("x")
    (root / "link-to-outside").symlink_to(keep)
    wheel.clear_downloads(root)
    assert root.is_dir() and list(root.iterdir()) == []
    assert (keep / "precious").exists()


def test_clear_downloads_root_symlink_not_followed(tmp_path):
    keep = tmp_path / "outside"
    keep.mkdir()
    (keep / "precious").write_text("x")
    root = tmp_path / "downloads"
    root.symlink_to(keep)
    wheel.clear_downloads(root)
    assert not root.exists() and not root.is_symlink()
    assert (keep / "precious").exists()


def test_clear_downloads_missing_is_fine(tmp_path):
    wheel.clear_downloads(tmp_path / "nope")


Usage = namedtuple("Usage", "total used free")


def test_check_free_space(monkeypatch, tmp_path):
    monkeypatch.setattr(wheel.shutil, "disk_usage", lambda p: Usage(0, 0, 1000))
    wheel.check_free_space(tmp_path, 1000)
    with pytest.raises(DownloadError, match="not enough free disk space"):
        wheel.check_free_space(tmp_path, 1001)


def test_check_free_space_error(monkeypatch, tmp_path):
    def boom(p):
        raise FileNotFoundError(str(p))

    monkeypatch.setattr(wheel.shutil, "disk_usage", boom)
    with pytest.raises(DownloadError, match="could not check") as info:
        wheel.check_free_space(tmp_path / "secret", 1)
    assert "secret" not in str(info.value)


# --- download_wheel -----------------------------------------------------------------


class FakeResponse:
    def __init__(self, body, url):
        self._buf = io.BytesIO(body)
        self.url = url
        self.status = 200
        self.length = None

    def geturl(self):
        return self.url

    def read1(self, n):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def serving(body, calls=None):
    def opener(request, timeout):
        if calls is not None:
            calls.append(request.full_url)
        return FakeResponse(body, request.full_url)

    return opener


def test_download_wheel_ok(tmp_path):
    body = build_wheel(tmp_path / "src.whl").read_bytes()
    entry = make_entry(sha256=hashlib.sha256(body).hexdigest())
    d = wheel.make_private_dir(tmp_path / "downloads")
    calls = []
    path = wheel.download_wheel(entry, d, opener=serving(body, calls))
    assert path == d / WHEEL_NAME
    assert path.read_bytes() == body
    assert calls == [WHEEL_URL]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    wheel.verify_manifest(wheel.read_manifest(path, entry.id), entry)
    assert wheel.net.sha256_file(path) == entry.sha256


def test_download_wheel_sha_mismatch_leaves_nothing(tmp_path):
    d = wheel.make_private_dir(tmp_path / "downloads")
    with pytest.raises(DownloadError, match="sha256 mismatch"):
        wheel.download_wheel(make_entry(sha256="b" * 64), d, opener=serving(b"PK data"))
    assert list(d.iterdir()) == []


@pytest.mark.parametrize("url", [
    "https://evil.example/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/" + WHEEL_NAME,
    "https://github.com/other/repo/releases/download/v2.1.0/" + WHEEL_NAME,
    "https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
    "openhop_openbot_plugin-2.0.0-py3-none-any.whl",
    "https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
    "openhop%20openbot-2.1.0-py3-none-any.whl",
    "https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
    "a;b-2.1.0-x.whl",
    WHEEL_URL + "?token=1",
])
def test_download_wheel_rejects_url(tmp_path, url):
    d = wheel.make_private_dir(tmp_path / "downloads")
    calls = []
    with pytest.raises(DownloadError) as info:
        wheel.download_wheel(make_entry(wheel_url=url), d, opener=serving(b"x", calls))
    assert calls == []
    assert "token" not in str(info.value)


def test_download_wheel_rejects_bad_sha(tmp_path):
    d = wheel.make_private_dir(tmp_path / "downloads")
    with pytest.raises(DownloadError, match="sha256"):
        wheel.download_wheel(make_entry(sha256="A" * 64), d, opener=serving(b"x"))


def test_download_wheel_checks_free_space(tmp_path, monkeypatch):
    seen = []

    def usage(p):
        seen.append(p)
        return Usage(0, 0, 2 * MAX_WHEEL_BYTES - 1)

    monkeypatch.setattr(wheel.shutil, "disk_usage", usage)
    d = wheel.make_private_dir(tmp_path / "downloads")
    calls = []
    with pytest.raises(DownloadError, match="not enough free disk space"):
        wheel.download_wheel(make_entry(), d, opener=serving(b"x", calls))
    assert calls == [] and seen


def test_download_wheel_requires_private_dir(tmp_path):
    d = tmp_path / "open"
    d.mkdir()
    os.chmod(d, 0o755)
    with pytest.raises(DownloadError, match="not private"):
        wheel.download_wheel(make_entry(), d, opener=serving(b"x"))
    link = tmp_path / "link"
    link.symlink_to(wheel.make_private_dir(tmp_path / "downloads"))
    with pytest.raises(DownloadError, match="not a directory"):
        wheel.download_wheel(make_entry(), link, opener=serving(b"x"))
    with pytest.raises(DownloadError, match="missing"):
        wheel.download_wheel(make_entry(), tmp_path / "nope", opener=serving(b"x"))


def test_download_wheel_existing_file_refused(tmp_path):
    d = wheel.make_private_dir(tmp_path / "downloads")
    (d / WHEEL_NAME).write_bytes(b"planted")
    with pytest.raises(DownloadError, match="already exists"):
        wheel.download_wheel(make_entry(sha256=hashlib.sha256(b"x").hexdigest()), d,
                             opener=serving(b"x"))
    assert (d / WHEEL_NAME).read_bytes() == b"planted"
