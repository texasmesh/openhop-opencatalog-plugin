# openCatalog: design

openCatalog is an openHop Repeater plugin that installs and updates other
plugins from a GitHub-hosted catalogue. You install openCatalog once (by
uploading its wheel), and its page lets you browse the catalogue and
install, update, enable, disable or remove plugins.

## Two repositories

| Repo | Local path | What it holds |
|---|---|---|
| `zfouts/openhop-opencatalog-plugin` | `~/Development/openhop-opencatalog-plugin` | The plugin: Python service + static UI, built into a wheel by CI |
| `zfouts/opencatalog` | `~/Development/opencatalog` | The catalogue: `catalogue.json`, its JSON schema, a validator, and CI that validates every PR |

The plugin reads `https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json`
by default. **Anyone can run their own catalogue:** fork `zfouts/opencatalog`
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
      "repository": "zfouts/openhop-openbot-plugin",// required, owner/repo, unique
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

Updating openCatalog itself works the same way. The service writes the
result to runtime.json **before** asking the manager to restart it.
openCatalog refuses to disable or uninstall itself from its own page;
openHop's Plugins page does that.

## Contracts

### config.json (defaults)

```json
{
  "schema_version": 1,
  "catalogue_repo": "zfouts/opencatalog",
  "catalogue_ref": "main",
  "catalogue_url": "",
  "refresh_hours": 6
}
```

Resolving the catalogue source (service, `resolve_catalogue_source` in
`opencatalog/catalogue.py`):

- `catalogue_url` non-empty (stripped) → used as-is; it must be `https://` with a host,
  else the source is invalid (`catalogue.error`, no fetch). It is never rewritten.
- else `catalogue_repo` must match `REPO_RE` (≤ 100 chars) and `catalogue_ref` must match
  `^[A-Za-z0-9._/-]{1,100}$` with no `..` segment, no leading or trailing `/`, and no `//`;
  URL = `https://raw.githubusercontent.com/{repo}/{ref}/catalogue.json`.
- An empty/missing `catalogue_repo` → default `zfouts/opencatalog`; an empty ref → `main`.
- The **default source** is repo `zfouts/opencatalog`, ref `main`, with no URL override.

### `_cmd` mailbox (in config.json)

`"_cmd": {"id": "c-<ms>-<rand>", "action": "<action>", "args": {…}}`. Each
`id` runs once. Its result goes to `runtime.mailbox.results[id]` as
`{"ok": true, "result": …}` or `{"ok": false, "error": "…"}`, and the id is
appended to `runtime.mailbox.processed` (last 50 kept).

| action | args | result |
|---|---|---|
| `refresh` | | `{"plugins": n}`: re-fetches the catalogue now (at most once per 60 s; sooner returns the cached count) |
| `install` | `plugin_id`, `replace` (strict bool, default false) | `{"plugin_id", "version"}`. Refused when the id is already installed and not managed by openCatalog, unless `replace` is true (the UI asks for a typed confirmation) |
| `update` | `plugin_id` | `{"plugin_id", "from", "to"}`. Requires a managed plugin, the same `repository` as recorded at install, and a strictly greater PEP 440 version (no downgrades, no rollback in v1) |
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
    "url": "…", "source": "zfouts/opencatalog@main" | "<the override URL>",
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
- C3: the entry for openCatalog's own id must have `repository ==
  zfouts/openhop-opencatalog-plugin`, else it is dropped.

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
- M3: `install`/`update` ids must be in the cached validated catalogue.
  Nothing installs or updates without a command (no auto-update in v1).
- M4: update: managed + same repository + strictly greater version (§ above).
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
