"""A faithful fake of openHop's plugin manager (openHop 1.1.5, origin/main 633bced).

A real AF_UNIX server in a thread over a temp state dir with openHop's on-disk layout.
Plugin processes are simulated (no subprocess), everything else follows the source.
Stdlib only. Every behaviour below mirrors repeater/plugins/<file>:<line>:

Transport (ipc.py)
- one newline-terminated JSON request per connection, answered with
  ``{"id", "ok": true, "result"}`` or ``{"id", "ok": false, "error", "code"}``  ipc.py:227-279
- compact JSON, "\\n"-terminated                                     ipc.py:97-99
- request line capped at 8 MiB; an oversize/incomplete line closes the
  connection without an answer                                       ipc.py:25, 65-94, 216-222
- not an object → 400 "request must be a JSON object"; unknown op →
  400 "unknown op: 'x'"; unparseable JSON → 500 with the json error text,
  id null                                                            ipc.py:233-240, 274-279
- 16 concurrent connections; the 17th gets (no id)
  ``{"ok": false, "error": "plugin IPC busy; retry later", "code": 503}``  ipc.py:22, 199-210
- one slow op (install) at a time: 503 "plugin download/install busy; retry later"
                                                                     ipc.py:23, 241-243
- install: 400 "wheel_path is required"; the wheel is staged (copied) first, only
  then, with completion_protocol 1, ``{"id", "ok": true, "processing": true}`` is sent
                                                                     ipc.py:245-252
- an OSError while handling (e.g. the wheel path does not exist) closes the connection
  without any answer                                                 ipc.py:271-273, manager.py:203
- plugin_id missing → 400 "plugin_id is required"                    ipc.py:287-294
- list → ``{"plugins": [status_dict, ...]}`` (NOT a bare list)       ipc.py:284-285
- uninstall's delete_data defaults to false                          ipc.py:328-330
- socket path: ``<state>/plugin-manager.sock``, or when that is longer than 92 chars,
  ``<tempfile.gettempdir()>/openhop-plugin-<sha256(path)[:16]>.sock``  storage.py:372-394,
                                                                     ipc.py:26-38
- stale socket unlinked, chmod 0660, listen(16)                      ipc.py:138-159

Lifecycle (manager.py)
- stage_upload: regular file only (400), 100 MiB cap (413)           manager.py:189-219
- status / every op on an unknown id → 404 "plugin not found: <id>"  manager.py:257-261, 280-282
- install: manifest errors → 400 with the manifest message; a concurrent op on
  the same id → 409 "plugin operation already in progress: <id>"; install failure
  → 500 "install failed: <exc>"; returns status_dict                  manager.py:144-159, 263-276
- enable: enabled=true in state.json, start → status; start failure →
  500 "enable start failed: <exc>"; UI-only → STOPPED                manager.py:278-294
- disable: stop (errors ignored), enabled=false, DISABLED            manager.py:296-309
- restart: disabled → 409 "plugin is disabled; enable it before restarting: <id>";
  failure → 500 "restart failed: <exc>"                              manager.py:337-350
- uninstall: stop, remove releases/, current, state.json; delete_data also removes
  data/ and logs/ and the plugin dir; result
  ``{"id", "uninstalled": true, "data_deleted": bool}``   manager.py:458-475, storage.py:241-269

Runtime and storage (runtime.py, storage.py)
- layout ``<root>/<id>/{releases/<ver>/, current -> releases/<ver>, data/, logs/,
  state.json}``, root = ``<state>/plugins``         storage.py:27-70, 188-195, 354-369
- current is a relative symlink, replaced atomically                 storage.py:197-209
- state.json ``{"id","version","enabled"[,"source","repository"]}``, indent 2,
  sorted keys; source/repository kept across writes                 storage.py:169-186, 335-351
- list = dirs with a state.json, sorted         storage.py:147-154, manager.py:248-255
- install_wheel: release dir, manifest copy, the wheel copied into the release (older
  *.whl there removed), venv reused if venv/bin/python exists, pip --upgrade (a wheel of
  the version already installed is skipped by pip, so a same-version reinstall keeps the
  old code), config seeded from manifest defaults, current + state.json updated with the
  enabled flag preserved; a running process is NOT touched
                                                   runtime.py:88-145, 288-331, 517-543
- status_dict fields and uppercase states                            runtime.py:35-41, 824-852
- get_state: disabled → DISABLED (unless STARTING/STOPPING); live process → RUNNING;
  else the last runtime state, default STOPPED                        runtime.py:549-562
- start: needs enabled; already running → no-op; UI-only → STOPPED    runtime.py:564-638
- stop/restart: SIGTERM to the process group, SIGKILL after 5 s;
  restart = stop + start                                             runtime.py:25, 657-719

Simulated: a plugin "process" is a FakeProcess holding the code marker (sha256 of the
wheel pip installed into the venv) it was started with. Not mirrored: catalogue ops,
logs/config/ui ops, the crash supervisor, Python-minor venv rebuilds, config.default.json.

Test hooks: ``on_restart(plugin_id)`` and ``on_stop(plugin_id)`` (return DROP to close the
connection without answering, as when restart kills the caller); ``delay[op] = seconds``;
``fail[op] = (message, code)``; ``requests`` records every request received.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Optional

MANIFEST_FILENAME = "openhop-plugin.json"
MAX_CONNECTIONS = 16
SLOW_OPS = frozenset({"install", "catalogue_install", "update", "catalogue", "check_update"})
MAX_LINE_BYTES = 8 * 1024 * 1024
MAX_WHEEL_BYTES = 100 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0
STOP_TIMEOUT_SECONDS = 5.0

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:[-+][0-9A-Za-z.-]+)?$")

DISABLED, STOPPED, STARTING, RUNNING, STOPPING, FAILED = (
    "DISABLED", "STOPPED", "STARTING", "RUNNING", "STOPPING", "FAILED")

DROP = object()  # a hook's return value: close the connection without answering


class FakeError(Exception):
    """PluginManagerError / PluginIPCError: answered as {"ok": false, "error", "code"}."""

    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


class _Drop(Exception):
    pass


class FakeProcess:
    """A simulated plugin process: what it was started from."""

    def __init__(self, pid: int, version: str, code: Optional[str]):
        self.pid = pid
        self.version = version
        self.code = code
        self.alive = True
        self.signals: list[str] = []


def socket_path_for(state_dir: Path | str) -> Path:
    """storage.py:390-394: <state>/plugin-manager.sock, or the /tmp fallback past 92 chars."""
    candidate = Path(state_dir).expanduser().resolve() / "plugin-manager.sock"
    if len(str(candidate)) <= 92:
        return candidate
    digest = hashlib.sha256(candidate.as_posix().encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"openhop-plugin-{digest}.sock"


def make_wheel(directory: Path | str, plugin_id: str, version: str, *,
               name: Optional[str] = None, dist: Optional[str] = None,
               runtime: bool = True, ui: bool = True, payload: str = "",
               manifest: Optional[dict[str, Any]] = None) -> Path:
    """A minimal wheel with openhop-plugin.json where setuptools data-files put it.

    ``payload`` changes the bytes (and so the sha256) without changing the version.
    """
    dist = dist or plugin_id.replace(".", "_").replace("-", "_")
    if manifest is None:
        manifest = {"schema": 1, "id": plugin_id, "name": name or plugin_id, "version": version}
        if runtime:
            manifest["runtime"] = {"type": "python", "entrypoint": dist.replace("_", "-")}
        if ui:
            manifest["ui"] = {"type": "application", "entry": "ui/index.html"}
    path = Path(directory) / f"{dist}-{version}-py3-none-any.whl"
    member = f"{dist}-{version}.data/data/share/openhop/plugins/{plugin_id}/{MANIFEST_FILENAME}"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, json.dumps(manifest))
        zf.writestr(f"{dist}/__init__.py", "PAYLOAD = %r\n" % payload)
        zf.writestr(f"{dist}-{version}.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: %s\nVersion: %s\n" % (dist, version))
    return path


class FakeOpenHop:
    """openHop's plugin manager (ipc.py + manager.py + runtime.py + storage.py), faked."""

    def __init__(self, state_dir: Path | str):
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.root = self.state_dir / "plugins"  # storage.py:369
        self.socket_path = socket_path_for(self.state_dir)
        self.requests: list[dict[str, Any]] = []
        self.delay: dict[str, float] = {}
        self.fail: dict[str, tuple[str, int]] = {}
        self.on_restart: Optional[Callable[[str], Any]] = None
        self.on_stop: Optional[Callable[[str], Any]] = None
        self.processes: dict[str, FakeProcess] = {}  # runtime._handles
        self._runtime_state: dict[str, str] = {}
        self._operations: dict[str, tuple[int, int]] = {}
        self._lock = threading.RLock()
        self._pids = itertools.count(41000)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._slow_slot = threading.BoundedSemaphore(1)
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "list": self._op_list,
            "status": lambda r: self.status(self._require_id(r)),
            "install": None,  # handled inline, like ipc.py:245-252
            "enable": lambda r: self.enable(self._require_id(r)),
            "disable": lambda r: self.disable(self._require_id(r)),
            "restart": lambda r: self.restart(self._require_id(r)),
            "uninstall": lambda r: self.uninstall(
                self._require_id(r), delete_data=bool(r.get("delete_data", False))),
            "ping": lambda r: {"pong": True},
        }

    # ------------------------------------------------------------------ paths

    def plugin_dir(self, plugin_id: str) -> Path:
        return self.root / plugin_id

    def data_dir(self, plugin_id: str) -> Path:
        """What openHop puts in the plugin's OPENHOP_PLUGIN_DATA (runtime.py:604)."""
        return self.plugin_dir(plugin_id) / "data"

    def release_dir(self, plugin_id: str, version: str) -> Path:
        return self.plugin_dir(plugin_id) / "releases" / version

    def venv_code(self, plugin_id: str, version: str) -> Optional[str]:
        """The code pip installed in releases/<version>/venv (sha256 of that wheel)."""
        marker = self.release_dir(plugin_id, version) / "venv" / "code"
        return marker.read_text() if marker.is_file() else None

    # ------------------------------------------------------------------ server

    def start(self) -> "FakeOpenHop":
        self.root.mkdir(parents=True, exist_ok=True)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o660)
        self._sock.listen(16)
        self._sock.settimeout(0.05)  # openHop polls every 1.0 s; shorter so tests stop fast
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="fake-openhop",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        if self.socket_path.exists():
            self.socket_path.unlink()

    def __enter__(self) -> "FakeOpenHop":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    def _serve_loop(self) -> None:
        sock = self._sock
        assert sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except (socket.timeout, OSError):
                continue
            conn.setblocking(True)
            if not self._slots.acquire(blocking=False):
                try:
                    conn.settimeout(0.1)
                    _send(conn, {"ok": False, "error": "plugin IPC busy; retry later",
                                 "code": 503})
                except OSError:
                    pass
                finally:
                    conn.close()
                continue
            threading.Thread(target=self._worker, args=(conn,), daemon=True).start()

    def _worker(self, conn: socket.socket) -> None:
        try:
            self._handle(conn)
        except Exception:
            pass  # ipc.py:219-220: logged at debug, connection closed
        finally:
            conn.close()
            self._slots.release()

    def _handle(self, conn: socket.socket) -> None:
        conn.settimeout(DEFAULT_TIMEOUT)
        raw = _read_line(conn)
        if not raw:
            return
        req_id: Any = None
        try:
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise FakeError("request must be a JSON object", 400)
            self.requests.append(request)
            req_id = request.get("id")
            op = request.get("op")
            if not isinstance(op, str) or op not in self._handlers:
                raise FakeError(f"unknown op: {op!r}", 400)
            slow = op in SLOW_OPS
            if slow and not self._slow_slot.acquire(blocking=False):
                raise FakeError("plugin download/install busy; retry later", 503)
            try:
                if op == "install":
                    wheel_path = request.get("wheel_path")
                    if not isinstance(wheel_path, str) or not wheel_path.strip():
                        raise FakeError("wheel_path is required", 400)
                    with self._stage_upload(wheel_path.strip()) as staged:
                        if request.get("completion_protocol") == 1:
                            _send(conn, {"id": req_id, "ok": True, "processing": True})
                        self._injected(op)
                        result = self.install(staged)
                else:
                    self._injected(op)
                    result = self._handlers[op](request)
                _send(conn, {"id": req_id, "ok": True, "result": result})
            finally:
                if slow:
                    self._slow_slot.release()
        except FakeError as exc:
            _send(conn, {"id": req_id, "ok": False, "error": str(exc), "code": int(exc.code)})
        except (_Drop, OSError):
            raise
        except Exception as exc:
            _send(conn, {"id": req_id, "ok": False, "error": str(exc), "code": 500})

    def _injected(self, op: str) -> None:
        if self.delay.get(op):
            time.sleep(self.delay[op])
        if op in self.fail:
            message, code = self.fail[op]
            raise FakeError(message, code)

    def _op_list(self, request: dict[str, Any]) -> dict[str, Any]:
        return {"plugins": self.list_plugins()}

    @staticmethod
    def _require_id(request: dict[str, Any]) -> str:
        plugin_id = request.get("plugin_id") or request.get("id_name")
        if plugin_id is None:
            plugin_id = request.get("plugin")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise FakeError("plugin_id is required", 400)
        return plugin_id.strip()

    @contextmanager
    def _stage_upload(self, wheel_path: str):
        root = self.root / ".ipc-staging"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="install-", dir=root) as directory:
            source = Path(wheel_path)
            staged = Path(directory) / source.name
            fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK)  # missing → OSError → no answer
            with os.fdopen(fd, "rb") as incoming:
                metadata = os.fstat(incoming.fileno())
                if not stat.S_ISREG(metadata.st_mode):
                    raise FakeError("wheel must be a regular file", 400)
                if metadata.st_size > MAX_WHEEL_BYTES:
                    raise FakeError("wheel exceeds 100 MiB limit", 413)
                with staged.open("wb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing)
            yield staged

    # ------------------------------------------------------------------ manager.py

    @contextmanager
    def _operation(self, plugin_id: str):
        owner = threading.get_ident()
        with self._lock:
            active = self._operations.get(plugin_id)
            if active and active[0] != owner:
                raise FakeError(f"plugin operation already in progress: {plugin_id}", 409)
            self._operations[plugin_id] = (owner, active[1] + 1 if active else 1)
        try:
            yield
        finally:
            with self._lock:
                depth = self._operations[plugin_id][1]
                if depth == 1:
                    del self._operations[plugin_id]
                else:
                    self._operations[plugin_id] = (owner, depth - 1)

    def list_plugins(self) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        return [self.status_dict(c.name) for c in sorted(self.root.iterdir())
                if c.is_dir() and (c / "state.json").is_file()]

    def status(self, plugin_id: str) -> dict[str, Any]:
        if self.read_state(plugin_id) is None:
            raise FakeError(f"plugin not found: {plugin_id}", 404)
        return self.status_dict(plugin_id)

    def install(self, wheel_path: Path | str) -> dict[str, Any]:
        """manager.py:263-276. Also usable directly to seed a plugin "from another source"."""
        manifest = _load_manifest_from_wheel(Path(wheel_path))
        with self._operation(manifest["id"]):
            try:
                self._install_wheel(Path(wheel_path), manifest)
            except Exception as exc:
                raise FakeError(f"install failed: {exc}", 500) from exc
        return self.status(manifest["id"])

    def enable(self, plugin_id: str) -> dict[str, Any]:
        with self._operation(plugin_id):
            state = self._need_state(plugin_id)
            self.write_state(plugin_id, {**state, "enabled": True})
            manifest = self._manifest(plugin_id)
            if manifest and manifest.get("runtime") is not None:
                try:
                    self._start(plugin_id)
                except Exception as exc:
                    raise FakeError(f"enable start failed: {exc}", 500) from exc
            else:
                self._runtime_state[plugin_id] = STOPPED
            return self.status(plugin_id)

    def disable(self, plugin_id: str) -> dict[str, Any]:
        with self._operation(plugin_id):
            state = self._need_state(plugin_id)
            try:
                self._stop_process(plugin_id, mark_disabled=True)
            except _Drop:
                raise
            except Exception:
                pass
            self.write_state(plugin_id, {**state, "enabled": False})
            self._runtime_state[plugin_id] = DISABLED
            return self.status(plugin_id)

    def restart(self, plugin_id: str) -> dict[str, Any]:
        with self._operation(plugin_id):
            state = self._need_state(plugin_id)
            if not state.get("enabled", False):
                raise FakeError(
                    f"plugin is disabled; enable it before restarting: {plugin_id}", 409)
            if self.on_restart is not None and self.on_restart(plugin_id) is DROP:
                raise _Drop()
            try:
                self._stop_process(plugin_id)
                self._start(plugin_id)
            except _Drop:
                raise
            except Exception as exc:
                raise FakeError(f"restart failed: {exc}", 500) from exc
            return self.status(plugin_id)

    def uninstall(self, plugin_id: str, *, delete_data: bool = False) -> dict[str, Any]:
        with self._operation(plugin_id):
            self._need_state(plugin_id)
            try:
                self._stop_process(plugin_id, mark_disabled=True)
            except _Drop:
                raise
            except Exception:
                pass
            self._remove_release_code(plugin_id, keep_data=not delete_data)
            self._runtime_state.pop(plugin_id, None)
            return {"id": plugin_id, "uninstalled": True, "data_deleted": bool(delete_data)}

    def _need_state(self, plugin_id: str) -> dict[str, Any]:
        state = self.read_state(plugin_id)
        if state is None:
            raise FakeError(f"plugin not found: {plugin_id}", 404)
        return dict(state)

    # ------------------------------------------------------------------ runtime.py

    def _install_wheel(self, wheel_path: Path, manifest: dict[str, Any]) -> None:
        wheel_path = wheel_path.resolve()
        if not wheel_path.is_file():
            raise FileNotFoundError(f"wheel not found: {wheel_path}")
        if not wheel_path.name.endswith(".whl"):
            raise ValueError("install source must be a .whl file")
        plugin_id, version = manifest["id"], manifest["version"]
        pdir = self.plugin_dir(plugin_id)
        release = self.release_dir(plugin_id, version)
        for d in (release, pdir / "data", pdir / "logs"):
            d.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(release / MANIFEST_FILENAME, manifest)
        archived = release / wheel_path.name
        if archived.resolve() != wheel_path:
            for previous in release.glob("*.whl"):
                previous.unlink(missing_ok=True)
            shutil.copy2(wheel_path, archived)
        if manifest.get("runtime") is not None:
            venv = release / "venv"
            python = venv / "bin" / "python"
            if not python.is_file():  # _create_venv reuses a working venv
                python.parent.mkdir(parents=True, exist_ok=True)
                python.write_text("")
            # pip install --upgrade: the same version already installed is skipped.
            code = venv / "code"
            if not code.is_file():
                code.write_text(hashlib.sha256(archived.read_bytes()).hexdigest())
        defaults = (manifest.get("config") or {}).get("defaults")
        config = pdir / "data" / "config.json"
        if defaults and not config.is_file():
            _atomic_write_json(config, dict(defaults))
        prev = self.read_state(plugin_id) or {}
        enabled = bool(prev.get("enabled", False))
        self._set_current(plugin_id, version)
        self.write_state(plugin_id, {"version": version, "enabled": enabled})
        with self._lock:
            if plugin_id not in self._runtime_state:
                self._runtime_state[plugin_id] = STOPPED if enabled else DISABLED

    def _set_current(self, plugin_id: str, version: str) -> None:
        pdir = self.plugin_dir(plugin_id)
        tmp = pdir / f".current.tmp.{os.getpid()}"
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        tmp.symlink_to(Path("releases") / version)
        os.replace(tmp, pdir / "current")

    def _manifest(self, plugin_id: str) -> Optional[dict[str, Any]]:
        path = self.plugin_dir(plugin_id) / "current" / MANIFEST_FILENAME
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def get_state(self, plugin_id: str) -> str:
        with self._lock:
            persisted = self.read_state(plugin_id)
            if persisted is not None and not persisted.get("enabled", False):
                current = self._runtime_state.get(plugin_id)
                if current in (STOPPING, STARTING):
                    return current
                return DISABLED
            proc = self.processes.get(plugin_id)
            if proc is not None and proc.alive:
                return RUNNING
            return self._runtime_state.get(plugin_id, STOPPED)

    def _start(self, plugin_id: str) -> str:
        with self._lock:
            state = self.read_state(plugin_id)
            if state is None:
                raise KeyError(f"plugin not installed: {plugin_id}")
            if not state.get("enabled", False):
                raise RuntimeError(f"plugin is disabled: {plugin_id}")
            existing = self.processes.get(plugin_id)
            if existing is not None and existing.alive:
                self._runtime_state[plugin_id] = RUNNING
                return RUNNING
            manifest = self._manifest(plugin_id)
            if manifest is None:
                raise RuntimeError(f"manifest missing for {plugin_id}")
            if manifest.get("runtime") is None:
                self._runtime_state[plugin_id] = STOPPED
                return STOPPED
            version = str(state.get("version") or manifest["version"])
            self.processes[plugin_id] = FakeProcess(
                next(self._pids), version, self.venv_code(plugin_id, version))
            self._runtime_state[plugin_id] = RUNNING
            return RUNNING

    def _stop_process(self, plugin_id: str, *, mark_disabled: bool = False) -> str:
        with self._lock:
            proc = self.processes.get(plugin_id)
            done = DISABLED if mark_disabled else STOPPED
            self._runtime_state[plugin_id] = DISABLED if mark_disabled else STOPPING
            if proc is None:
                self._runtime_state[plugin_id] = done
                return done
        # SIGTERM to the group; SIGKILL after STOP_TIMEOUT_SECONDS (simulated as instant).
        proc.signals.append("SIGTERM")
        hook = self.on_stop(plugin_id) if self.on_stop is not None else None
        proc.signals.append("SIGKILL")
        proc.alive = False
        with self._lock:
            self.processes.pop(plugin_id, None)
            self._runtime_state[plugin_id] = done
        if hook is DROP:
            raise _Drop()
        return done

    def status_dict(self, plugin_id: str) -> dict[str, Any]:
        state = self.read_state(plugin_id)
        if state is None:
            raise KeyError(plugin_id)
        manifest = self._manifest(plugin_id)
        runtime_state = self.get_state(plugin_id)
        with self._lock:
            proc = self.processes.get(plugin_id)
            pid = proc.pid if proc is not None and proc.alive else None
        ui = (manifest or {}).get("ui")
        return {
            "id": plugin_id,
            "name": manifest["name"] if manifest else plugin_id,
            "version": state.get("version"),
            "enabled": bool(state.get("enabled", False)),
            "state": runtime_state,
            "pid": pid,
            "last_exit_code": None,
            "has_runtime": bool(manifest and manifest.get("runtime")),
            "has_ui": bool(manifest and ui),
            "ui_entry": ui["entry"] if ui else None,
            "data_dir": str(self.data_dir(plugin_id)),
            "description": (manifest or {}).get("description", ""),
            "source": state.get("source") or "local",
            "repository": state.get("repository") or None,
        }

    # ------------------------------------------------------------------ storage.py

    def read_state(self, plugin_id: str) -> Optional[dict[str, Any]]:
        path = self.plugin_dir(plugin_id) / "state.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_state(self, plugin_id: str, state: dict[str, Any]) -> None:
        prev = self.read_state(plugin_id) or {}
        payload: dict[str, Any] = {
            "id": plugin_id,
            "version": str(state.get("version", prev.get("version", ""))),
            "enabled": bool(state.get("enabled", prev.get("enabled", False))),
        }
        for key in ("source", "repository"):
            value = state.get(key, prev.get(key))
            if value is not None and str(value).strip():
                payload[key] = str(value).strip()
        _atomic_write_json(self.plugin_dir(plugin_id) / "state.json", payload)

    def _remove_release_code(self, plugin_id: str, keep_data: bool = True) -> None:
        pdir = self.plugin_dir(plugin_id)
        current = pdir / "current"
        if current.exists() or current.is_symlink():
            current.unlink()
        shutil.rmtree(pdir / "releases", ignore_errors=True)
        (pdir / "state.json").unlink(missing_ok=True)
        if not keep_data:
            shutil.rmtree(pdir / "data", ignore_errors=True)
            shutil.rmtree(pdir / "logs", ignore_errors=True)
            shutil.rmtree(pdir, ignore_errors=True)


# ---------------------------------------------------------------------- helpers

def _send(conn: socket.socket, payload: dict[str, Any]) -> None:
    conn.sendall((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))


def _read_line(conn: socket.socket) -> bytes:
    """ipc.py:65-94. Oversize or incomplete → exception (connection closed, no answer)."""
    buf = bytearray()
    deadline = time.monotonic() + (conn.gettimeout() or DEFAULT_TIMEOUT)
    while True:
        end = buf.find(b"\n")
        if end >= 0:
            if end > MAX_LINE_BYTES:
                raise FakeError("IPC message too large", 413)
            return bytes(buf[:end])
        if len(buf) > MAX_LINE_BYTES:
            raise FakeError("IPC message too large", 413)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("IPC response deadline exceeded")
        conn.settimeout(remaining)
        chunk = conn.recv(min(4096, MAX_LINE_BYTES + 1 - len(buf)))
        if not chunk:
            if buf:
                raise FakeError("incomplete IPC message", 502)
            return b""
        buf.extend(chunk)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def _load_manifest_from_wheel(wheel_path: Path) -> dict[str, Any]:
    """manifest.py:189-229, 269-298 (main checks; messages verbatim). Errors → 400."""
    if not wheel_path.is_file():
        raise FakeError(f"wheel not found: {wheel_path}", 400)
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            candidates = [n for n in zf.namelist()
                          if n.endswith(f"/{MANIFEST_FILENAME}") or n == MANIFEST_FILENAME]
            if not candidates:
                raise FakeError(f"wheel does not contain {MANIFEST_FILENAME}", 400)
            preferred = [c for c in candidates if "share/openhop/plugins/" in c]
            raw = zf.read(preferred[0] if preferred else candidates[0])
    except zipfile.BadZipFile as exc:
        raise FakeError(f"invalid wheel archive: {exc}", 400) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FakeError(f"invalid manifest JSON in wheel: {exc}", 400) from exc
    if not isinstance(data, dict):
        raise FakeError("manifest must be a JSON object", 400)
    if data.get("schema") != 1:
        raise FakeError(f"unsupported manifest schema {data.get('schema')!r}; expected 1", 400)
    pid = data.get("id")
    if not isinstance(pid, str) or not pid.strip():
        raise FakeError("id is required", 400)
    pid = pid.strip()
    if ".." in pid or "/" in pid or "\\" in pid:
        raise FakeError("id must not contain path separators or '..'", 400)
    if not PLUGIN_ID_RE.match(pid):
        raise FakeError(
            "id must match ^[a-z0-9][a-z0-9._-]*$ (lowercase letters, digits, . _ -)", 400)
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        raise FakeError("name is required", 400)
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise FakeError("version is required", 400)
    if not VERSION_RE.match(version.strip()):
        raise FakeError("version must look like a semantic version (e.g. 1.2.3)", 400)
    if data.get("runtime") is None and data.get("ui") is None:
        raise FakeError("manifest must declare runtime and/or ui", 400)
    out: dict[str, Any] = {"schema": 1, "id": pid, "name": name.strip(),
                           "version": version.strip()}
    if (data.get("description") or "").strip():
        out["description"] = data["description"].strip()
    for key in ("runtime", "ui", "config"):
        if data.get(key) is not None:
            out[key] = data[key]
    return out
