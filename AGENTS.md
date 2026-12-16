# AGENTS.md

Instructions for AI coding agents (Claude Code, Codex, Copilot and others)
working in this repository. People are welcome to read it too.

Follow [CONTRIBUTING.md](https://github.com/texasmesh/.github/blob/main/CONTRIBUTING.md).
The rules below are the ones agents most often get wrong.

## Setup and checks

```sh
python -m pip install -e ".[dev]"
python -m ruff check .
python -m pytest -q
python scripts/check_site_docs.py
```

All three must pass before you say the work is done. CI runs the same
commands. Report what you ran and the result; don't say tests pass without
running them.

## Standards to follow

Read these before changing code, and follow them. They are the project's
standards, not suggestions; where they differ from your habits, they win.

- **[openHop plugin facts](https://github.com/texasmesh/openhop-plugin-starter/blob/main/docs/GUIDE.md)**
  (the starter's `docs/GUIDE.md`).
  This repository has no local copy.
  The rules agents most often break:
  - The page shares openHop's admin origin. Build DOM with `h()` in
    `ui/js/api.js` and set text with `textContent`. Never use `innerHTML`,
    inline script or style, or load anything from another site.
  - Never ask for or store an openHop API token. openCatalog doesn't use one;
    a feature that seems to need one starts with an issue.
  - Read the whole saved config, change it, and save all of it back.
    Write `runtime.json` atomically.
  - Stop quickly on SIGTERM; persist state before anything that restarts the
    plugin.
  - A new `ui/` subdirectory needs its own line in
    `[tool.setuptools.data-files]` in `pyproject.toml`.
- **`docs/DESIGN.md`:** what openCatalog is for, its security requirements,
  and the contracts for `config.json`, the `_cmd` mailbox, `runtime.json`,
  `installed.json` and `mailbox.json`. Change a shape only with a migration
  that runs once on upgrade, a test for it, and an Upgrade note. The hard
  limits:
  - Install only pinned entries. Every entry carries `version`, `wheel_url`
    and `sha256`; never install an unpinned "latest release".
  - The page sends a plugin id only. The browser never supplies a URL,
    version or hash, and openCatalog's own update source (`SELF_REPOSITORY`
    in `opencatalog/constants.py`) is never configurable.
  A change that goes against DESIGN.md starts with an issue, and updates it in
  the same PR.
- **`docs/ATTRIBUTION.md`, `about/about.toml` and the starter's
  `docs/ABOUT.md`:** what leaves the repeater, and third-party licenses.
  Any new destination, data sent, dependency, font or bundled asset is added
  to `ATTRIBUTION.md` and `about/about.toml` in the same PR. `docs/ABOUT.md`
  describes the `about.toml` format.
- **No radio:** openCatalog never transmits on the mesh. Downloads keep their
  size caps, deadlines and refresh limits from DESIGN.md; don't add a network
  path around them.
- **User docs** follow the starter's
  [`docs/SITE.md`](https://github.com/texasmesh/openhop-plugin-starter/blob/main/docs/SITE.md):
  write for someone running a repeater. `docs/site.json` lists the pages
  published on openbot.party. `docs/USING.md` and `docs/SETUP.md` are the
  user pages.
- **Match the code around you:** its naming, structure, error handling and
  test style.

## Tests are required

- Every behaviour change gets a test. A bug fix gets a test that fails
  without the fix: run it before the fix and see it fail.
- Tests run offline and give the same result every time. Fake the network
  and the clock; never call real services or a real radio.
- Never delete, skip, or loosen a test (`xfail`, wider tolerances, weaker
  asserts) to make the suite pass. If a test is wrong, say so and explain.
- Anything that downloads or installs needs a test showing its limit holds
  (size cap, deadline, hash check).

## Scope

- Change only what the task needs. No drive-by refactors, renames or
  reformatting.
- Don't add dependencies without asking.
- Don't bump the version or edit release sections of `CHANGELOG.md`. Add an
  entry under `## Unreleased` instead.
- New docs pages that should appear on openbot.party go in `docs/site.json`
  (see the plugin starter's `docs/SITE.md` for the rules).
- Don't hand-edit `ui/about.json`. Edit `about/about.toml`, then regenerate:
  `python -m build --wheel`, `python scripts/make_sbom.py dist/*.whl --out
  dist/sbom.cdx.json`, then `python scripts/make_about.py --sbom
  dist/sbom.cdx.json --out ui/about.json`. CI only warns when the committed
  copy is stale; keep it current anyway.

## Data and secrets

- Never commit or print secrets, keys, or real mesh data (node names,
  positions, messages).
- In examples and tests, use the callsign `N0CALL` and made-up node names.

## Pull requests

Fill in the PR template, including the **AI use** section. The person who
opens the PR answers for it, so make the description say what changed, why,
and exactly how it was tested.
