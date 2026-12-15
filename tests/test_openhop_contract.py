"""opencatalog.manager.PluginManager against a faithful fake of openHop's plugin manager.

The fake (tests/openhop_fake.py) mirrors openHop 1.1.5's source; these tests pin the
shapes and behaviours openCatalog relies on.
"""

import hashlib
import json
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from opencatalog import manager
from opencatalog.errors import ManagerError
from opencatalog.manager import PluginManager, manager_socket
from tests.openhop_fake import DROP, FakeOpenHop, make_wheel

PID = "acme.thing"
STATUS_KEYS = {"id", "name", "version", "enabled", "state", "pid", "last_exit_code",
               "has_runtime", "has_ui", "ui_entry", "data_dir", "description", "source",
               "repository"}


@pytest.fixture
def short_dir():
    d = Path(tempfile.mkdtemp(dir="/tmp"))  # AF_UNIX paths are short on macOS
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def fake(short_dir):
    with FakeOpenHop(short_dir / "state") as f:
        yield f


@pytest.fixture
def pm(fake):
    return PluginManager(fake.socket_path)


@pytest.fixture
def wheels(short_dir):
    d = short_dir / "wheels"
    d.mkdir()
    return d


def raw_call(sock_path, request):
    """Every line openHop sends for one request (the connection is closed after it)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(str(sock_path))
    s.sendall((json.dumps(request) + "\n").encode())
    buf = b""
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
    s.close()
    return [json.loads(line) for line in buf.splitlines()]


def test_list_is_wrapped_in_a_plugins_object_on_the_wire(fake, wheels):
    # Do not "simplify" the fake's list to a bare list. openHop answers
    # {"plugins": [...]} (ipc.py _op_list); openCatalog once assumed a bare list because
    # its test fake answered one, and the installed list broke on a live repeater.
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    lines = raw_call(fake.socket_path, {"id": 7, "op": "list"})
    assert len(lines) == 1
    assert lines[0]["id"] == 7 and lines[0]["ok"] is True
    result = lines[0]["result"]
    assert isinstance(result, dict) and set(result) == {"plugins"}
    assert [p["id"] for p in result["plugins"]] == [PID]


def test_list_empty_and_populated(pm, fake, wheels):
    assert pm.list() == []
    fake.install(make_wheel(wheels, "b.two", "1.0.0"))
    fake.install(make_wheel(wheels, "a.one", "2.0.0", name="One"))
    rows = pm.list()
    assert [r["id"] for r in rows] == ["a.one", "b.two"]
    assert set(rows[0]) == STATUS_KEYS
    assert rows[0]["name"] == "One" and rows[0]["version"] == "2.0.0"
    assert rows[0]["state"] == "DISABLED" and rows[0]["enabled"] is False
    assert rows[0]["source"] == "local" and rows[0]["repository"] is None


def test_install_shapes_layout_and_processing_line(pm, fake, wheels):
    wheel = make_wheel(wheels, PID, "1.0.0")
    st = pm.install(wheel)
    assert set(st) == STATUS_KEYS
    assert (st["id"], st["version"], st["enabled"], st["state"]) == \
        (PID, "1.0.0", False, "DISABLED")
    req = fake.requests[-1]
    assert req["op"] == "install" and req["wheel_path"] == str(wheel)
    assert req["completion_protocol"] == 1

    pdir = fake.plugin_dir(PID)
    assert (pdir / "current").is_symlink()
    assert str((pdir / "current").readlink()) == "releases/1.0.0"
    assert (pdir / "current" / wheel.name).read_bytes() == wheel.read_bytes()
    assert (pdir / "current" / "venv" / "bin" / "python").is_file()
    assert (pdir / "data").is_dir()
    assert json.loads((pdir / "state.json").read_text()) == \
        {"id": PID, "version": "1.0.0", "enabled": False}

    lines = raw_call(fake.socket_path, {"id": 3, "op": "install",
                                        "wheel_path": str(wheel), "completion_protocol": 1})
    assert lines[0] == {"id": 3, "ok": True, "processing": True}
    assert lines[1]["ok"] is True and lines[1]["result"]["id"] == PID


def test_install_does_not_touch_a_running_plugin(pm, fake, wheels):
    pm.install(make_wheel(wheels, PID, "1.0.0"))
    pid = pm.enable(PID)["pid"]
    st = pm.install(make_wheel(wheels, PID, "1.1.0"))
    assert st["version"] == "1.1.0" and st["state"] == "RUNNING" and st["pid"] == pid
    assert fake.processes[PID].version == "1.0.0"  # old code until restart
    st = pm.restart(PID)
    assert st["pid"] != pid and fake.processes[PID].version == "1.1.0"


def test_same_version_reinstall_keeps_the_old_code(pm, fake, wheels):
    first = make_wheel(wheels, PID, "1.0.0", payload="old")
    pm.install(first)
    old_code = hashlib.sha256(first.read_bytes()).hexdigest()
    other = wheels / "other"
    other.mkdir()
    second = make_wheel(other, PID, "1.0.0", payload="new")
    pm.install(second)
    # openHop archives the new wheel, but pip skips an already-installed version.
    assert (fake.plugin_dir(PID) / "current" / second.name).read_bytes() == second.read_bytes()
    assert fake.venv_code(PID, "1.0.0") == old_code
    pm.enable(PID)
    assert fake.processes[PID].code == old_code


def test_install_keeps_enabled_flag(pm, fake, wheels):
    pm.install(make_wheel(wheels, PID, "1.0.0"))
    pm.enable(PID)
    assert pm.install(make_wheel(wheels, PID, "1.1.0"))["enabled"] is True


def test_install_bad_wheels(pm, wheels, short_dir):
    bad = wheels / "bad-1.0.0-py3-none-any.whl"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ManagerError, match="invalid wheel archive"):
        pm.install(bad)
    bad_version = make_wheel(wheels, PID, "1.0", manifest={
        "schema": 1, "id": PID, "name": "x", "version": "1.0",
        "runtime": {"type": "python", "entrypoint": "x"}})
    with pytest.raises(ManagerError) as info:
        pm.install(bad_version)
    assert str(info.value) == "version must look like a semantic version (e.g. 1.2.3)"
    # openHop's stage_upload: os.fdopen() on a directory raises IsADirectoryError
    # (an OSError) before its regular-file check, so no answer comes back at all.
    with pytest.raises(ManagerError, match="closed the connection"):
        pm.install(wheels)


def test_install_missing_wheel_closes_without_answer(pm, fake, short_dir):
    # stage_upload's os.open raises OSError, which openHop's IPC handler re-raises.
    with pytest.raises(ManagerError, match="closed the connection"):
        pm.install(short_dir / "nope-1.0.0-py3-none-any.whl")
    assert raw_call(fake.socket_path, {"id": 1, "op": "install",
                                       "wheel_path": "/nonexistent.whl"}) == []


def test_status(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    st = pm.status(PID)
    assert set(st) == STATUS_KEYS and st["id"] == PID
    assert fake.requests[-1] == {"id": fake.requests[-1]["id"], "op": "status",
                                 "plugin_id": PID}


@pytest.mark.parametrize("op", ["status", "enable", "disable", "restart", "uninstall"])
def test_unknown_plugin_is_not_found(pm, fake, op):
    with pytest.raises(ManagerError) as info:
        getattr(pm, op)("no.such")
    assert str(info.value) == "plugin not found: no.such"
    lines = raw_call(fake.socket_path, {"id": 9, "op": op, "plugin_id": "no.such"})
    assert lines == [{"id": 9, "ok": False, "error": "plugin not found: no.such", "code": 404}]


def test_enable_disable(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    st = pm.enable(PID)
    assert st["enabled"] is True and st["state"] == "RUNNING" and isinstance(st["pid"], int)
    st = pm.disable(PID)
    assert st["enabled"] is False and st["state"] == "DISABLED" and st["pid"] is None
    assert fake.read_state(PID)["enabled"] is False


def test_enable_ui_only_plugin_is_stopped(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0", runtime=False))
    st = pm.enable(PID)
    assert st["state"] == "STOPPED" and st["has_runtime"] is False and st["pid"] is None


def test_restart_disabled_plugin_is_409(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    with pytest.raises(ManagerError) as info:
        pm.restart(PID)
    assert str(info.value) == f"plugin is disabled; enable it before restarting: {PID}"
    lines = raw_call(fake.socket_path, {"id": 2, "op": "restart", "plugin_id": PID})
    assert lines[0]["code"] == 409


def test_restart_new_process(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    pid = pm.enable(PID)["pid"]
    proc = fake.processes[PID]
    st = pm.restart(PID)
    assert st["state"] == "RUNNING" and st["pid"] != pid
    assert proc.signals == ["SIGTERM", "SIGKILL"] and not proc.alive


def test_restart_of_the_caller_never_answers(pm, fake, wheels):
    # openHop kills the plugin's process group before the IPC call returns.
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    pm.enable(PID)
    seen = []
    fake.on_restart = lambda pid: (seen.append(pid), DROP)[1]
    with pytest.raises(ManagerError, match="closed the connection"):
        pm.restart(PID)
    assert seen == [PID]


def test_uninstall_keeps_data_by_default(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    pm.enable(PID)
    (fake.data_dir(PID) / "x.json").write_text("{}")
    assert pm.uninstall(PID) == {"id": PID, "uninstalled": True, "data_deleted": False}
    assert fake.requests[-1]["delete_data"] is False
    pdir = fake.plugin_dir(PID)
    assert not (pdir / "releases").exists() and not (pdir / "state.json").exists()
    assert not (pdir / "current").is_symlink()
    assert (fake.data_dir(PID) / "x.json").is_file()
    assert PID not in fake.processes
    assert pm.list() == []


def test_uninstall_delete_data(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    assert pm.uninstall(PID, delete_data=True) == \
        {"id": PID, "uninstalled": True, "data_deleted": True}
    assert not fake.plugin_dir(PID).exists()


def test_reinstall_after_uninstall_starts_disabled(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    pm.enable(PID)
    pm.uninstall(PID)
    st = pm.install(make_wheel(wheels, PID, "1.0.0"))
    assert st["enabled"] is False and st["state"] == "DISABLED"


def test_injected_failure_and_error_envelope(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    fake.fail["enable"] = ("enable start failed: boom", 500)
    with pytest.raises(ManagerError) as info:
        pm.enable(PID)
    assert str(info.value) == "enable start failed: boom"
    lines = raw_call(fake.socket_path, {"id": 4, "op": "enable", "plugin_id": PID})
    assert lines == [{"id": 4, "ok": False, "error": "enable start failed: boom", "code": 500}]


def test_install_failure_after_processing_is_sanitised(pm, fake, wheels):
    fake.fail["install"] = ("install failed: pip install failed (1): ...", 500)
    with pytest.raises(ManagerError) as info:
        pm.install(make_wheel(wheels, PID, "1.0.0"))
    assert str(info.value) == "plugin manager: install failed (see openHop's plugin logs)"


def test_concurrent_op_on_same_plugin_is_409(pm, fake, wheels):
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    pm.enable(PID)
    # Hold the per-plugin operation with a slow restart, then race an enable.
    entered, release = threading.Event(), threading.Event()
    fake.on_restart = lambda pid: (entered.set(), release.wait(5))[0]
    t = threading.Thread(target=pm.restart, args=(PID,))
    t.start()
    assert entered.wait(5)
    with pytest.raises(ManagerError) as info:
        pm.enable(PID)
    assert str(info.value) == f"plugin operation already in progress: {PID}"
    release.set()
    t.join(5)


def test_second_install_while_one_runs_is_busy(pm, fake, wheels):
    fake.delay["install"] = 0.5
    t = threading.Thread(target=pm.install, args=(make_wheel(wheels, PID, "1.0.0"),))
    t.start()
    time.sleep(0.2)
    with pytest.raises(ManagerError) as info:
        pm.install(make_wheel(wheels, "b.two", "1.0.0"))
    assert str(info.value) == "plugin download/install busy; retry later"
    t.join(5)


def test_unknown_op_and_bad_requests(fake):
    assert raw_call(fake.socket_path, {"id": 1, "op": "nope"}) == \
        [{"id": 1, "ok": False, "error": "unknown op: 'nope'", "code": 400}]
    assert raw_call(fake.socket_path, {"id": 1, "op": "status"}) == \
        [{"id": 1, "ok": False, "error": "plugin_id is required", "code": 400}]
    assert raw_call(fake.socket_path, [1]) == \
        [{"id": None, "ok": False, "error": "request must be a JSON object", "code": 400}]


def test_lifecycle_ops_outlive_the_default_timeout(pm, fake, wheels, monkeypatch):
    monkeypatch.setattr(manager, "IPC_TIMEOUT_S", 0.2)
    monkeypatch.setattr(manager, "IPC_LIFECYCLE_TIMEOUT_S", 2.0)
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    for op in ("enable", "restart", "uninstall"):
        fake.delay[op] = 0.5
    assert pm.enable(PID)["state"] == "RUNNING"
    assert pm.restart(PID)["state"] == "RUNNING"
    assert pm.uninstall(PID)["uninstalled"] is True
    fake.delay["list"] = 0.5
    with pytest.raises(ManagerError, match="did not answer in time"):
        pm.list()


def test_install_waits_past_the_default_timeout_once_processing(pm, fake, wheels,
                                                               monkeypatch):
    monkeypatch.setattr(manager, "IPC_TIMEOUT_S", 0.2)
    monkeypatch.setattr(manager, "IPC_INSTALL_TIMEOUT_S", 2.0)
    fake.delay["install"] = 0.5
    assert pm.install(make_wheel(wheels, PID, "1.0.0"))["version"] == "1.0.0"


def test_long_state_dir_uses_openhops_socket_fallback(short_dir, wheels, monkeypatch):
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    state = short_dir / ("s" * 90)
    with FakeOpenHop(state) as fake:
        assert fake.socket_path.name.startswith("openhop-plugin-")
        fake.install(make_wheel(wheels, PID, "1.0.0"))
        sock = manager_socket(fake.data_dir(PID))
        assert sock == fake.socket_path
        assert [r["id"] for r in PluginManager(sock).list()] == [PID]


def test_short_state_dir_socket(fake, wheels, monkeypatch):
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    fake.install(make_wheel(wheels, PID, "1.0.0"))
    assert manager_socket(fake.data_dir(PID)) == fake.state_dir / "plugin-manager.sock"
    assert fake.socket_path == fake.state_dir / "plugin-manager.sock"
