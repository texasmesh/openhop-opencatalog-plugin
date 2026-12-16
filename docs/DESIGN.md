# openCatalog: design

openCatalog is an openHop Repeater plugin that installs and updates other
plugins from a GitHub-hosted catalogue. You install openCatalog once (by
uploading its wheel), and its page lets you browse the catalogue and
install, update, enable, disable or remove plugins.

## Two repositories

| Repo | Local path | What it holds |
|---|---|---|
| `texasmesh/openhop-opencatalog-plugin` | `~/Development/openhop-opencatalog-plugin` | The plugin: Python service + static UI, built into a wheel by CI |
| `texasmesh/opencatalog` | `~/Development/opencatalog` | The catalogue: `catalogue.json`, its JSON schema, a validator, and CI that validates every PR |

The plugin reads `https://raw.githubusercontent.com/texasmesh/opencatalog/main/catalogue.json`
by default. **Anyone can run their own catalogue:** fork `texasmesh/opencatalog`
(or start one with the same layout), then set openCatalog's `catalogue_repo`
to `owner/repo` (and `catalogue_ref` to a branch or tag, default `main`).
openCatalog reads `https://raw.githubusercontent.com/<owner>/<repo>/<ref>/catalogue.json`.
`catalogue_url` is an advanced override (any HTTPS URL to a schema-2 file). When
it is non-empty it wins over the repo. A
plugin is listed by a PR to `catalogue.json`. Merging the PR to `main` is
the approval step; there is no build or publish step.

## Catalogue format

This is the same **schema 2** as openHop's official catalogue
(`openhop-dev/openhop-plugin-catalogue`), so an entry is portable both ways
and OpenBot's CI `catalogue-entry.json` works as-is.

```json
{
  "schema": 2,
  "plugins": [
    {
      "id": "openhop.openbot",                      // required, ^[a-z0-9][a-z0-9._-]*$, unique
      "name": "OpenBot",                            // required
      "description": "…",                           // required (may be "")
      "repository": "texasmesh/openhop-openbot-plugin",// required, owner/repo, unique
      "category": "bot",                            // optional
      "logo": "https://…",                          // optional, https only
      "homepage": "https://…",                      // optional, https only
      "tags": ["mesh"],                             // optional, list of strings
      "distribution": "openhop-openbot-plugin",     // optional
      "source_revision": "<40 hex>",                // optional
      "min_repeater_version": "1.1.4",              // optional
      "version": "2.1.0",                           // required
      "wheel_url": "https://github.com/<repository>/releases/download/<tag>/<name>-<version>-….whl", // required
      "sha256": "<64 lowercase hex>"                // required
    }
  ]
}
```

**Pinned only:** every entry must carry `version`, `wheel_url` and
`sha256`. openCatalog never installs an unpinned "latest release". The
`wheel_url` rules match openHop's `_validate_approved_wheel_url`: origin
`https://github.com`, path `/<repository>/releases/download/<tag>/<file>.whl`,
filename containing `-<version>-`, no query and no fragment.

## How the plugin works

openHop gives a plugin no SDK. It gets `OPENHOP_PLUGIN_ID` and
`OPENHOP_PLUGIN_DATA` in its environment, runs as the same OS user as the
plugin manager, and can reach the manager's unauthenticated
`plugin-manager.sock` (newline-delimited JSON: ops `list`, `status`,
`install{wheel_path}`, `enable`, `disable`, `restart`,
`uninstall{delete_data}`, …). OpenBot already self-updates through it.
openHop serves the plugin's static `ui/` and gives the page two
authenticated endpoints:

- `GET /api/plugins/settings?id=<id>` returns the config; `POST /api/plugins/settings {id, config, restart:false}` saves it
- `GET /api/plugins/runtime?id=<id>` returns the plugin's `runtime.json`

So the page and the service talk through files, the same way OpenBot does:

```
browser ──POST settings {_cmd}──▶ config.json ──poll 2s──▶ service
browser ◀──GET runtime────────── runtime.json ◀──write──── service
service ──AF_UNIX JSON──▶ plugin-manager.sock ──▶ openHop installs/enables
service ──HTTPS──▶ raw.githubusercontent.com (catalogue), github.com (wheels)
service ──HTTPS──▶ api.github.com (openCatalog's own releases, rev 3)
```

### Install / update flow (service side)

1. The `_cmd` asks for `install` or `update` with a **plugin id only**. The
   browser never supplies a URL, version or hash.
2. The service looks the id up in **its own** last validated catalogue
   (re-fetching if older than the cache TTL).
3. It downloads `wheel_url` into `<data>/downloads/` (HTTPS, redirects only
   to GitHub's release-asset host, 100 MiB cap, time budget), hashes while
   streaming, and rejects the file on a sha256 mismatch.
4. It opens the wheel as a zip, finds `share/openhop/plugins/<id>/openhop-plugin.json`
   (via the `*.data/data/` prefix), and requires manifest `id == entry.id`
   and `version == entry.version`.
5. It calls the manager: `install{wheel_path}`, then `enable{plugin_id}`.
   (For `update` of a running plugin: `install`, then `restart`.)
6. It records provenance in `<data>/installed.json` and deletes the wheel.

Updating openCatalog itself works the same way, except that since 1.2.0 the
entry comes from openCatalog's own GitHub releases, not the catalogue (revision 3).
The service writes the result to runtime.json **before** asking the manager to restart it.
openCatalog refuses to disable or uninstall itself from its own page;
openHop's Plugins page does that.

## Contracts

### config.json (defaults)

```json
{
  "schema_version": 1,
  "catalogue_repo": "texasmesh/opencatalog",
  "catalogue_ref": "main",
  "catalogue_url": "",
  "refresh_hours": 6,
  "auto_update_self": false,
  "auto_update_plugins": false
}
```

`auto_update_self` and `auto_update_plugins` (1.2.0, revision 3) must be real JSON bools;
a missing key or any other value means off (logged once per value).

Resolving the catalogue source (service, `resolve_catalogue_source` in
`opencatalog/catalogue.py`):

- `catalogue_url` non-empty (stripped) → used as-is; it must be `https://` with a host,
  else the source is invalid (`catalogue.error`, no fetch). It is never rewritten.
- else `catalogue_repo` must match `REPO_RE` (≤ 100 chars) and `catalogue_ref` must match
  `^[A-Za-z0-9._/-]{1,100}$` with no `..` segment, no leading or trailing `/`, and no `//`;
  URL = `https://raw.githubusercontent.com/{repo}/{ref}/catalogue.json`.
- An empty/missing `catalogue_repo` → default `texasmesh/opencatalog`; an empty ref → `main`.
- The **default source** is repo `texasmesh/opencatalog`, ref `main`, with no URL override.
- Legacy default (1.2.3): exactly repo `zfouts/opencatalog` with ref `main` (what 1.2.2 and
  older saved) resolves to the default source: same URL, source `texasmesh/opencatalog@main`,
  kind `default`. A plugin-updates binding (`auto_update_plugins_source`, S5) of exactly
  `https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json` counts as
  bound to the default URL (`catalogue.same_catalogue_url`). Only that pair, one way: any
  other `zfouts/` repo or ref is a custom source, fetched through GitHub's redirect.

### `_cmd` mailbox (in config.json)

`"_cmd": {"id": "c-<ms>-<rand>", "action": "<action>", "args": {…}}`. Each
`id` runs once. Its result goes to `runtime.mailbox.results[id]` as
`{"ok": true, "result": …}` or `{"ok": false, "error": "…"}`, and the id is
appended to `runtime.mailbox.processed` (last 50 kept).

| action | args | result |
|---|---|---|
| `refresh` | | `{"plugins": n}`: re-fetches the catalogue now (at most once per 60 s; sooner returns the cached count) |
| `check_update` | | `{"version", "latest", "update_available"}`: checks openCatalog's GitHub releases now (at most once per 60 s; sooner returns the last answer). 1.2.0 |
| `install` | `plugin_id`, `replace` (strict bool, default false) | `{"plugin_id", "version"}`. Refused when the id is already installed and not managed by openCatalog, unless `replace` is true (the UI asks for a typed confirmation) |
| `update` | `plugin_id` | `{"plugin_id", "from", "to"}`. Requires a managed plugin, the same `repository` as recorded at install, and a strictly greater PEP 440 version (no downgrades, no rollback in v1). For openCatalog's own id the target is its newest GitHub release (revision 3) |
| `enable` / `disable` | `plugin_id` | `{"plugin_id", "enabled"}` |
| `uninstall` | `plugin_id`, `delete_data` (strict bool, default false) | `{"plugin_id"}` |

`disable` and `uninstall` of openCatalog's own id are refused.

Long actions (`install`, `update`) run one at a time. Progress goes to
`runtime.job`, and a second request while a job runs is rejected with an
error.

### runtime.json

```json
{
  "version": "1.0.0",
  "updated_at": 1797030900.1,
  "catalogue": {
    "url": "…", "source": "texasmesh/opencatalog@main" | "<the override URL>",
    "kind": "default" | "repo" | "url",
    "default_url": true, "fetched_at": 1797030000.0, "error": null,
    "warnings": ["plugins[3] dropped: …"],
    "plugins": [ /* validated schema-2 entries, as dicts */ ]
  },
  "self": {"id": "opencatalog", "version": "1.0.0"},
  "installed": [
    {"id": "…", "name": "…", "version": "…", "enabled": true, "state": "running",
     "catalogue_version": "…" | null, "update_available": false, "managed": true}
  ],
  "manager": {"reachable": true, "error": null},
  "job": null | {"id": "<cmd id>", "action": "install", "plugin_id": "…",
                  "stage": "downloading|verifying|installing|enabling|restarting|done|failed",
                  "started_at": 0.0, "error": null},
  "mailbox": {"processed": ["…"], "results": {"<id>": {"ok": true, "result": {}}}}
}
```

`managed` is true when openCatalog installed the plugin (it appears in
`installed.json`). `catalogue.kind` is `default` (the default source),
`repo` (a custom GitHub repo) or `url` (a custom URL override). For both, the UI
shows a warning banner naming the source (security review #2: a custom ref can
serve attacker content from the default repo's name, so a neutral notice understates it).
`default_url` stays true exactly when `kind == "default"`.

### installed.json (provenance, `<data>/installed.json`)

```json
{"plugins": {"<id>": {"repository": "owner/repo", "version": "1.2.0", "sha256": "…",
                      "catalogue_url": "…", "installed_at": 1797030900.1}}}
```

### mailbox.json (`<data>/mailbox.json`)

`{"processed": ["c-…", …]}`, the last 200 ids, so a command never runs
twice across restarts.

## Security requirements

From the design-mode threat model. Every ticket that touches these must
honor them.

**Network**
- N1: default verifying TLS context. Catalogue fetch: HTTPS only, redirects
  only same-origin, 4 MiB cap, 30 s total deadline (bounded `read1` reads plus
  socket shutdown watchdog, as in openHop `catalogue.py::_bounded_chunks`).
- N2: wheel download: the URL must pass the approved-wheel rule; redirects only to
  `https://release-assets.githubusercontent.com` (or same origin); 100 MiB
  cap; 120 s deadline; check free disk ≥ 2× the cap before starting.
- N3: forced refresh ≤ 1 per 60 s; `refresh_hours` clamped to [1, 168];
  failed scheduled fetches back off (5 min doubling, ≤ refresh interval).

**Catalogue parsing**
- C1: validate as openHop `parse_catalogue` does for schema 2 (id regex, owner/repo,
  https logo/homepage, version, approved wheel URL, lowercase sha256,
  unique id/repository/wheel_url). An invalid entry is **dropped with a
  warning**; it does not reject the whole catalogue. A non-object, wrong schema, or
  `plugins` that isn't a list rejects the whole catalogue.
- C2: caps: name ≤ 64, description ≤ 2000, category ≤ 32, tags ≤ 16
  items of ≤ 32 chars, repository ≤ 100, URLs ≤ 500. An entry over a cap is dropped.
- C3: the entry for openCatalog's own id must have its `repository` in
  `SELF_REPOSITORIES` (exact match), else it is dropped. Since 1.2.1 that is
  `texasmesh/openhop-opencatalog-plugin` (canonical since 1.2.3) or
  `zfouts/openhop-opencatalog-plugin`: the repos moved to github.com/texasmesh, and
  `zfouts/` will be retired once the field has updated.

**Wheel handling**
- W1: download into a fresh `tempfile.mkdtemp()` dir (0700) under
  `<data>/downloads/`, opened `O_CREAT|O_EXCL|O_NOFOLLOW|O_WRONLY`, 0600;
  file name = URL basename matched against `^[A-Za-z0-9_.+-]+\.whl$` (no
  URL-decoding); sha256 while streaming; mismatch → error, file removed.
- W2: never extract. Reject: > 10 000 members, duplicate member names, any
  member with `..` segments, a leading `/`, or `\`; more than one member
  ending in `openhop-plugin.json`; the manifest not at
  `<anything>.data/data/share/openhop/plugins/<entry.id>/openhop-plugin.json`;
  manifest `file_size` > 64 KiB. Manifest `id`/`version` must equal the entry's.
- W3: re-hash the file immediately before IPC `install`; delete the temp dir
  in `finally`; clear `<data>/downloads/` at startup.
- W4: after install, the manager's `status` for the id must report the entry's
  `id` and `version`, else the job fails, with an error saying so.

**Mailbox**
- M1: only the listed actions; `args` must contain only the listed keys
  (unknown keys → error, so no `url`/`version`/`sha256` smuggling);
  `plugin_id` matches `^[a-z0-9][a-z0-9._-]*$`; bools must be real JSON bools.
- M2: command ids must match `^c-(\d{13})-[a-z0-9]{1,16}$`; a command whose
  ms timestamp is > 10 min old (or > 2 min in the future) is recorded as
  `expired` and not run. Processed ids are durable (`mailbox.json`).
- M3: `install`/`update` ids must be in the cached validated catalogue (except
  `update` of openCatalog itself, which uses its GitHub release: S1-S4).
  Nothing installs or updates without a command, unless the operator turned on an
  automatic update (S5).
- M4: update: managed + same repository + strictly greater version (§ above).
  "Same repository" (`catalogue.same_source`, 1.2.2): equal, exactly as before, or the
  same repo name moved by a GitHub transfer from an owner in `MOVED_OWNERS` to its new
  owner (`zfouts/<repo>` -> `texasmesh/<repo>` only; never the reverse, another repo name
  or another owner pair). Such an update records the new repository in installed.json,
  so later checks are exact again.
- M5: one job at a time; mailbox `results` keeps the last 50.

**UI**
- U1: every catalogue/runtime string goes in via `textContent`/`setAttribute`;
  no `innerHTML`, `insertAdjacentHTML`, or HTML built from template strings.
- U2: `homepage`/`logo` re-parsed with `new URL()`, `protocol === 'https:'`;
  links `target=_blank rel="noopener noreferrer"`; logos only from hosts
  `raw.githubusercontent.com`, `github.com`, `avatars.githubusercontent.com`,
  `user-images.githubusercontent.com`, loaded with `referrerpolicy="no-referrer"`;
  otherwise a letter placeholder.
- U3: `index.html` meta CSP: `default-src 'self'; script-src 'self';
  style-src 'self'; object-src 'none'; base-uri 'none'; img-src 'self'
  https://raw.githubusercontent.com https://github.com
  https://avatars.githubusercontent.com https://user-images.githubusercontent.com`.
- U4: a warning banner naming the source while `catalogue.kind != "default"`. Refs
  starting with `refs/` and bare 7–40-hex commit SHAs are rejected (fork commits are
  served under the parent repo's name); a typed
  confirmation (the plugin id) for `uninstall` with `delete_data` and for
  `install` with `replace`.

**Output**
- O1: error strings in runtime.json carry no tracebacks, tokens, or absolute
  paths outside the plugin data dir.

**Inherent to openHop, accepted:** no socket auth and no sandbox (any plugin
can do what openCatalog does); pip resolves a plugin's dependencies
unpinned; a TOCTOU window remains between our re-hash and the manager's
`stage_upload` copy of the wheel (openHop 1.1.5 copies it before acknowledging the
install), until openHop's IPC `install` accepts an `expected_sha256` (upstream ask). Deferred: an ed25519-signed catalogue.

## Revision 2 (second review: code review against openHop 1.1.5 + UX review)

These contracts override the sections above where they differ.

### openHop facts this relies on (checked against openHop 1.1.5 source and a live repeater)

- IPC `list` answers `{"plugins": [...]}`; `state` values are uppercase (`RUNNING`).
  openCatalog lowercases them in runtime.json.
- `restart` of our own id kills this process (SIGTERM to the process group, SIGKILL
  after 5 s) **before** the IPC call returns.
- `install` of a version already in `releases/<version>/` reuses that venv, and pip skips
  a wheel whose version is already installed. So reinstalling the same version does not
  replace the Python code. `uninstall(delete_data=false)` removes `releases/` and
  `state.json` and keeps `data/`.
- openHop keeps each installed wheel: `<plugins_root>/<id>/current/<wheel>.whl`, where
  `current` is a symlink to `releases/<version>` and `plugins_root =
  OPENHOP_PLUGIN_DATA.parents[1]`.
- POST settings replaces config.json wholesale (last writer wins) and never strips `_cmd`.
- Socket path: `<state>/plugin-manager.sock`, or, when that path is longer than 92 bytes,
  `/tmp/openhop-plugin-<sha256(path)[:16]>.sock` (storage.py). `OPENHOP_PLUGIN_SOCKET`
  overrides both.

### Taking over a plugin from another source ("Manage with openCatalog")

The `install` action with `replace: true` on an installed plugin that openCatalog doesn't manage:

- **Adopt** when the installed version equals the catalogue entry's version and the
  sha256 of the single `*.whl` in `<plugins_root>/<id>/current/` equals `entry.sha256`.
  The code is byte-identical, so nothing is installed or restarted. The service only records
  provenance. Result: `{"plugin_id", "version", "adopted": true}`.
- **Reinstall** otherwise: download and verify as usual, then `uninstall(delete_data=false)`
  → `install` → `enable` only if it was enabled before. Data is kept; the plugin is offline
  briefly. Result: `{"plugin_id", "version", "adopted": false}`. If the install fails
  after the uninstall, the error says the plugin was removed but its data kept, and that
  pressing Install again restores it.
- **Refused** (1.1.1) when the catalogue's version is older than the installed one, or
  the two can't be compared under PEP 440: a plugin's own updater may be ahead of the
  catalogue, or GitHub's cache may still serve the catalogue from before a release.
  Nothing is downloaded or removed.

runtime.json `installed[]` rows gain `adoptable: bool` (true exactly when the Adopt
condition holds; computed by the service, with the hash cached by (path, size, mtime)).
They also gain `name` from the catalogue when openHop's is missing, and
`catalogue_older: bool` (1.1.1): unmanaged, and take-over is refused as above. The page
shows "Newer than catalogue" instead of Manage.

### Jobs

- `job` gains `stages` (the ordered list of stages this job will run, ending in `done`), `failed_stage` (the stage that was running when the job failed; null otherwise)
  and `plugin_name`.
- Stages are only those that apply: install = downloading → verifying → installing →
  enabling (only when enabling) → done; update = … → installing → restarting (only if
  enabled) → done; reinstall-replace adds `removing` before `installing`.
- Provenance is recorded right after `install` plus the W4 status check, **before**
  enable/restart, so a failed enable leaves the plugin managed (the job still fails).
- **Self-update hand-off:** the service records success in mailbox.json and runtime.json,
  sets a hand-off flag, then calls `restart`. Cancellation or SIGTERM after the hand-off must
  not overwrite that result. On SIGTERM the process must exit within 1 s, even if a worker
  thread is blocked (flush state, then `os._exit(0)`).

### Service behaviour

- The heartbeat (runtime.json write every 5 s) is independent of the manager `list` call.
  A slow `list` never stops the heartbeat; the last known list is kept, with `manager.error`
  set if it fails.
- When the resolved catalogue source changes, the service fetches it immediately, without the
  60 s forced-refresh limit.
- installed.json records whose id is no longer in the manager's list are dropped (after a
  successful list only).
- IPC timeouts: `enable`/`restart`/`uninstall` 450 s (openHop may rebuild a venv: up to 420 s); `install`
  as before.

### Command ids (UI)

`c-<ms>-<rand>` where `<ms>` comes from the **repeater's** clock:
`round(rt.updated_at*1000 + (Date.now() - beatSeenAt))`. Settings → Save keeps an
unprocessed `_cmd`. `sendCmd` doesn't overwrite a `_cmd` that isn't in
`runtime.mailbox.processed` yet. It waits (polling) up to 15 s, then gives up with an error.
"Update all" is page-side: one `update` command per plugin, sent after the previous job
finishes.

## Revision 3 (1.2.0): self-update from GitHub, automatic updates

These contracts override the sections above where they differ.

openCatalog no longer updates itself from the catalogue. The catalogue's `opencatalog`
entry stays (and C3 still pins its repository) but is used only for fresh installs. A 1.1.x
install reaches 1.2.0 through the catalogue once; from then on it updates from its own
GitHub releases. Managed plugins keep updating from the version the catalogue pins.

### Security requirements

**Self-update** (`opencatalog/selfupdate.py`, `Service._cmd_update_self`)
- S1: the source is the constant `SELF_REPOSITORY` (`texasmesh/openhop-opencatalog-plugin`),
  never configurable; no config key, catalogue or fork can change it. The release list is
  `GET https://api.github.com/repos/<SELF_REPOSITORY>/releases?per_page=30`. A release is
  usable only when `draft` and `prerelease` are both JSON `false`, its tag is not `edge`,
  the tag (minus a leading `v`) is a PEP 440 version with no pre/dev/local part, it has
  exactly one asset named `openhop_opencatalog_plugin-*.whl` and exactly one asset named
  `<that wheel>.sha256`, the wheel URL passes `validate_wheel_url(repo, version, url)` for
  one of `SELF_REPOSITORIES` (1.2.3: the list is asked of `texasmesh/`; 1.2.1 and 1.2.2
  still ask `zfouts/`, which GitHub redirects, and get assets named under `texasmesh/`)
  with the release's own tag and asset name, and the `.sha256` URL is the wheel URL plus
  `.sha256`. The newest usable release by PEP 440 order wins; others are skipped
  silently. A body that isn't a JSON array is an error.
- S2: network: the release list's origin must be exactly `https://api.github.com`
  (no port, no userinfo); redirects only to the same origin; 2 MiB cap
  (`MAX_RELEASES_JSON_BYTES`); 30 s deadline (N1's machinery). Checked every 6 h
  (`SELF_CHECK_INTERVAL_S`), failures backing off from 5 min, doubling, capped at 6 h.
  Every request counts against one shared last-attempt time: at most one per 60 s, whoever
  asks (scheduled, `check_update`, or before an update), judged again after taking the
  check lock so concurrent callers never both ask GitHub. Forced checks (`check_update`) may
  ignore the failure backoff but not the 60 s spacing. The page asks for one when it opens
  and the last good check is over 10 min old by the service's clock (as the 1.1.0 catalogue
  re-read does). An update re-checks first only when the last good answer is over 10 min old
  (`CACHE_TTL_S`), the 60 s spacing allows it and no failure backoff is running; otherwise,
  or if that fails, it uses the last good answer (an error when there has been none).
- S3: the sha256 comes only from the release's `.sha256` asset, fetched from
  `https://github.com` (redirects only to the same origin or the release-asset host, as N2),
  ≤ 1 KiB (`MAX_SHA_FILE_BYTES`), 30 s. It must be ASCII: one line of exactly 64 lowercase
  hex, optionally followed by one or two spaces, an optional `*`, and the wheel's own file
  name; one trailing `\n` allowed. Anything else is an error, not a fallback to an older
  release. It is fetched only when the newest release is newer than the running version.
- S4: install only when the release is strictly newer (PEP 440) than both the running
  `__version__` and the version openHop's manager reports for our id; uncomparable versions
  are refused. The release becomes a `CatalogueEntry` (id `opencatalog`, name "openCatalog",
  repository: the one of `SELF_REPOSITORIES` its wheel URL is under) and goes through the
  unchanged pipeline: N2/W1 download and sha256, W2 wheel checks (manifest `id`/`version` must equal the release's), W3 re-hash,
  install, W4 status, provenance (installed.json `catalogue_url` is the release-list URL),
  then the restart hand-off.
- S6: a GitHub failure or junk answer is recorded as `self.error` in runtime.json (O1: a
  short message, "internal error" for anything unexpected) and shown on the page; it never
  raises out of the service loop. The last good answer is kept.

**Automatic updates** (`Service._auto_update`)
- S5: both toggles are off by default and must be JSON `true` to be on.
  - `auto_update_plugins` is bound to a catalogue: the page stores the resolved catalogue
    URL in `auto_update_plugins_source` only in a save that turns the toggle from off to on;
    any other save keeps the stored value. While the configured source resolves to another
    URL, or the key is missing (a config from before this rule, or edited by hand), the
    toggle counts as off: `self.auto_update_plugins_paused`, with
    `auto_update_plugins_paused_why` `"source_changed"` or `"unbound"`, logged once. The page
    shows the toggle off with a banner worded for the reason; ticking it and saving binds it
    to the current source.
    The old default URL counts as the default URL (1.2.3; § Resolving the catalogue source).
  - A run is due after a successful catalogue fetch (scheduled, forced, or for a new
    source), after a successful release check, when a toggle is switched on, or when a retry
    (below) or a waiting openCatalog release (S7) comes due; never on a plain loop tick.
  - Plugins first, sorted by id, then openCatalog last (its restart ends the run).
  - Plugins: only ids in installed.json (managed), present in the manager's list, whose
    catalogue entry has the recorded repository (M4's `same_source`) and a strictly newer PEP 440 version with no
    pre-release, dev or local part (unless the installed version already has one); never
    an unmanaged plugin, never a take-over. If the plugin list can't be read, the plugin
    step is skipped and the run is tried again in 60 s (`AUTO_LIST_RETRY_S`); turning the
    toggle off mid-run stops the plugin step. Neither skips the openCatalog step. Each runs through `_execute("update")`, so M4/M5
    and the `_cmd_update` rules apply unchanged; a disabled plugin is updated and stays
    disabled.
  - Self: only when `auto_update_self` is on, S4 holds and S7's delay has passed.
  - One job at a time (M5 lock). If a job is running, the rest of the run waits for a later
    poll. `runtime.job_busy` publishes the lock (written as soon as it is taken and
    released) and the page counts it as locked, so the gaps between and before automatic
    jobs never invite a doomed click or stop "Update all".
  - Retries: a failed (plugin id, version) is tried again 1 h after its first failure, 6 h
    after its second, and 24 h after every later one (`AUTO_RETRY_STEPS_S`, in memory, lost
    on restart). The service schedules a run for the earliest retry, so it happens then
    without waiting for another trigger, but never sooner than 60 s
    (`AUTO_LIST_RETRY_S`) after a run: a retry that is due but could not be tried (no plugin
    list, no cached catalogue, the plugin's row missing) waits that long, so a run never
    repeats on every poll. A failure record (and its backoff step) is dropped only when the
    plugin was evaluated against a loaded catalogue and the catalogue no longer offers that
    version as an update (or no longer lists the plugin), or the plugin is no longer
    managed; openCatalog's own when a good release check no longer offers that version.
  - Each automatic job is written to `runtime.job` like a manual one, with an id
    `auto-<ms>-<n>` (never a valid `_cmd` id, so it can't be replayed through the mailbox)
    and `auto: true`. It appears at once with stage `starting` (before the lookup and list);
    a failure before the pipeline starts marks that job failed. Its result is logged; it is
    not written to the mailbox.
  - Before an automatic self-update's restart hand-off, the service waits up to 5 s
    (`HANDOFF_WAIT_S`) for running enable/disable/uninstall commands to finish.
  - Every self-update (manual or automatic) is recorded in `<data>/selfupdate.json`
    (`{"from", "to", "auto", "at"}`) before the restart; the new process reports it as
    `self.last_update` while `to` is its own version, and the page announces an automatic one.
- S7: an automatic self-update installs a release only 24 h (`AUTO_SELF_DELAY_S`, by the
  repeater's wall clock) after the latest of the release's `published_at` and the
  `updated_at` of its wheel and `.sha256` assets (`self.released_at`): GitHub lets the owner
  replace an asset after publishing without changing `published_at`. Any of the three
  missing or unparsable (ISO 8601 with a zone) means never automatically. **Update now**
  installs at once. The service schedules a run for that moment; the page shows it
  (`self.auto_install_at`).

### runtime.json

`self` grows to:

```json
"self": {"id": "opencatalog", "version": "1.2.0",
         "repository": "texasmesh/openhop-opencatalog-plugin",
         "latest": "1.2.1" | null, "update_available": false,
         "checked_at": 1797030900.1 | null, "error": null | "…",
         "auto_update_self": false, "auto_update_plugins": false,
         "auto_update_plugins_paused": false,
         "auto_update_plugins_paused_why": null | "source_changed" | "unbound",
         "released_at": 1797030000.0 | null, "auto_install_at": 1797116400.0 | null,
         "last_update": null | {"from": "1.1.1", "to": "1.2.0", "auto": true, "at": 0.0}},
"job_busy": false
```

`latest` is the newest usable release from the last good check (null when none);
`update_available` is S4's condition; `checked_at` is the service's clock at the last good
check. On openCatalog's own `installed[]` row, `update_available` now follows the GitHub
release, and `catalogue_version` stays the catalogue's (informational). `job` gains
`auto: bool` and the stage `starting`. `auto_update_plugins` is the effective value (on and
bound to the current source). `auto_install_at` is set while `auto_update_self` is on and a
newer release with a usable `released_at` waits (S7).

config.json gains `auto_update_plugins_source` (string, written by the page; S5).

### Network origins

| Origin | Used for | Redirects |
|---|---|---|
| `https://raw.githubusercontent.com` (or the configured catalogue URL) | the catalogue (N1) | same origin |
| `https://github.com` | wheels (N2) and openCatalog's `.sha256` assets (S3) | same origin or `release-assets.githubusercontent.com` |
| `https://api.github.com` | openCatalog's release list only (S2) | same origin |

### Accepted risks (revision 3)

- **The `.sha256` proves integrity, not authenticity.** It comes from the same release as
  the wheel, so it detects a corrupted or swapped download but not a malicious release.
  Anyone who can publish a release of `SELF_REPOSITORY` (a stolen session or token, or a
  compromised release workflow) can ship code that openCatalog installs. The mitigation
  for automatic installs is S7's 24 h delay, which gives time to notice and pull a bad
  release; it counts from the last change to the release's files, since GitHub lets the
  owner replace assets after publishing. A manual **Update now** has no delay. GitHub's
  immutable releases (assets locked once published) would close the asset-swap path
  further; signing releases (e.g. Sigstore or an ed25519 key pinned in the plugin) was
  considered and deferred.
- **The repository is bound by name only.** If the `texasmesh` or `zfouts` account or the
  repository were renamed, deleted and re-registered, or otherwise taken over, whoever holds
  the name controls openCatalog's self-update.
- **One inflated release freezes updates.** A release with a too-high version (say 99.0.0),
  by mistake or by an attacker, is installed and then every real release is older, so
  nothing newer is ever offered (no downgrades). Recovery is a manual wheel upload on
  openHop's Plugins page.
- **Catalogue owners can no longer hold openCatalog back.** Before 1.2.0 a catalogue could
  pin openCatalog at a version; now it updates from GitHub regardless of the catalogue.
