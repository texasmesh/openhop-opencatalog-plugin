"""openCatalog's own GitHub releases (S1-S3, S6). No network: an injected opener."""

from __future__ import annotations

import io
import json

import pytest

from opencatalog import selfupdate
from opencatalog.constants import (
    PLUGIN_ID,
    SELF_RELEASES_URL,
    SELF_REPOSITORIES,
    SELF_REPOSITORY,
)
from opencatalog.errors import ReleaseError

SHA = "0123456789abcdef" * 4
GH = f"https://github.com/{SELF_REPOSITORY}/releases/download"


def wheel_name(version):
    return f"openhop_opencatalog_plugin-{version}-py3-none-any.whl"


def asset(name, url):
    return {"name": name, "browser_download_url": url}


def release(version="1.2.0", *, tag=None, draft=False, prerelease=False, assets=None):
    tag = tag if tag is not None else f"v{version}"
    name = wheel_name(version)
    if assets is None:
        assets = [asset(name, f"{GH}/{tag}/{name}"),
                  asset(name + ".sha256", f"{GH}/{tag}/{name}.sha256"),
                  asset("sbom.cdx.json", f"{GH}/{tag}/sbom.cdx.json"),
                  asset("catalogue-entry.json", f"{GH}/{tag}/catalogue-entry.json")]
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease, "assets": assets}


def versions(data):
    r = selfupdate.pick_release(data)
    return r.version if r is not None else None


# ------------------------------------------------------------- picking ----


def test_picks_newest_by_pep440_not_list_order():
    data = [release("1.9.0"), release("1.10.0"), release("1.2.0")]
    r = selfupdate.pick_release(data)
    assert r.version == "1.10.0" and r.tag == "v1.10.0"
    assert r.wheel_url == f"{GH}/v1.10.0/{wheel_name('1.10.0')}"
    assert r.sha256_url == r.wheel_url + ".sha256"


def test_tag_without_v():
    assert versions([release("1.3.0", tag="1.3.0")]) == "1.3.0"


@pytest.mark.parametrize("skipped", [
    release("2.0.0", draft=True),
    release("2.0.0", prerelease=True),
    release("2.0.0+edge.12", tag="edge", prerelease=True),
    release("2.0.0+edge.12", tag="edge"),               # edge, even if not flagged
    release("2.0.0+edge.12"),                           # a local version
    release("2.0.0rc1"),                                # PEP 440 pre-release
    release("2.0.0.dev3"),
    {**release("2.0.0"), "draft": None},                # flags must be real false
    {k: v for k, v in release("2.0.0").items() if k != "prerelease"},
    release("not-a-version", tag="vnot-a-version"),     # not PEP 440
    release("2.0.0", tag=""),
    "a string",
    None,
])
def test_skipped_releases(skipped):
    assert versions([release("1.2.0"), skipped]) == "1.2.0"


def assets_for(version, *names, tag=None):
    tag = tag or f"v{version}"
    return [asset(n, f"{GH}/{tag}/{n}") for n in names]


W = wheel_name("2.0.0")


@pytest.mark.parametrize("assets", [
    assets_for("2.0.0", W),                                          # no .sha256
    assets_for("2.0.0", W + ".sha256"),                              # no wheel
    assets_for("2.0.0", W, W + ".sha256", wheel_name("2.0.0") .replace("py3", "py2")),
    assets_for("2.0.0", W, W + ".sha256", W + ".sha256"),            # two sums
    assets_for("2.0.0", W, "SHA256SUMS"),                            # another sums name
    assets_for("2.0.0", wheel_name("2.0.1"), wheel_name("2.0.1") + ".sha256"),  # version
    assets_for("2.0.0", "other_plugin-2.0.0-py3-none-any.whl",
               "other_plugin-2.0.0-py3-none-any.whl.sha256"),
    "not a list",
])
def test_missing_or_extra_assets_skipped(assets):
    assert versions([release("1.2.0"), release("2.0.0", assets=assets)]) == "1.2.0"


@pytest.mark.parametrize("wheel_url", [
    f"https://github.com/evil/fork/releases/download/v2.0.0/{W}",    # another repo
    f"https://evil.example/{SELF_REPOSITORY}/releases/download/v2.0.0/{W}",
    f"http://github.com/{SELF_REPOSITORY}/releases/download/v2.0.0/{W}",
    f"{GH}/v2.0.0/{W}?x=1",
    f"{GH}/v9.9.9/{W}",                                              # another tag
    f"{GH}/v2.0.0/sub/{W}",
])
def test_wheel_url_outside_the_release_rejected(wheel_url):
    data = release("2.0.0", assets=[asset(W, wheel_url),
                                    asset(W + ".sha256", wheel_url + ".sha256")])
    assert versions([release("1.2.0"), data]) == "1.2.0"


def test_sha_url_must_sit_next_to_the_wheel():
    data = release("2.0.0", assets=[
        asset(W, f"{GH}/v2.0.0/{W}"),
        asset(W + ".sha256", f"https://github.com/evil/fork/releases/download/v2.0.0/{W}.sha256")])
    assert versions([release("1.2.0"), data]) == "1.2.0"


def test_no_usable_release():
    assert selfupdate.pick_release([]) is None
    assert selfupdate.pick_release([release("1.0.0", draft=True)]) is None


@pytest.mark.parametrize("data", [{"message": "rate limited"}, "x", None, 5])
def test_not_a_list_is_an_error(data):
    with pytest.raises(ReleaseError):
        selfupdate.pick_release(data)


# ---------------------------------------------------------- sha256 file ----


@pytest.mark.parametrize("body", [
    SHA.encode(),
    (SHA + "\n").encode(),
    f"{SHA}  {W}\n".encode(),
    f"{SHA} *{W}\n".encode(),
    f"{SHA} {W}".encode(),
])
def test_sha_file_accepted(body):
    assert selfupdate.parse_sha_file(body, W) == SHA


@pytest.mark.parametrize("body", [
    b"",
    b"\n",
    SHA.upper().encode(),                                 # lowercase only
    SHA[:-1].encode(),
    (SHA + "0").encode(),
    f"{SHA}  other.whl\n".encode(),                       # another file's digest
    f"{SHA}  {W}\n{SHA}  {W}\n".encode(),                 # more than one line
    f"{SHA}\n\n".encode(),
    f"  {SHA}".encode(),
    f"{SHA}   {W}".encode(),
    f"{SHA}\t{W}".encode(),
    f"{SHA}  {W} extra".encode(),
    f"{SHA}\r\n".encode(),
    "é".encode(),
])
def test_bad_sha_line_rejected(body):
    with pytest.raises(ReleaseError, match=".sha256"):
        selfupdate.parse_sha_file(body, W)


# --------------------------------------------------------------- check ----


class Response(io.BytesIO):
    status = 200
    length = None

    def __init__(self, body, url):
        super().__init__(body)
        self._url = url

    def geturl(self):
        return self._url


def web(routes, seen=None):
    def opener(request, timeout):
        url = request.full_url
        if seen is not None:
            seen.append(url)
        if url not in routes:
            raise ConnectionRefusedError("no route")
        body = routes[url]
        return Response(body if isinstance(body, bytes) else json.dumps(body).encode(), url)
    return opener


def test_check_newer_builds_a_pinned_entry():
    rel = release("1.2.0")
    seen = []
    name = wheel_name("1.2.0")
    out = selfupdate.check("1.1.1", opener=web({
        SELF_RELEASES_URL: [rel, release("1.1.1")],
        f"{GH}/v1.2.0/{name}.sha256": f"{SHA}  {name}\n".encode()}, seen))
    assert out.latest == "1.2.0"
    e = out.entry
    assert (e.id, e.name, e.repository, e.version, e.sha256) == \
        (PLUGIN_ID, "openCatalog", SELF_REPOSITORY, "1.2.0", SHA)
    assert e.wheel_url == f"{GH}/v1.2.0/{name}" and e.wheel_filename == name
    assert seen == [SELF_RELEASES_URL, f"{GH}/v1.2.0/{name}.sha256"]


TM = "https://github.com/texasmesh/openhop-opencatalog-plugin/releases/download"


def test_check_after_move_to_texasmesh_builds_its_entry():
    # Once the repo is transferred, GitHub lists its assets under texasmesh/.
    name = wheel_name("1.3.0")
    rel = release("1.3.0", assets=[asset(name, f"{TM}/v1.3.0/{name}"),
                                   asset(name + ".sha256", f"{TM}/v1.3.0/{name}.sha256")])
    seen = []
    out = selfupdate.check("1.2.0", opener=web({
        SELF_RELEASES_URL: [rel, release("1.2.0")],
        f"{TM}/v1.3.0/{name}.sha256": f"{SHA}  {name}\n".encode()}, seen))
    e = out.entry
    assert (e.repository, e.version, e.sha256) == \
        ("texasmesh/openhop-opencatalog-plugin", "1.3.0", SHA)
    assert e.wheel_url == f"{TM}/v1.3.0/{name}"
    assert seen == [SELF_RELEASES_URL, f"{TM}/v1.3.0/{name}.sha256"]


ZF = "https://github.com/zfouts/openhop-opencatalog-plugin/releases/download"


def test_release_list_is_asked_of_texasmesh_first():
    """1.2.3: texasmesh is canonical (the release list, the page); zfouts is still accepted."""
    assert SELF_REPOSITORIES == ("texasmesh/openhop-opencatalog-plugin",
                                 "zfouts/openhop-opencatalog-plugin")
    assert SELF_REPOSITORY == "texasmesh/openhop-opencatalog-plugin"
    assert SELF_RELEASES_URL == ("https://api.github.com/repos/texasmesh/"
                                 "openhop-opencatalog-plugin/releases?per_page=30")


def test_check_still_takes_assets_named_under_zfouts():
    # Still accepted until the field has updated: a release listing its assets under zfouts/.
    name = wheel_name("1.3.0")
    rel = release("1.3.0", assets=[asset(name, f"{ZF}/v1.3.0/{name}"),
                                   asset(name + ".sha256", f"{ZF}/v1.3.0/{name}.sha256")])
    seen = []
    out = selfupdate.check("1.2.0", opener=web({
        SELF_RELEASES_URL: [rel, release("1.2.0")],
        f"{ZF}/v1.3.0/{name}.sha256": f"{SHA}  {name}\n".encode()}, seen))
    e = out.entry
    assert (e.repository, e.version, e.wheel_url) == \
        ("zfouts/openhop-opencatalog-plugin", "1.3.0", f"{ZF}/v1.3.0/{name}")
    assert seen == [SELF_RELEASES_URL, f"{ZF}/v1.3.0/{name}.sha256"]


@pytest.mark.parametrize("owner_repo", ["texasmesh/other", "evil/openhop-opencatalog-plugin",
                                        "zfouts/other", "TexasMesh/openhop-opencatalog-plugin"])
def test_release_in_lookalike_repository_skipped(owner_repo):
    base = f"https://github.com/{owner_repo}/releases/download/v2.0.0"
    rel = release("2.0.0", assets=[asset(W, f"{base}/{W}"),
                                   asset(W + ".sha256", f"{base}/{W}.sha256")])
    assert versions([release("1.2.0"), rel]) == "1.2.0"


@pytest.mark.parametrize("current", ["1.2.0", "1.3.0", "not a version"])
def test_check_not_newer_reads_no_sha_and_offers_nothing(current):
    seen = []
    out = selfupdate.check(current, opener=web({SELF_RELEASES_URL: [release("1.2.0")]}, seen))
    assert out == selfupdate.SelfCheck("1.2.0", None)
    assert seen == [SELF_RELEASES_URL]


def test_check_no_release():
    out = selfupdate.check("1.0.0", opener=web({SELF_RELEASES_URL: []}))
    assert out == selfupdate.SelfCheck(None, None)


@pytest.mark.parametrize("routes,needle", [
    ({}, "GitHub release check failed: network error"),
    ({SELF_RELEASES_URL: b"<html>"}, "not valid JSON"),
    ({SELF_RELEASES_URL: {"message": "API rate limit exceeded"}}, "not a list"),
    ({SELF_RELEASES_URL: [release("1.2.0")]}, "could not read the release's .sha256 file"),
    ({SELF_RELEASES_URL: [release("1.2.0")],
      f"{GH}/v1.2.0/{wheel_name('1.2.0')}.sha256": b"nope"}, ".sha256 file is not"),
])
def test_check_errors_are_short_release_errors(routes, needle):
    with pytest.raises(ReleaseError, match=needle) as info:
        selfupdate.check("1.0.0", opener=web(routes))
    assert "Traceback" not in str(info.value) and len(str(info.value)) < 200


@pytest.mark.parametrize("value,want", [
    ("2026-12-15T10:00:00Z", 1797328800.0),
    ("2026-12-15T12:00:00+02:00", 1797328800.0),
    ("2026-12-15T10:00:00", None),          # no zone
    ("yesterday", None),
    ("", None),
    (None, None),
    (1797328800, None),
])
def test_github_time(value, want):
    assert selfupdate.parse_github_time(value) == want


T_PUB, T_WHEEL, T_SUM = "2026-12-15T10:00:00Z", "2026-12-15T09:59:00Z", "2026-12-15T09:59:30Z"


def timed(version="1.2.0", *, pub=T_PUB, wheel=T_WHEEL, sums=T_SUM):
    rel = release(version)
    rel["published_at"] = pub
    rel["assets"][0]["updated_at"] = wheel
    rel["assets"][1]["updated_at"] = sums
    return rel


@pytest.mark.parametrize("kw,want", [
    ({}, 1797328800.0),                                           # published last
    ({"wheel": "2026-12-16T08:00:00Z"}, 1797408000.0),            # wheel replaced later
    ({"sums": "2026-12-16T09:00:00Z"}, 1797411600.0),             # .sha256 replaced later
    ({"pub": None}, None),                                        # any time missing:
    ({"wheel": None}, None),                                      # never automatic
    ({"sums": "not a time"}, None),
])
def test_released_at_is_the_latest_of_release_and_files(kw, want):
    out = selfupdate.check("1.2.0", opener=web({SELF_RELEASES_URL: [timed(**kw)]}))
    assert out.released_at == want


def test_check_reports_released_at_when_newer():
    name = wheel_name("1.2.0")
    out = selfupdate.check("1.0.0", opener=web({
        SELF_RELEASES_URL: [timed()],
        f"{GH}/v1.2.0/{name}.sha256": f"{SHA}  {name}\n".encode()}))
    assert out.entry is not None and out.released_at == 1797328800.0
