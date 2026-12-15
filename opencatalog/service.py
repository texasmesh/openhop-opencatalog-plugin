"""The openCatalog service: config/_cmd polling, jobs, runtime.json. See docs/DESIGN.md."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from packaging.version import InvalidVersion, Version

from . import __version__, catalogue, net, wheel
from .catalogue import CatalogueClient
from .constants import (
    BACKOFF_START_S,
    CACHE_TTL_S,
    CMD_ID_RE,
    CMD_MAX_AGE_S,
    CMD_MAX_FUTURE_S,
    CONFIG_POLL_S,
    ID_RE,
    MAILBOX_PROCESSED_KEPT,
    MAILBOX_RESULTS_KEPT,
    MIN_FORCED_REFRESH_S,
    PLUGIN_ID,
    REFRESH_HOURS_MAX,
    REFRESH_HOURS_MIN,
    RUNTIME_HEARTBEAT_S,
    SELF_REPOSITORY,
)
from .errors import CatalogueError, ManagerError, OpenCatalogError, WheelError
from .manager import PluginManager, manager_socket

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_HOURS = 6
MAX_CMD_ID_LEN = 64       # longer ids are not recorded (they can't match CMD_ID_RE anyway)
MAX_PLUGIN_ID_LEN = 128
MAX_ERROR_LEN = 300
JOB_ACTIONS = ("install", "update")

# M1: the args each action accepts, as key -> (type, required). Anything else is an error.
_ARGS: dict[str, dict[str, tuple[type, bool]]] = {
    "refresh": {},
    "install": {"plugin_id": (str, True), "replace": (bool, False)},
    "update": {"plugin_id": (str, True)},
    "enable": {"plugin_id": (str, True)},
    "disable": {"plugin_id": (str, True)},
    "uninstall": {"plugin_id": (str, True), "delete_data": (bool, False)},
}


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _short(value: Any, limit: int = 64) -> str:
    """One line, at most ``limit`` characters."""
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clamp_hours(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return DEFAULT_REFRESH_HOURS
    return min(max(value, REFRESH_HOURS_MIN), REFRESH_HOURS_MAX)


def _newer(candidate: str, current: str) -> bool:
    """candidate > current under PEP 440; raises InvalidVersion."""
    return Version(candidate) > Version(current)


def _validate_args(cmd: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """M1: a known action, only its listed args, plugin_id matching ID_RE, real bools."""
    action = cmd.get("action")
    if not isinstance(action, str) or action not in _ARGS:
        raise OpenCatalogError("unknown action")
    args = cmd.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise OpenCatalogError("args must be an object")
    spec = _ARGS[action]
    unknown = sorted(str(k) for k in args if k not in spec)
    if unknown:
        raise OpenCatalogError("unknown argument: " + ", ".join(_short(k, 32) for k in unknown[:5]))
    out: dict[str, Any] = {}
    for key, (typ, required) in spec.items():
        if key not in args:
            if required:
                raise OpenCatalogError(f"missing argument: {key}")
            out[key] = False
            continue
        value = args[key]
        if typ is bool:
            if type(value) is not bool:
                raise OpenCatalogError(f"{key} must be true or false")
        elif (not isinstance(value, str) or len(value) > MAX_PLUGIN_ID_LEN
              or not ID_RE.fullmatch(value)):
            raise OpenCatalogError(f"invalid {key}")
        out[key] = value
    return action, out


class _StatusMismatch(ManagerError):
    """W4: after install the manager reports another id or version than the entry's."""


class Service:
    """One asyncio service. Blocking work (HTTP, socket, zip) runs via asyncio.to_thread.

    Files in ``data_dir``: config.json (read), runtime.json (written atomically),
    installed.json and mailbox.json (written atomically; see DESIGN.md), downloads/.
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        manager: Optional[PluginManager] = None,
        client_factory: Optional[Callable[[str], CatalogueClient]] = None,
        clock: Callable[[], float] = time.time,  # time.time; injectable for tests
    ):
        self.data_dir = Path(data_dir)
        self._config_path = self.data_dir / "config.json"
        self._runtime_path = self.data_dir / "runtime.json"
        self._installed_path = self.data_dir / "installed.json"
        self._mailbox_path = self.data_dir / "mailbox.json"
        self._downloads = self.data_dir / "downloads"
        self._manager = manager if manager is not None else PluginManager(
            manager_socket(self.data_dir))
        self._client_factory = client_factory or (
            lambda url: CatalogueClient(url, cache_ttl=CACHE_TTL_S))
        self._clock = clock
        self._stopping = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._named: dict[str, asyncio.Task] = {}
        self._config_problem: Optional[str] = None
        self._bad_cmd_seen: Optional[str] = None

        # catalogue
        self._configured = False
        self._url: Optional[str] = None   # the resolved URL; None while the source is invalid
        self._source: Optional[str] = None
        self._kind: Optional[str] = None
        self._client: Optional[CatalogueClient] = None
        self._catalogue_error: Optional[str] = None
        self._refresh_hours: float = DEFAULT_REFRESH_HOURS
        self._next_refresh = 0.0          # clock() time of the next scheduled fetch
        self._backoff: Optional[float] = None
        self._last_ok: Optional[float] = None
        self._last_forced: Optional[float] = None

        # manager
        self._rows: dict[str, dict[str, Any]] = {}
        self._manager_ok = True
        self._manager_error: Optional[str] = None

        # jobs (M5)
        self._job: Optional[dict[str, Any]] = None
        self._job_busy = False
        self._job_plugin: Optional[str] = None

        # durable state
        self._installed: dict[str, dict[str, Any]] = self._load_installed()
        self._processed: list[str] = []
        self._results: dict[str, dict[str, Any]] = {}
        self._load_mailbox()
        self._processed_set = set(self._processed)

        self._apply_config(self._read_config())

    # ------------------------------------------------------------ lifecycle ----

    async def run(self) -> None:
        """Run until stop(): clear downloads/, load state, then loop: poll config every
        CONFIG_POLL_S (handle catalogue_url/refresh_hours changes and _cmd), refresh the
        catalogue on schedule, refresh the installed list, write runtime.json at least every
        RUNTIME_HEARTBEAT_S and on change. Writes runtime.json on exit."""
        try:
            await asyncio.to_thread(wheel.clear_downloads, self._downloads)
        except Exception as exc:
            logger.warning("could not clear downloads/: %s", type(exc).__name__)
        next_poll = next_beat = 0.0
        try:
            while not self._stopping.is_set():
                now = time.monotonic()
                if now >= next_poll:
                    next_poll = now + CONFIG_POLL_S
                    self._poll()
                if now >= next_beat:
                    next_beat = now + RUNTIME_HEARTBEAT_S
                    self._spawn(self._heartbeat(), name="heartbeat")
                await self._sleep(min(next_poll, next_beat) - time.monotonic())
        finally:
            tasks = list(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._write_runtime()

    def stop(self) -> None:
        self._stopping.set()

    async def _sleep(self, secs: float) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=max(0.0, secs))

    def _spawn(self, coro, *, name: Optional[str] = None) -> None:
        """Run ``coro`` as a background task; a named one at most once at a time."""
        if name is not None:
            running = self._named.get(name)
            if running is not None and not running.done():
                coro.close()
                return
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if name is not None:
            self._named[name] = task

    @staticmethod
    async def _guard(coro) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("background task failed")

    def _poll(self) -> None:
        cfg = self._read_config()
        self._apply_config(cfg)
        cmd = cfg.get("_cmd")
        if cmd is not None:
            cid = cmd.get("id") if isinstance(cmd, dict) else None
            if isinstance(cid, str) and 0 < len(cid) <= MAX_CMD_ID_LEN:
                if cid not in self._processed_set:
                    self._spawn(self.handle_command(cmd))
            else:
                sig = _short(json.dumps(cmd, sort_keys=True, default=str), 200)
                if sig != self._bad_cmd_seen:
                    self._bad_cmd_seen = sig
                    logger.warning("ignoring a _cmd without a usable id")
        if self._refresh_due():
            self._spawn(self._refresh_if_due(), name="refresh")

    async def _heartbeat(self) -> None:
        await self._refresh_installed()
        self._write_runtime()

    # --------------------------------------------------------------- config ----

    def _read_config(self) -> dict[str, Any]:
        """config.json as a dict; missing or invalid → {} (all defaults)."""
        problem = None
        cfg: Any = {}
        try:
            cfg = json.loads(self._config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            cfg = {}
        except (OSError, ValueError) as exc:
            problem = f"config.json unreadable, using defaults: {type(exc).__name__}"
            cfg = {}
        if not isinstance(cfg, dict):
            problem = "config.json is not an object, using defaults"
            cfg = {}
        if problem != self._config_problem:
            self._config_problem = problem
            if problem:
                logger.warning("%s", problem)
        return cfg

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        try:
            src = catalogue.resolve_catalogue_source(cfg)
            problem = None
        except CatalogueError as exc:
            src, problem = None, _short(exc, MAX_ERROR_LEN)
        except Exception:
            logger.exception("could not resolve the catalogue source")
            src, problem = None, "internal error"
        if src is None:
            if not self._configured or self._url is not None or problem != self._catalogue_error:
                self._set_source(None, None, None, problem)
        elif src.url != self._url or not self._configured:
            self._set_source(src.url, src.source, src.kind, None)
        elif (src.source, src.kind) != (self._source, self._kind):
            self._source, self._kind = src.source, src.kind
            self._write_runtime()
        hours = _clamp_hours(cfg.get("refresh_hours", DEFAULT_REFRESH_HOURS))
        if hours != self._refresh_hours:
            self._refresh_hours = hours
            interval = self._interval()
            if self._backoff is not None:
                self._backoff = min(self._backoff, interval)
            elif self._last_ok is not None:
                self._next_refresh = self._last_ok + interval

    def _set_source(self, url: Optional[str], source: Optional[str], kind: Optional[str],
                    problem: Optional[str]) -> None:
        """A new resolved catalogue URL: a fresh client (so no cached catalogue), fetched on
        the next tick. An invalid source (url None) has no client and never fetches. Never
        installs or updates anything."""
        first = not self._configured
        self._configured = True
        self._url, self._source, self._kind = url, source, kind
        self._client = None
        self._catalogue_error = problem
        self._backoff = None
        self._last_ok = None
        self._next_refresh = 0.0
        if url is not None:
            try:
                self._client = self._client_factory(url)
            except CatalogueError as exc:
                self._catalogue_error = _short(exc, MAX_ERROR_LEN)
            except Exception:
                logger.exception("could not create the catalogue client")
                self._catalogue_error = "internal error"
        if url is None:
            logger.warning("catalogue source is invalid: %s", problem)
        elif not first:
            logger.info("catalogue source changed to %s (%s)", _short(source, 200), kind)
        if not first:
            self._write_runtime()

    def _interval(self) -> float:
        return self._refresh_hours * 3600.0

    # ------------------------------------------------------------ catalogue ----

    def _refresh_due(self) -> bool:
        return self._client is not None and self._clock() >= self._next_refresh

    async def _refresh_if_due(self) -> None:
        """Scheduled fetch (N3): every refresh_hours; failures back off from BACKOFF_START_S,
        doubling, capped at the refresh interval."""
        client = self._client
        if client is None or self._clock() < self._next_refresh:
            return
        try:
            await asyncio.to_thread(client.fetch)
        except Exception as exc:
            if client is not self._client:
                return
            self._catalogue_error = self._error_text(exc)
            interval = self._interval()
            self._backoff = (BACKOFF_START_S if self._backoff is None
                             else min(self._backoff * 2, interval))
            self._next_refresh = self._clock() + self._backoff
            logger.warning("catalogue fetch failed (retry in %ds): %s",
                           self._backoff, self._catalogue_error)
        else:
            if client is not self._client:
                return
            self._fetch_ok()
        self._write_runtime()

    def _fetch_ok(self) -> None:
        now = self._clock()
        self._catalogue_error = None
        self._backoff = None
        self._last_ok = now
        self._next_refresh = now + self._interval()

    async def _cmd_refresh(self) -> dict[str, Any]:
        client = self._client
        if client is None:
            raise CatalogueError(self._catalogue_error or "no catalogue")
        now = self._clock()
        if self._last_forced is not None and now - self._last_forced < MIN_FORCED_REFRESH_S:
            cat = client.cached
            return {"plugins": len(cat.plugins) if cat is not None else 0}
        self._last_forced = now
        try:
            cat = await asyncio.to_thread(client.fetch, force=True)
        except Exception as exc:
            if client is self._client:
                self._catalogue_error = self._error_text(exc)
            raise
        if client is self._client:
            self._fetch_ok()
        return {"plugins": len(cat.plugins)}

    async def _lookup(self, plugin_id: str):
        """M3: the entry from our own validated catalogue (re-fetched when older than the
        cache TTL; the last good copy if that fails). Returns (client, entry)."""
        client = self._client
        if client is None:
            raise CatalogueError(self._catalogue_error or "no catalogue")
        try:
            cat = await asyncio.to_thread(client.fetch)
        except CatalogueError as exc:
            if client is self._client:
                self._catalogue_error = _short(exc, MAX_ERROR_LEN)
            cat = client.cached
            if cat is None:
                raise
            logger.warning("catalogue re-fetch failed, using the cached copy: %s", exc)
        if client is not self._client:
            raise OpenCatalogError("the catalogue URL changed; try again")
        entry = cat.get(plugin_id)
        if entry is None:
            raise OpenCatalogError(f"{plugin_id} is not in the catalogue")
        return client, entry

    # -------------------------------------------------------------- manager ----

    async def _list_installed(self) -> dict[str, dict[str, Any]]:
        """manager.list() by id; records manager.reachable/error either way."""
        try:
            rows = await asyncio.to_thread(self._manager.list)
            if not isinstance(rows, list):
                raise ManagerError("plugin manager sent an unexpected list reply")
        except Exception as exc:
            if isinstance(exc, OpenCatalogError):
                text = _short(exc, MAX_ERROR_LEN)
            else:
                text = "internal error"
                if self._manager_error != text:
                    logger.error("plugin manager list failed", exc_info=exc)
            self._manager_ok, self._manager_error = False, text
            raise
        clean = {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
        self._rows = clean
        self._manager_ok, self._manager_error = True, None
        return clean

    async def _refresh_installed(self) -> None:
        with contextlib.suppress(Exception):
            await self._list_installed()

    async def _check_status(self, entry) -> None:
        """W4: the manager must report the entry's id and version after install."""
        st = await asyncio.to_thread(self._manager.status, entry.id)
        sid = st.get("id") if isinstance(st, dict) else None
        sver = st.get("version") if isinstance(st, dict) else None
        if sid != entry.id or str(sver or "").strip() != entry.version:
            raise _StatusMismatch(
                f"after install the plugin manager reports {_short(sid)} {_short(sver)}, "
                f"expected {entry.id} {entry.version}")

    # ------------------------------------------------------------- commands ----

    async def handle_command(self, cmd: Any) -> Optional[dict[str, Any]]:
        """Validate and run one _cmd (M1-M5). Returns the mailbox result
        ({"ok": True, "result": ...} / {"ok": False, "error": "..."}), or None when the id
        was already processed. Exposed for tests."""
        if not isinstance(cmd, dict):
            return {"ok": False, "error": "invalid command"}
        cid = cmd.get("id")
        if not isinstance(cid, str) or not cid or len(cid) > MAX_CMD_ID_LEN:
            return {"ok": False, "error": "invalid command id"}
        if cid in self._processed_set:
            return None
        # M2: durable before anything runs, so a crash can't replay it.
        if not self._mark_processed(cid):
            return self._finish(cid, {"ok": False, "error": "could not save mailbox.json"})
        m = CMD_ID_RE.fullmatch(cid)
        if m is None:
            return self._finish(cid, {"ok": False, "error": "invalid command id"})
        skew_ms = self._clock() * 1000.0 - int(m.group(1))
        if skew_ms > CMD_MAX_AGE_S * 1000.0 or -skew_ms > CMD_MAX_FUTURE_S * 1000.0:
            return self._finish(cid, {"ok": False, "error": "expired"})
        try:
            action, args = _validate_args(cmd)
            result = await self._execute(cid, action, args)
            out: dict[str, Any] = {"ok": True, "result": result}
        except asyncio.CancelledError:
            self._finish(cid, {"ok": False, "error": "interrupted"})
            raise
        except Exception as exc:
            out = {"ok": False, "error": self._error_text(exc)}
        return self._finish(cid, out)

    async def _execute(self, cid: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if action == "refresh":
            return await self._cmd_refresh()
        plugin_id = args["plugin_id"]
        if action in JOB_ACTIONS:
            # M5: check-and-set with no await in between, so it's atomic on the loop.
            if self._job_busy:
                raise OpenCatalogError("another install or update is running")
            self._job_busy, self._job_plugin = True, plugin_id
            try:
                if action == "install":
                    return await self._cmd_install(cid, plugin_id, args["replace"])
                return await self._cmd_update(cid, plugin_id)
            finally:
                self._job_busy, self._job_plugin = False, None
                if not self._stopping.is_set():
                    await self._refresh_installed()
        if self._job_busy and self._job_plugin == plugin_id:
            raise OpenCatalogError(f"a job is running for {plugin_id}")
        if plugin_id == PLUGIN_ID and action in ("disable", "uninstall"):
            raise OpenCatalogError(
                f"openCatalog can't {action} itself; use openHop's Plugins page")
        rows = await self._list_installed()
        if plugin_id not in rows:
            raise OpenCatalogError(f"{plugin_id} is not installed")
        try:
            if action == "enable":
                await asyncio.to_thread(self._manager.enable, plugin_id)
                return {"plugin_id": plugin_id, "enabled": True}
            if action == "disable":
                await asyncio.to_thread(self._manager.disable, plugin_id)
                return {"plugin_id": plugin_id, "enabled": False}
            await asyncio.to_thread(self._manager.uninstall, plugin_id,
                                    delete_data=args["delete_data"])
            if self._installed.pop(plugin_id, None) is not None:
                self._save_installed("uninstalled, but could not update installed.json")
            return {"plugin_id": plugin_id}
        finally:
            if not self._stopping.is_set():
                await self._refresh_installed()

    async def _cmd_install(self, cid: str, plugin_id: str, replace: bool) -> dict[str, Any]:
        if plugin_id == PLUGIN_ID:
            # It's running, so it is installed; it is always managed (C3 pins its source).
            raise OpenCatalogError("openCatalog is already installed; use update")
        client, entry = await self._lookup(plugin_id)
        rows = await self._list_installed()
        row = rows.get(plugin_id)
        if row is not None:
            if plugin_id in self._installed:
                raise OpenCatalogError(
                    f"{plugin_id} is already installed by openCatalog; use update")
            if not replace:
                raise OpenCatalogError(
                    f"{plugin_id} is already installed and not managed by openCatalog")
        then = "restart" if row is not None and row.get("enabled") else "enable"
        result = {"plugin_id": plugin_id, "version": entry.version}
        await self._pipeline(cid, "install", entry, client.url, then, result)
        return result

    async def _cmd_update(self, cid: str, plugin_id: str) -> dict[str, Any]:
        record = self._installed.get(plugin_id)
        if record is None and plugin_id == PLUGIN_ID:
            # openCatalog is always managed: first installed by upload, its source pinned (C3).
            record = {"repository": SELF_REPOSITORY}
        if record is None:
            raise OpenCatalogError(f"{plugin_id} is not managed by openCatalog")
        client, entry = await self._lookup(plugin_id)
        if entry.repository != record.get("repository"):
            raise OpenCatalogError(
                f"{plugin_id}: the catalogue repository differs from the one it was "
                "installed from")
        if plugin_id == PLUGIN_ID and entry.repository != SELF_REPOSITORY:
            raise OpenCatalogError("catalogue entry for openCatalog has the wrong repository")
        rows = await self._list_installed()
        row = rows.get(plugin_id)
        if row is None:
            raise OpenCatalogError(f"{plugin_id} is not installed")
        current = str(row.get("version") or "").strip()
        try:
            newer = _newer(entry.version, current)
        except InvalidVersion:
            raise OpenCatalogError(
                f"{plugin_id}: cannot compare versions {_short(current)} and "
                f"{_short(entry.version)}") from None
        if not newer:
            raise OpenCatalogError(
                f"{plugin_id}: catalogue version {_short(entry.version)} is not newer than "
                f"installed {_short(current)}")
        then = "restart" if row.get("enabled") else None
        result = {"plugin_id": plugin_id, "from": current, "to": entry.version}
        await self._pipeline(cid, "update", entry, client.url, then, result)
        return result

    async def _pipeline(self, cid: str, action: str, entry, catalogue_url: str,
                        then: Optional[str], result: dict[str, Any]) -> None:
        """Download → verify → re-hash (W3) → install → enable/restart → status (W4) →
        record. For openCatalog's own id: status, record, persist the result, restart last."""
        job: dict[str, Any] = {"id": cid, "action": action, "plugin_id": entry.id,
                               "stage": "downloading", "started_at": self._clock(),
                               "error": None}
        self._job = job
        self._write_runtime()
        private: Optional[Path] = None
        try:
            private = await asyncio.to_thread(wheel.make_private_dir, self._downloads)
            path = await asyncio.to_thread(wheel.download_wheel, entry, private)
            self._stage(job, "verifying")
            manifest = await asyncio.to_thread(wheel.read_manifest, path, entry.id)
            wheel.verify_manifest(manifest, entry)
            digest = await asyncio.to_thread(net.sha256_file, path)
            if digest != entry.sha256:
                raise WheelError("wheel changed after download (sha256 mismatch)")
            self._stage(job, "installing")
            await asyncio.to_thread(self._manager.install, path)
            if entry.id == PLUGIN_ID:
                await self._check_status(entry)
                self._record_installed(entry, catalogue_url, digest)
                job["stage"] = "restarting"
                # The restart kills this process: persist the result first.
                self._record_result(cid, {"ok": True, "result": result})
                self._write_runtime()
                await asyncio.to_thread(self._manager.restart, PLUGIN_ID)
            else:
                if then == "restart":
                    self._stage(job, "restarting")
                    await asyncio.to_thread(self._manager.restart, entry.id)
                elif then == "enable":
                    self._stage(job, "enabling")
                    await asyncio.to_thread(self._manager.enable, entry.id)
                try:
                    await self._check_status(entry)
                except _StatusMismatch as exc:
                    await self._disable_mismatched(entry)
                    raise ManagerError(
                        f"{entry.id} was disabled: the installed plugin's id/version didn't "
                        f"match the catalogue ({exc})") from None
                self._record_installed(entry, catalogue_url, digest)
            self._stage(job, "done")
        except asyncio.CancelledError:
            job.update(stage="failed", error="interrupted")
            raise
        except Exception as exc:
            text = self._error_text(exc)
            job.update(stage="failed", error=text)
            self._write_runtime()
            raise OpenCatalogError(text) from exc
        finally:
            if private is not None:
                shutil.rmtree(private, ignore_errors=True)

    async def _disable_mismatched(self, entry) -> None:
        """Best effort after a W4 mismatch; a failure is logged, never masks the W4 error."""
        try:
            await asyncio.to_thread(self._manager.disable, entry.id)
        except Exception as exc:
            logger.error("could not disable %s after a W4 mismatch: %s", entry.id,
                         _short(exc, MAX_ERROR_LEN))

    def _stage(self, job: dict[str, Any], stage: str) -> None:
        job["stage"] = stage
        self._write_runtime()

    def _error_text(self, exc: BaseException) -> str:
        """O1: an OpenCatalogError's message as-is (one short line); anything else is
        "internal error", with the details only in the log."""
        if isinstance(exc, OpenCatalogError):
            return _short(exc, MAX_ERROR_LEN) or type(exc).__name__
        logger.error("internal error", exc_info=exc)
        return "internal error"

    # ---------------------------------------------------------------- state ----

    def _load_json(self, path: Path) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning("%s is unreadable, starting empty: %s", path.name,
                           type(exc).__name__)
            return None
        if not isinstance(data, dict):
            logger.warning("%s is not an object, starting empty", path.name)
            return None
        return data

    def _load_installed(self) -> dict[str, dict[str, Any]]:
        data = self._load_json(self._installed_path) or {}
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            if data:
                logger.warning("installed.json has no plugins object, starting empty")
            return {}
        out = {}
        for pid, rec in plugins.items():
            if (isinstance(pid, str) and ID_RE.fullmatch(pid) and isinstance(rec, dict)
                    and isinstance(rec.get("repository"), str)
                    and isinstance(rec.get("version"), str)):
                out[pid] = {k: rec.get(k) for k in
                            ("repository", "version", "sha256", "catalogue_url",
                             "installed_at")}
            else:
                logger.warning("installed.json: dropping an invalid record")
        return out

    def _save_installed(self, error: str = "could not save installed.json") -> None:
        try:
            atomic_write_json(self._installed_path, {"plugins": self._installed})
        except OSError as exc:
            logger.error("installed.json write failed: %s", exc)
            raise OpenCatalogError(error) from None

    def _record_installed(self, entry, catalogue_url: str, digest: str) -> None:
        self._installed[entry.id] = {"repository": entry.repository, "version": entry.version,
                                     "sha256": digest, "catalogue_url": catalogue_url,
                                     "installed_at": self._clock()}
        self._save_installed()

    def _load_mailbox(self) -> None:
        data = self._load_json(self._mailbox_path) or {}
        processed = data.get("processed")
        if isinstance(processed, list):
            self._processed = [p for p in processed
                               if isinstance(p, str) and 0 < len(p) <= MAX_CMD_ID_LEN
                               ][-MAILBOX_PROCESSED_KEPT:]
        elif data:
            logger.warning("mailbox.json has no processed list, starting empty")
        results = data.get("results")
        if isinstance(results, dict):
            for cid, res in results.items():
                if (cid in self._processed and isinstance(res, dict)
                        and type(res.get("ok")) is bool):
                    self._results[cid] = (
                        {"ok": True, "result": res.get("result")} if res["ok"] else
                        {"ok": False, "error": _short(res.get("error"), MAX_ERROR_LEN)})
            while len(self._results) > MAILBOX_RESULTS_KEPT:
                self._results.pop(next(iter(self._results)))

    def _save_mailbox(self) -> bool:
        try:
            atomic_write_json(self._mailbox_path, {"processed": self._processed,
                                                   "results": self._results})
            return True
        except (OSError, TypeError, ValueError) as exc:
            logger.error("mailbox.json write failed: %s", exc)
            return False

    def _mark_processed(self, cid: str) -> bool:
        self._processed.append(cid)
        self._processed_set.add(cid)
        if len(self._processed) > MAILBOX_PROCESSED_KEPT:
            self._processed = self._processed[-MAILBOX_PROCESSED_KEPT:]
            self._processed_set = set(self._processed)
        return self._save_mailbox()

    def _record_result(self, cid: str, out: dict[str, Any]) -> None:
        self._results.pop(cid, None)
        self._results[cid] = out
        while len(self._results) > MAILBOX_RESULTS_KEPT:
            self._results.pop(next(iter(self._results)))
        self._save_mailbox()

    def _finish(self, cid: str, out: dict[str, Any]) -> dict[str, Any]:
        self._record_result(cid, out)
        self._write_runtime()
        return out

    # -------------------------------------------------------------- runtime ----

    def _installed_rows(self, cat) -> list[dict[str, Any]]:
        rows = []
        for pid in sorted(self._rows):
            r = self._rows[pid]
            version = str(r.get("version") or "")
            entry = cat.get(pid) if cat is not None else None
            update = False
            if entry is not None:
                try:
                    update = _newer(entry.version, version)
                except InvalidVersion:
                    update = False
            rows.append({"id": pid, "name": str(r.get("name") or pid), "version": version,
                         "enabled": bool(r.get("enabled")),
                         "state": str(r.get("state") or "").lower(),
                         "catalogue_version": entry.version if entry is not None else None,
                         "update_available": update,
                         "managed": pid in self._installed or pid == PLUGIN_ID})
        return rows

    def runtime_payload(self) -> dict[str, Any]:
        """The runtime.json document (DESIGN.md § runtime.json)."""
        client = self._client
        cat = client.cached if client is not None else None
        return {
            "version": __version__,
            "updated_at": self._clock(),
            "catalogue": {
                "url": self._url,
                "source": self._source,
                "kind": self._kind,
                "default_url": self._kind == "default",
                "fetched_at": client.fetched_at if client is not None else None,
                "error": self._catalogue_error,
                "warnings": list(cat.warnings) if cat is not None else [],
                "plugins": [e.to_dict() for e in cat.plugins] if cat is not None else [],
            },
            "self": {"id": PLUGIN_ID, "version": __version__},
            "installed": self._installed_rows(cat),
            "manager": {"reachable": self._manager_ok, "error": self._manager_error},
            "job": dict(self._job) if self._job is not None else None,
            "mailbox": {"processed": self._processed[-MAILBOX_RESULTS_KEPT:],
                        "results": json.loads(json.dumps(self._results))},
        }

    def _write_runtime(self) -> None:
        try:
            atomic_write_json(self._runtime_path, self.runtime_payload())
        except Exception:
            logger.exception("runtime.json write failed")
