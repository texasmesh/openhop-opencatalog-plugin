"""Service tests: every collaborator (manager, catalogue client, wheel/net functions) is a fake."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from packaging.version import Version

from opencatalog import net, selfupdate, service as service_mod, wheel
from opencatalog.constants import (
    BACKOFF_START_S,
    DEFAULT_CATALOGUE_URL,
    LEGACY_DEFAULT_CATALOGUE_URL,
    MIN_FORCED_REFRESH_S,
    PLUGIN_ID,
    SELF_REPOSITORY,
)
from opencatalog.errors import (
    CatalogueError,
    DownloadError,
    ManagerError,
    ReleaseError,
    WheelError,
)
from opencatalog.service import Service

T0 = 1797030900.0
OTHER_URL = "https://example.com/catalogue.json"


# ------------------------------------------------------------------ fakes ----


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, secs: float) -> None:
        self.t += secs


@dataclass(frozen=True)
class Entry:
    id: str
    version: str
    repository: str
    sha256: str = "a" * 64
    name: str = ""
    wheel_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "version": self.version, "repository": self.repository}


@dataclass(frozen=True)
class Cat:
    plugins: tuple
    warnings: tuple = ()
    schema: int = 2

    def get(self, pid):
        return next((e for e in self.plugins if e.id == pid), None)


def entry(pid="acme.thing", version="1.0.0", repo="acme/thing", sha="a" * 64):
    return Entry(pid, version, repo, sha)


class FakeClient:
    def __init__(self, url: str, catalogue: Optional[Cat]):
        if not url.startswith("https://"):
            raise CatalogueError("catalogue URL must be https")
        self.url = url
        self.next = catalogue
        self.cached: Optional[Cat] = None
        self.fetched_at: Optional[float] = None
        self.fail: Optional[Exception] = None
        self.calls: list[bool] = []
        self.gate: Optional[threading.Event] = None

    def fetch(self, *, force: bool = False):
        self.calls.append(force)
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail is not None:
            raise self.fail
        self.cached = self.next
        self.fetched_at = T0
        return self.cached


class FakeManager:
    """Records calls; install() reads '<id>__<version>.whl' and upserts the row."""

    def __init__(self, rows=()):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.calls: list[tuple] = []
        self.fail: dict[str, Exception] = {}
        self.status_override: Optional[dict] = None
        self.hooks: dict[str, Any] = {}

    def _call(self, op, *args):
        self.calls.append((op, *args))
        if op in self.hooks:
            self.hooks[op](*args)
        if op in self.fail:
            raise self.fail[op]

    def ops(self):
        return [c[0] for c in self.calls if c[0] != "list"]

    def list(self):
        self._call("list")
        return [dict(r) for r in self.rows.values()]

    def status(self, pid):
        self._call("status", pid)
        if self.status_override is not None:
            return dict(self.status_override)
        return dict(self.rows[pid])

    def install(self, path):
        self._call("install", Path(path).name)
        pid, version = Path(path).name[:-4].split("__")
        row = self.rows.setdefault(pid, {"id": pid, "name": pid, "enabled": False,
                                         "state": "stopped"})
        row["version"] = version
        return {}

    def enable(self, pid):
        self._call("enable", pid)
        self.rows[pid].update(enabled=True, state="running")
        return {}

    def disable(self, pid):
        self._call("disable", pid)
        self.rows[pid].update(enabled=False, state="stopped")
        return {}

    def restart(self, pid):
        self._call("restart", pid)
        return {}

    def uninstall(self, pid, *, delete_data=False):
        self._call("uninstall", pid, delete_data)
        self.rows.pop(pid, None)
        return {}


def row(pid, version, enabled=True):
    return {"id": pid, "name": pid, "version": version, "enabled": enabled,
            "state": "running" if enabled else "stopped", "source": "wheel", "repository": ""}


class Wheels:
    """Fakes for opencatalog.wheel / net.sha256_file."""

    def __init__(self, root: Path):
        self.root = root
        self.made: list[Path] = []
        self.download_error: Optional[Exception] = None
        self.manifest_version: Optional[str] = None
        self.tamper = False
        self.gate: Optional[threading.Event] = None
        self.started = threading.Event()
        self.sha: dict[str, str] = {}

    def make_private_dir(self, root):
        Path(root).mkdir(parents=True, exist_ok=True)
        d = Path(tempfile.mkdtemp(dir=root))
        self.made.append(d)
        return d

    def clear_downloads(self, root):
        shutil.rmtree(root, ignore_errors=True)

    def download_wheel(self, e, private, opener=None):
        self.started.set()
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.download_error is not None:
            raise self.download_error
        p = Path(private) / f"{e.id}__{e.version}.whl"
        p.write_bytes(b"wheel")
        self.sha[p.name] = e.sha256
        return p

    def read_manifest(self, path, expected_id):
        version = self.manifest_version or Path(path).name[:-4].split("__")[1]
        return {"id": expected_id, "version": version}

    def verify_manifest(self, manifest, e):
        if manifest["id"] != e.id or manifest["version"] != e.version:
            raise WheelError("manifest id/version does not match the catalogue entry")

    def sha256_file(self, path):
        return "0" * 64 if self.tamper else self.sha[Path(path).name]


@pytest.fixture
def wheels(tmp_path, monkeypatch):
    w = Wheels(tmp_path / "downloads")
    for name in ("make_private_dir", "clear_downloads", "download_wheel", "read_manifest",
                 "verify_manifest"):
        monkeypatch.setattr(wheel, name, getattr(w, name))
    monkeypatch.setattr(net, "sha256_file", w.sha256_file)
    return w


class FakeSelfCheck:
    """Stands in for selfupdate.check: GitHub's newest openCatalog release is ``release``
    (an Entry, or None); the entry is returned only when newer than the running version."""

    def __init__(self):
        self.release: Optional[Entry] = None
        self.released_at: Optional[float] = T0 - 2 * 86400   # old enough to auto-install
        self.fail: Optional[Exception] = None
        self.calls: list[str] = []

    def __call__(self, current: str) -> selfupdate.SelfCheck:
        self.calls.append(current)
        if self.fail is not None:
            raise self.fail
        r = self.release
        if r is None:
            return selfupdate.SelfCheck(None, None)
        return selfupdate.SelfCheck(r.version, r if Version(r.version) > Version(current) else None,
                                    self.released_at)


RUNNING = "1.0.0"   # the running openCatalog version in these tests


class Env:
    def __init__(self, tmp_path: Path, wheels: Wheels):
        # openHop's layout: <plugins_root>/<id>/data, so plugins_root = dir.parents[1]
        self.plugins_root = tmp_path / "plugins"
        self.dir = self.plugins_root / PLUGIN_ID / "data"
        self.dir.mkdir(parents=True)
        self.wheels = wheels
        self.clock = Clock()
        self.manager = FakeManager()
        self.catalogue = Cat((entry(),))
        self.clients: list[FakeClient] = []
        self.n = 0
        self.github = FakeSelfCheck()

    def factory(self, url):
        c = FakeClient(url, self.catalogue)
        self.clients.append(c)
        return c

    @property
    def client(self) -> FakeClient:
        return self.clients[-1]

    def service(self) -> Service:
        return Service(self.dir, manager=self.manager, client_factory=self.factory,
                       clock=self.clock, self_check=self.github)

    def cid(self, offset_s: float = 0.0) -> str:
        self.n += 1
        return f"c-{int((self.clock.t + offset_s) * 1000):013d}-x{self.n}"

    def cmd(self, action, offset_s=0.0, **args):
        return {"id": self.cid(offset_s), "action": action, "args": args}

    def write_config(self, **cfg):
        (self.dir / "config.json").write_text(json.dumps(cfg))

    def read(self, name):
        return json.loads((self.dir / name).read_text())


@pytest.fixture
def env(tmp_path, wheels, monkeypatch):
    monkeypatch.setattr(service_mod, "__version__", RUNNING)
    return Env(tmp_path, wheels)


async def run(svc: Service, env: Env, action: str, **args):
    return await svc.handle_command(env.cmd(action, **args))


def err(res):
    assert res is not None and res["ok"] is False, res
    return res["error"]


def ok(res):
    assert res is not None and res["ok"] is True, res
    return res["result"]


def spy_stages(svc: Service) -> list[str]:
    """The distinct job stages, in the order runtime.json was written with them."""
    stages: list[str] = []
    orig = svc._write_runtime

    def spy():
        if svc._job and (not stages or stages[-1] != svc._job["stage"]):
            stages.append(svc._job["stage"])
        orig()

    svc._write_runtime = spy
    return stages


# ---------------------------------------------------------------- M1 args ----


@pytest.mark.parametrize("cmd_args,action,needle", [
    ({}, "frobnicate", "unknown action"),
    ({"plugin_id": "acme.thing", "url": "https://evil/x.whl"}, "install", "unknown argument"),
    ({"plugin_id": "acme.thing", "sha256": "0" * 64}, "update", "unknown argument"),
    ({"plugin_id": "acme.thing", "version": "9"}, "enable", "unknown argument"),
    ({"x": 1}, "refresh", "unknown argument"),
    ({"plugin_id": "acme.thing", "replace": "true"}, "install", "replace must be"),
    ({"plugin_id": "acme.thing", "replace": 1}, "install", "replace must be"),
    ({"plugin_id": "acme.thing", "delete_data": 0}, "uninstall", "delete_data must be"),
    ({"plugin_id": "Acme"}, "install", "invalid plugin_id"),
    ({"plugin_id": "../etc"}, "install", "invalid plugin_id"),
    ({"plugin_id": "acme\n"}, "enable", "invalid plugin_id"),
    ({"plugin_id": 5}, "enable", "invalid plugin_id"),
    ({}, "install", "missing argument: plugin_id"),
])
async def test_m1_strict_args(env, cmd_args, action, needle):
    svc = env.service()
    res = await svc.handle_command({"id": env.cid(), "action": action, "args": cmd_args})
    assert needle in err(res)
    assert env.manager.ops() == []
    assert not env.wheels.made


async def test_m1_args_must_be_object(env):
    svc = env.service()
    res = await svc.handle_command({"id": env.cid(), "action": "refresh", "args": [1]})
    assert err(res) == "args must be an object"


# --------------------------------------------------------------- M2 ids ----


@pytest.mark.parametrize("cid", [
    "c-123-abc", "x-1797030900000-abc", "c-1797030900000-ABC", "c-1797030900000-",
    "c-1797030900000-abc\n", "c-1797030900000-" + "a" * 17,
])
async def test_m2_malformed_id_recorded(env, cid):
    svc = env.service()
    res = await svc.handle_command({"id": cid, "action": "refresh"})
    assert err(res) == "invalid command id"
    assert env.client.calls == []
    assert svc.runtime_payload()["mailbox"]["results"][cid] == res


async def test_m2_non_string_id_not_recorded(env):
    svc = env.service()
    assert err(await svc.handle_command({"id": 5, "action": "refresh"})) == "invalid command id"
    assert err(await svc.handle_command("refresh")) == "invalid command"
    assert svc.runtime_payload()["mailbox"] == {"processed": [], "results": {}}


@pytest.mark.parametrize("offset,expired", [
    (-601, True), (-599, False), (121, True), (119, False),
])
async def test_m2_age_window(env, offset, expired):
    svc = env.service()
    cmd = env.cmd("refresh", offset_s=offset)
    res = await svc.handle_command(cmd)
    if expired:
        assert err(res) == "expired"
        assert env.client.calls == []
    else:
        assert ok(res) == {"plugins": 1}
    assert cmd["id"] in svc.runtime_payload()["mailbox"]["processed"]
    assert cmd["id"] in env.read("mailbox.json")["processed"]


async def test_m2_runs_once(env):
    svc = env.service()
    cmd = env.cmd("refresh")
    assert ok(await svc.handle_command(cmd))
    assert await svc.handle_command(cmd) is None
    assert env.client.calls == [True]


async def test_m2_mailbox_written_before_running(env):
    svc = env.service()
    cmd = env.cmd("install", plugin_id="acme.thing")
    seen = []
    env.manager.hooks["install"] = lambda _name: seen.append(env.read("mailbox.json"))
    ok(await svc.handle_command(cmd))
    assert cmd["id"] in seen[0]["processed"]


async def test_m2_no_replay_after_restart(env):
    svc = env.service()
    cmd = env.cmd("install", plugin_id="acme.thing")
    ok(await svc.handle_command(cmd))
    installs = env.manager.ops().count("install")
    svc2 = env.service()
    assert await svc2.handle_command(cmd) is None
    assert env.manager.ops().count("install") == installs
    # results survive the restart too
    assert svc2.runtime_payload()["mailbox"]["results"][cmd["id"]]["ok"] is True


async def test_m2_no_replay_after_crash_mid_job(env):
    """The process dies during the manager install: the new process must not rerun it."""
    svc = env.service()
    cmd = env.cmd("install", plugin_id="acme.thing")

    class Crash(BaseException):
        pass

    def die(_name):
        raise Crash()

    env.manager.hooks["install"] = die
    with pytest.raises(Crash):
        await svc.handle_command(cmd)
    env.manager.hooks.clear()
    svc2 = env.service()
    assert await svc2.handle_command(cmd) is None
    assert env.manager.ops().count("install") == 1


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"processed": "c-1"}'])
async def test_corrupt_state_files_start_empty(env, content):
    (env.dir / "mailbox.json").write_text(content)
    (env.dir / "installed.json").write_text(content)
    svc = env.service()
    assert svc.runtime_payload()["mailbox"] == {"processed": [], "results": {}}
    assert ok(await run(svc, env, "refresh"))


async def test_m5_results_and_processed_capped(env):
    svc = env.service()
    ids = []
    for _ in range(210):
        cmd = {"id": env.cid(), "action": "nope"}
        ids.append(cmd["id"])
        await svc.handle_command(cmd)
    mb = svc.runtime_payload()["mailbox"]
    assert list(mb["results"]) == ids[-50:]
    assert mb["processed"] == ids[-50:]
    disk = env.read("mailbox.json")
    assert disk["processed"] == ids[-200:]
    assert len(disk["results"]) == 50
    # ids that fell out of the window are still remembered up to 200 back
    assert await svc.handle_command({"id": ids[-150], "action": "nope"}) is None


# --------------------------------------------------------------- refresh ----


async def test_refresh_rate_limited(env):
    svc = env.service()
    assert ok(await run(svc, env, "refresh")) == {"plugins": 1}
    env.client.next = Cat((entry(), entry("acme.two", repo="acme/two")))
    env.clock.advance(MIN_FORCED_REFRESH_S - 1)
    assert ok(await run(svc, env, "refresh")) == {"plugins": 1}  # cached count
    assert env.client.calls == [True]
    env.clock.advance(1)
    assert ok(await run(svc, env, "refresh")) == {"plugins": 2}
    assert env.client.calls == [True, True]


async def test_refresh_failure_is_an_error_and_recorded(env):
    svc = env.service()
    env.client.fail = CatalogueError("catalogue fetch failed: HTTP 404")
    assert err(await run(svc, env, "refresh")) == "catalogue fetch failed: HTTP 404"
    assert svc.runtime_payload()["catalogue"]["error"] == "catalogue fetch failed: HTTP 404"
    # too soon to retry: the cached count (none yet), not an error
    assert ok(await run(svc, env, "refresh")) == {"plugins": 0}


async def test_scheduled_refresh_and_backoff(env):
    env.write_config(refresh_hours=1)
    svc = env.service()
    await svc._refresh_if_due()
    assert env.client.calls == [False]
    await svc._refresh_if_due()          # not due yet
    assert len(env.client.calls) == 1
    env.client.fail = CatalogueError("down")
    env.clock.advance(3600)
    await svc._refresh_if_due()
    assert len(env.client.calls) == 2
    assert svc.runtime_payload()["catalogue"]["error"] == "down"
    waits = []
    for _ in range(6):
        before = len(env.client.calls)
        step = 0
        while len(env.client.calls) == before:
            env.clock.advance(60)
            step += 60
            await svc._refresh_if_due()
        waits.append(step)
    assert waits == [300, 600, 1200, 2400, 3600, 3600]
    assert waits[0] == BACKOFF_START_S
    env.client.fail = None
    env.clock.advance(3600)
    await svc._refresh_if_due()
    assert svc.runtime_payload()["catalogue"]["error"] is None
    n = len(env.client.calls)
    env.clock.advance(3599)
    await svc._refresh_if_due()
    assert len(env.client.calls) == n


async def test_scheduled_refresh_internal_error_is_short(env):
    svc = env.service()
    env.client.fail = RuntimeError("boom at /etc/secret")
    await svc._refresh_if_due()
    assert svc.runtime_payload()["catalogue"]["error"] == "internal error"


@pytest.mark.parametrize("value,expected", [
    (0, 1), (-5, 1), (1000, 168), (12, 12), (2.5, 2.5), ("6", 6), (True, 6), (None, 6),
    (float("nan"), 6),
])
def test_refresh_hours_clamped(env, value, expected):
    env.write_config(refresh_hours=value)
    assert env.service()._refresh_hours == expected


# ------------------------------------------------------------ config/url ----


async def test_url_change_replaces_client_without_installing(env):
    svc = env.service()
    await svc._refresh_if_due()
    first = env.client
    assert svc.runtime_payload()["catalogue"]["plugins"]
    assert svc.runtime_payload()["catalogue"]["default_url"] is True
    env.write_config(catalogue_url=OTHER_URL)
    svc._poll()
    await asyncio.sleep(0)
    for t in list(svc._tasks):
        await t
    assert env.client is not first and env.client.url == OTHER_URL
    cat = svc.runtime_payload()["catalogue"]
    assert cat["url"] == OTHER_URL and cat["default_url"] is False
    assert cat["kind"] == "url" and cat["source"] == OTHER_URL
    assert env.manager.ops() == []
    # the new catalogue was fetched on the next tick, not installed from
    assert env.client.calls == [False]


async def test_url_change_clears_cache(env):
    svc = env.service()
    await svc._refresh_if_due()
    env.write_config(catalogue_url=OTHER_URL)
    svc._apply_config(svc._read_config())
    assert svc.runtime_payload()["catalogue"]["plugins"] == []
    assert svc.runtime_payload()["catalogue"]["fetched_at"] is None


async def test_invalid_url_goes_into_error(env):
    env.write_config(catalogue_url="http://insecure.example/c.json")
    svc = env.service()
    cat = svc.runtime_payload()["catalogue"]
    assert "https" in cat["error"]
    assert cat["default_url"] is False and cat["plugins"] == [] and cat["url"] is None
    assert env.clients == []          # no client, so nothing is ever fetched
    await svc._refresh_if_due()
    assert "https" in err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert "https" in err(await run(svc, env, "refresh"))
    assert env.manager.ops() == [] and env.clients == []


@pytest.mark.parametrize("cfg,field", [
    ({"catalogue_repo": "not a repo"}, "catalogue_repo"),
    ({"catalogue_ref": "../main"}, "catalogue_ref"),
    ({"catalogue_ref": "a//b"}, "catalogue_ref"),
])
async def test_invalid_repo_source(env, cfg, field):
    env.write_config(**cfg)
    svc = env.service()
    cat = svc.runtime_payload()["catalogue"]
    assert field in cat["error"] and cat["plugins"] == [] and env.clients == []
    # fixing the config creates a client and fetches on the next tick
    env.write_config(catalogue_repo="acme/catalogue", catalogue_ref="dev")
    svc._apply_config(svc._read_config())
    await svc._refresh_if_due()
    cat = svc.runtime_payload()["catalogue"]
    assert cat["error"] is None and cat["plugins"] and env.client.calls == [False]


async def test_valid_to_invalid_source_drops_catalogue(env):
    svc = env.service()
    await svc._refresh_if_due()
    env.write_config(catalogue_repo="bad")
    svc._apply_config(svc._read_config())
    cat = svc.runtime_payload()["catalogue"]
    assert cat["plugins"] == [] and "catalogue_repo" in cat["error"]
    assert "catalogue_repo" in err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.manager.ops() == []


async def test_repo_source_resolves_and_records_url(env):
    env.write_config(catalogue_repo="acme/catalogue", catalogue_ref="stable")
    svc = env.service()
    url = "https://raw.githubusercontent.com/acme/catalogue/stable/catalogue.json"
    cat = svc.runtime_payload()["catalogue"]
    assert (cat["url"], cat["source"], cat["kind"], cat["default_url"]) == \
        (url, "acme/catalogue@stable", "repo", False)
    assert env.client.url == url
    ok(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.read("installed.json")["plugins"]["acme.thing"]["catalogue_url"] == url


async def test_default_source(env):
    env.write_config(catalogue_repo="", catalogue_ref="", catalogue_url="  ")
    cat = env.service().runtime_payload()["catalogue"]
    assert (cat["url"], cat["source"], cat["kind"], cat["default_url"]) == \
        (DEFAULT_CATALOGUE_URL, "texasmesh/opencatalog@main", "default", True)


async def test_same_url_new_kind_keeps_client(env):
    svc = env.service()
    await svc._refresh_if_due()
    first = env.client
    env.write_config(catalogue_url=DEFAULT_CATALOGUE_URL)
    svc._apply_config(svc._read_config())
    cat = svc.runtime_payload()["catalogue"]
    assert env.client is first and cat["plugins"]
    assert cat["kind"] == "url" and cat["default_url"] is False


async def test_service_delegates_resolution(env, monkeypatch):
    from opencatalog import catalogue
    from opencatalog.catalogue import CatalogueSource

    seen = []

    def fake(cfg):
        seen.append(dict(cfg))
        return CatalogueSource(url=OTHER_URL, source="x", kind="repo")

    monkeypatch.setattr(catalogue, "resolve_catalogue_source", fake)
    env.write_config(catalogue_repo="whatever/thing", extra=1)
    cat = env.service().runtime_payload()["catalogue"]
    assert seen[0]["catalogue_repo"] == "whatever/thing"
    assert (cat["url"], cat["source"], cat["kind"]) == (OTHER_URL, "x", "repo")
    assert env.client.url == OTHER_URL


@pytest.mark.parametrize("content", ["{bad", "[]", '{"catalogue_url": 5, "refresh_hours": "x"}'])
def test_invalid_config_means_defaults(env, content):
    (env.dir / "config.json").write_text(content)
    svc = env.service()
    assert svc.runtime_payload()["catalogue"]["url"] == DEFAULT_CATALOGUE_URL
    assert svc._refresh_hours == 6


def test_unknown_config_keys_tolerated(env):
    env.write_config(catalogue_url=OTHER_URL, schema_version=1, extra={"a": 1}, _cmd=None)
    assert env.service().runtime_payload()["catalogue"]["url"] == OTHER_URL


# --------------------------------------------------------------- install ----


async def test_install_happy_path(env):
    svc = env.service()
    stages = []
    orig = svc._write_runtime

    def spy():
        if svc._job:
            stages.append(svc._job["stage"])
        orig()

    svc._write_runtime = spy
    res = await run(svc, env, "install", plugin_id="acme.thing")
    assert ok(res) == {"plugin_id": "acme.thing", "version": "1.0.0"}
    assert env.manager.ops() == ["install", "status", "enable"]
    rec = env.read("installed.json")["plugins"]["acme.thing"]
    assert rec == {"repository": "acme/thing", "version": "1.0.0", "sha256": "a" * 64,
                   "catalogue_url": DEFAULT_CATALOGUE_URL, "installed_at": T0}
    assert list(dict.fromkeys(stages)) == ["downloading", "verifying", "installing",
                                           "enabling", "done"]
    rt = env.read("runtime.json")
    assert rt["job"]["stage"] == "done" and rt["job"]["error"] is None
    assert rt["job"]["failed_stage"] is None and rt["job"]["plugin_name"] == "acme.thing"
    assert rt["installed"][0]["managed"] is True
    assert all(not d.exists() for d in env.wheels.made)


async def test_install_not_in_catalogue(env):
    svc = env.service()
    assert "not in the catalogue" in err(await run(svc, env, "install", plugin_id="acme.none"))
    assert env.manager.ops() == [] and not env.wheels.made


async def test_install_unmanaged_refused_without_replace(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0", enabled=True)
    svc = env.service()
    assert "not managed" in err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.manager.ops() == []
    res = await run(svc, env, "install", plugin_id="acme.thing", replace=True)
    assert ok(res) == {"plugin_id": "acme.thing", "version": "1.0.0", "adopted": False}
    # reinstall: uninstall keeping data, install, then enable because it was enabled
    assert env.manager.ops() == ["uninstall", "install", "status", "enable"]
    assert ("uninstall", "acme.thing", False) in env.manager.calls
    assert "acme.thing" in env.read("installed.json")["plugins"]


async def test_install_replace_disabled_plugin_stays_disabled(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0", enabled=False)
    svc = env.service()
    stages = spy_stages(svc)
    ok(await run(svc, env, "install", plugin_id="acme.thing", replace=True))
    assert env.manager.ops() == ["uninstall", "install", "status"]
    assert env.manager.rows["acme.thing"]["enabled"] is False
    assert stages == ["downloading", "verifying", "removing", "installing", "done"]


async def test_install_managed_installed_refused(env):
    svc = env.service()
    ok(await run(svc, env, "install", plugin_id="acme.thing"))
    n = len(env.manager.ops())
    assert "use update" in err(await run(svc, env, "install", plugin_id="acme.thing",
                                         replace=True))
    assert len(env.manager.ops()) == n


async def test_install_uses_cached_catalogue_when_refetch_fails(env):
    svc = env.service()
    await svc._refresh_if_due()
    env.client.fail = CatalogueError("down")
    ok(await run(svc, env, "install", plugin_id="acme.thing"))


async def test_install_no_catalogue_at_all(env):
    svc = env.service()
    env.client.fail = CatalogueError("down")
    assert err(await run(svc, env, "install", plugin_id="acme.thing")) == "down"


async def test_w3_rehash_mismatch(env):
    svc = env.service()
    env.wheels.tamper = True
    assert "sha256 mismatch" in err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.manager.ops() == []
    assert all(not d.exists() for d in env.wheels.made)
    assert svc.runtime_payload()["job"]["stage"] == "failed"


async def test_manifest_mismatch(env):
    svc = env.service()
    env.wheels.manifest_version = "6.6.6"
    assert "manifest" in err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.manager.ops() == []


async def test_w4_status_mismatch_fails_job(env):
    svc = env.service()
    env.manager.status_override = {"id": "acme.thing", "version": "0.0.1"}
    msg = err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert "expected acme.thing 1.0.0" in msg and "0.0.1" in msg
    assert "acme.thing was disabled" in msg
    assert env.manager.ops() == ["install", "status", "disable"]   # never enabled
    job = env.read("runtime.json")["job"]
    assert job["stage"] == "failed" and job["error"] == msg
    assert job["failed_stage"] == "installing"
    assert not (env.dir / "installed.json").exists()


async def test_w4_mismatch_on_update_disables_and_keeps_old_record(env):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=True)
    env.catalogue = Cat((entry(version="1.2.0"),))
    env.manager.status_override = {"id": "acme.thing", "version": "1.0.0"}
    svc = env.service()
    assert "was disabled" in err(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == ["install", "status", "disable"]   # no restart
    assert env.read("installed.json")["plugins"]["acme.thing"]["version"] == "1.0.0"


async def test_w4_mismatch_disable_failure_keeps_w4_error(env):
    svc = env.service()
    env.manager.status_override = {"id": "acme.thing", "version": "0.0.1"}
    env.manager.fail["disable"] = ManagerError("socket closed")
    msg = err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert "expected acme.thing 1.0.0" in msg and "socket closed" not in msg
    assert not (env.dir / "installed.json").exists()


async def test_status_ipc_failure_does_not_disable(env):
    svc = env.service()
    env.manager.fail["status"] = ManagerError("plugin manager timed out")
    assert err(await run(svc, env, "install", plugin_id="acme.thing")) == \
        "plugin manager timed out"
    assert "disable" not in env.manager.ops()


async def test_w4_status_wrong_id(env):
    svc = env.service()
    env.manager.status_override = {"id": "evil", "version": "1.0.0"}
    assert "expected acme.thing" in err(await run(svc, env, "install", plugin_id="acme.thing"))


@pytest.mark.parametrize("where", ["download", "install"])
async def test_private_dir_removed_on_failure(env, where):
    svc = env.service()
    if where == "download":
        env.wheels.download_error = DownloadError("download exceeded 100 MiB")
    else:
        env.manager.fail["install"] = ManagerError("pip failed")
    msg = err(await run(svc, env, "install", plugin_id="acme.thing"))
    assert msg in ("download exceeded 100 MiB", "pip failed")
    assert env.wheels.made and all(not d.exists() for d in env.wheels.made)


async def test_internal_error_hides_details(env):
    svc = env.service()
    env.wheels.download_error = RuntimeError("Traceback /home/secret/token=abc")
    assert err(await run(svc, env, "install", plugin_id="acme.thing")) == "internal error"
    text = (env.dir / "runtime.json").read_text()
    assert "secret" not in text and "Traceback" not in text
    assert env.read("runtime.json")["job"]["error"] == "internal error"


async def test_m5_one_job_at_a_time(env):
    env.catalogue = Cat((entry(), entry("acme.two", repo="acme/two")))
    svc = env.service()
    env.wheels.gate = threading.Event()
    first = asyncio.create_task(run(svc, env, "install", plugin_id="acme.thing"))
    await asyncio.to_thread(env.wheels.started.wait, 5)
    assert "another" in err(await run(svc, env, "install", plugin_id="acme.two"))
    assert "another" in err(await run(svc, env, "update", plugin_id="acme.two"))
    assert ok(await run(svc, env, "refresh"))  # short actions still run
    assert "job is running" in err(await run(svc, env, "enable", plugin_id="acme.thing"))
    env.wheels.gate.set()
    assert ok(await first)
    env.wheels.gate = None
    assert ok(await run(svc, env, "install", plugin_id="acme.two"))


# ---------------------------------------------------------------- update ----


def managed(env, pid="acme.thing", version="1.0.0", repo="acme/thing"):
    data = {"plugins": {pid: {"repository": repo, "version": version, "sha256": "a" * 64,
                              "catalogue_url": DEFAULT_CATALOGUE_URL, "installed_at": T0}}}
    (env.dir / "installed.json").write_text(json.dumps(data))


async def test_update_happy_path_restarts_running_plugin(env):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=True)
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    res = await run(svc, env, "update", plugin_id="acme.thing")
    assert ok(res) == {"plugin_id": "acme.thing", "from": "1.0.0", "to": "1.2.0"}
    assert env.manager.ops() == ["install", "status", "restart"]
    assert env.read("installed.json")["plugins"]["acme.thing"]["version"] == "1.2.0"


async def test_update_disabled_plugin_stays_disabled(env):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=False)
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    ok(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == ["install", "status"]


async def test_update_unmanaged_refused(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.1.0")
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    assert "not managed" in err(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == []


async def test_update_repository_mismatch(env):
    managed(env, repo="acme/thing")
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0")
    env.catalogue = Cat((entry(version="2.0.0", repo="evil/thing"),))
    svc = env.service()
    assert "repository" in err(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == [] and not env.wheels.made


async def test_update_across_repo_move_records_new_repository(env):
    """zfouts/<repo> -> texasmesh/<repo> (a GitHub transfer) keeps updating; the record
    then names texasmesh/, so later checks are exact again."""
    managed(env, repo="zfouts/openhop-openbot-plugin")
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=True)
    env.catalogue = Cat((entry(version="1.2.0", repo="texasmesh/openhop-openbot-plugin"),))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_installed()
    (r,) = svc.runtime_payload()["installed"]
    assert r["update_available"] is True and r["managed"] is True
    res = await run(svc, env, "update", plugin_id="acme.thing")
    assert ok(res) == {"plugin_id": "acme.thing", "from": "1.0.0", "to": "1.2.0"}
    rec = env.read("installed.json")["plugins"]["acme.thing"]
    assert (rec["repository"], rec["version"]) == ("texasmesh/openhop-openbot-plugin", "1.2.0")


@pytest.mark.parametrize("installed,catalogue", [
    ("texasmesh/openhop-openbot-plugin", "zfouts/openhop-openbot-plugin"),   # reverse
    ("zfouts/openhop-openbot-plugin", "texasmesh/openhop-advisor-plugin"),   # other name
    ("zfouts/openhop-openbot-plugin", "evil/openhop-openbot-plugin"),        # other owner
    ("zfouts/openhop-openbot-plugin", "TexasMesh/openhop-openbot-plugin"),   # exact, as ever
    ("Zfouts/openhop-openbot-plugin", "texasmesh/openhop-openbot-plugin"),
])
async def test_update_across_other_moves_refused(env, installed, catalogue):
    managed(env, repo=installed)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0")
    env.catalogue = Cat((entry(version="2.0.0", repo=catalogue),))
    svc = env.service()
    assert "repository" in err(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == [] and not env.wheels.made
    assert env.read("installed.json")["plugins"]["acme.thing"]["repository"] == installed


@pytest.mark.parametrize("cat_version", ["1.0.0", "0.9.0", "1.0.0.post0.dev1", "1.0"])
async def test_update_downgrade_or_equal_refused(env, cat_version):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0")
    env.catalogue = Cat((entry(version=cat_version),))
    svc = env.service()
    if cat_version == "1.0.0.post0.dev1":
        # a post-release dev build is > 1.0.0 in PEP 440: allowed
        ok(await run(svc, env, "update", plugin_id="acme.thing"))
        return
    assert "not newer" in err(await run(svc, env, "update", plugin_id="acme.thing"))
    assert env.manager.ops() == []


async def test_update_unparseable_version(env):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "banana")
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    assert "cannot compare" in err(await run(svc, env, "update", plugin_id="acme.thing"))


async def test_update_not_installed(env):
    managed(env)
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    assert "not installed" in err(await run(svc, env, "update", plugin_id="acme.thing"))


# ------------------------------------------------------------ self-update ----
# openCatalog updates from its own GitHub releases (env.github), never from the catalogue.


def self_release(version="1.1.0", sha="b" * 64):
    return Entry(PLUGIN_ID, version, SELF_REPOSITORY, sha, "openCatalog")


def self_update_env(env, *, record=True):
    if record:
        managed(env, PLUGIN_ID, "1.0.0", SELF_REPOSITORY)
    env.manager.rows[PLUGIN_ID] = row(PLUGIN_ID, "1.0.0")
    env.github.release = self_release()


async def test_self_update_persists_result_before_restart(env):
    self_update_env(env)
    svc = env.service()
    cmd = env.cmd("update", plugin_id=PLUGIN_ID)
    seen = {}

    def at_restart(pid):
        seen["mailbox"] = env.read("mailbox.json")
        seen["runtime"] = env.read("runtime.json")
        seen["installed"] = env.read("installed.json")

    env.manager.hooks["restart"] = at_restart
    res = await svc.handle_command(cmd)
    assert ok(res) == {"plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}
    assert env.manager.ops() == ["install", "status", "restart"]
    want = {"ok": True, "result": res["result"]}
    assert seen["mailbox"]["results"][cmd["id"]] == want
    assert cmd["id"] in seen["mailbox"]["processed"]
    assert seen["runtime"]["mailbox"]["results"][cmd["id"]] == want
    assert seen["runtime"]["job"]["stage"] == "restarting"
    assert seen["runtime"]["job"]["auto"] is False
    assert seen["installed"]["plugins"][PLUGIN_ID]["version"] == "1.1.0"
    # the restarted process reports the same result
    assert env.service().runtime_payload()["mailbox"]["results"][cmd["id"]] == want


def assert_handed_off(env, cid):
    want = {"ok": True, "result": {"plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}}
    assert env.read("mailbox.json")["results"][cid] == want
    rt = env.read("runtime.json")
    assert rt["mailbox"]["results"][cid] == want
    assert rt["job"]["stage"] in ("restarting", "done")
    assert rt["job"]["error"] is None and rt["job"]["failed_stage"] is None
    assert "interrupted" not in (env.dir / "mailbox.json").read_text()
    assert env.service().runtime_payload()["mailbox"]["results"][cid] == want


async def test_self_update_sigterm_during_restart_keeps_success(env):
    """The reviewer's repro: openHop's restart of our id SIGTERMs us (stop()) before the
    IPC call returns; run() then cancels the command task."""
    self_update_env(env)
    svc = env.service()
    cmd = env.cmd("update", plugin_id=PLUGIN_ID)
    env.write_config(_cmd=cmd)
    loop = asyncio.get_running_loop()
    release = threading.Event()

    def at_restart(pid):
        loop.call_soon_threadsafe(svc.stop)
        release.wait(5)

    env.manager.hooks["restart"] = at_restart
    try:
        await asyncio.wait_for(svc.run(), 10)
    finally:
        release.set()
    assert_handed_off(env, cmd["id"])


async def test_self_update_cancelled_during_restart_keeps_success(env):
    self_update_env(env)
    svc = env.service()
    cmd = env.cmd("update", plugin_id=PLUGIN_ID)
    called, release = threading.Event(), threading.Event()

    def at_restart(pid):
        called.set()
        release.wait(5)

    env.manager.hooks["restart"] = at_restart
    task = asyncio.create_task(svc.handle_command(cmd))
    try:
        assert await asyncio.to_thread(called.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert_handed_off(env, cmd["id"])


async def test_self_update_cancelled_before_hand_off_is_interrupted(env):
    self_update_env(env)
    svc = env.service()
    cmd = env.cmd("update", plugin_id=PLUGIN_ID)
    env.wheels.gate = threading.Event()
    task = asyncio.create_task(svc.handle_command(cmd))
    try:
        await asyncio.to_thread(env.wheels.started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        env.wheels.gate.set()
    assert env.read("mailbox.json")["results"][cmd["id"]] == {"ok": False,
                                                             "error": "interrupted"}
    job = env.read("runtime.json")["job"]
    assert job["stage"] == "failed" and job["failed_stage"] == "downloading"
    assert "restart" not in env.manager.ops()


async def test_self_update_restart_error_is_reported(env):
    """A real error answer (we were not stopped) replaces the recorded success."""
    self_update_env(env)
    svc = env.service()
    env.manager.fail["restart"] = ManagerError("restart refused")
    msg = err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert "openCatalog 1.1.0 is installed but the restart failed (restart refused)" in msg
    job = env.read("runtime.json")["job"]
    assert job["stage"] == "failed" and job["failed_stage"] == "restarting"
    assert env.read("installed.json")["plugins"][PLUGIN_ID]["version"] == "1.1.0"


async def test_self_update_uses_github_not_the_catalogue(env):
    """The manual Update for openCatalog installs GitHub's release; the catalogue's
    opencatalog entry (newer here, from a fork) is ignored."""
    self_update_env(env)
    env.catalogue = Cat((entry(PLUGIN_ID, "9.0.0", SELF_REPOSITORY, sha="c" * 64),))
    svc = env.service()
    await svc._refresh_if_due()
    res = await run(svc, env, "update", plugin_id=PLUGIN_ID)
    assert ok(res) == {"plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}
    assert env.github.calls == ["1.0.0"]
    assert [c for c in env.manager.calls if c[0] == "install"] == \
        [("install", f"{PLUGIN_ID}__1.1.0.whl")]
    rec = env.read("installed.json")["plugins"][PLUGIN_ID]
    assert (rec["repository"], rec["version"], rec["sha256"]) == \
        (SELF_REPOSITORY, "1.1.0", "b" * 64)
    assert rec["catalogue_url"] == service_mod.SELF_RELEASES_URL


async def test_self_update_without_catalogue_entry(env):
    """The catalogue needn't list openCatalog at all (or be reachable) for a self-update."""
    self_update_env(env, record=False)
    env.catalogue = Cat(())
    svc = env.service()
    res = await run(svc, env, "update", plugin_id=PLUGIN_ID)
    assert ok(res) == {"plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}
    assert env.manager.ops() == ["install", "status", "restart"]
    rec = env.read("installed.json")["plugins"][PLUGIN_ID]
    assert rec["repository"] == SELF_REPOSITORY and rec["version"] == "1.1.0"


async def test_self_update_from_texasmesh(env):
    """After the repo moves, GitHub's release is under texasmesh/; an install recorded
    from zfouts/ still updates, and the new record names texasmesh/."""
    moved = "texasmesh/openhop-opencatalog-plugin"
    self_update_env(env)
    env.github.release = Entry(PLUGIN_ID, "1.1.0", moved, "b" * 64, "openCatalog")
    svc = env.service()
    await svc._self_check_if_due()
    assert svc.runtime_payload()["self"]["update_available"] is True
    res = await run(svc, env, "update", plugin_id=PLUGIN_ID)
    assert ok(res) == {"plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}
    assert env.manager.ops() == ["install", "status", "restart"]
    rec = env.read("installed.json")["plugins"][PLUGIN_ID]
    assert (rec["repository"], rec["version"]) == (moved, "1.1.0")


@pytest.mark.parametrize("repo", ["evil/fork", "texasmesh/other",
                                  "evil/openhop-opencatalog-plugin"])
async def test_self_update_requires_self_repository(env, repo):
    self_update_env(env)
    env.github.release = Entry(PLUGIN_ID, "1.1.0", repo, "b" * 64)
    svc = env.service()
    assert "wrong repository" in err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert env.manager.ops() == []
    assert svc.runtime_payload()["self"]["update_available"] is False


@pytest.mark.parametrize("release", ["1.0.0", "0.9.0", None])
async def test_self_update_never_downgrades(env, release):
    self_update_env(env)
    env.github.release = self_release(release) if release else None
    svc = env.service()
    msg = err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert "no newer openCatalog release on GitHub" in msg
    assert env.manager.ops() == [] and not env.wheels.made
    assert svc.runtime_payload()["self"]["update_available"] is False


async def test_self_update_not_newer_than_what_openhop_has(env):
    """openHop already has a newer copy installed (not yet restarted into): refused."""
    self_update_env(env)
    env.manager.rows[PLUGIN_ID] = row(PLUGIN_ID, "1.2.0")
    svc = env.service()
    assert "not newer than installed 1.2.0" in err(await run(svc, env, "update",
                                                             plugin_id=PLUGIN_ID))
    assert env.manager.ops() == []


async def test_self_update_github_error_is_reported(env):
    self_update_env(env)
    env.github.fail = ReleaseError("GitHub release check failed: HTTP 403")
    svc = env.service()
    assert err(await run(svc, env, "update", plugin_id=PLUGIN_ID)) == \
        "GitHub release check failed: HTTP 403"
    assert env.manager.ops() == []
    assert env.read("runtime.json")["self"]["error"] == "GitHub release check failed: HTTP 403"


async def test_self_update_uses_last_answer_when_recheck_fails(env):
    self_update_env(env)
    svc = env.service()
    await svc._self_check_if_due()
    env.clock.advance(service_mod.CACHE_TTL_S + 1)
    env.github.fail = ReleaseError("GitHub release check failed: network error")
    assert ok(await run(svc, env, "update", plugin_id=PLUGIN_ID))["to"] == "1.1.0"
    assert len(env.github.calls) == 2


async def test_self_update_w4_mismatch_never_restarts(env):
    self_update_env(env)
    env.manager.status_override = {"id": PLUGIN_ID, "version": "1.0.0"}
    svc = env.service()
    msg = err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert "expected" in msg and "disabled" not in msg
    assert env.manager.ops() == ["install", "status"]   # no restart, no disable
    assert env.read("installed.json")["plugins"][PLUGIN_ID]["version"] == "1.0.0"
    assert env.read("runtime.json")["job"]["stage"] == "failed"


@pytest.mark.parametrize("replace", [False, True])
async def test_self_install_refused(env, replace):
    env.manager.rows[PLUGIN_ID] = row(PLUGIN_ID, "1.0.0")
    env.catalogue = Cat((entry(PLUGIN_ID, "1.1.0", SELF_REPOSITORY),))
    svc = env.service()
    msg = err(await run(svc, env, "install", plugin_id=PLUGIN_ID, replace=replace))
    assert msg == "openCatalog is already installed; use update"
    assert env.manager.ops() == [] and not env.wheels.made


async def test_self_row_is_managed_and_targets_github(env):
    env.manager.rows[PLUGIN_ID] = row(PLUGIN_ID, "1.0.0")
    env.catalogue = Cat((entry(PLUGIN_ID, "1.1.0", SELF_REPOSITORY),))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_installed()
    (r,) = svc.runtime_payload()["installed"]
    assert r["id"] == PLUGIN_ID and r["managed"] is True
    # the catalogue's newer entry does not make an update: only GitHub does
    assert r["update_available"] is False and r["catalogue_version"] == "1.1.0"
    env.github.release = self_release("1.0.5")
    await svc._self_check_if_due()
    (r,) = svc.runtime_payload()["installed"]
    assert r["update_available"] is True
    me = svc.runtime_payload()["self"]
    assert (me["latest"], me["update_available"], me["checked_at"], me["error"]) == \
        ("1.0.5", True, T0, None)


@pytest.mark.parametrize("action", ["disable", "uninstall"])
async def test_self_disable_uninstall_refused(env, action):
    env.manager.rows[PLUGIN_ID] = row(PLUGIN_ID, "1.0.0")
    svc = env.service()
    assert "itself" in err(await run(svc, env, action, plugin_id=PLUGIN_ID))
    assert env.manager.ops() == []


# ----------------------------------------------------------- release checks ----


async def test_scheduled_self_check_and_backoff(env):
    svc = env.service()
    env.github.fail = ReleaseError("GitHub release check failed: network error")
    await svc._self_check_if_due()
    me = env.read("runtime.json")["self"]
    assert me["error"] == "GitHub release check failed: network error"
    assert me["checked_at"] is None and me["latest"] is None
    assert svc._self_next == T0 + BACKOFF_START_S
    await svc._self_check_if_due()                      # not due yet: no call
    assert len(env.github.calls) == 1
    env.clock.advance(BACKOFF_START_S)
    await svc._self_check_if_due()
    assert svc._self_backoff == 2 * BACKOFF_START_S     # doubling
    env.github.fail = None
    env.github.release = self_release()
    env.clock.advance(2 * BACKOFF_START_S)
    await svc._self_check_if_due()
    me = env.read("runtime.json")["self"]
    assert (me["error"], me["latest"], me["update_available"]) == (None, "1.1.0", True)
    assert svc._self_next == env.clock.t + service_mod.SELF_CHECK_INTERVAL_S == \
        env.clock.t + 6 * 3600


async def test_self_check_internal_error_is_short(env):
    svc = env.service()
    env.github.fail = RuntimeError("/secret/path exploded")
    await svc._self_check_if_due()              # never raises
    assert env.read("runtime.json")["self"]["error"] == "internal error"


async def test_check_update_command_and_rate_limit(env):
    svc = env.service()
    env.github.release = self_release("1.1.0")
    assert ok(await run(svc, env, "check_update")) == \
        {"version": "1.0.0", "latest": "1.1.0", "update_available": True}
    env.github.release = self_release("1.2.0")
    env.clock.advance(MIN_FORCED_REFRESH_S - 1)
    # within the limit: the last answer, no new request
    assert ok(await run(svc, env, "check_update"))["latest"] == "1.1.0"
    assert len(env.github.calls) == 1
    env.clock.advance(1)
    assert ok(await run(svc, env, "check_update"))["latest"] == "1.2.0"
    assert len(env.github.calls) == 2


async def test_check_update_error_is_reported(env):
    svc = env.service()
    env.github.fail = ReleaseError("GitHub's release list is not valid JSON")
    assert err(await run(svc, env, "check_update")) == "GitHub's release list is not valid JSON"
    assert env.read("runtime.json")["self"]["error"] == "GitHub's release list is not valid JSON"


async def test_check_update_takes_no_args(env):
    svc = env.service()
    assert "unknown argument" in err(await run(svc, env, "check_update", plugin_id="x"))
    assert env.github.calls == []


# ------------------------------------------------------------ auto-update ----

BOUND = {"auto_update_plugins_source": DEFAULT_CATALOGUE_URL}


@pytest.mark.parametrize("cfg,want", [
    ({}, (False, False)),
    ({"auto_update_self": True}, (True, False)),
    ({"auto_update_plugins": True, **BOUND}, (False, True)),
    ({"auto_update_self": True, "auto_update_plugins": True, **BOUND}, (True, True)),
    ({"auto_update_self": "true", "auto_update_plugins": 1, **BOUND}, (False, False)),
    ({"auto_update_self": None, "auto_update_plugins": [True], **BOUND}, (False, False)),
])
def test_auto_update_toggles_validated_and_off_by_default(env, cfg, want):
    env.write_config(**cfg)
    me = env.service().runtime_payload()["self"]
    assert (me["auto_update_self"], me["auto_update_plugins"]) == want
    assert me["auto_update_plugins_paused"] is False


@pytest.mark.parametrize("bound", [None, OTHER_URL, 5, ""])
def test_plugin_toggle_needs_the_current_source(env, bound):
    """auto_update_plugins counts only for the catalogue source it was turned on for."""
    cfg = {"auto_update_plugins": True}
    if bound is not None:
        cfg["auto_update_plugins_source"] = bound
    env.write_config(**cfg)
    me = env.service().runtime_payload()["self"]
    assert (me["auto_update_plugins"], me["auto_update_plugins_paused"]) == (False, True)


def auto_env(env, *, self_auto=True, plugins_auto=True):
    """Managed acme.thing 1.0.0 (catalogue 1.2.0), managed acme.off 1.0.0 disabled
    (catalogue 2.0.0), unmanaged other.x 1.0.0 (catalogue 3.0.0), and openCatalog 1.0.0
    with 1.1.0 on GitHub."""
    data = {"plugins": {
        pid: {"repository": repo, "version": "1.0.0", "sha256": "a" * 64,
              "catalogue_url": DEFAULT_CATALOGUE_URL, "installed_at": T0}
        for pid, repo in (("acme.thing", "acme/thing"), ("acme.off", "acme/off"))}}
    (env.dir / "installed.json").write_text(json.dumps(data))
    env.manager.rows.update({
        "acme.thing": row("acme.thing", "1.0.0"),
        "acme.off": row("acme.off", "1.0.0", enabled=False),
        "other.x": row("other.x", "1.0.0"),
        PLUGIN_ID: row(PLUGIN_ID, "1.0.0"),
    })
    env.catalogue = Cat((entry("acme.thing", "1.2.0", "acme/thing"),
                         entry("acme.off", "2.0.0", "acme/off"),
                         entry("other.x", "3.0.0", "other/x")))
    env.github.release = self_release()
    env.write_config(auto_update_self=self_auto, auto_update_plugins=plugins_auto, **BOUND)


def installs(env):
    return [c[1] for c in env.manager.calls if c[0] == "install"]


async def ready(env, **kw):
    """A service with the catalogue fetched and the release checked."""
    auto_env(env, **kw)
    svc = env.service()
    await svc._refresh_if_due()
    await svc._self_check_if_due()
    return svc


async def via_poll(svc):
    """Let _poll start the automatic run (the real trigger), and wait for it."""
    svc._poll()
    task = svc._named.get("auto")
    if task is not None:
        await task
    return task is not None


async def test_auto_update_order_plugins_then_self(env):
    svc = await ready(env)
    assert svc._auto_pending
    assert await via_poll(svc)
    assert installs(env) == ["acme.off__2.0.0.whl", "acme.thing__1.2.0.whl",
                             f"{PLUGIN_ID}__1.1.0.whl"]
    assert [c for c in env.manager.calls if c[0] != "list"][-1] == ("restart", PLUGIN_ID)
    # the unmanaged plugin is never touched, even with a newer catalogue version
    assert all(c[1:] != ("other.x",) for c in env.manager.calls)
    assert env.manager.rows["other.x"]["version"] == "1.0.0"
    # the disabled plugin was updated but stays disabled (no enable, no restart)
    assert ("enable", "acme.off") not in env.manager.calls
    assert ("restart", "acme.off") not in env.manager.calls
    assert env.manager.rows["acme.off"]["enabled"] is False
    assert ("restart", "acme.thing") in env.manager.calls
    rec = env.read("installed.json")["plugins"]
    assert (rec["acme.thing"]["version"], rec["acme.off"]["version"],
            rec[PLUGIN_ID]["version"]) == ("1.2.0", "2.0.0", "1.1.0")
    job = env.read("runtime.json")["job"]
    assert job["auto"] is True and job["id"].startswith("auto-")
    # automatic jobs leave nothing in the command mailbox
    assert not (env.dir / "mailbox.json").exists()


async def test_auto_job_is_visible_before_the_pipeline_starts(env):
    """While the lookup and list run (before the pipeline's own job), runtime.json already
    shows a running automatic job and the job lock."""
    svc = await ready(env, self_auto=False)
    seen = []

    def at_list():
        if svc._job_busy:
            seen.append((env.read("runtime.json")["job"], env.read("runtime.json")["job_busy"]))

    env.manager.hooks["list"] = at_list
    await via_poll(svc)
    job, busy = seen[0]
    assert busy is True
    assert (job["stage"], job["auto"], job["plugin_id"]) == ("starting", True, "acme.off")
    assert env.read("runtime.json")["job_busy"] is False


async def test_auto_failure_before_the_pipeline_is_shown(env):
    svc = await ready(env, plugins_auto=False)
    env.github.release = self_release()
    env.manager.fail["list"] = ManagerError("plugin manager not reachable")
    await svc._auto_update()
    job = env.read("runtime.json")["job"]
    assert (job["stage"], job["failed_stage"], job["auto"]) == ("failed", "starting", True)
    assert job["error"] == "plugin manager not reachable"
    assert env.read("runtime.json")["job_busy"] is False


async def test_auto_update_jobs_show_in_runtime(env):
    svc = await ready(env, self_auto=False)
    stages = spy_stages(svc)
    await svc._auto_update()
    assert stages[:4] == ["starting", "downloading", "verifying", "installing"]
    assert env.read("runtime.json")["job"]["stage"] == "done"


async def test_auto_update_nothing_when_toggles_off(env):
    svc = await ready(env, self_auto=False, plugins_auto=False)
    assert not await via_poll(svc)       # pending, but both toggles off: nothing spawned
    assert installs(env) == [] and not svc._auto_pending


async def test_auto_update_self_only(env):
    svc = await ready(env, plugins_auto=False)
    await via_poll(svc)
    assert installs(env) == [f"{PLUGIN_ID}__1.1.0.whl"]


async def test_auto_update_plugins_only_never_self(env):
    svc = await ready(env, self_auto=False)
    await via_poll(svc)
    assert installs(env) == ["acme.off__2.0.0.whl", "acme.thing__1.2.0.whl"]


async def test_auto_update_skips_repository_change_and_equal_versions(env):
    auto_env(env, self_auto=False)
    env.catalogue = Cat((entry("acme.thing", "1.2.0", "evil/thing"),
                         entry("acme.off", "1.0.0", "acme/off")))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._auto_update()
    assert installs(env) == []


@pytest.mark.parametrize("catalogue_repo,taken", [
    ("texasmesh/thing", True),
    ("texasmesh/other", False),
    ("evil/thing", False),
])
async def test_auto_update_across_repo_move(env, catalogue_repo, taken):
    auto_env(env, self_auto=False)
    data = env.read("installed.json")
    data["plugins"]["acme.thing"]["repository"] = "zfouts/thing"
    (env.dir / "installed.json").write_text(json.dumps(data))
    env.catalogue = Cat((entry("acme.thing", "1.2.0", catalogue_repo),))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._auto_update()
    assert installs(env) == (["acme.thing__1.2.0.whl"] if taken else [])
    rec = env.read("installed.json")["plugins"]["acme.thing"]
    assert rec["repository"] == (catalogue_repo if taken else "zfouts/thing")


@pytest.mark.parametrize("installed,offered,taken", [
    ("1.0.0", "1.1.0rc1", False),
    ("1.0.0", "1.1.0.dev2", False),
    ("1.0.0", "1.1.0+local.1", False),
    ("1.1.0rc1", "1.1.0rc2", True),        # already on a pre-release: fine
    ("1.0.0+edge.3", "1.1.0+edge.4", True),
    ("1.0.0", "1.1.0", True),
])
async def test_auto_plugin_updates_take_stable_releases_only(env, installed, offered, taken):
    auto_env(env, self_auto=False)
    env.manager.rows["acme.thing"]["version"] = installed
    env.catalogue = Cat((entry("acme.thing", offered, "acme/thing"),))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._auto_update()
    assert installs(env) == ([f"acme.thing__{offered}.whl"] if taken else [])


async def test_catalogue_change_pauses_plugin_updates(env, caplog):
    svc = await ready(env, self_auto=False)
    env.write_config(auto_update_plugins=True, catalogue_url=OTHER_URL, **BOUND)
    with caplog.at_level("WARNING"):
        svc._poll()
    me = svc.runtime_payload()["self"]
    assert (me["auto_update_plugins"], me["auto_update_plugins_paused"]) == (False, True)
    assert "automatic plugin updates paused" in caplog.text and OTHER_URL in caplog.text
    await svc._refresh_if_due()          # the new source's catalogue (it lists newer ones)
    await svc._auto_update()
    assert installs(env) == []
    # turned on again for the new source: allowed again
    env.write_config(auto_update_plugins=True, catalogue_url=OTHER_URL,
                     auto_update_plugins_source=OTHER_URL)
    svc._poll()
    assert svc.runtime_payload()["self"]["auto_update_plugins_paused"] is False
    assert svc._auto_plugins is True


async def test_auto_update_retry_backoff_1h_6h_24h(env):
    """A failing version is retried 1 h, then 6 h, then every 24 h later, and the retry
    really runs then (_poll sets _auto_pending), without any new fetch."""
    svc = await ready(env, self_auto=False)
    env.client.next = env.catalogue = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("download timed out")
    await via_poll(svc)
    # No other trigger (catalogue refresh, release check) in the way: only the retry runs.
    svc._next_refresh = svc._self_next = float("inf")
    attempts = [len(env.wheels.made)]
    for wait in (3600, 6 * 3600, 24 * 3600, 24 * 3600):
        env.clock.advance(wait - 1)
        assert not await via_poll(svc)            # not yet due: nothing runs
        assert len(env.wheels.made) == attempts[-1]
        env.clock.advance(1)
        assert await via_poll(svc)                # due: retried without a new trigger
        attempts.append(len(env.wheels.made))
    assert attempts == [1, 2, 3, 4, 5]
    assert env.read("runtime.json")["job"]["stage"] == "failed"
    env.wheels.download_error = None
    env.clock.advance(24 * 3600)
    assert await via_poll(svc)
    assert installs(env) == ["acme.thing__1.2.0.whl"]
    assert svc._auto_failed == {} and svc._auto_retry_at is None


async def test_failed_version_waits_but_a_new_version_goes_at_once(env):
    svc = await ready(env, self_auto=False)
    env.client.next = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("download timed out")
    await svc._auto_update()
    env.wheels.download_error = None
    env.clock.advance(MIN_FORCED_REFRESH_S)
    env.client.next = Cat((entry("acme.thing", "1.3.0", "acme/thing"),))
    await svc._cmd_refresh()
    await via_poll(svc)
    assert installs(env) == ["acme.thing__1.3.0.whl"]
    # the old version's retry is dropped once it comes due and no longer applies
    env.clock.advance(3600)
    await via_poll(svc)
    assert svc._auto_failed == {}


async def test_auto_update_self_failure_backs_off_too(env):
    svc = await ready(env, plugins_auto=False)
    env.wheels.download_error = DownloadError("download timed out")
    await via_poll(svc)
    await svc._auto_update()
    assert len(env.wheels.made) == 1                       # once
    env.wheels.download_error = None
    env.clock.advance(3600)
    assert await via_poll(svc)
    assert installs(env) == [f"{PLUGIN_ID}__1.1.0.whl"]


async def test_list_failure_still_updates_self_and_retries_plugins(env):
    svc = await ready(env)
    real_list = env.manager.list
    calls = {"n": 0}

    def flaky_list():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ManagerError("plugin manager not reachable")
        return real_list()

    env.manager.list = flaky_list
    await via_poll(svc)
    # openCatalog's own step was not skipped (its update restarts us, so it runs last)
    assert installs(env) == [f"{PLUGIN_ID}__1.1.0.whl"]
    assert svc._auto_retry_at == env.clock.t + service_mod.AUTO_LIST_RETRY_S
    env.clock.advance(service_mod.AUTO_LIST_RETRY_S)
    assert await via_poll(svc)
    assert installs(env)[1:] == ["acme.off__2.0.0.whl", "acme.thing__1.2.0.whl"]


async def test_plugins_turned_off_mid_run_still_updates_self(env):
    svc = await ready(env)

    def turn_off(_name):
        env.write_config(auto_update_self=True, auto_update_plugins=False)
        svc._apply_config(svc._read_config())

    env.manager.hooks["install"] = turn_off
    await via_poll(svc)
    assert installs(env) == ["acme.off__2.0.0.whl", f"{PLUGIN_ID}__1.1.0.whl"]


async def test_auto_update_waits_for_a_running_job(env):
    svc = await ready(env, self_auto=False)
    svc._job_busy = True
    await svc._auto_update()
    assert installs(env) == [] and svc._auto_pending      # retried on a later poll
    assert not await via_poll(svc)                         # still busy: not started
    svc._job_busy = False
    assert await via_poll(svc)
    assert len(installs(env)) == 2


async def test_user_job_during_auto_run_is_refused_and_visible(env):
    """The page sees job_busy for the whole automatic job, so it can lock its buttons."""
    svc = await ready(env, self_auto=False)
    env.wheels.gate = threading.Event()
    task = asyncio.create_task(svc._auto_update())
    try:
        await asyncio.to_thread(env.wheels.started.wait, 5)
        assert env.read("runtime.json")["job_busy"] is True
        msg = err(await run(svc, env, "install", plugin_id="other.x", replace=True))
        assert msg == "another install or update is running"
    finally:
        env.wheels.gate.set()
    await task


async def test_auto_update_runs_only_after_a_successful_fetch_or_check(env):
    auto_env(env, self_auto=False)
    svc = env.service()
    svc._auto_pending = False
    env.clients[-1].fail = CatalogueError("catalogue fetch failed: HTTP 500")
    await svc._refresh_if_due()
    assert not svc._auto_pending
    env.clients[-1].fail = None
    env.clock.advance(BACKOFF_START_S)
    await svc._refresh_if_due()
    assert svc._auto_pending
    svc._auto_pending = False
    env.github.fail = ReleaseError("GitHub release check failed: HTTP 500")
    await svc._self_check_if_due()
    assert not svc._auto_pending


async def test_switching_a_toggle_on_runs_once(env):
    auto_env(env, self_auto=False, plugins_auto=False)
    svc = env.service()
    await svc._refresh_if_due()
    svc._auto_pending = False
    env.write_config(auto_update_plugins=True, **BOUND)
    assert await via_poll(svc)
    assert len(installs(env)) == 2


async def test_auto_self_update_waits_for_running_commands(env):
    """The hand-off restart of an automatic self-update lets a running enable finish."""
    svc = await ready(env, plugins_auto=False)
    env.manager.rows["other.x"]["enabled"] = False
    started, release = threading.Event(), threading.Event()

    def slow_enable(pid):
        started.set()
        release.wait(5)

    env.manager.hooks["enable"] = slow_enable
    cmd_task = asyncio.create_task(run(svc, env, "enable", plugin_id="other.x"))
    await asyncio.to_thread(started.wait, 5)
    auto_task = asyncio.create_task(svc._auto_update())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if svc._job and svc._job["stage"] == "restarting":
            break
    await asyncio.sleep(0.1)
    assert ("restart", PLUGIN_ID) not in env.manager.calls   # still waiting for the enable
    release.set()
    ok(await cmd_task)
    await auto_task
    ops = [c for c in env.manager.calls if c[0] in ("enable", "restart")]
    assert ops == [("enable", "other.x"), ("restart", PLUGIN_ID)]


async def test_auto_self_update_wait_is_bounded(env, monkeypatch):
    monkeypatch.setattr(service_mod, "HANDOFF_WAIT_S", 0.2)
    svc = await ready(env, plugins_auto=False)
    svc._cmds_running = 1                     # a command that never finishes
    await asyncio.wait_for(svc._auto_update(), 5)
    assert ("restart", PLUGIN_ID) in env.manager.calls


async def test_last_self_update_is_reported_after_restart(env, monkeypatch):
    svc = await ready(env, plugins_auto=False)
    await svc._auto_update()
    rec = env.read("selfupdate.json")
    assert (rec["from"], rec["to"], rec["auto"]) == ("1.0.0", "1.1.0", True)
    assert svc.runtime_payload()["self"]["last_update"] is None   # still the old process
    monkeypatch.setattr(service_mod, "__version__", "1.1.0")
    me = env.service().runtime_payload()["self"]
    assert me["last_update"] == {"from": "1.0.0", "to": "1.1.0", "auto": True, "at": T0}
    monkeypatch.setattr(service_mod, "__version__", "1.2.0")       # a later manual upload
    assert env.service().runtime_payload()["self"]["last_update"] is None


async def test_manual_self_update_records_it_too(env, monkeypatch):
    self_update_env(env)
    svc = env.service()
    ok(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert env.read("selfupdate.json")["auto"] is False


async def test_auto_update_run_loop(env):
    """End to end through run(): fetch → auto run, plugins then self."""
    auto_env(env)
    svc = env.service()
    task = asyncio.create_task(svc.run())
    try:
        for _ in range(300):
            await asyncio.sleep(0.01)
            if ("restart", PLUGIN_ID) in env.manager.calls:
                break
    finally:
        svc.stop()
        await asyncio.wait_for(task, 5)
    assert installs(env) == ["acme.off__2.0.0.whl", "acme.thing__1.2.0.whl",
                             f"{PLUGIN_ID}__1.1.0.whl"]


# ------------------------------------------------------ enable/disable/rm ----


async def test_enable_disable_any_installed(env):
    env.manager.rows["other.x"] = row("other.x", "1.0", enabled=False)
    svc = env.service()
    assert ok(await run(svc, env, "enable", plugin_id="other.x")) == \
        {"plugin_id": "other.x", "enabled": True}
    assert ok(await run(svc, env, "disable", plugin_id="other.x")) == \
        {"plugin_id": "other.x", "enabled": False}
    assert "not installed" in err(await run(svc, env, "enable", plugin_id="nope"))


async def test_uninstall_removes_record(env):
    svc = env.service()
    ok(await run(svc, env, "install", plugin_id="acme.thing"))
    res = await run(svc, env, "uninstall", plugin_id="acme.thing", delete_data=True)
    assert ok(res) == {"plugin_id": "acme.thing"}
    assert ("uninstall", "acme.thing", True) in env.manager.calls
    assert env.read("installed.json")["plugins"] == {}
    assert svc.runtime_payload()["installed"] == []


async def test_uninstall_default_keeps_data(env):
    env.manager.rows["other.x"] = row("other.x", "1.0")
    svc = env.service()
    ok(await run(svc, env, "uninstall", plugin_id="other.x"))
    assert ("uninstall", "other.x", False) in env.manager.calls


# ------------------------------------------------------- runtime/installed ----


async def test_installed_rows_merge(env):
    managed(env)
    env.manager.rows = {r["id"]: r for r in (
        row("acme.thing", "1.0.0"), row("acme.two", "3.0.0", enabled=False),
        row("local.only", "0.1"))}
    env.catalogue = Cat((entry(version="1.10.0"), entry("acme.two", "2.0.0", "acme/two")))
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_installed()
    rows = {r["id"]: r for r in svc.runtime_payload()["installed"]}
    assert rows["acme.thing"] == {"id": "acme.thing", "name": "acme.thing", "version": "1.0.0",
                                  "enabled": True, "state": "running",
                                  "catalogue_version": "1.10.0", "update_available": True,
                                  "managed": True, "adoptable": False,
                                  "catalogue_older": False}
    assert rows["acme.two"]["update_available"] is False
    assert rows["acme.two"]["managed"] is False
    assert rows["acme.two"]["catalogue_older"] is True
    assert rows["local.only"]["catalogue_version"] is None


async def test_manager_unreachable(env):
    env.manager.fail["list"] = ManagerError("plugin manager not reachable")
    svc = env.service()
    await svc._refresh_installed()
    assert svc.runtime_payload()["manager"] == {"reachable": False,
                                                "error": "plugin manager not reachable"}
    assert "not reachable" in err(await run(svc, env, "enable", plugin_id="acme.thing"))
    env.manager.fail.clear()
    await svc._refresh_installed()
    assert svc.runtime_payload()["manager"] == {"reachable": True, "error": None}


def test_runtime_shape(env):
    rt = env.service().runtime_payload()
    assert set(rt) == {"version", "updated_at", "catalogue", "self", "installed", "manager",
                       "job", "job_busy", "mailbox"}
    assert rt["self"] == {"id": PLUGIN_ID, "version": rt["version"],
                          "repository": SELF_REPOSITORY, "latest": None,
                          "update_available": False, "checked_at": None, "error": None,
                          "auto_update_self": False, "auto_update_plugins": False,
                          "auto_update_plugins_paused": False,
                          "auto_update_plugins_paused_why": None, "released_at": None,
                          "auto_install_at": None, "last_update": None}
    assert rt["job_busy"] is False
    assert set(rt["catalogue"]) == {"url", "source", "kind", "default_url", "fetched_at",
                                    "error", "warnings", "plugins"}
    assert rt["job"] is None


# -------------------------------------------------------------- run loop ----


async def test_run_loop_handles_cmd_and_writes_runtime(env, monkeypatch):
    (env.dir / "downloads").mkdir()
    (env.dir / "downloads" / "stale.whl").write_bytes(b"x")
    cmd = env.cmd("install", plugin_id="acme.thing")
    env.write_config(_cmd=cmd)
    svc = env.service()
    task = asyncio.create_task(svc.run())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if cmd["id"] in svc.runtime_payload()["mailbox"]["results"]:
            break
    svc.stop()
    await asyncio.wait_for(task, 5)
    assert not (env.dir / "downloads" / "stale.whl").exists()
    rt = env.read("runtime.json")
    assert rt["mailbox"]["results"][cmd["id"]]["ok"] is True
    assert env.manager.ops().count("install") == 1
    assert env.client.calls  # the scheduled refresh ran


async def test_run_loop_ignores_processed_cmd(env, monkeypatch):
    svc = env.service()
    cmd = env.cmd("refresh")
    ok(await svc.handle_command(cmd))
    env.write_config(_cmd=cmd)
    svc2 = env.service()
    task = asyncio.create_task(svc2.run())
    await asyncio.sleep(0.05)
    svc2.stop()
    await asyncio.wait_for(task, 5)
    assert env.clients[-1].calls.count(True) == 0


def test_main_wires_service(monkeypatch, tmp_path):
    from opencatalog import main as main_mod

    seen = {}

    class Fake:
        def __init__(self, data_dir):
            seen["dir"] = data_dir

        def stop(self):
            pass

        async def run(self):
            seen["ran"] = True

    def fake_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(service_mod, "Service", Fake)
    monkeypatch.setattr(main_mod.os, "_exit", fake_exit)
    monkeypatch.setenv("OPENHOP_PLUGIN_DATA", str(tmp_path))
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    assert exc.value.code == 0
    assert seen == {"dir": tmp_path, "ran": True}


# ---------------------------------------------------------------- take over ----


def stored_wheel(env, pid="acme.thing", version="1.0.0", content=b"stored wheel",
                 name=None) -> str:
    """openHop's layout: <root>/<id>/releases/<version>/<wheel>, current -> releases/<v>."""
    rel = env.plugins_root / pid / "releases" / version
    rel.mkdir(parents=True)
    (rel / (name or f"{pid.replace('.', '_')}-{version}-py3-none-any.whl")).write_bytes(content)
    (env.plugins_root / pid / "current").symlink_to(Path("releases") / version)
    return hashlib.sha256(content).hexdigest()


async def test_take_over_adopts_identical_code(env):
    sha = stored_wheel(env)
    env.catalogue = Cat((entry(sha=sha),))
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=True)
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_list()
    (r,) = env.read("runtime.json")["installed"]
    assert r["adoptable"] is True and r["managed"] is False
    res = await run(svc, env, "install", plugin_id="acme.thing", replace=True)
    assert ok(res) == {"plugin_id": "acme.thing", "version": "1.0.0", "adopted": True}
    assert env.manager.ops() == []            # nothing installed, enabled or restarted
    assert not env.wheels.made                # nothing downloaded
    rec = env.read("installed.json")["plugins"]["acme.thing"]
    assert rec["sha256"] == sha and rec["repository"] == "acme/thing"
    rt = env.read("runtime.json")
    assert rt["job"]["stage"] == "done" and rt["job"]["action"] == "install"
    (r,) = rt["installed"]
    assert r["managed"] is True and r["adoptable"] is False


@pytest.mark.parametrize("why", ["version", "sha"])
async def test_take_over_reinstalls_when_not_identical(env, why):
    sha = stored_wheel(env, version="0.9.0" if why == "version" else "1.0.0")
    env.catalogue = Cat((entry(sha=sha if why == "version" else "b" * 64),))
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0" if why == "version" else "1.0.0")
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_list()
    assert env.read("runtime.json")["installed"][0]["adoptable"] is False
    stages = spy_stages(svc)
    res = await run(svc, env, "install", plugin_id="acme.thing", replace=True)
    assert ok(res)["adopted"] is False
    assert env.manager.ops() == ["uninstall", "install", "status", "enable"]
    assert stages == ["downloading", "verifying", "removing", "installing", "enabling", "done"]


async def test_take_over_install_failure_after_uninstall_says_data_kept(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0")
    env.manager.fail["install"] = ManagerError("pip exploded")
    svc = env.service()
    msg = err(await run(svc, env, "install", plugin_id="acme.thing", replace=True))
    assert msg == ("acme.thing was removed but its data was kept; press Install again to "
                   "restore it (pip exploded)")
    job = env.read("runtime.json")["job"]
    assert job["failed_stage"] == "installing" and job["error"] == msg
    assert ("uninstall", "acme.thing", False) in env.manager.calls
    # pressing Install again: it is no longer installed, so a plain install restores it
    env.manager.fail.clear()
    ok(await run(svc, env, "install", plugin_id="acme.thing"))


async def test_take_over_download_failure_never_uninstalls(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0")
    env.wheels.download_error = DownloadError("download failed")
    svc = env.service()
    assert err(await run(svc, env, "install", plugin_id="acme.thing", replace=True)) == \
        "download failed"
    assert env.manager.ops() == []


async def test_stored_wheel_hash_is_cached_by_path_size_mtime(env):
    sha = stored_wheel(env, content=b"one")
    svc = env.service()
    assert svc._stored_wheel_sha("acme.thing") == sha
    path = next((env.plugins_root / "acme.thing" / "current").iterdir())
    st = path.stat()
    path.write_bytes(b"two")                         # same size, same mtime: cached
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert svc._stored_wheel_sha("acme.thing") == sha
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert svc._stored_wheel_sha("acme.thing") == hashlib.sha256(b"two").hexdigest()


@pytest.mark.parametrize("odd", ["no_current", "current_is_dir", "escapes", "points_at_releases",
                                 "two_wheels", "no_wheel", "symlinked_wheel", "wheel_is_dir",
                                 "too_big", "bad_id"])
def test_stored_wheel_oddities_are_not_adoptable(env, monkeypatch, odd):
    pid = "acme.thing"
    pdir = env.plugins_root / pid
    if odd != "bad_id":
        stored_wheel(env)
    current = pdir / "current"
    rel = pdir / "releases" / "1.0.0"
    if odd == "no_current":
        current.unlink()
    elif odd == "current_is_dir":
        current.unlink()
        current.mkdir()
        (current / "x-1.0.0-py3-none-any.whl").write_bytes(b"x")
    elif odd == "escapes":
        outside = env.plugins_root / "elsewhere"
        outside.mkdir()
        (outside / "x-1.0.0-py3-none-any.whl").write_bytes(b"x")
        current.unlink()
        current.symlink_to(outside)
    elif odd == "points_at_releases":
        current.unlink()
        current.symlink_to("releases")
    elif odd == "two_wheels":
        (rel / "other-1.0.0-py3-none-any.whl").write_bytes(b"y")
    elif odd == "no_wheel":
        for p in rel.iterdir():
            p.unlink()
    elif odd == "symlinked_wheel":
        (w,) = rel.iterdir()
        target = env.plugins_root / "target.whl"
        target.write_bytes(w.read_bytes())
        w.unlink()
        w.symlink_to(target)
    elif odd == "wheel_is_dir":
        (w,) = rel.iterdir()
        w.unlink()
        w.mkdir()
    elif odd == "too_big":
        monkeypatch.setattr(service_mod, "MAX_WHEEL_BYTES", 3)
    svc = env.service()
    assert svc._stored_wheel_sha("../etc" if odd == "bad_id" else pid) is None


async def test_installed_row_name_from_catalogue_when_missing(env):
    env.catalogue = Cat((Entry("acme.thing", "1.0.0", "acme/thing", name="Acme Thing"),))
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0")   # openHop's name == id
    env.manager.rows["acme.thing"]["name"] = "acme.thing"
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_list()
    assert env.read("runtime.json")["installed"][0]["name"] == "Acme Thing"
    env.manager.rows["acme.thing"]["name"] = "Own Name"
    await svc._refresh_list()
    assert env.read("runtime.json")["installed"][0]["name"] == "Own Name"


# ------------------------------------------------------------------ jobs ----


async def test_failed_enable_leaves_plugin_managed(env):
    svc = env.service()
    env.manager.fail["enable"] = ManagerError("enable failed")
    assert err(await run(svc, env, "install", plugin_id="acme.thing")) == "enable failed"
    assert env.manager.ops() == ["install", "status", "enable"]
    assert "acme.thing" in env.read("installed.json")["plugins"]
    rt = env.read("runtime.json")
    assert rt["job"]["stage"] == "failed" and rt["job"]["failed_stage"] == "enabling"
    assert rt["installed"][0]["managed"] is True


async def test_job_plugin_name_from_catalogue(env):
    env.catalogue = Cat((Entry("acme.thing", "1.0.0", "acme/thing", name="Acme Thing"),))
    svc = env.service()
    ok(await run(svc, env, "install", plugin_id="acme.thing"))
    assert env.read("runtime.json")["job"]["plugin_name"] == "Acme Thing"


@pytest.mark.parametrize("enabled,expected", [
    (True, ["downloading", "verifying", "installing", "restarting", "done"]),
    (False, ["downloading", "verifying", "installing", "done"]),
])
async def test_update_stages_only_those_that_apply(env, enabled, expected):
    managed(env)
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0", enabled=enabled)
    env.catalogue = Cat((entry(version="1.2.0"),))
    svc = env.service()
    stages = spy_stages(svc)
    ok(await run(svc, env, "update", plugin_id="acme.thing"))
    assert stages == expected


# ---------------------------------------------------- service behaviour ----


async def test_heartbeat_does_not_wait_for_list(env, monkeypatch):
    monkeypatch.setattr(service_mod, "RUNTIME_HEARTBEAT_S", 0.02)
    monkeypatch.setattr(service_mod, "CONFIG_POLL_S", 0.02)
    block = threading.Event()
    env.manager.hooks["list"] = lambda: block.wait(10)
    svc = env.service()
    writes = []
    orig = svc._write_runtime

    def spy():
        writes.append(env.clock())
        orig()

    svc._write_runtime = spy
    task = asyncio.create_task(svc.run())
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(writes) >= 5:
                break
        assert len(writes) >= 5                       # still beating while list hangs
        assert env.manager.calls.count(("list",)) == 1   # one list at a time
        assert (env.dir / "runtime.json").exists()
    finally:
        svc.stop()
        block.set()
        await asyncio.wait_for(task, 5)


async def test_failed_list_keeps_last_known_rows(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "1.0.0")
    svc = env.service()
    await svc._refresh_list()
    env.manager.fail["list"] = ManagerError("plugin manager timed out")
    await svc._refresh_list()
    rt = env.read("runtime.json")
    assert [r["id"] for r in rt["installed"]] == ["acme.thing"]
    assert rt["manager"] == {"reachable": False, "error": "plugin manager timed out"}


async def test_source_change_fetches_at_once(env):
    svc = env.service()
    assert ok(await run(svc, env, "refresh")) == {"plugins": 1}   # forced: 60 s limit starts
    old = env.client
    old.gate = threading.Event()                    # a slow fetch of the old source
    env.clock.advance(svc._interval())
    svc._poll()
    await asyncio.to_thread(lambda: None)
    env.write_config(catalogue_url=OTHER_URL)
    svc._poll()                                     # the new source is fetched right away
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if env.client is not old and env.client.calls:
                break
        assert env.client.url == OTHER_URL and env.client.calls == [False]
        # and the 60 s forced-refresh limit doesn't carry over from the old source
        assert ok(await run(svc, env, "refresh")) == {"plugins": 1}
        assert env.client.calls == [False, True]
    finally:
        old.gate.set()
        for t in list(svc._tasks):
            await t


async def test_records_of_uninstalled_plugins_are_dropped(env):
    managed(env)
    env.manager.rows["other.x"] = row("other.x", "1.0")
    svc = env.service()
    env.manager.fail["list"] = ManagerError("down")
    await svc._refresh_list()
    assert "acme.thing" in env.read("installed.json")["plugins"]   # only after a good list
    env.manager.fail.clear()
    await svc._refresh_list()
    assert env.read("installed.json")["plugins"] == {}
    assert svc.runtime_payload()["installed"][0]["managed"] is False


async def test_record_made_during_a_list_survives_it(env):
    """A list that started before an install finished must not drop the new record."""
    svc = env.service()
    lists = []

    def during_list():
        lists.append(1)
        if len(lists) == 1:
            svc._record_installed(entry(), DEFAULT_CATALOGUE_URL, "a" * 64)

    env.manager.hooks["list"] = during_list
    await svc._refresh_list()
    assert "acme.thing" in env.read("installed.json")["plugins"]
    await svc._refresh_list()                       # a later list does drop it
    assert env.read("installed.json")["plugins"] == {}


def test_own_record_never_dropped(env):
    managed(env, PLUGIN_ID, "1.0.0", SELF_REPOSITORY)
    svc = env.service()
    asyncio.run(svc._refresh_list())
    assert PLUGIN_ID in env.read("installed.json")["plugins"]



@pytest.mark.parametrize("installed", ["1.1.0", "2.0.0", "1.0.0+edge.3", "not-a-version"])
async def test_take_over_never_installs_an_older_or_uncomparable_version(env, installed):
    """A plugin updated some other way (its own updater) must not be downgraded to
    an older catalogue entry, e.g. one GitHub's cache still served after a release."""
    env.manager.rows["acme.thing"] = row("acme.thing", installed)
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_list()
    (r,) = env.read("runtime.json")["installed"]
    assert r["catalogue_older"] is True and r["adoptable"] is False
    msg = err(await run(svc, env, "install", plugin_id="acme.thing", replace=True))
    assert "1.0.0" in msg and "older" in msg
    assert env.manager.ops() == [] and not env.wheels.made


async def test_take_over_of_an_older_install_is_still_allowed(env):
    env.manager.rows["acme.thing"] = row("acme.thing", "0.9.0")
    svc = env.service()
    await svc._refresh_if_due()
    await svc._refresh_list()
    assert env.read("runtime.json")["installed"][0]["catalogue_older"] is False
    ok(await run(svc, env, "install", plugin_id="acme.thing", replace=True))


# ------------------------------------------------- 24 h delay for self (S7) ----


async def test_auto_self_update_waits_24h_after_publishing(env):
    auto_env(env, plugins_auto=False)
    env.github.released_at = T0 - 3600                  # published an hour ago
    svc = env.service()
    await svc._self_check_if_due()
    svc._next_refresh = float("inf")
    await via_poll(svc)
    assert installs(env) == []
    me = svc.runtime_payload()["self"]
    assert me["update_available"] is True
    assert me["auto_install_at"] == T0 - 3600 + 86400 == svc._auto_retry_at
    svc._self_next = float("inf")
    env.clock.advance(86400 - 3600 - 1)
    assert not await via_poll(svc)                       # 1 s short of 24 h
    assert installs(env) == []
    env.clock.advance(1)
    assert await via_poll(svc)                           # at 24 h it installs by itself
    assert installs(env) == [f"{PLUGIN_ID}__1.1.0.whl"]


@pytest.mark.parametrize("published", [None])
async def test_auto_self_update_never_without_released_at(env, published):
    auto_env(env, plugins_auto=False)
    env.github.released_at = published
    svc = env.service()
    await svc._self_check_if_due()
    await via_poll(svc)
    env.clock.advance(30 * 86400)
    svc._self_next = svc._next_refresh = float("inf")
    await svc._auto_update()
    assert installs(env) == []
    me = svc.runtime_payload()["self"]
    assert me["update_available"] is True and me["auto_install_at"] is None
    assert svc._auto_retry_at is None


async def test_manual_update_ignores_the_delay(env):
    self_update_env(env)
    env.github.released_at = T0 - 60                     # a minute old
    svc = env.service()
    assert ok(await run(svc, env, "update", plugin_id=PLUGIN_ID))["to"] == "1.1.0"
    assert installs(env) == [f"{PLUGIN_ID}__1.1.0.whl"]


# ------------------------------------------------- release-check spacing (S2) ----


async def test_update_command_respects_the_shared_check_spacing(env):
    """While GitHub fails, repeated Update presses don't each ask GitHub: one request per
    60 s across every caller, and none during the failure backoff."""
    self_update_env(env)
    svc = env.service()
    env.github.fail = ReleaseError("GitHub release check failed: HTTP 503")
    await svc._self_check_if_due()                               # scheduled: fails
    assert len(env.github.calls) == 1
    for _ in range(3):
        assert "HTTP 503" in err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
        ok(await run(svc, env, "check_update"))      # within 60 s: the last answer
    assert len(env.github.calls) == 1                            # all within 60 s
    env.clock.advance(MIN_FORCED_REFRESH_S)
    err(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert len(env.github.calls) == 1                            # still in the backoff
    assert "HTTP 503" in err(await run(svc, env, "check_update"))   # Check now may ask
    assert len(env.github.calls) == 2
    env.github.fail = None
    env.clock.advance(2 * BACKOFF_START_S)                       # backoff over
    assert ok(await run(svc, env, "update", plugin_id=PLUGIN_ID))["to"] == "1.1.0"
    assert len(env.github.calls) == 3


async def test_update_uses_a_recent_answer_without_asking_again(env):
    self_update_env(env)
    svc = env.service()
    await svc._self_check_if_due()
    env.clock.advance(service_mod.CACHE_TTL_S - 1)
    ok(await run(svc, env, "update", plugin_id=PLUGIN_ID))
    assert len(env.github.calls) == 1


async def test_concurrent_checks_ask_github_once(env):
    svc = env.service()
    env.github.release = self_release()
    gate = threading.Event()
    real = env.github.__call__

    def slow(current):
        gate.wait(5)
        return real(current)

    svc._self_check = slow
    first = asyncio.create_task(svc._self_check_if_due())
    await asyncio.sleep(0.05)
    second = asyncio.create_task(svc._self_check_if_due())
    third = asyncio.create_task(svc._cmd_check_update())
    await asyncio.sleep(0.05)
    gate.set()
    await asyncio.gather(first, second, third)
    assert len(env.github.calls) == 1


# ------------------------------------------------ second review (rev 3 fixes) ----


async def test_due_retry_with_a_failing_list_does_not_loop(env):
    """The reviewer's repro: a retry comes due while manager.list() fails. The run must
    not repeat on every 2 s poll; the next try is AUTO_LIST_RETRY_S later."""
    svc = await ready(env, self_auto=False)
    env.client.next = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("x")
    await via_poll(svc)
    svc._next_refresh = svc._self_next = float("inf")
    assert svc._auto_failed
    env.clock.advance(3600)
    calls = {"n": 0}

    def down():
        calls["n"] += 1
        raise ManagerError("down")

    env.manager.list = down
    assert await via_poll(svc)
    assert svc._auto_retry_at == env.clock.t + service_mod.AUTO_LIST_RETRY_S
    runs = 0
    for _ in range(5):
        env.clock.advance(2)
        runs += await via_poll(svc)
    assert runs == 0 and calls["n"] == 1
    assert svc._auto_failed                              # the retry is still owed


@pytest.mark.parametrize("why", ["no catalogue", "row missing"])
# "row missing": the plugin's row is absent from one list while its installed.json record
# stays (a record made while that list was in flight survives it).
async def test_due_retry_kept_when_the_plugin_could_not_be_evaluated(env, why):
    svc = await ready(env, self_auto=False)
    env.client.next = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("x")
    await via_poll(svc)
    env.wheels.download_error = DownloadError("x")
    env.clock.advance(3600)
    await svc._auto_update()                             # second failure: step 2 (6 h)
    assert svc._auto_failed[("acme.thing", "1.2.0")][0] == 2
    env.wheels.download_error = None
    svc._next_refresh = svc._self_next = float("inf")
    env.clock.advance(6 * 3600)
    if why == "no catalogue":
        env.client.cached = None
    else:
        row_ = env.manager.rows.pop("acme.thing")
        svc._record_seqs["acme.thing"] = svc._record_seq + 1   # recorded "during" the list
    await svc._auto_update()
    assert svc._auto_failed[("acme.thing", "1.2.0")][0] == 2   # kept, with its step
    assert installs(env) == []
    if why == "no catalogue":
        env.client.cached = env.client.next
    else:
        env.manager.rows["acme.thing"] = row_
    env.clock.advance(service_mod.AUTO_LIST_RETRY_S)
    assert await via_poll(svc)
    assert installs(env) == ["acme.thing__1.2.0.whl"] and svc._auto_failed == {}


async def test_due_retry_dropped_when_no_longer_offered(env):
    svc = await ready(env, self_auto=False)
    env.client.next = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("x")
    await via_poll(svc)
    env.client.next = Cat((entry("acme.thing", "1.0.0", "acme/thing"),))   # pulled
    env.clock.advance(3600)
    await svc._cmd_refresh()
    await svc._auto_update()
    assert svc._auto_failed == {} and svc._auto_retry_at is None


async def test_due_retry_dropped_when_the_plugin_leaves_the_catalogue(env):
    svc = await ready(env, self_auto=False)
    env.client.next = Cat((entry("acme.thing", "1.2.0", "acme/thing"),))
    await svc._cmd_refresh()
    env.wheels.download_error = DownloadError("x")
    await via_poll(svc)
    env.client.next = Cat(())
    env.clock.advance(3600)
    await svc._cmd_refresh()
    await svc._auto_update()
    assert svc._auto_failed == {} and svc._auto_retry_at is None


# A repeater upgraded from 1.2.2: the page saved the old default repo and bound plugin updates
# to the old default URL. Both still mean the default catalogue (same repo, moved).
LEGACY_SAVED = {"catalogue_repo": "zfouts/opencatalog", "catalogue_ref": "main",
                "catalogue_url": "", "auto_update_plugins_source": LEGACY_DEFAULT_CATALOGUE_URL}


@pytest.mark.parametrize("cfg", [
    LEGACY_SAVED,
    {**LEGACY_SAVED, "catalogue_repo": "", "catalogue_ref": ""},
    {**LEGACY_SAVED, "catalogue_repo": "texasmesh/opencatalog"},
])
async def test_legacy_default_stays_default_and_keeps_plugin_updates(env, cfg):
    auto_env(env, self_auto=False)
    env.write_config(auto_update_self=False, auto_update_plugins=True, **cfg)
    svc = env.service()
    payload = svc.runtime_payload()
    cat, me = payload["catalogue"], payload["self"]
    assert (cat["url"], cat["source"], cat["kind"], cat["default_url"]) == \
        (DEFAULT_CATALOGUE_URL, "texasmesh/opencatalog@main", "default", True)
    assert env.client.url == DEFAULT_CATALOGUE_URL
    assert (me["auto_update_plugins"], me["auto_update_plugins_paused"],
            me["auto_update_plugins_paused_why"]) == (True, False, None)
    await svc._refresh_if_due()
    await svc._self_check_if_due()
    await via_poll(svc)
    assert installs(env) == ["acme.off__2.0.0.whl", "acme.thing__1.2.0.whl"]


@pytest.mark.parametrize("cfg", [
    {**LEGACY_SAVED, "catalogue_ref": "dev"},
    {**LEGACY_SAVED, "catalogue_repo": "acme/catalogue"},
    {**LEGACY_SAVED, "catalogue_url": OTHER_URL},
    {**LEGACY_SAVED, "catalogue_repo": "zfouts/opencatalog-fork"},
])
def test_legacy_binding_is_the_default_only(env, cfg):
    """The old default URL binding stands for the default catalogue, nothing else."""
    env.write_config(auto_update_plugins=True, **cfg)
    me = env.service().runtime_payload()["self"]
    assert (me["auto_update_plugins"], me["auto_update_plugins_paused"],
            me["auto_update_plugins_paused_why"]) == (False, True, "source_changed")


async def test_unbound_plugin_toggle_says_so(env, caplog):
    env.write_config(auto_update_plugins=True)          # a config from before the binding
    with caplog.at_level("WARNING"):
        me = env.service().runtime_payload()["self"]
    assert (me["auto_update_plugins"], me["auto_update_plugins_paused"],
            me["auto_update_plugins_paused_why"]) == (False, True, "unbound")
    assert "until they are turned on again" in caplog.text
    env.write_config(auto_update_plugins=True, auto_update_plugins_source=OTHER_URL)
    me = env.service().runtime_payload()["self"]
    assert me["auto_update_plugins_paused_why"] == "source_changed"


async def test_self_auto_update_gate_uses_released_at(env):
    """S7: the delay counts from the latest of publishing and the assets' uploads."""
    auto_env(env, plugins_auto=False)
    env.github.released_at = T0 - 3600                  # e.g. the wheel replaced an hour ago
    svc = env.service()
    await svc._self_check_if_due()
    await via_poll(svc)
    assert installs(env) == []
    assert svc.runtime_payload()["self"]["auto_install_at"] == T0 - 3600 + 86400
