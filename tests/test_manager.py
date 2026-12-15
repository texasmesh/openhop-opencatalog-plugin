import json
import shutil
import socket
import tempfile
import threading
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


def test_each_op_sends_the_right_request(short_dir):
    sock = short_dir / "pm.sock"
    seen, t = serve(sock, [lines(ok([{"id": "a"}]))] + [lines(ok({"state": "x"}))] * 6)
    pm = PluginManager(sock)
    assert pm.list() == [{"id": "a"}]
    assert pm.status("p.a") == {"state": "x"}
    pm.install(Path("/tmp/x.whl"))
    pm.enable("p.a")
    pm.disable("p.a")
    pm.restart("p.a")
    pm.uninstall("p.a", delete_data=True)
    t.join(2)
    ids = [r.pop("id") for r in seen]
    assert len(set(ids)) == len(ids)
    assert seen == [
        {"op": "list"},
        {"op": "status", "plugin_id": "p.a"},
        {"op": "install", "wheel_path": "/tmp/x.whl", "completion_protocol": 1},
        {"op": "enable", "plugin_id": "p.a"},
        {"op": "disable", "plugin_id": "p.a"},
        {"op": "restart", "plugin_id": "p.a"},
        {"op": "uninstall", "plugin_id": "p.a", "delete_data": True},
    ]


def test_uninstall_defaults_to_keeping_data(short_dir):
    sock = short_dir / "pm.sock"
    seen, t = serve(sock, [lines(ok({}))])
    PluginManager(sock).uninstall("p.a")
    t.join(2)
    assert seen[0]["delete_data"] is False


def test_processing_lines_then_final(short_dir):
    sock = short_dir / "pm.sock"
    proc = lambda r: {"id": r["id"], "ok": True, "processing": True}  # noqa: E731
    seen, t = serve(sock, [lines(proc, proc, ok({"version": "2"}))])
    assert PluginManager(sock).install(Path("/x.whl")) == {"version": "2"}
    t.join(2)
    assert seen[0]["completion_protocol"] == 1


def test_response_split_across_chunks(short_dir):
    sock = short_dir / "pm.sock"

    def handler(req, conn):
        data = (json.dumps({"id": req["id"], "ok": True, "result": [{"id": "a"}]}) + "\n").encode()
        for i in range(0, len(data), 5):
            conn.sendall(data[i:i + 5])

    serve(sock, [handler])
    assert PluginManager(sock).list() == [{"id": "a"}]


def test_server_error_message(short_dir):
    sock = short_dir / "pm.sock"
    serve(sock, [lines(lambda r: {"id": r["id"], "ok": False, "error": "no such plugin"})])
    with pytest.raises(ManagerError, match="no such plugin"):
        PluginManager(sock).enable("p.a")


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


def test_list_unwraps_openhop_plugins_object(short_dir):
    # openHop's real answer (repeater/plugins/ipc.py _op_list): {"plugins": [...]}
    sock = short_dir / "pm.sock"
    rows = [{"id": "openhop.openbot", "version": "2.1.0", "state": "RUNNING"}]
    serve(sock, [lines(ok({"plugins": rows}))])
    assert PluginManager(sock).list() == rows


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


def test_manager_socket_derived(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENHOP_PLUGIN_SOCKET", raising=False)
    data = tmp_path / "plugins" / "openhop.opencatalog" / "data"
    data.mkdir(parents=True)
    assert manager_socket(data) == tmp_path.resolve() / "plugin-manager.sock"
