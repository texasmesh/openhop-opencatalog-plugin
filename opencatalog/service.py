"""The openCatalog service: config/_cmd polling, jobs, runtime.json. See docs/DESIGN.md."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from packaging.version import InvalidVersion, Version

from . import __version__, catalogue, net, selfupdate, wheel
from .catalogue import CatalogueClient, same_source
from .constants import (
    AUTO_LIST_RETRY_S,
    AUTO_RETRY_STEPS_S,
    AUTO_SELF_DELAY_S,
    BACKOFF_START_S,
    CACHE_TTL_S,
    CMD_ID_RE,
    CMD_MAX_AGE_S,
    CMD_MAX_FUTURE_S,
    CONFIG_POLL_S,
    HANDOFF_WAIT_S,
    ID_RE,
    MAILBOX_PROCESSED_KEPT,
    MAILBOX_RESULTS_KEPT,
    MAX_WHEEL_BYTES,
    MIN_FORCED_REFRESH_S,
    PLUGIN_ID,
    REFRESH_HOURS_MAX,
    REFRESH_HOURS_MIN,
    RUNTIME_HEARTBEAT_S,
    SELF_CHECK_INTERVAL_S,
    SELF_RELEASES_URL,
    SELF_REPOSITORIES,
    SELF_REPOSITORY,
)
from .errors import CatalogueError, ManagerError, OpenCatalogError, ReleaseError, WheelError
from .manager import PluginManager, manager_socket

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_HOURS = 6
MAX_CMD_ID_LEN = 64       # longer ids are not recorded (they can't match CMD_ID_RE anyway)
MAX_PLUGIN_ID_LEN = 128
MAX_ERROR_LEN = 300
JOB_ACTIONS = ("install", "update")
HASH_CHUNK = 1024 * 1024
AUTO_PREFIX = "auto-"   # job ids of automatic updates (never a valid _cmd id, M2)
TOGGLES = ("auto_update_self", "auto_update_plugins")   # config.json, strict bools, off
# config.json: the resolved catalogue URL auto_update_plugins was turned on for (S5)
PLUGINS_SOURCE_KEY = "auto_update_plugins_source"

# M1: the args each action accepts, as key -> (type, required). Anything else is an error.
_ARGS: dict[str, dict[str, tuple[type, bool]]] = {
    "refresh": {},
    "check_update": {},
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


def _older_than_installed(candidate: str, installed: str) -> bool:
    """True when installing ``candidate`` over ``installed`` would not move forward:
    it is older, or the two can't be compared under PEP 440. Equal is fine."""
    try:
        return Version(candidate) < Version(installed)
    except InvalidVersion:
        return candidate.strip() != installed.strip()


def _stable(version: str) -> bool:
    """No pre-release, dev-release or local part; raises InvalidVersion."""
    v = Version(version)
    return not v.is_prerelease and v.local is None


def _version_of(row: dict[str, Any]) -> str:
    return str(row.get("version") or "").strip()


def _known_name(row: dict[str, Any]) -> str:
    """openHop's name for a plugin, or "" when it has none (it falls back to the id)."""
    name = row.get("name")
    if not isinstance(name, str) or not name.strip() or name == row.get("id"):
        return ""
    return name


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
        self_check: Optional[Callable[[str], selfupdate.SelfCheck]] = None,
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
        self._self_check = self_check or selfupdate.check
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
        self._source_gen = 0              # bumped per new source: its fetch never waits
        self._next_refresh = 0.0          # clock() time of the next scheduled fetch
        self._backoff: Optional[float] = None
        self._last_ok: Optional[float] = None
        self._last_forced: Optional[float] = None

        # openCatalog's own GitHub releases (S1-S6)
        self._self_latest: Optional[str] = None    # newest usable release, from the last check
        self._self_entry = None                     # its entry, when newer than the running one
        self._self_checked_at: Optional[float] = None
        self._self_released_at: Optional[float] = None   # of _self_latest (S7)
        self._self_error: Optional[str] = None
        self._self_next = 0.0                       # clock() time of the next scheduled check
        self._self_backoff: Optional[float] = None
        self._self_last_attempt: Optional[float] = None   # any check, for the 60 s spacing
        self._self_lock = asyncio.Lock()

        # automatic updates (S5): config toggles (auto_plugins is the effective value: on and
        # bound to the current catalogue source), a pending run, its next retry time, and
        # failed (id, version) -> (failures, time of the last)
        self._auto_self = False
        self._auto_plugins = False
        self._auto_plugins_paused = False
        self._auto_plugins_paused_why: Optional[str] = None   # "unbound" | "source_changed"
        self._auto_pending = False
        self._auto_retry_at: Optional[float] = None
        self._auto_failed: dict[tuple[str, str], tuple[int, float]] = {}
        self._cmds_running = 0   # enable/disable/uninstall in flight (the hand-off waits)
        self._auto_seq = 0
        self._bad_toggles: dict[str, str] = {}

        # manager
        self._rows: dict[str, dict[str, Any]] = {}
        self._manager_ok = True
        self._manager_error: Optional[str] = None
        # openHop's stored wheel per unmanaged plugin: id -> sha256 (or None), for `adoptable`
        self._wheel_sha: dict[str, Optional[str]] = {}
        self._hash_cache: dict[str, tuple[str, int, int, str]] = {}  # id -> path,size,mtime,sha

        # jobs (M5)
        self._job: Optional[dict[str, Any]] = None
        self._job_busy = False
        self._job_plugin: Optional[str] = None
        # The self-update command id once its success is recorded and restart is called:
        # from then on, cancellation (openHop's SIGTERM) must not overwrite that result.
        self._handoff: Optional[str] = None

        # durable state
        self._installed: dict[str, dict[str, Any]] = self._load_installed()
        # Records made while a list call was in flight must survive that list (it predates
        # them): each record gets a sequence number; records loaded from disk have 0.
        self._record_seq = 0
        self._record_seqs: dict[str, int] = {}
        self._processed: list[str] = []
        self._results: dict[str, dict[str, Any]] = {}
        self._load_mailbox()
        self._processed_set = set(self._processed)
        self._selfupdate_path = self.data_dir / "selfupdate.json"
        self._last_update = self._load_last_update()

        self._apply_config(self._read_config())

    # ------------------------------------------------------------ lifecycle ----

    async def run(self) -> None:
        """Run until stop(): clear downloads/, load state, then loop: poll config every
        CONFIG_POLL_S (handle catalogue_url/refresh_hours changes and _cmd), refresh the
        catalogue on schedule, refresh the installed list, write runtime.json at least every
        RUNTIME_HEARTBEAT_S and on change. The heartbeat never waits for the manager's list.
        Writes runtime.json on exit."""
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
                    # The list task writes runtime.json when it ends; while a slow one is
                    # still running, the heartbeat writes it from what is already known.
                    if not self._spawn(self._refresh_list(), name="list"):
                        self._write_runtime()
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

    def _spawn(self, coro, *, name: Optional[str] = None) -> bool:
        """Run ``coro`` as a background task; a named one at most once at a time. Returns
        False (and closes ``coro``) when that name is already running."""
        if name is not None:
            running = self._named.get(name)
            if running is not None and not running.done():
                coro.close()
                return False
        task = asyncio.create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if name is not None:
            self._named[name] = task

            def forget(t: asyncio.Task, name: str = name) -> None:
                if self._named.get(name) is t:
                    del self._named[name]

            task.add_done_callback(forget)
        return True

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
            # Per source: a fetch of a new source never waits behind one of the old source.
            self._spawn(self._refresh_if_due(), name=f"refresh-{self._source_gen}")
        if self._self_due():
            self._spawn(self._self_check_if_due(), name="selfcheck")
        if self._auto_retry_at is not None and self._clock() >= self._auto_retry_at:
            self._auto_retry_at = None
            self._auto_pending = True
        if self._auto_pending and not self._job_busy and not self._stopping.is_set():
            if self._auto_self or self._auto_plugins:
                self._spawn(self._auto_update(), name="auto")
            else:
                self._auto_pending = False

    async def _refresh_list(self) -> None:
        """The background list: rows, stale installed.json records, stored-wheel hashes
        for `adoptable`; then runtime.json."""
        try:
            await self._list_installed()
        except Exception:
            pass  # recorded in manager.error; the last known list is kept
        else:
            await self._refresh_wheel_shas()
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
        auto_self, want_plugins = (self._toggle(cfg, key) for key in TOGGLES)
        # S5: plugin updates were allowed for one catalogue source; another one pauses them.
        bound = cfg.get(PLUGINS_SOURCE_KEY)
        auto_plugins = (want_plugins and self._url is not None and isinstance(bound, str)
                        and bound == self._url)
        paused = want_plugins and not auto_plugins
        # "unbound": on in config.json with no source (saved before 1.2.0's binding, or
        # edited by hand); "source_changed": bound to another catalogue than today's.
        why = None if not paused else (
            "source_changed" if isinstance(bound, str) and bound else "unbound")
        if (paused, why) != (self._auto_plugins_paused, self._auto_plugins_paused_why):
            self._auto_plugins_paused, self._auto_plugins_paused_why = paused, why
            if why == "source_changed":
                logger.warning("automatic plugin updates paused: the catalogue source is not "
                               "the one they were turned on for; turn them on again to allow "
                               "updates from %s", _short(self._source, 200))
            elif why == "unbound":
                logger.warning("automatic plugin updates paused until they are turned on "
                               "again on openCatalog's page")
        if (auto_self and not self._auto_self) or (auto_plugins and not self._auto_plugins):
            self._auto_pending = True   # just switched on: act on what is already known
        if (auto_self, auto_plugins) != (self._auto_self, self._auto_plugins):
            self._auto_self, self._auto_plugins = auto_self, auto_plugins
            logger.info("automatic updates: openCatalog %s, managed plugins %s",
                        "on" if auto_self else "off", "on" if auto_plugins else "off")
        hours = _clamp_hours(cfg.get("refresh_hours", DEFAULT_REFRESH_HOURS))
        if hours != self._refresh_hours:
            self._refresh_hours = hours
            interval = self._interval()
            if self._backoff is not None:
                self._backoff = min(self._backoff, interval)
            elif self._last_ok is not None:
                self._next_refresh = self._last_ok + interval

    def _toggle(self, cfg: dict[str, Any], key: str) -> bool:
        """An auto-update toggle: a real JSON bool; missing or anything else is off."""
        value = cfg.get(key, False)
        if type(value) is bool:
            self._bad_toggles.pop(key, None)
            return value
        sig = _short(repr(value), 40)
        if self._bad_toggles.get(key) != sig:
            self._bad_toggles[key] = sig
            logger.warning("config %s must be true or false, not %s; treating it as off",
                           key, sig)
        return False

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
        self._next_refresh = 0.0   # due now: _poll fetches it right away
        self._last_forced = None   # the 60 s refresh limit applies per source
        self._source_gen += 1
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
        self._auto_pending = True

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

    # ------------------------------------------------------ own releases (S*) ----

    def _self_spaced(self) -> bool:
        """S2: at most one GitHub release check per MIN_FORCED_REFRESH_S, whoever asks."""
        last = self._self_last_attempt
        return last is None or not 0 <= self._clock() - last < MIN_FORCED_REFRESH_S

    def _self_due(self) -> bool:
        return self._clock() >= self._self_next and self._self_spaced()

    async def _self_check_if_due(self) -> None:
        """Scheduled check of openCatalog's GitHub releases: every SELF_CHECK_INTERVAL_S;
        failures back off from BACKOFF_START_S, doubling, capped at the interval."""
        if not self._self_due():
            return
        with contextlib.suppress(OpenCatalogError):
            # Re-judged under the lock: a check that ran meanwhile makes this one moot.
            await self._run_self_check(self._self_due)   # a failure is recorded in self.error
        self._write_runtime()

    async def _run_self_check(self, allowed: Callable[[], bool]) -> bool:
        """Check now, if ``allowed()`` still holds once the lock is held (so concurrent
        callers never both ask GitHub), and schedule the next one. Returns whether a check
        ran. Raises OpenCatalogError after recording it (S6: GitHub being down or answering
        junk is an error, never a crash)."""
        async with self._self_lock:
            if not allowed():
                return False
            self._self_last_attempt = self._clock()
            try:
                result = await asyncio.to_thread(self._self_check, __version__)
                if not isinstance(result, selfupdate.SelfCheck):
                    raise ReleaseError("internal error")
            except Exception as exc:
                text = self._error_text(exc)
                self._self_error = text
                self._self_backoff = (BACKOFF_START_S if self._self_backoff is None
                                      else min(self._self_backoff * 2, SELF_CHECK_INTERVAL_S))
                self._self_next = self._clock() + self._self_backoff
                logger.warning("openCatalog release check failed (retry in %ds): %s",
                               self._self_backoff, text)
                raise ReleaseError(text) from None
            now = self._clock()
            found = result.latest != self._self_latest or self._self_checked_at is None
            self._self_latest, self._self_entry = result.latest, result.entry
            released = result.released_at
            self._self_released_at = (float(released) if isinstance(released, (int, float))
                                      and not isinstance(released, bool) else None)
            self._self_checked_at = now
            self._self_error = None
            self._self_backoff = None
            self._self_next = now + SELF_CHECK_INTERVAL_S
            self._auto_pending = True
            if found:
                if result.entry is not None:
                    logger.info("openCatalog %s is available on GitHub (running %s)",
                                result.entry.version, __version__)
                else:
                    logger.info("openCatalog %s is up to date (newest release: %s)",
                                __version__, result.latest or "none")
            return True

    def _self_target(self, row_version: Optional[str] = None):
        """The release entry to update openCatalog to, or None: it must be strictly newer
        (PEP 440) than the running version and than openHop's installed one (S4)."""
        entry = self._self_entry
        if entry is None or entry.repository not in SELF_REPOSITORIES:
            return None
        if row_version is None:
            r = self._rows.get(PLUGIN_ID)
            row_version = _version_of(r) if r is not None else ""
        for have in (__version__, row_version):
            if not have:
                continue
            try:
                if not _newer(entry.version, have):
                    return None
            except InvalidVersion:
                return None
        return entry

    def _self_auto_at(self) -> Optional[float]:
        """S7: when the waiting release may install automatically (24 h after GitHub says it
        was published, by this repeater's clock), or None: no newer release, or no usable
        published_at (then only a manual update installs it)."""
        if self._self_target() is None or self._self_released_at is None:
            return None
        return self._self_released_at + AUTO_SELF_DELAY_S

    def _self_summary(self) -> dict[str, Any]:
        return {"version": __version__, "latest": self._self_latest,
                "update_available": self._self_target() is not None}

    async def _cmd_check_update(self) -> dict[str, Any]:
        """Forced check, at most once per MIN_FORCED_REFRESH_S counting every check
        (scheduled, forced or before an update); sooner returns the last answer (S2)."""
        await self._run_self_check(self._self_spaced)
        return self._self_summary()

    def _self_recheck_allowed(self) -> bool:
        """Before an update: the last good answer is older than the cache TTL, the shared
        60 s spacing allows a request, and a failure backoff isn't running (S2)."""
        checked = self._self_checked_at
        stale = checked is None or not 0 <= self._clock() - checked < CACHE_TTL_S
        backing_off = self._self_backoff is not None and self._clock() < self._self_next
        return stale and not backing_off and self._self_spaced()

    async def _self_lookup(self):
        """The newer release to install: re-checked when allowed (above), else, or if that
        fails, the last good answer, like _lookup for the catalogue."""
        try:
            await self._run_self_check(self._self_recheck_allowed)
        except OpenCatalogError:
            if self._self_checked_at is None:
                raise
            logger.warning("release re-check failed, using the last answer")
        if self._self_checked_at is None:
            raise ReleaseError(self._self_error or "openCatalog's releases have not been "
                               "checked yet; try again in a minute")
        entry = self._self_entry
        if entry is None:
            raise OpenCatalogError("no newer openCatalog release on GitHub"
                                   + (f" (newest: {_short(self._self_latest)})"
                                      if self._self_latest else ""))
        return entry

    # ---------------------------------------------------------- auto-update ----

    def _auto_due_at(self, key: tuple[str, str]) -> Optional[float]:
        """When a failed (plugin id, version) may be tried again (S5), or None."""
        failed = self._auto_failed.get(key)
        if failed is None:
            return None
        count, at = failed
        return at + AUTO_RETRY_STEPS_S[min(count, len(AUTO_RETRY_STEPS_S)) - 1]

    def _schedule_auto_retry(self, extra: Optional[float] = None) -> None:
        """_poll sets _auto_pending at the earliest retry due time (or ``extra``). A retry
        that is already due but could not be tried in this run (no plugin list, no cached
        catalogue, the plugin briefly missing) waits AUTO_LIST_RETRY_S, never less, so a
        run can't repeat on every poll."""
        floor = self._clock() + AUTO_LIST_RETRY_S
        times = [max(t, floor) for t in (self._auto_due_at(k) for k in self._auto_failed)
                 if t is not None]
        if extra is not None:
            times.append(max(extra, floor))
        auto_at = self._self_auto_at() if self._auto_self else None
        if auto_at is not None and auto_at > self._clock():
            times.append(auto_at)   # the waiting openCatalog release comes of age then
        self._auto_retry_at = min(times) if times else None

    async def _auto_update(self) -> None:
        """One automatic run (S5), after a successful catalogue fetch or release check, a
        toggle switched on, or a retry coming due: managed plugins first, then openCatalog
        itself (its restart ends the run). Each update is an ordinary job (M5 lock,
        runtime.job). A user job in the way postpones the rest to the next poll."""
        self._auto_pending = False
        list_retry = None
        if self._auto_plugins:
            try:
                rows = await self._list_installed()
            except Exception:
                logger.warning("automatic plugin updates skipped: the plugin list is not "
                               "available; trying again in %ds", AUTO_LIST_RETRY_S)
                rows, list_retry = None, self._clock() + AUTO_LIST_RETRY_S
            client = self._client
            cat = client.cached if client is not None else None
            if rows is not None:
                # Plugins no longer managed: their failed versions will never be retried.
                self._forget_failures(lambda pid, _v: pid != PLUGIN_ID
                                      and pid not in self._installed)
            for pid in sorted(self._installed) if rows is not None else ():
                if not self._auto_plugins or self._stopping.is_set():
                    break
                record = self._installed.get(pid)
                row = rows.get(pid)
                if pid == PLUGIN_ID or record is None or row is None or cat is None:
                    continue   # not evaluated: any failure record is kept as it is
                e = cat.get(pid)
                offered = self._auto_offer(e, record, row) if e is not None else None
                # Evaluated: a failed version the catalogue no longer offers is dropped.
                self._forget_failures(lambda p, v, pid=pid, offered=offered:
                                      p == pid and v != offered)
                if offered is None:
                    continue
                if not await self._auto_job(pid, offered, getattr(e, "name", "")):
                    break
        if (self._auto_self and not self._stopping.is_set() and not self._auto_pending
                and self._self_checked_at is not None):
            target = self._self_target()
            self._forget_failures(lambda p, v: p == PLUGIN_ID
                                  and (target is None or v != target.version))
            auto_at = self._self_auto_at()
            if target is not None and auto_at is not None and self._clock() >= auto_at:
                await self._auto_job(PLUGIN_ID, target.version, "openCatalog")
        self._schedule_auto_retry(list_retry)

    @staticmethod
    def _auto_offer(e, record: dict[str, Any], row: dict[str, Any]) -> Optional[str]:
        """The version to update a managed plugin to automatically, or None (S5)."""
        if not same_source(record.get("repository"), e.repository):
            return None   # _cmd_update refuses it too; not worth a failed job
        current = _version_of(row)
        try:
            if not _newer(e.version, current):
                return None
            if not _stable(e.version) and _stable(current):
                return None   # no pre/dev/local release unless already on one
        except InvalidVersion:
            return None
        return e.version

    def _forget_failures(self, drop: Callable[[str, str], bool]) -> None:
        for key in [k for k in self._auto_failed if drop(*k)]:
            del self._auto_failed[key]

    async def _auto_job(self, plugin_id: str, version: str, name: str = "") -> bool:
        """Update one plugin automatically. False when the run must stop here (a job is
        running: the run is retried on a later poll)."""
        due = self._auto_due_at((plugin_id, version))
        if due is not None and self._clock() < due:
            return True
        if self._job_busy or self._stopping.is_set():
            self._auto_pending = True
            return False
        self._auto_seq += 1
        cid = f"{AUTO_PREFIX}{int(self._clock() * 1000)}-{self._auto_seq}"
        # Shown at once: the lookup and list before the pipeline's own job can take a while.
        placeholder = {"id": cid, "action": "update", "plugin_id": plugin_id,
                       "plugin_name": name or plugin_id, "stage": "starting",
                       "stages": ["done"], "failed_stage": None, "started_at": self._clock(),
                       "error": None, "auto": True}
        self._job = placeholder
        self._write_runtime()
        logger.info("automatic update: %s to %s", plugin_id, _short(version))
        try:
            result = await self._execute(cid, "update", {"plugin_id": plugin_id})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._job is placeholder and placeholder["stage"] == "starting":
                self._fail(placeholder, exc)   # failed before the pipeline started
            count = self._auto_failed.get((plugin_id, version), (0, 0.0))[0] + 1
            self._auto_failed[(plugin_id, version)] = (count, self._clock())
            wait = AUTO_RETRY_STEPS_S[min(count, len(AUTO_RETRY_STEPS_S)) - 1]
            logger.warning("automatic update of %s to %s failed (attempt %d, next try in "
                           "%d h): %s", plugin_id, _short(version), count, wait // 3600,
                           self._error_text(exc))
            return True
        self._auto_failed.pop((plugin_id, version), None)
        logger.info("automatic update: %s updated from %s to %s", plugin_id,
                    _short(result.get("from")), _short(result.get("to")))
        return True

    # -------------------------------------------------------------- manager ----

    async def _list_installed(self) -> dict[str, dict[str, Any]]:
        """manager.list() by id; records manager.reachable/error either way."""
        try:
            seq = self._record_seq
            rows = await asyncio.to_thread(self._manager.list)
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
        self._drop_stale_records(clean, seq)
        return clean

    def _drop_stale_records(self, rows: dict[str, dict[str, Any]], seq: int) -> None:
        """Forget installed.json records whose plugin is gone from a successful list, except
        ones recorded after that list call started, and openCatalog's own."""
        stale = [pid for pid in self._installed
                 if pid not in rows and pid != PLUGIN_ID
                 and self._record_seqs.get(pid, 0) <= seq]
        if not stale:
            return
        for pid in stale:
            del self._installed[pid]
            self._record_seqs.pop(pid, None)
        logger.info("no longer installed, forgetting: %s", ", ".join(_short(p) for p in stale))
        with contextlib.suppress(OpenCatalogError):
            self._save_installed()   # logged there; retried with the next change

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
            if self._handoff != cid:   # after the self-update hand-off its success stands
                self._finish(cid, {"ok": False, "error": "interrupted"})
            raise
        except Exception as exc:
            out = {"ok": False, "error": self._error_text(exc)}
        return self._finish(cid, out)

    async def _execute(self, cid: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if action == "refresh":
            return await self._cmd_refresh()
        if action == "check_update":
            return await self._cmd_check_update()
        plugin_id = args["plugin_id"]
        if action in JOB_ACTIONS:
            # M5: check-and-set with no await in between, so it's atomic on the loop.
            if self._job_busy:
                raise OpenCatalogError("another install or update is running")
            self._job_busy, self._job_plugin = True, plugin_id
            self._write_runtime()   # job_busy: the page locks its buttons at once
            try:
                if action == "install":
                    return await self._cmd_install(cid, plugin_id, args["replace"])
                return await self._cmd_update(cid, plugin_id)
            finally:
                self._job_busy, self._job_plugin = False, None
                if not self._stopping.is_set():
                    await self._refresh_installed()
                self._write_runtime()
        self._cmds_running += 1
        try:
            return await self._run_plugin_cmd(action, plugin_id, args)
        finally:
            self._cmds_running -= 1

    async def _run_plugin_cmd(self, action: str, plugin_id: str,
                              args: dict[str, Any]) -> dict[str, Any]:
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
        if row is None:
            result = {"plugin_id": plugin_id, "version": entry.version}
            await self._pipeline(cid, "install", entry, client.url, result, then="enable")
            return result
        if plugin_id in self._installed:
            raise OpenCatalogError(f"{plugin_id} is already installed by openCatalog; use update")
        if not replace:
            raise OpenCatalogError(
                f"{plugin_id} is already installed and not managed by openCatalog")
        # Take over (DESIGN rev 2): adopt identical code, else uninstall (data kept) and
        # reinstall from the catalogue, enabling it only if it was enabled. Never to an
        # older release: a plugin's own updater may be ahead of the catalogue, or GitHub's
        # cache may still serve the catalogue from before a release.
        if _older_than_installed(entry.version, _version_of(row)):
            raise OpenCatalogError(
                f"{plugin_id}: the catalogue lists {_short(entry.version)}, older than the "
                f"installed {_short(_version_of(row))}; openCatalog won't downgrade it. "
                "Refresh the catalogue, or take it over once the catalogue lists this "
                "version or newer")
        if _version_of(row) == entry.version:
            sha = await asyncio.to_thread(self._stored_wheel_sha, plugin_id)
            if sha == entry.sha256:
                return self._adopt(cid, entry, client.url, row)
        result = {"plugin_id": plugin_id, "version": entry.version, "adopted": False}
        await self._pipeline(cid, "install", entry, client.url, result, remove_first=True,
                             then="enable" if row.get("enabled") else None, row=row)
        return result

    def _adopt(self, cid: str, entry, catalogue_url: str, row: dict[str, Any]
               ) -> dict[str, Any]:
        """The installed code is byte-identical to the entry's wheel: only record provenance."""
        self._job = self._new_job(cid, "install", entry, row, "done")
        try:
            self._record_installed(entry, catalogue_url, entry.sha256)
        except OpenCatalogError as exc:
            self._fail(self._job, exc)
            raise
        self._write_runtime()
        return {"plugin_id": entry.id, "version": entry.version, "adopted": True}

    async def _cmd_update(self, cid: str, plugin_id: str) -> dict[str, Any]:
        if plugin_id == PLUGIN_ID:
            return await self._cmd_update_self(cid)
        record = self._installed.get(plugin_id)
        if record is None:
            raise OpenCatalogError(f"{plugin_id} is not managed by openCatalog")
        client, entry = await self._lookup(plugin_id)
        # Across a repo move (MOVED_OWNERS) the update records the new repository, so
        # later checks are exact again.
        if not same_source(record.get("repository"), entry.repository):
            raise OpenCatalogError(
                f"{plugin_id}: the catalogue repository differs from the one it was "
                "installed from")
        rows = await self._list_installed()
        row = rows.get(plugin_id)
        if row is None:
            raise OpenCatalogError(f"{plugin_id} is not installed")
        current = _version_of(row)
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
        await self._pipeline(cid, "update", entry, client.url, result, then=then, row=row)
        return result

    async def _cmd_update_self(self, cid: str) -> dict[str, Any]:
        """openCatalog updates from its own GitHub releases, never the catalogue (S1-S4):
        SELF_REPOSITORIES only, strictly newer than the running and the installed version,
        then the usual pipeline ending in the restart hand-off."""
        entry = await self._self_lookup()
        if entry.repository not in SELF_REPOSITORIES or entry.id != PLUGIN_ID:
            raise OpenCatalogError("openCatalog's release has the wrong repository")
        rows = await self._list_installed()
        row = rows.get(PLUGIN_ID)
        if row is None:
            raise OpenCatalogError(f"{PLUGIN_ID} is not installed")
        for have in (__version__, _version_of(row)):
            try:
                newer = _newer(entry.version, have)
            except InvalidVersion:
                raise OpenCatalogError(
                    f"{PLUGIN_ID}: cannot compare versions {_short(have)} and "
                    f"{_short(entry.version)}") from None
            if not newer:
                raise OpenCatalogError(
                    f"{PLUGIN_ID}: release {_short(entry.version)} is not newer than "
                    f"installed {_short(have)}")
        result = {"plugin_id": PLUGIN_ID, "from": __version__, "to": entry.version}
        # We are running, so enabled; the restart is the hand-off.
        await self._pipeline(cid, "update", entry, SELF_RELEASES_URL, result, then="restart",
                             row=row)
        return result

    def _new_job(self, cid: str, action: str, entry, row: Optional[dict[str, Any]],
                 stage: str, stages: Optional[list[str]] = None) -> dict[str, Any]:
        """``stages``: the stages this job will go through, in order, so the page shows
        only the ones that apply (DESIGN.md rev 2 "Jobs")."""
        name = getattr(entry, "name", "") or (_known_name(row) if row else "") or entry.id
        return {"id": cid, "action": action, "plugin_id": entry.id, "plugin_name": name,
                "stage": stage, "stages": list(stages or [stage]), "failed_stage": None,
                "started_at": self._clock(), "error": None,
                "auto": cid.startswith(AUTO_PREFIX)}

    def _fail(self, job: dict[str, Any], exc: BaseException) -> str:
        text = "interrupted" if isinstance(exc, asyncio.CancelledError) else self._error_text(exc)
        if job["stage"] != "failed":
            job["failed_stage"] = job["stage"]
        job.update(stage="failed", error=text)
        self._write_runtime()
        return text

    async def _pipeline(self, cid: str, action: str, entry, catalogue_url: str,
                        result: dict[str, Any], *, then: Optional[str],
                        remove_first: bool = False,
                        row: Optional[dict[str, Any]] = None) -> None:
        """Download → verify → [remove] → re-hash (W3) + install → status (W4) → record →
        [enable|restart] → done. Provenance is recorded before enable/restart, so a failed
        enable leaves the plugin managed. For openCatalog's own id the restart is the
        hand-off: the success is persisted first, and nothing after it may overwrite it."""
        stages = ["downloading", "verifying"] + (["removing"] if remove_first else [])
        stages.append("installing")
        if entry.id == PLUGIN_ID or then == "restart":
            stages.append("restarting")
        elif then == "enable":
            stages.append("enabling")
        job = self._new_job(cid, action, entry, row, "downloading", stages + ["done"])
        self._job = job
        self._write_runtime()
        private: Optional[Path] = None
        removed = False
        try:
            private = await asyncio.to_thread(wheel.make_private_dir, self._downloads)
            path = await asyncio.to_thread(wheel.download_wheel, entry, private)
            self._stage(job, "verifying")
            manifest = await asyncio.to_thread(wheel.read_manifest, path, entry.id)
            wheel.verify_manifest(manifest, entry)
            if remove_first:
                self._stage(job, "removing")
                await asyncio.to_thread(self._manager.uninstall, entry.id, delete_data=False)
                removed = True
            self._stage(job, "installing")
            try:
                digest = await asyncio.to_thread(net.sha256_file, path)
                if digest != entry.sha256:
                    raise WheelError("wheel changed after download (sha256 mismatch)")
                await asyncio.to_thread(self._manager.install, path)
            except Exception as exc:
                if not removed:
                    raise
                raise OpenCatalogError(
                    f"{entry.id} was removed but its data was kept; press Install again to "
                    f"restore it ({self._error_text(exc)})") from exc
            try:
                await self._check_status(entry)
            except _StatusMismatch as exc:
                if entry.id == PLUGIN_ID:
                    raise   # never disable ourselves; the restart doesn't happen
                await self._disable_mismatched(entry)
                raise ManagerError(
                    f"{entry.id} was disabled: the installed plugin's id/version didn't "
                    f"match the catalogue ({exc})") from None
            self._record_installed(entry, catalogue_url, digest)
            if entry.id == PLUGIN_ID:
                await self._hand_off(cid, job, entry, result)
                # Past the hand-off this process is being replaced: write nothing more.
                # (openHop may drop the IPC connection before our SIGTERM lands; marking
                # the job "done" here would make the final state depend on that race.)
                return
            if then == "restart":
                self._stage(job, "restarting")
                await asyncio.to_thread(self._manager.restart, entry.id)
            elif then == "enable":
                self._stage(job, "enabling")
                await asyncio.to_thread(self._manager.enable, entry.id)
            self._stage(job, "done")
        except asyncio.CancelledError as exc:
            if self._handoff != cid:
                self._fail(job, exc)
            raise
        except Exception as exc:
            raise OpenCatalogError(self._fail(job, exc)) from exc
        finally:
            if private is not None:
                shutil.rmtree(private, ignore_errors=True)

    async def _hand_off(self, cid: str, job: dict[str, Any], entry,
                        result: dict[str, Any]) -> None:
        """openHop's restart of our own id SIGTERMs this process before the call returns:
        persist the success (mailbox.json, runtime.json), then restart."""
        job["stage"] = "restarting"
        auto = cid.startswith(AUTO_PREFIX)
        if auto:
            # Nobody asked for this restart: let enable/disable/uninstall commands that are
            # already running finish first (bounded; openHop's own calls may take minutes).
            self._write_runtime()
            deadline = time.monotonic() + HANDOFF_WAIT_S
            while self._cmds_running and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
        else:   # an automatic job has no mailbox entry
            self._record_result(cid, {"ok": True, "result": result})
        self._save_last_update({"from": result.get("from"), "to": result.get("to"),
                                "auto": auto, "at": self._clock()})
        self._write_runtime()
        self._handoff = cid
        try:
            await asyncio.to_thread(self._manager.restart, PLUGIN_ID)
        except Exception as exc:
            if self._stopping.is_set():
                return   # we are being stopped by that restart; the success stands
            self._handoff = None
            raise ManagerError(
                f"openCatalog {entry.version} is installed but the restart failed "
                f"({self._error_text(exc)}); restart it from openHop's Plugins page") from None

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

    # --------------------------------------------------------- stored wheels ----

    def _managed(self, plugin_id: str) -> bool:
        return plugin_id in self._installed or plugin_id == PLUGIN_ID

    async def _refresh_wheel_shas(self) -> None:
        """For `adoptable`: hash openHop's stored wheel of each unmanaged plugin whose
        installed version is the catalogue's (cached, so normally no hashing at all)."""
        client = self._client
        cat = client.cached if client is not None else None
        want = []
        for pid, r in self._rows.items():
            e = cat.get(pid) if cat is not None else None
            if e is not None and not self._managed(pid) and _version_of(r) == e.version:
                want.append(pid)
        if not want:
            self._wheel_sha = {}
            return

        def hash_all() -> dict[str, Optional[str]]:
            return {pid: self._stored_wheel_sha(pid) for pid in want}

        self._wheel_sha = await asyncio.to_thread(hash_all)

    def _stored_wheel_sha(self, plugin_id: str) -> Optional[str]:
        """sha256 of the wheel openHop keeps in <plugins_root>/<id>/current/, or None when
        anything about it is unexpected. Blocking; cached by (path, size, mtime)."""
        if len(plugin_id) > MAX_PLUGIN_ID_LEN or not ID_RE.fullmatch(plugin_id):
            return None
        try:
            return self._read_stored_wheel_sha(plugin_id)
        except (OSError, ValueError, RuntimeError, IndexError) as exc:
            logger.debug("stored wheel of %s unreadable: %s", plugin_id, type(exc).__name__)
            return None

    def _read_stored_wheel_sha(self, plugin_id: str) -> Optional[str]:
        plugin_dir = self.data_dir.resolve().parents[1] / plugin_id
        releases = (plugin_dir / "releases").resolve(strict=True)
        current = (plugin_dir / "current").resolve(strict=True)
        # `current` must resolve (through its symlink) to a release under releases/.
        if current == releases or not current.is_relative_to(releases) or not current.is_dir():
            return None
        wheels = [p for p in current.iterdir() if p.name.endswith(".whl")]
        if len(wheels) != 1:
            return None
        path = wheels[0]
        # O_NOFOLLOW: no symlinked wheel; O_NONBLOCK: a FIFO can't block the open.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_WHEEL_BYTES:
                return None
            key = (str(path), st.st_size, st.st_mtime_ns)
            hit = self._hash_cache.get(plugin_id)
            if hit is not None and hit[:3] == key:
                return hit[3]
            digest = hashlib.sha256()
            total = 0
            for block in iter(lambda: fh.read(HASH_CHUNK), b""):
                total += len(block)
                if total > MAX_WHEEL_BYTES:
                    return None
                digest.update(block)
        sha = digest.hexdigest()
        self._hash_cache[plugin_id] = (*key, sha)
        return sha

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
        self._record_seq += 1
        self._record_seqs[entry.id] = self._record_seq
        self._wheel_sha.pop(entry.id, None)
        self._save_installed()

    def _load_last_update(self) -> Optional[dict[str, Any]]:
        """The last self-update (selfupdate.json), shown while it is the running version."""
        data = self._load_json(self._selfupdate_path)
        if (data is None or data.get("to") != __version__ or not isinstance(data.get("from"), str)
                or type(data.get("auto")) is not bool
                or not isinstance(data.get("at"), (int, float))):
            return None
        return {"from": _short(data["from"]), "to": __version__, "auto": data["auto"],
                "at": float(data["at"])}

    def _save_last_update(self, record: dict[str, Any]) -> None:
        try:
            atomic_write_json(self._selfupdate_path, record)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("selfupdate.json write failed: %s", type(exc).__name__)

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
            if pid == PLUGIN_ID:
                # openCatalog's own target is its newest GitHub release, not the catalogue.
                update = self._self_target(version) is not None
            elif entry is not None:
                try:
                    update = _newer(entry.version, version)
                except InvalidVersion:
                    update = False
            managed = self._managed(pid)
            name = _known_name(r) or (getattr(entry, "name", "") if entry is not None else "")
            adoptable = (entry is not None and not managed and version.strip() == entry.version
                         and self._wheel_sha.get(pid) == entry.sha256)
            older = (entry is not None and not managed
                     and _older_than_installed(entry.version, version))
            rows.append({"id": pid, "name": str(name or r.get("name") or pid),
                         "version": version, "enabled": bool(r.get("enabled")),
                         "state": str(r.get("state") or "").lower(),
                         "catalogue_version": entry.version if entry is not None else None,
                         "update_available": update, "managed": managed,
                         "adoptable": adoptable, "catalogue_older": older})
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
            "self": {
                "id": PLUGIN_ID,
                "version": __version__,
                "repository": SELF_REPOSITORY,
                "latest": self._self_latest,
                "update_available": self._self_target() is not None,
                "checked_at": self._self_checked_at,
                "error": self._self_error,
                "auto_update_self": self._auto_self,
                "auto_update_plugins": self._auto_plugins,
                "auto_update_plugins_paused": self._auto_plugins_paused,
                "auto_update_plugins_paused_why": self._auto_plugins_paused_why,
                "released_at": self._self_released_at,
                "auto_install_at": self._self_auto_at() if self._auto_self else None,
                "last_update": dict(self._last_update) if self._last_update else None,
            },
            "installed": self._installed_rows(cat),
            "manager": {"reachable": self._manager_ok, "error": self._manager_error},
            "job": dict(self._job) if self._job is not None else None,
            "job_busy": self._job_busy,
            "mailbox": {"processed": self._processed[-MAILBOX_RESULTS_KEPT:],
                        "results": json.loads(json.dumps(self._results))},
        }

    def _write_runtime(self) -> None:
        try:
            atomic_write_json(self._runtime_path, self.runtime_payload())
        except Exception:
            logger.exception("runtime.json write failed")
