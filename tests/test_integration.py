"""End to end: the real Service against tests/openhop_fake.py, openHop's plugin manager.

Nothing is faked on our side except the network: the real CatalogueClient/parse_catalogue,
wheel.read_manifest/verify_manifest, net.download_to (its hashing and sha check) and
manager.PluginManager (on the fake's AF_UNIX socket) all run. The network seam is
net._build_opener, replaced by an opener that serves the catalogue and real wheels from a
dict. The service's data dir sits in the fake's layout, <state>/plugins/opencatalog/data.
"""

import asyncio
import hashlib
import io
import json
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from opencatalog import net, service
from opencatalog.catalogue import CatalogueClient
from opencatalog.constants import (
    DEFAULT_CATALOGUE_URL,
    PLUGIN_ID,
    SELF_RELEASES_URL,
    SELF_REPOSITORY,
)
from opencatalog.service import Service
from tests.openhop_fake import DROP, FakeOpenHop, make_wheel

PID = "acme.thing"
REPO = "acme/thing-plugin"


class Response(io.BytesIO):
    """What net._stream needs from an http response."""

    status = 200
    length = None

    def __init__(self, body: bytes, url: str):
        super().__init__(body)
        self._url = url

    def geturl(self) -> str:
        return self._url


class World:
    """A fake openHop, a fake internet, and Services over the data dir openHop would give."""

    def __init__(self, root: Path, monkeypatch):
        self.root = root
        self.fake = FakeOpenHop(root / "state").start()
        self.wheels = root / "wheels"
        self.wheels.mkdir()
        self.web: dict[str, bytes] = {}
        self.catalogue: list[dict] = []
        self.releases: list[dict] = []
        self.data_dir = self.fake.data_dir(PLUGIN_ID)
        self.data_dir.mkdir(parents=True)
        self.n = 0
        monkeypatch.setattr(net, "_build_opener", lambda rule, *handlers: self.opener)
        self.publish()

    def opener(self, request, timeout):
        url = request.full_url
        if url not in self.web:
            raise AssertionError(f"unexpected request to {url}")
        return Response(self.web[url], url)

    def wheel(self, plugin_id, version, *, payload="", sub="", name=None) -> Path:
        directory = self.wheels / sub
        directory.mkdir(exist_ok=True)
        return make_wheel(directory, plugin_id, version, payload=payload, name=name)

    def sell(self, plugin_id, wheel: Path, version, repository=REPO) -> str:
        """Put the wheel on the 'internet' and in the catalogue; returns its sha256."""
        data = wheel.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        url = (f"https://github.com/{repository}/releases/download/v{version}/{wheel.name}")
        self.web[url] = data
        self.catalogue = [e for e in self.catalogue if e["id"] != plugin_id]
        self.catalogue.append({"id": plugin_id, "name": plugin_id.title(), "description": "d",
                               "repository": repository, "version": version,
                               "wheel_url": url, "sha256": sha})
        self.publish()
        return sha

    def publish(self) -> None:
        self.web[DEFAULT_CATALOGUE_URL] = json.dumps(
            {"schema": 2, "plugins": self.catalogue}).encode()
        self.web[SELF_RELEASES_URL] = json.dumps(self.releases).encode()

    def release_self(self, wheel: Path, version, *, sha_line=None) -> str:
        """Publish an openCatalog GitHub release (wheel + .sha256), plus the rolling edge
        prerelease that must be ignored. Returns the wheel's sha256."""
        data = wheel.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        base = f"https://github.com/{SELF_REPOSITORY}/releases/download/v{version}/"
        self.web[base + wheel.name] = data
        self.web[base + wheel.name + ".sha256"] = (
            sha_line if sha_line is not None else f"{sha}  {wheel.name}\n").encode()
        edge = f"https://github.com/{SELF_REPOSITORY}/releases/download/edge/"
        self.releases = [
            {"tag_name": "edge", "draft": False, "prerelease": True, "assets": [
                {"name": "x.whl", "browser_download_url": edge + "x.whl"}]},
            {"tag_name": f"v{version}", "draft": False, "prerelease": False, "assets": [
                {"name": wheel.name, "browser_download_url": base + wheel.name},
                {"name": wheel.name + ".sha256",
                 "browser_download_url": base + wheel.name + ".sha256"}]},
        ]
        self.publish()
        return sha

    def service(self) -> Service:
        # cache_ttl 0: every lookup re-reads the 'internet', so tests can change it.
        return Service(self.data_dir, client_factory=lambda url: CatalogueClient(
            url, cache_ttl=0.0, opener=self.opener))

    def cmd(self, action, **args) -> dict:
        self.n += 1
        return {"id": f"c-{int(time.time() * 1000):013d}-x{self.n}", "action": action,
                "args": args}

    async def run(self, svc, action, **args):
        return await svc.handle_command(self.cmd(action, **args))

    async def settle(self, svc) -> dict:
        """Refresh the catalogue and the installed list, then read runtime.json."""
        await self.run(svc, "refresh")
        await svc._refresh_list()
        return self.runtime()

    def runtime(self) -> dict:
        return json.loads((self.data_dir / "runtime.json").read_text())

    def row(self, plugin_id) -> dict:
        return next(r for r in self.runtime()["installed"] if r["id"] == plugin_id)

    def installed_json(self) -> dict:
        path = self.data_dir / "installed.json"
        return json.loads(path.read_text())["plugins"] if path.exists() else {}

    def ops(self, plugin_id=None, since=0) -> list[str]:
        return [r["op"] for r in self.fake.requests[since:]
                if plugin_id is None or r.get("plugin_id") in (None, plugin_id)]

    def mailbox(self, cid) -> dict:
        return json.loads((self.data_dir / "mailbox.json").read_text())["results"][cid]


@pytest.fixture
def world(monkeypatch):
    root = Path(tempfile.mkdtemp(dir="/tmp"))  # AF_UNIX paths are short on macOS
    w = World(root, monkeypatch)
    yield w
    w.fake.stop()
    shutil.rmtree(root, ignore_errors=True)


async def test_fresh_install_is_installed_enabled_and_managed(world):
    fake = world.fake
    wheel = world.wheel(PID, "1.0.0")
    sha = world.sell(PID, wheel, "1.0.0")
    svc = world.service()
    cmd = world.cmd("install", plugin_id=PID)

    out = await svc.handle_command(cmd)

    assert out == {"ok": True, "result": {"plugin_id": PID, "version": "1.0.0"}}
    assert world.mailbox(cmd["id"]) == out
    # openHop side
    state = json.loads((fake.plugin_dir(PID) / "state.json").read_text())
    assert state == {"id": PID, "version": "1.0.0", "enabled": True}
    assert fake.status(PID)["state"] == "RUNNING"
    assert fake.processes[PID].code == sha     # the process runs the wheel we downloaded
    ops = [r["op"] for r in fake.requests if r.get("plugin_id") in (None, PID)]
    assert [o for o in ops if o != "list"] == ["install", "status", "enable"]
    installs = [r for r in fake.requests if r["op"] == "install"]
    assert Path(installs[0]["wheel_path"]).name == wheel.name
    assert installs[0]["completion_protocol"] == 1
    # openCatalog side
    rt = world.runtime()
    job = rt["job"]
    assert job["stages"] == ["downloading", "verifying", "installing", "enabling", "done"]
    assert job["stage"] == "done" and job["failed_stage"] is None and job["error"] is None
    row = world.row(PID)
    assert (row["managed"], row["enabled"], row["version"], row["state"]) == \
        (True, True, "1.0.0", "running")
    record = world.installed_json()[PID]
    assert (record["repository"], record["version"], record["sha256"]) == (REPO, "1.0.0", sha)
    assert not list((world.data_dir / "downloads").glob("*/*"))   # private dir cleaned up


async def test_update_of_an_enabled_plugin_restarts_it(world):
    fake = world.fake
    world.sell(PID, world.wheel(PID, "1.0.0", sub="v1"), "1.0.0")
    svc = world.service()
    assert (await world.run(svc, "install", plugin_id=PID))["ok"]
    old_pid = fake.processes[PID].pid
    v2 = world.wheel(PID, "2.0.0", sub="v2")
    sha2 = world.sell(PID, v2, "2.0.0")
    mark = len(fake.requests)
    cmd = world.cmd("update", plugin_id=PID)

    out = await svc.handle_command(cmd)

    assert out == {"ok": True, "result": {"plugin_id": PID, "from": "1.0.0", "to": "2.0.0"}}
    # openHop side: restart, not enable; the new process runs the new code
    assert [o for o in world.ops(PID, mark) if o != "list"] == ["install", "status", "restart"]
    state = json.loads((fake.plugin_dir(PID) / "state.json").read_text())
    assert state == {"id": PID, "version": "2.0.0", "enabled": True}
    assert fake.processes[PID].pid != old_pid
    assert fake.processes[PID].version == "2.0.0" and fake.processes[PID].code == sha2
    # openCatalog side
    job = world.runtime()["job"]
    assert job["stages"][-3:] == ["installing", "restarting", "done"]
    assert job["stage"] == "done" and job["failed_stage"] is None
    row = world.row(PID)
    assert (row["version"], row["update_available"], row["managed"]) == ("2.0.0", False, True)
    record = world.installed_json()[PID]
    assert (record["version"], record["sha256"]) == ("2.0.0", sha2)


async def test_adopt_identical_wheel_touches_nothing_in_openhop(world):
    fake = world.fake
    wheel = world.wheel(PID, "1.0.0")
    sha = world.sell(PID, wheel, "1.0.0")
    fake.install(wheel)              # installed "from another source": the same bytes
    fake.enable(PID)
    pid_before = fake.processes[PID].pid
    svc = world.service()
    await world.settle(svc)
    row = world.row(PID)
    assert (row["managed"], row["adoptable"]) == (False, True)
    mark = len(fake.requests)
    cmd = world.cmd("install", plugin_id=PID, replace=True)

    out = await svc.handle_command(cmd)

    assert out == {"ok": True, "result": {"plugin_id": PID, "version": "1.0.0",
                                          "adopted": True}}
    # openHop side: only list requests; the running plugin is untouched
    assert set(world.ops(since=mark)) == {"list"}
    assert fake.processes[PID].pid == pid_before and fake.processes[PID].alive
    assert json.loads((fake.plugin_dir(PID) / "state.json").read_text())["enabled"] is True
    # openCatalog side
    job = world.runtime()["job"]
    assert job["stage"] == "done" and job["stages"] == ["done"] and job["failed_stage"] is None
    record = world.installed_json()[PID]
    assert (record["repository"], record["version"], record["sha256"]) == (REPO, "1.0.0", sha)
    row = world.row(PID)
    assert (row["managed"], row["adoptable"], row["enabled"]) == (True, False, True)


async def test_replace_with_different_bytes_reinstalls_and_keeps_data_and_disabled(world):
    fake = world.fake
    fake.install(world.wheel(PID, "1.0.0", payload="what openHop has", sub="theirs"))
    (fake.data_dir(PID) / "keep.txt").write_text("user data")
    ours = world.wheel(PID, "1.0.0", payload="what the catalogue pins", sub="ours")
    sha = world.sell(PID, ours, "1.0.0")
    assert fake.status(PID)["enabled"] is False
    svc = world.service()
    await world.settle(svc)
    row = world.row(PID)
    assert (row["version"], row["managed"], row["adoptable"]) == ("1.0.0", False, False)
    mark = len(fake.requests)
    cmd = world.cmd("install", plugin_id=PID, replace=True)

    out = await svc.handle_command(cmd)

    assert out == {"ok": True, "result": {"plugin_id": PID, "version": "1.0.0",
                                          "adopted": False}}
    # openHop side: uninstall (data kept) then install; never enabled
    mine = [r for r in fake.requests[mark:] if r["op"] != "list"]
    assert [r["op"] for r in mine] == ["uninstall", "install", "status"]
    assert mine[0]["plugin_id"] == PID and mine[0]["delete_data"] is False
    assert (fake.data_dir(PID) / "keep.txt").read_text() == "user data"
    assert json.loads((fake.plugin_dir(PID) / "state.json").read_text()) == \
        {"id": PID, "version": "1.0.0", "enabled": False}
    stored = list((fake.plugin_dir(PID) / "current").glob("*.whl"))
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in stored] == [sha]
    # openCatalog side
    job = world.runtime()["job"]
    assert job["stages"] == ["downloading", "verifying", "removing", "installing", "done"]
    assert job["stage"] == "done" and job["failed_stage"] is None
    assert world.installed_json()[PID]["sha256"] == sha
    row = world.row(PID)
    assert (row["managed"], row["enabled"], row["state"]) == (True, False, "disabled")


def self_wheel(world, version, **kw):
    directory = world.wheels / f"self-{version}"
    directory.mkdir(exist_ok=True)
    return make_wheel(directory, PLUGIN_ID, version, dist="openhop_opencatalog_plugin", **kw)


async def test_self_update_result_survives_the_restart_that_kills_the_service(
        world, monkeypatch):
    monkeypatch.setattr(service, "__version__", "1.0.0")
    fake = world.fake
    fake.install(world.wheel(PLUGIN_ID, "1.0.0", sub="v1"))
    fake.enable(PLUGIN_ID)
    v2 = self_wheel(world, "1.1.0")
    sha = world.release_self(v2, "1.1.0")
    # The catalogue's entry for openCatalog is for fresh installs only: ignored here.
    world.sell(PLUGIN_ID, world.wheel(PLUGIN_ID, "9.0.0", sub="v9"), "9.0.0",
               repository=SELF_REPOSITORY)
    svc = world.service()
    loop = asyncio.get_running_loop()

    def sigterm(plugin_id):
        # openHop SIGTERMs the plugin's process group and the restart never answers.
        loop.call_soon_threadsafe(svc.stop)
        return DROP

    fake.on_restart = sigterm
    cmd = world.cmd("update", plugin_id=PLUGIN_ID)
    (world.data_dir / "config.json").write_text(json.dumps({"_cmd": cmd}))

    await asyncio.wait_for(svc.run(), 10)

    # openHop side: the new version is installed, and the restart was asked for
    ops = [r["op"] for r in fake.requests if r["op"] != "list"]
    assert ops == ["install", "status", "restart"]
    assert fake.status(PLUGIN_ID)["version"] == "1.1.0"
    # openCatalog side, as the old process left it
    assert world.mailbox(cmd["id"]) == {"ok": True, "result": {
        "plugin_id": PLUGIN_ID, "from": "1.0.0", "to": "1.1.0"}}
    job = world.runtime()["job"]
    assert job["stage"] == "restarting" and job["failed_stage"] is None
    assert job["error"] is None
    record = world.installed_json()[PLUGIN_ID]
    assert (record["version"], record["sha256"], record["repository"]) == \
        ("1.1.0", sha, SELF_REPOSITORY)
    assert fake.status(PLUGIN_ID)["version"] == "1.1.0"
    # ... and as the NEW process finds it
    svc2 = world.service()
    payload = svc2.runtime_payload()
    assert payload["mailbox"]["results"][cmd["id"]]["ok"] is True
    assert "interrupted" not in json.dumps(payload["mailbox"])
    assert await svc2.handle_command(cmd) is None     # not run twice
    assert world.mailbox(cmd["id"])["ok"] is True


async def test_status_version_mismatch_disables_and_records_nothing(world):
    fake = world.fake
    world.sell(PID, world.wheel(PID, "1.0.0"), "1.0.0")
    real_install = fake.install

    def skewed(wheel_path):
        real_install(wheel_path)
        fake.write_state(PID, {"version": "9.9.9"})   # openHop now reports another version
        return fake.status(PID)

    fake.install = skewed
    svc = world.service()
    cmd = world.cmd("install", plugin_id=PID)

    out = await svc.handle_command(cmd)

    assert out["ok"] is False
    assert "was disabled" in out["error"] and "9.9.9" in out["error"]
    # openHop side: disabled, never enabled
    ops = [r["op"] for r in fake.requests if r.get("plugin_id") in (None, PID)
           and r["op"] != "list"]
    assert ops == ["install", "status", "disable"]
    assert fake.status(PID)["enabled"] is False
    # openCatalog side
    assert world.mailbox(cmd["id"]) == out
    job = world.runtime()["job"]
    assert job["stage"] == "failed" and job["failed_stage"] == "installing"
    assert job["error"] == out["error"]
    assert world.installed_json() == {}
    assert world.row(PID)["managed"] is False


async def test_plugin_removed_in_openhop_is_forgotten_after_the_next_list(world):
    fake = world.fake
    other = "acme.other"
    world.sell(PID, world.wheel(PID, "1.0.0"), "1.0.0")
    world.sell(other, world.wheel(other, "1.0.0"), "1.0.0", repository="acme/other-plugin")
    svc = world.service()
    assert (await world.run(svc, "install", plugin_id=PID))["ok"]
    assert (await world.run(svc, "install", plugin_id=other))["ok"]
    assert set(world.installed_json()) == {PID, other}

    fake.uninstall(PID, delete_data=True)             # removed from openHop's own page
    await svc._refresh_list()

    assert set(world.installed_json()) == {other}
    assert [r["id"] for r in world.runtime()["installed"]] == [other]
    assert not fake.plugin_dir(PID).exists()


async def test_heartbeat_keeps_beating_while_the_manager_is_slow(world, monkeypatch):
    monkeypatch.setattr(service, "RUNTIME_HEARTBEAT_S", 0.05)
    fake = world.fake
    fake.delay["list"] = 1.5
    svc = world.service()
    task = asyncio.create_task(svc.run())
    try:
        started = time.monotonic()
        stamps = set()
        deadline = started + 10
        while len(stamps) < 4 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
            path = world.data_dir / "runtime.json"
            if path.exists() and any(r["op"] == "list" for r in fake.requests):
                stamps.add(json.loads(path.read_text())["updated_at"])
        # several distinct updated_at values, all before the slow list could have answered
        assert len(stamps) >= 4
        assert time.monotonic() - started < fake.delay["list"]
    finally:
        svc.stop()
        await asyncio.wait_for(task, 10)


@pytest.mark.parametrize("sha_line", ["0" * 64 + "\n", "not a digest\n"])
async def test_self_update_bad_checksum_installs_nothing(world, monkeypatch, sha_line):
    monkeypatch.setattr(service, "__version__", "1.0.0")
    fake = world.fake
    fake.install(world.wheel(PLUGIN_ID, "1.0.0", sub="v1"))
    fake.enable(PLUGIN_ID)
    world.release_self(self_wheel(world, "1.1.0"), "1.1.0", sha_line=sha_line)
    svc = world.service()
    mark = len(fake.requests)

    out = await world.run(svc, "update", plugin_id=PLUGIN_ID)

    assert out["ok"] is False
    assert ("sha256 mismatch" if sha_line.startswith("0") else ".sha256 file") in out["error"]
    assert set(world.ops(since=mark)) <= {"list"}          # never installed or restarted
    assert fake.status(PLUGIN_ID)["version"] == "1.0.0"
    assert not list((world.data_dir / "downloads").glob("*/*"))


async def test_self_check_reports_github_junk_and_recovers(world, monkeypatch):
    monkeypatch.setattr(service, "__version__", "1.0.0")
    world.fake.install(world.wheel(PLUGIN_ID, "1.0.0", sub="v1"))
    world.web[SELF_RELEASES_URL] = b'{"message": "API rate limit exceeded"}'
    svc = world.service()
    assert (await world.run(svc, "check_update"))["ok"] is False
    me = world.runtime()["self"]
    assert me["error"] == "GitHub's release list is not a list" and me["latest"] is None
    world.release_self(self_wheel(world, "1.1.0"), "1.1.0")
    svc._self_last_attempt = None   # the real clock: skip the 60 s spacing
    out = await world.run(svc, "check_update")
    assert out == {"ok": True, "result": {"version": "1.0.0", "latest": "1.1.0",
                                          "update_available": True}}
    await svc._refresh_list()
    assert world.row(PLUGIN_ID)["update_available"] is True
    assert world.runtime()["self"]["error"] is None
