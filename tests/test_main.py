"""The real entry point: SIGTERM exits promptly even while a manager call hangs."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from opencatalog.constants import PLUGIN_ID

ROOT = Path(__file__).resolve().parents[1]


class HangingManager:
    """A plugin-manager socket whose `list` never answers."""

    def __init__(self, path: Path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        self.sock.listen(8)
        self.list_seen = threading.Event()
        self.conns: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        buf = b""
        with __import__("contextlib").suppress(OSError):
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            req = json.loads(buf.split(b"\n", 1)[0])
            if req.get("op") == "list":
                self.list_seen.set()
                return          # keep the connection open, never answer
            conn.sendall(json.dumps({"id": req.get("id"), "ok": True, "result": {}}).encode()
                         + b"\n")

    def close(self) -> None:
        self.sock.close()
        for c in self.conns:
            c.close()


def _command() -> list[str]:
    script = Path(sys.executable).parent / "openhop-opencatalog"
    if script.exists():
        return [str(script)]
    return [sys.executable, "-m", "opencatalog.main"]


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs AF_UNIX")
def test_sigterm_exits_fast_with_a_blocked_worker(tmp_path):
    data = tmp_path / "plugins" / PLUGIN_ID / "data"
    data.mkdir(parents=True)
    # Nothing to fetch from the network: a refused local HTTPS URL.
    (data / "config.json").write_text(json.dumps(
        {"catalogue_url": "https://127.0.0.1:9/catalogue.json"}))
    sockdir = Path(tempfile.mkdtemp(prefix="oc-", dir="/tmp"))   # AF_UNIX path length
    manager = HangingManager(sockdir / "pm.sock")
    env = dict(os.environ, OPENHOP_PLUGIN_DATA=str(data),
               OPENHOP_PLUGIN_SOCKET=str(sockdir / "pm.sock"))
    proc = subprocess.Popen(_command(), env=env, cwd=str(ROOT),
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        assert manager.list_seen.wait(10), "the service never called list"
        runtime = data / "runtime.json"
        deadline = time.monotonic() + 10
        while not runtime.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runtime.exists(), "no heartbeat while list hangs"
        before = runtime.stat().st_mtime_ns
        time.sleep(0.05)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=5)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"took {elapsed:.2f}s to exit"
        assert code == 0, proc.stderr.read().decode(errors="replace")
        assert runtime.stat().st_mtime_ns > before          # flushed on the way out
        rt = json.loads(runtime.read_text())
        assert rt["self"]["id"] == PLUGIN_ID
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stderr:
            proc.stderr.close()
        manager.close()
        shutil.rmtree(sockdir, ignore_errors=True)
