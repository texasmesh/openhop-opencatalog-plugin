"""Schema-2 catalogue validation (C1-C3) and the caching client."""

from __future__ import annotations

import copy
import io
import json
import threading

import pytest

from opencatalog import catalogue as cat
from opencatalog.catalogue import (
    Catalogue,
    CatalogueClient,
    CatalogueEntry,
    CatalogueSource,
    parse_catalogue,
    resolve_catalogue_source,
    same_catalogue_url,
    validate_wheel_url,
)
from opencatalog.constants import (
    DEFAULT_CATALOGUE_URL,
    LEGACY_DEFAULT_CATALOGUE_URL,
    MAX_CATALOGUE_WARNINGS,
)
from opencatalog.errors import CatalogueError

URL = "https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json"
SHA = "3" * 64
OPENBOT = {
    "id": "openhop.openbot",
    "name": "OpenBot",
    "description": "A bot for the mesh.",
    "repository": "zfouts/openhop-openbot-plugin",
    "category": "bot",
    "logo": "https://raw.githubusercontent.com/zfouts/openhop-openbot-plugin/main/ui/icon.png",
    "homepage": "https://github.com/zfouts/openhop-openbot-plugin",
    "tags": ["mesh", "bot"],
    "distribution": "openhop-openbot-plugin",
    "source_revision": "0123456789abcdef0123456789abcdef01234567",
    "min_repeater_version": "1.1.4",
    "version": "2.1.0",
    "wheel_url": "https://github.com/zfouts/openhop-openbot-plugin/releases/download/v2.1.0/"
                 "openhop_openbot_plugin-2.1.0-py3-none-any.whl",
    "sha256": SHA,
}
MINIMAL = {k: OPENBOT[k] for k in
           ("id", "name", "description", "repository", "version", "wheel_url", "sha256")}


def entry(**changes):
    out = copy.deepcopy(OPENBOT)
    for key, value in changes.items():
        if value is _DELETE:
            out.pop(key, None)
        else:
            out[key] = value
    return out


_DELETE = object()


def other(n, **changes):
    """A second valid entry with its own id/repository/wheel_url."""
    repo = f"someone/plugin-{n}"
    base = {
        "id": f"plugin.n{n}",
        "name": f"Plugin {n}",
        "description": "",
        "repository": repo,
        "version": "1.0.0",
        "wheel_url": f"https://github.com/{repo}/releases/download/v1.0.0/"
                     f"plugin_{n}-1.0.0-py3-none-any.whl",
        "sha256": "a" * 64,
    }
    base.update(changes)
    return base


def parse(*plugins):
    return parse_catalogue({"schema": 2, "plugins": list(plugins)})


# --- valid entries ------------------------------------------------------------------


def test_real_openbot_entry_parses_fully():
    c = parse(OPENBOT)
    assert c.schema == 2
    assert c.warnings == ()
    e = c.get("openhop.openbot")
    assert e is not None
    assert e.tags == ("mesh", "bot")
    assert e.wheel_filename == "openhop_openbot_plugin-2.1.0-py3-none-any.whl"
    assert e.to_dict() == OPENBOT
    assert c.get("nope") is None


def test_minimal_entry_to_dict_leaves_out_empty_optionals():
    e = parse(MINIMAL).plugins[0]
    assert e.to_dict() == MINIMAL
    assert isinstance(parse(OPENBOT).plugins[0].to_dict()["tags"], list)
    json.dumps(e.to_dict())


def test_unknown_keys_ignored_and_none_optionals_allowed():
    c = parse(entry(extra="x", nested={"a": 1}, category=None, logo=None, tags=None))
    assert len(c.plugins) == 1 and c.warnings == ()
    assert c.plugins[0].category == ""


def test_missing_description_defaults_to_empty():
    c = parse(entry(description=_DELETE))
    assert c.plugins[0].description == ""


def test_strings_are_stripped():
    c = parse(entry(id="  openhop.openbot ", name=" OpenBot ", version=" 2.1.0 "))
    e = c.plugins[0]
    assert (e.id, e.name, e.version) == ("openhop.openbot", "OpenBot", "2.1.0")


@pytest.mark.parametrize("repo", ["texasmesh/openhop-opencatalog-plugin",
                                  "zfouts/openhop-opencatalog-plugin"])
def test_self_entry_with_own_repository_kept(repo):
    c = parse(other(1, id="opencatalog", repository=repo,
                    wheel_url=f"https://github.com/{repo}/releases/download/v1.0.0/"
                              "openhop_opencatalog_plugin-1.0.0-py3-none-any.whl"))
    assert c.get("opencatalog") is not None


def test_caps_at_limit_are_ok():
    c = parse(entry(name="n" * 64, description="d" * 2000, category="c" * 32,
                    tags=["t" * 32] * 16))
    assert len(c.plugins) == 1, c.warnings


def test_multiline_description_ok():
    assert parse(entry(description="line 1\nline 2\ttab")).plugins


# --- whole-catalogue errors ---------------------------------------------------------


@pytest.mark.parametrize("data", [
    [],
    "catalogue",
    None,
    {"plugins": []},
    {"schema": 1, "plugins": []},
    {"schema": 3, "plugins": []},
    {"schema": "2", "plugins": []},
    {"schema": 2.0, "plugins": []},
    {"schema": True, "plugins": []},
    {"schema": 2},
    {"schema": 2, "plugins": {}},
    {"schema": 2, "plugins": None},
    {"schema": 2, "plugins": "x"},
])
def test_whole_catalogue_errors(data):
    with pytest.raises(CatalogueError):
        parse_catalogue(data)


def test_empty_plugins_ok():
    assert parse_catalogue({"schema": 2, "plugins": []}).plugins == ()


# --- dropped entries ----------------------------------------------------------------

LONG_URL = "https://example.com/" + "a" * 490


@pytest.mark.parametrize("bad, reason", [
    # shape / id
    ("not an object", "entry must be an object"),
    (["list"], "entry must be an object"),
    (entry(id=_DELETE), "id is required"),
    (entry(id=""), "id is required"),
    (entry(id=5), "id is required"),
    (entry(id="OpenBot"), "id is invalid"),
    (entry(id="-bot"), "id is invalid"),
    (entry(id="bot/../x"), "id is invalid"),
    (entry(id="bot\nx"), "id is invalid"),
    (entry(id="a" * 65), "id is invalid"),
    # name / description / category (C2)
    (entry(name=_DELETE), "name is required"),
    (entry(name="   "), "name is required"),
    (entry(name=1), "name must be a string"),
    (entry(name="n" * 65), "name is longer than 64"),
    (entry(name="a\x1bb"), "name contains control characters"),
    (entry(description=7), "description must be a string"),
    (entry(description="d" * 2001), "description is longer than 2000"),
    (entry(category="c" * 33), "category is longer than 32"),
    (entry(category=["bot"]), "category must be a string"),
    # repository
    (entry(repository=_DELETE), "repository is required"),
    (entry(repository="zfouts"), "repository must be owner/repo"),
    (entry(repository="zfouts/a/b"), "repository must be owner/repo"),
    (entry(repository="../openhop-openbot-plugin"), "repository must be owner/repo"),
    (entry(repository="zfouts/repo name"), "repository must be owner/repo"),
    (entry(repository="zfouts/plu\ngin"), "repository"),
    (entry(repository="o/" + "r" * 99), "repository is longer than 100"),
    # logo / homepage
    (entry(logo="http://example.com/x.png"), "logo must be an https:// URL"),
    (entry(logo="javascript:alert(1)"), "logo must be an https:// URL"),
    (entry(logo="data:image/png;base64,AAAA"), "logo must be an https:// URL"),
    (entry(logo="https://github.com@evil.example/x.png"), "logo must be an https:// URL"),
    (entry(logo="https:///x.png"), "logo must be an https:// URL"),
    (entry(logo="https://a b.com/x.png"), "logo must be an https:// URL"),
    (entry(homepage="ftp://example.com"), "homepage must be an https:// URL"),
    (entry(homepage=LONG_URL), "homepage is longer than 500"),
    (entry(homepage=True), "homepage must be a string"),
    # tags
    (entry(tags="mesh"), "tags must be a list"),
    (entry(tags=["ok", 3]), "non-empty strings"),
    (entry(tags=["ok", " "]), "non-empty strings"),
    (entry(tags=["t"] * 17), "more than 16"),
    (entry(tags=["t" * 33]), "longer than 32"),
    # distribution / source_revision / min_repeater_version
    (entry(distribution="bad name!"), "distribution must be"),
    (entry(distribution="-x"), "distribution must be"),
    (entry(source_revision="abc123"), "source_revision must be"),
    (entry(source_revision="0123456789ABCDEF0123456789ABCDEF01234567"), "source_revision"),
    (entry(source_revision="g" * 40), "source_revision must be"),
    (entry(source_revision=40), "source_revision must be a string"),
    (entry(min_repeater_version="latest"), "min_repeater_version must be a PEP 440"),
    # version
    (entry(version=_DELETE), "version is required"),
    (entry(version=""), "version is required"),
    (entry(version=2.1), "version must be a string"),
    (entry(version="not-a-version"), "version must be a PEP 440"),
    # sha256
    (entry(sha256=_DELETE), "sha256 must be a lowercase"),
    (entry(sha256="A" * 64), "sha256 must be a lowercase"),
    (entry(sha256="a" * 63), "sha256 must be a lowercase"),
    (entry(sha256="a" * 64 + "\n"), "sha256 must be a lowercase"),
    (entry(sha256="g" * 64), "sha256 must be a lowercase"),
    # wheel_url
    (entry(wheel_url=_DELETE), "wheel_url is required"),
    (entry(wheel_url="http://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://evil.example/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com:443/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://x@github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/someone/else/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.0.0/openhop_openbot_plugin-2.0.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl?x=1"),
     "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl#frag"),
     "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.whl?"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/extra/openhop_openbot_plugin-2.1.0-py3-none-any.whl"),
     "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "../openhop_openbot_plugin-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop_openbot_plugin-2.1.0-py3-none-any.zip"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v2.1.0/openhop%2Fopenbot-2.1.0-py3-none-any.whl"), "wheel_url must"),
    (entry(wheel_url="https://github.com/zfouts/openhop-openbot-plugin/releases/download/"
                     "v" + "1" * 450 + "/openhop_openbot_plugin-2.1.0-py3-none-any.whl"),
     "wheel_url is longer than 500"),
])
def test_bad_entry_dropped_with_warning(bad, reason):
    c = parse(other(1), bad, other(2))
    assert [e.id for e in c.plugins] == ["plugin.n1", "plugin.n2"]
    assert len(c.warnings) == 1
    assert c.warnings[0].startswith("plugins[1]")
    assert "dropped: " in c.warnings[0]
    assert reason in c.warnings[0]


def test_warning_names_the_id_when_valid():
    c = parse(entry(sha256="bad"))
    assert c.warnings == (
        "plugins[0] (openhop.openbot) dropped: sha256 must be a lowercase SHA-256 digest",
    )


def test_warning_omits_invalid_id():
    c = parse(entry(id="<script>"))
    assert c.warnings == ("plugins[0] dropped: id is invalid",)


def test_self_id_from_other_repository_dropped():
    c = parse(other(1, id="opencatalog"))
    assert c.plugins == ()
    assert "opencatalog must come from texasmesh/openhop-opencatalog-plugin" in c.warnings[0]


@pytest.mark.parametrize("repo", ["evil/openhop-opencatalog-plugin", "texasmesh/other",
                                  "zfouts/other", "TexasMesh/openhop-opencatalog-plugin"])
def test_self_id_from_lookalike_repository_dropped(repo):
    c = parse(other(1, id="opencatalog", repository=repo,
                    wheel_url=f"https://github.com/{repo}/releases/download/v1.0.0/"
                              "openhop_opencatalog_plugin-1.0.0-py3-none-any.whl"))
    assert c.plugins == ()
    assert ("opencatalog must come from texasmesh/openhop-opencatalog-plugin or "
            "zfouts/openhop-opencatalog-plugin") in c.warnings[0]


# --- duplicates ---------------------------------------------------------------------


def test_duplicate_id_drops_later():
    c = parse(other(1), other(2, id="plugin.n1"))
    assert [e.repository for e in c.plugins] == ["someone/plugin-1"]
    assert c.warnings == ("plugins[1] (plugin.n1) dropped: duplicate id",)


def test_duplicate_repository_drops_later_case_insensitive():
    first = other(1)
    second = other(2, repository="SomeOne/Plugin-1",
                   wheel_url="https://github.com/SomeOne/Plugin-1/releases/download/v2/"
                             "plugin_2-1.0.0-py3-none-any.whl")
    c = parse(first, second)
    assert [e.id for e in c.plugins] == ["plugin.n1"]
    assert "duplicate repository" in c.warnings[0]


def test_duplicate_wheel_url_drops_later():
    # A wheel_url embeds its repository, so a repeated wheel_url is always also a
    # repeated repository; either way the later entry goes.
    first = other(1)
    c = parse(first, dict(first, id="plugin.other"))
    assert [e.id for e in c.plugins] == ["plugin.n1"]
    assert "plugins[1] (plugin.other) dropped: duplicate" in c.warnings[0]


def test_dropped_entry_does_not_reserve_its_id():
    c = parse(other(1, sha256="bad"), other(2, id="plugin.n1"))
    assert [e.repository for e in c.plugins] == ["someone/plugin-2"]


def test_warnings_are_capped():
    bad = [other(i, sha256="bad") for i in range(MAX_CATALOGUE_WARNINGS + 10)]
    c = parse(*bad)
    assert c.plugins == ()
    assert len(c.warnings) == MAX_CATALOGUE_WARNINGS + 1
    assert c.warnings[-1] == "10 more entries dropped"


# --- validate_wheel_url -------------------------------------------------------------


def test_validate_wheel_url_ok():
    validate_wheel_url(OPENBOT["repository"], OPENBOT["version"], OPENBOT["wheel_url"])


@pytest.mark.parametrize("repo, version, url", [
    (OPENBOT["repository"], "2.1.1", OPENBOT["wheel_url"]),
    ("other/repo", "2.1.0", OPENBOT["wheel_url"]),
    (OPENBOT["repository"], "", OPENBOT["wheel_url"]),
    (None, "2.1.0", OPENBOT["wheel_url"]),
    (OPENBOT["repository"], "2.1.0", OPENBOT["wheel_url"].replace("github.com",
                                                                   "github.com.evil.example")),
    (OPENBOT["repository"], "2.1.0", "https://github.com/[bad"),
    (OPENBOT["repository"], "2.1.0", OPENBOT["wheel_url"].replace("v2.1.0", ".")),
])
def test_validate_wheel_url_rejects(repo, version, url):
    with pytest.raises(CatalogueError):
        validate_wheel_url(repo, version, url)


def _wheel_url_with_tag(tag):
    return OPENBOT["wheel_url"].replace("/v2.1.0/", f"/{tag}/")


@pytest.mark.parametrize("tag", [
    "v2.1.0", "2.1.0", "V2", "release-2.1.0", "v2.1.0+build.1", "v2_1_0",
])
def test_validate_wheel_url_tag_ok(tag):
    validate_wheel_url(OPENBOT["repository"], OPENBOT["version"], _wheel_url_with_tag(tag))


@pytest.mark.parametrize("tag", [
    "%2e%2e",                  # percent-encoding (decoded later by someone else)
    "..%2f..%2fx",
    "v2%2F1",
    "t\\..\\x",                # backslash
    "t;x",                     # path parameter
    "x@evil.com",              # userinfo-looking
    "v2.1.0\u0130",            # non-ASCII (İ)
    "\u0661\u0662",            # non-ASCII digits
    "-v2", ".v2", "_v2", "+v2",  # must start with a letter or digit
    "v2:1", "v2!", "v2~1", "v2'1", "v2\"1",
])
def test_validate_wheel_url_tag_rejects(tag):
    with pytest.raises(CatalogueError):
        validate_wheel_url(OPENBOT["repository"], OPENBOT["version"], _wheel_url_with_tag(tag))


def test_catalogue_get_and_frozen():
    c = parse(other(1), other(2))
    assert c.get("plugin.n2").repository == "someone/plugin-2"
    assert isinstance(c, Catalogue)
    with pytest.raises(Exception):
        c.plugins[0].id = "x"  # frozen
    assert CatalogueEntry(**{k: v for k, v in MINIMAL.items()}).wheel_filename.endswith(".whl")


# --- CatalogueClient ----------------------------------------------------------------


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


class FakeServer:
    """An opener that serves whatever ``body`` currently is, counting calls."""

    def __init__(self, body):
        self.body = body
        self.calls = 0
        self.fail = None
        self.gate = None

    def set_catalogue(self, *plugins):
        self.body = json.dumps({"schema": 2, "plugins": list(plugins)}).encode()

    def __call__(self, request, timeout):
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail is not None:
            raise self.fail
        return FakeResponse(self.body, request.full_url)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def make_client(*plugins, ttl=600.0):
    server = FakeServer(b"")
    server.set_catalogue(*plugins)
    clock = Clock()
    client = CatalogueClient(URL, cache_ttl=ttl, opener=server, clock=clock)
    return client, server, clock


@pytest.mark.parametrize("url", [
    "http://raw.githubusercontent.com/x.json",
    "https://",
    "https:///x.json",
    "file:///etc/passwd",
    "raw.githubusercontent.com/x.json",
    " https://raw.githubusercontent.com/x.json",
    "https://raw.githubusercontent.com/x.json\n",
    "https://host:99999/x.json",
    "",
    None,
])
def test_client_rejects_bad_url(url):
    with pytest.raises(CatalogueError):
        CatalogueClient(url)


def test_client_keeps_url_as_given():
    url = "https://example.com:8443/path/Cat%20Log.json"
    assert CatalogueClient(url).url == url


@pytest.mark.parametrize("url", [
    "https://user:token@example.com/catalogue.json",
    "https://token@example.com/catalogue.json",
    "https://@example.com/catalogue.json",
    "https://example.com/catalogue.json?token=abc",
    "https://example.com/catalogue.json?",
    "https://example.com/catalogue.json#frag",
    "https://example.com/catalogue.json#",
])
def test_client_rejects_credentials_query_fragment(url):
    """O1: whatever the URL carries ends up in runtime.json and the UI."""
    with pytest.raises(CatalogueError,
                       match="must not contain credentials, a query or a fragment"):
        CatalogueClient(url)


def test_client_initially_empty():
    client, server, _ = make_client(other(1))
    assert client.cached is None
    assert client.fetched_at is None
    assert server.calls == 0


def test_client_fetch_and_cache_ttl():
    client, server, clock = make_client(other(1), ttl=600)
    c1 = client.fetch()
    assert [e.id for e in c1.plugins] == ["plugin.n1"]
    assert client.cached is c1
    assert isinstance(client.fetched_at, float)
    assert server.calls == 1

    clock.now += 599
    server.set_catalogue(other(1), other(2))
    assert client.fetch() is c1  # still fresh
    assert server.calls == 1

    clock.now += 1
    c2 = client.fetch()  # TTL reached
    assert server.calls == 2
    assert [e.id for e in c2.plugins] == ["plugin.n1", "plugin.n2"]
    assert client.cached is c2


def test_client_force_refetches():
    client, server, clock = make_client(other(1))
    client.fetch()
    client.fetch(force=True)
    assert server.calls == 2


def test_client_clock_going_backwards_refetches():
    client, server, clock = make_client(other(1))
    client.fetch()
    clock.now -= 10
    client.fetch()
    assert server.calls == 2


def test_client_failed_fetch_keeps_old_cache():
    client, server, clock = make_client(other(1))
    good = client.fetch()
    when = client.fetched_at

    server.fail = ConnectionResetError("boom")
    with pytest.raises(CatalogueError, match="catalogue fetch failed: network error"):
        client.fetch(force=True)
    assert client.cached is good
    assert client.fetched_at == when

    server.fail = None
    server.body = b"{not json"
    with pytest.raises(CatalogueError, match="not valid UTF-8 JSON"):
        client.fetch(force=True)
    assert client.cached is good

    server.body = b"\xff\xfe"
    with pytest.raises(CatalogueError, match="UTF-8"):
        client.fetch(force=True)

    server.body = b"[" * 100_000 + b"]" * 100_000
    with pytest.raises(CatalogueError):
        client.fetch(force=True)

    server.body = json.dumps({"schema": 1, "plugins": []}).encode()
    with pytest.raises(CatalogueError, match="schema"):
        client.fetch(force=True)
    assert client.cached is good


def test_client_failed_fetch_after_ttl_still_raises():
    client, server, clock = make_client(other(1))
    good = client.fetch()
    clock.now += 10_000
    server.fail = TimeoutError()
    with pytest.raises(CatalogueError):
        client.fetch()
    assert client.cached is good


def test_client_over_cap_body_rejected(monkeypatch):
    client, server, clock = make_client()
    monkeypatch.setattr(cat.net, "MAX_JSON_BYTES", 10)
    with pytest.raises(CatalogueError, match="exceeds"):
        client.fetch()
    assert client.cached is None


def test_client_carries_warnings():
    client, server, clock = make_client(other(1), other(2, sha256="x"))
    c = client.fetch()
    assert len(c.plugins) == 1 and len(c.warnings) == 1


def test_client_concurrent_fetches_hit_network_once():
    client, server, clock = make_client(other(1))
    server.gate = threading.Event()
    results = []

    def worker():
        results.append(client.fetch())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    # The first fetch is blocked in the opener; readers must not wait on it.
    assert client.cached is None
    server.gate.set()
    for t in threads:
        t.join(5)
    assert server.calls == 1
    assert len(results) == 8 and all(r is results[0] for r in results)


# --- resolve_catalogue_source -------------------------------------------------------

RAW = "https://raw.githubusercontent.com"


@pytest.mark.parametrize("config", [
    {},
    {"catalogue_url": "", "catalogue_repo": "", "catalogue_ref": ""},
    {"catalogue_url": None, "catalogue_repo": None, "catalogue_ref": None},
    {"catalogue_url": 5, "catalogue_repo": ["x"], "catalogue_ref": {}},
    {"catalogue_url": "   ", "catalogue_repo": " texasmesh/opencatalog ", "catalogue_ref": "main"},
    # The default before the move, as 1.2.2 and older saved it: the same repo, moved.
    {"catalogue_url": "", "catalogue_repo": "zfouts/opencatalog", "catalogue_ref": "main"},
    {"catalogue_repo": " zfouts/opencatalog ", "catalogue_ref": " main "},
    {"catalogue_repo": "zfouts/opencatalog"},
])
def test_resolve_default(config):
    src = resolve_catalogue_source(config)
    assert src == CatalogueSource(url=f"{RAW}/texasmesh/opencatalog/main/catalogue.json",
                                  source="texasmesh/opencatalog@main", kind="default")
    assert src.url == DEFAULT_CATALOGUE_URL


@pytest.mark.parametrize("config, source", [
    ({"catalogue_repo": "zfouts/opencatalog", "catalogue_ref": "dev"}, "zfouts/opencatalog@dev"),
    ({"catalogue_repo": "Zfouts/opencatalog"}, "Zfouts/opencatalog@main"),
    ({"catalogue_repo": "zfouts/OpenCatalog"}, "zfouts/OpenCatalog@main"),
    ({"catalogue_repo": "zfouts/opencatalog-fork"}, "zfouts/opencatalog-fork@main"),
    ({"catalogue_repo": "texasmesh/opencatalog", "catalogue_ref": "dev"},
     "texasmesh/opencatalog@dev"),
])
def test_resolve_legacy_default_is_exact(config, source):
    """Only zfouts/opencatalog on main is the old default; anything near it is custom and
    fetched as configured (GitHub redirects the old owner)."""
    src = resolve_catalogue_source(config)
    repo, ref = source.split("@")
    assert src == CatalogueSource(url=f"{RAW}/{repo}/{ref}/catalogue.json", source=source,
                                  kind="repo")


def test_resolve_legacy_default_url_override_is_never_rewritten():
    src = resolve_catalogue_source({"catalogue_url": LEGACY_DEFAULT_CATALOGUE_URL})
    assert src == CatalogueSource(url=LEGACY_DEFAULT_CATALOGUE_URL,
                                  source=LEGACY_DEFAULT_CATALOGUE_URL, kind="url")


@pytest.mark.parametrize("bound, url, same", [
    (DEFAULT_CATALOGUE_URL, DEFAULT_CATALOGUE_URL, True),
    (LEGACY_DEFAULT_CATALOGUE_URL, DEFAULT_CATALOGUE_URL, True),           # moved default
    (LEGACY_DEFAULT_CATALOGUE_URL, LEGACY_DEFAULT_CATALOGUE_URL, True),    # URL override
    ("https://example.com/c.json", "https://example.com/c.json", True),
    (DEFAULT_CATALOGUE_URL, LEGACY_DEFAULT_CATALOGUE_URL, False),          # never the reverse
    (LEGACY_DEFAULT_CATALOGUE_URL, "https://example.com/c.json", False),
    (f"{RAW}/zfouts/opencatalog/dev/catalogue.json", DEFAULT_CATALOGUE_URL, False),
    (f"{RAW}/zfouts/other/main/catalogue.json", f"{RAW}/texasmesh/other/main/catalogue.json",
     False),
    (LEGACY_DEFAULT_CATALOGUE_URL.upper(), DEFAULT_CATALOGUE_URL, False),
    (LEGACY_DEFAULT_CATALOGUE_URL + " ", DEFAULT_CATALOGUE_URL, False),
    ("https://example.com/c.json", DEFAULT_CATALOGUE_URL, False),
    ("", DEFAULT_CATALOGUE_URL, False),
    (None, DEFAULT_CATALOGUE_URL, False),
    (5, DEFAULT_CATALOGUE_URL, False),
    (LEGACY_DEFAULT_CATALOGUE_URL, None, False),
])
def test_same_catalogue_url(bound, url, same):
    assert same_catalogue_url(bound, url) is same


def test_resolve_custom_repo():
    src = resolve_catalogue_source({"catalogue_repo": "someone/my-catalogue"})
    assert src == CatalogueSource(url=f"{RAW}/someone/my-catalogue/main/catalogue.json",
                                  source="someone/my-catalogue@main", kind="repo")


def test_resolve_custom_ref_with_slash():
    src = resolve_catalogue_source({"catalogue_ref": "release/v1"})
    assert src.url == f"{RAW}/texasmesh/opencatalog/release/v1/catalogue.json"
    assert src.source == "texasmesh/opencatalog@release/v1"
    assert src.kind == "repo"


def test_resolve_custom_repo_and_ref():
    src = resolve_catalogue_source({"catalogue_repo": "a/b", "catalogue_ref": "v1.2.0"})
    assert (src.url, src.source, src.kind) == (f"{RAW}/a/b/v1.2.0/catalogue.json",
                                               "a/b@v1.2.0", "repo")


@pytest.mark.parametrize("config, field", [
    ({"catalogue_repo": "noslash"}, "catalogue_repo"),
    ({"catalogue_repo": "a/b/c"}, "catalogue_repo"),
    ({"catalogue_repo": "../b"}, "catalogue_repo"),
    ({"catalogue_repo": "a/.."}, "catalogue_repo"),
    ({"catalogue_repo": "a b/c"}, "catalogue_repo"),
    ({"catalogue_repo": "a/b\nc"}, "catalogue_repo"),
    ({"catalogue_repo": "a/" + "b" * 99}, "catalogue_repo"),
    ({"catalogue_repo": "https://github.com/a/b"}, "catalogue_repo"),
    ({"catalogue_ref": "../main"}, "catalogue_ref"),
    ({"catalogue_ref": "a/../b"}, "catalogue_ref"),
    ({"catalogue_ref": ".."}, "catalogue_ref"),
    ({"catalogue_ref": "/main"}, "catalogue_ref"),
    ({"catalogue_ref": "main/"}, "catalogue_ref"),
    ({"catalogue_ref": "release//v1"}, "catalogue_ref"),
    ({"catalogue_ref": "main?x=1"}, "catalogue_ref"),
    ({"catalogue_ref": "main#x"}, "catalogue_ref"),
    ({"catalogue_ref": "ma in"}, "catalogue_ref"),
    ({"catalogue_ref": "main\n"  "x"}, "catalogue_ref"),
    ({"catalogue_ref": "%2e%2e"}, "catalogue_ref"),
    ({"catalogue_ref": "r" * 101}, "catalogue_ref"),
    ({"catalogue_url": "http://example.com/catalogue.json"}, "catalogue_url"),
    ({"catalogue_url": "https:///catalogue.json"}, "catalogue_url"),
    ({"catalogue_url": "file:///etc/passwd"}, "catalogue_url"),
    ({"catalogue_url": "https://exa mple.com/c.json"}, "catalogue_url"),
    ({"catalogue_url": "https://example.com/" + "a" * 500}, "catalogue_url"),
])
def test_resolve_invalid(config, field):
    with pytest.raises(CatalogueError, match=field):
        resolve_catalogue_source(config)


def test_resolve_url_override_wins():
    url = "https://example.com:8443/my/catalogue.json"
    src = resolve_catalogue_source({"catalogue_url": f"  {url} ",
                                    "catalogue_repo": "a/b", "catalogue_ref": "dev"})
    assert src == CatalogueSource(url=url, source=url, kind="url")


@pytest.mark.parametrize("url", [
    "https://user:pw@example.com/catalogue.json",
    "https://example.com/catalogue.json?ref=x",
    "https://example.com/catalogue.json#x",
])
def test_resolve_url_override_rejects_credentials_query_fragment(url):
    with pytest.raises(CatalogueError,
                       match="must not contain credentials, a query or a fragment"):
        resolve_catalogue_source({"catalogue_url": url})


@pytest.mark.parametrize("ref", [
    "refs/pull/1/head",
    "refs/pull/1/merge",
    "refs/heads/main",
    "refs/tags/v1",
    "REFS/pull/1/head",
    "pull/1/head",
    "0123456789abcdef0123456789abcdef01234567",  # full SHA
    "0123456",                                   # 7-char short SHA
    "DEADBEEF",
    "deadbeefcafe",
])
def test_resolve_rejects_fork_reachable_refs(ref):
    """GitHub serves PR refs and commit SHAs from forks through the parent repo, so
    they would let anyone's fork stand in for the catalogue repo."""
    with pytest.raises(CatalogueError) as info:
        resolve_catalogue_source({"catalogue_ref": ref})
    msg = str(info.value)
    assert "catalogue_ref" in msg and "branch or tag" in msg and "URL override" in msg


@pytest.mark.parametrize("ref", [
    "main", "v1.2.0", "release/v1", "abcdef", "0123456789abcdef0123456789abcdef012345678",
    "deadbeefz", "my-refs/x", "pulls",
])
def test_resolve_accepts_branch_and_tag_names(ref):
    assert resolve_catalogue_source({"catalogue_ref": ref}).source == f"texasmesh/opencatalog@{ref}"


def test_resolve_http_override_rejected_even_with_valid_repo():
    with pytest.raises(CatalogueError, match="catalogue_url"):
        resolve_catalogue_source({"catalogue_url": "http://raw.githubusercontent.com/a/b.json",
                                  "catalogue_repo": "a/b"})


def test_resolved_url_is_accepted_by_client():
    src = resolve_catalogue_source({"catalogue_repo": "a/b", "catalogue_ref": "release/v1"})
    assert CatalogueClient(src.url).url == src.url


# --- same_source: a managed plugin's repository across a GitHub transfer ----------------


@pytest.mark.parametrize("installed,catalogue,same", [
    ("acme/thing", "acme/thing", True),
    ("zfouts/openhop-openbot-plugin", "texasmesh/openhop-openbot-plugin", True),
    ("texasmesh/openhop-openbot-plugin", "texasmesh/openhop-openbot-plugin", True),
    ("texasmesh/openhop-openbot-plugin", "zfouts/openhop-openbot-plugin", False),  # reverse
    ("zfouts/a", "texasmesh/b", False),
    ("zfouts/a", "evil/a", False),
    ("acme/a", "texasmesh/a", False),
    ("acme/thing", "Acme/thing", False),             # exact, as before
    ("zfouts/a", "TexasMesh/a", False),
    ("ZFOUTS/a", "texasmesh/a", False),
    ("zfouts/a", "texasmesh/A", False),
    ("zfouts/a/b", "texasmesh/a/b", False),
    ("zfouts/", "texasmesh/", False),
    (None, "texasmesh/a", False),
    ("zfouts/a", None, False),
])
def test_same_source(installed, catalogue, same):
    assert cat.same_source(installed, catalogue) is same
