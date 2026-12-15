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


@pytest.fixture
def short_dir():
    d = Path(tempfile.mkdtemp(dir="/tmp"))  # AF_UNIX paths are short on macOS
    yield d
    shutil.rmtree(d, ignore_errors=True)


def serve(sock_path, handlers):
    """One-shot fake plugin-manager: each handler takes (req, conn) and replies."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(4)
    seen = []

    def run():
        for handler in handlers:
            conn, _ = srv.accept()
            buf = b""
            while not buf.endswith(b"\n"):
                buf += conn.recv(4096)
            req = json.loads(buf)
            seen.append(req)
            handler(req, conn)
            conn.close()
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return seen, t


def lines(*items):
    def handler(req, conn):
        for item in items:
            item = item(req) if callable(item) else item
            conn.sendall((json.dumps(item) + "\n").encode())
    return handler


def ok(result):
    return lambda r: {"id": r["id"], "ok": True, "result": result}





def test_response_split_across_chunks(short_dir):
    sock = short_dir / "pm.sock"

    def handler(req, conn):
        data = (json.dumps({"id": req["id"], "ok": True, "result": [{"id": "a"}]}) + "\n").encode()
        for i in range(0, len(data), 5):
            conn.sendall(data[i:i + 5])

    serve(sock, [handler])
    assert PluginManager(sock).list() == [{"id": "a"}]



@pytest.mark.parametrize("error", [
    "install failed: pip install failed (exit 1)",
    "Install failed",
    "pip install failed: Could not find a version",
    "wheel not found: /home/pi/.local/state/openhop/plugins/x.whl",
    "bad path C:\\Users\\pi\\x.whl",
    "first line\nTraceback (most recent call last):",
    "first line\r\nsecond",
])
def test_server_error_with_paths_or_pip_output_is_replaced(short_dir, error):
    """O1: paths, multi-line output and pip failures never reach runtime.json."""
    sock = short_dir / "pm.sock"
    serve(sock, [lines(lambda r: {"id": r["id"], "ok": False, "error": error})])
    with pytest.raises(ManagerError) as info:
        PluginManager(sock).install(Path("/tmp/x.whl"))
    assert str(info.value) == "plugin manager: install failed (see openHop's plugin logs)"


def test_server_error_long_one_liner_is_capped(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lines(lambda r: {"id": r["id"], "ok": False, "error": "x" * 1000})])
    with pytest.raises(ManagerError) as info:
        PluginManager(sock).enable("p.a")
    assert str(info.value) == "x" * manager._MAX_ERROR_CHARS


def test_missing_socket(short_dir):
    pm = PluginManager(short_dir / "none.sock")
    assert not pm.available()
    with pytest.raises(ManagerError, match="not reachable") as info:
        pm.list()
    assert str(info.value) == \
        "openHop's plugin manager is not reachable (No such file or directory)"
    assert str(short_dir) not in str(info.value) and "/" not in str(info.value)


def test_connection_refused(short_dir):
    sock = short_dir / "pm.sock"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(str(sock))  # bound, never listening
    try:
        pm = PluginManager(sock)
        assert pm.available()
        with pytest.raises(ManagerError, match="not reachable") as info:
            pm.list()
        assert "/" not in str(info.value)
    finally:
        s.close()


def test_closed_mid_response(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lambda req, conn: conn.sendall(b'{"id": 1, "ok": tr')])
    with pytest.raises(ManagerError, match="closed"):
        PluginManager(sock).list()


def test_garbage_answer(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lambda req, conn: conn.sendall(b"not json\n")])
    with pytest.raises(ManagerError, match="unreadable"):
        PluginManager(sock).list()


def test_non_list_result(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lines(ok({"a": 1}))])
    with pytest.raises(ManagerError):
        PluginManager(sock).list()



def test_list_rejects_plugins_that_is_not_a_list(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lines(ok({"plugins": {"x": 1}}))])
    with pytest.raises(ManagerError):
        PluginManager(sock).list()


def test_oversize_response(short_dir, monkeypatch):
    monkeypatch.setattr(manager, "MAX_RESPONSE_BYTES", 1024)
    sock = short_dir / "pm.sock"

    def handler(req, conn):
        try:
            conn.sendall(b"x" * 100000)  # no newline
        except OSError:
            pass

    serve(sock, [handler])
    with pytest.raises(ManagerError, match="too large"):
        PluginManager(sock).list()


def test_manager_socket_env(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENHOP_PLUGIN_SOCKET", "/run/x.sock")
    assert manager_socket(tmp_path) == Path("/run/x.sock")
    long_data = tmp_path / ("x" * 100) / "plugins" / "p.a" / "data"
    assert manager_socket(long_data) == Path("/run/x.sock")  # the override wins


def test_manager_socket_derived(monkeypatch, short_dir):
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    data = short_dir / "plugins" / "openhop.opencatalog" / "data"
    data.mkdir(parents=True)
    assert manager_socket(data) == short_dir.resolve() / "plugin-manager.sock"


def _state_with_socket_len(base, length):
    """A state dir whose <state>/plugin-manager.sock is exactly `length` chars."""
    base = base.resolve()
    pad = length - len(str(base / "s" / "plugin-manager.sock")) + 1
    state = base / ("s" * pad)
    assert len(str(state / "plugin-manager.sock")) == length
    return state


@pytest.mark.parametrize("length", [92, 93, 140])
def test_manager_socket_long_path_fallback(monkeypatch, short_dir, length):
    """openHop storage.py resolve_plugin_socket_path: >92 chars → tempdir + sha256[:16]."""
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    state = _state_with_socket_len(short_dir, length)
    data = state / "plugins" / "p.a" / "data"
    data.mkdir(parents=True)
    candidate = state / "plugin-manager.sock"
    if length <= 92:
        assert manager_socket(data) == candidate
    else:
        digest = hashlib.sha256(candidate.as_posix().encode()).hexdigest()[:16]
        assert manager_socket(data) == \
            Path(tempfile.gettempdir()) / f"openhop-plugin-{digest}.sock"


@pytest.mark.parametrize("op,expected", [
    ("enable", 450.0), ("restart", 450.0), ("uninstall", 450.0),
    ("list", 30.0), ("status", 30.0), ("disable", 30.0), ("install", 30.0),
])
def test_op_timeout(op, expected):
    assert manager.op_timeout(op) == expected


def test_install_timeout_unchanged():
    assert manager.IPC_INSTALL_TIMEOUT_S == 900.0


@pytest.mark.parametrize("op,answers", [("enable", True), ("status", False)])
def test_per_op_timeout_applies(short_dir, monkeypatch, op, answers):
    monkeypatch.setattr(manager, "IPC_TIMEOUT_S", 0.2)
    monkeypatch.setattr(manager, "IPC_LIFECYCLE_TIMEOUT_S", 2.0)
    sock = short_dir / "pm.sock"

    def slow(req, conn):
        time.sleep(0.5)
        try:
            conn.sendall((json.dumps(ok({})(req)) + "\n").encode())
        except OSError:
            pass

    serve(sock, [slow])
    pm = PluginManager(sock)
    if answers:
        assert getattr(pm, op)("p.a") == {}
    else:
        with pytest.raises(ManagerError, match="did not answer in time"):
            getattr(pm, op)("p.a")


@pytest.mark.parametrize("error", ["plugin download/install busy; retry later",
                                   "plugin IPC busy; retry later"])
def test_openhop_busy_errors_pass_through(short_dir, error):
    sock = short_dir / "pm.sock"
    serve(sock, [lines(lambda r: {"id": r["id"], "ok": False, "error": error, "code": 503})])
    with pytest.raises(ManagerError) as info:
        PluginManager(sock).install(Path("/tmp/x.whl"))
    assert str(info.value) == error
