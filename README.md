<p align="center"><img src="assets/logo.png" alt="openCatalog" width="360"></p>

# openhop-opencatalog-plugin

**openCatalog** is a plugin for the [openHop](https://openhop.dev) Repeater
that installs and updates other plugins from a GitHub-hosted catalogue. You
install it once by uploading its wheel. After that, its page lists the
plugins in the catalogue and installs, updates, enables, disables or removes
them, and updates openCatalog itself.

It needs openHop Repeater 1.1.4 or newer.

## Features

- **Browse:** search the catalogue by text or category, and install a plugin with one click
- **Installed:** every plugin on the repeater, with its version, whether it is enabled, and an **Update** button when the catalogue has a newer version. You can also enable, disable or remove a plugin there.
- **Settings:** the catalogue to read, how often to refresh it, and automatic updates. Point it at your own catalogue, or leave the default.
- **Pinned installs only:** a catalogue entry carries an exact version, wheel URL and SHA-256. openCatalog installs that file and nothing else, and refuses the install if the checksum or the wheel's own manifest doesn't match.
- **Updates itself from GitHub:** openCatalog checks its own [GitHub releases](https://github.com/zfouts/openhop-opencatalog-plugin/releases) every 6 hours and when you open the page, and installs a newer one when you press **Update now**, after checking it against the SHA-256 published with the release (this checks the download, not who made it).
- **Updates when you click, or automatically if you want:** two switches in **Settings → Updates**, both off by default, update openCatalog and the plugins it manages on their own. It never downgrades, and never touches a plugin it doesn't manage.
- **Takes over plugins you installed by hand:** **Manage with openCatalog** adopts a plugin in place when it is byte-for-byte the catalogue's release, with no reinstall and no restart. Otherwise it reinstalls it from the catalogue, keeping its settings and data, after you type its id to confirm.
- **Looks like openHop:** follows the theme you picked in openHop (all ten), with openHop's fonts, panels and controls.

The default catalogue is [zfouts/opencatalog](https://github.com/zfouts/opencatalog).

## Install

1. Download `openhop_opencatalog_plugin-<version>-py3-none-any.whl` from the [Releases page](https://github.com/zfouts/openhop-opencatalog-plugin/releases).
2. On the repeater's **Plugins** page, choose **Install** and upload the wheel.
3. Enable **openCatalog** and open its page.

From then on, openCatalog updates from its own GitHub releases: **Installed**, then **Update**, or **Settings → Updates → Update now**. (Before 1.2.0 it updated from the catalogue; a 1.1.x install reaches 1.2.0 that way once.) Step-by-step instructions are in [docs/SETUP.md](docs/SETUP.md).

openCatalog can't disable or remove itself. Use openHop's **Plugins** page for that.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Catalogue repository | `zfouts/opencatalog` | A GitHub `owner/repo` that holds a `catalogue.json` |
| Branch or tag | `main` | The ref to read |
| Catalogue URL | empty | Advanced: any HTTPS URL to a schema-2 catalogue file. When set, it overrides the repository and branch. |
| Refresh every (hours) | `6` | How often to re-read the catalogue, from 1 to 168 |
| Update openCatalog automatically | off | Install a newer openCatalog release from GitHub 24 hours after it, or any of its files, was published or last changed |
| Update managed plugins automatically | off | Install a newer stable catalogue version of each plugin openCatalog manages, from the catalogue it was turned on for (changing the catalogue pauses it). Plugins installed some other way are never touched. |

openCatalog reads `https://raw.githubusercontent.com/<repository>/<branch>/catalogue.json`.
**Refresh catalogue now** re-reads it at once, at most once a minute. Opening the page also re-reads it if the copy openCatalog has is more than 10 minutes old, so new plugins and versions show up without waiting for the next scheduled refresh.

### Use your own catalogue

Fork [zfouts/opencatalog](https://github.com/zfouts/opencatalog), then set
**Catalogue repository** to `your-name/your-fork` and **Branch or tag** to the
branch you list plugins on. Save, and press **Refresh catalogue now**. While a
custom repository is in use, the page shows a warning naming it. Use a branch
or tag name: pull-request refs and bare commit SHAs are refused. See
[docs/SETUP.md](docs/SETUP.md#run-your-own-catalogue) for the full steps.

## Listing a plugin

A plugin is listed by a pull request to the catalogue's `catalogue.json`.
Merging to `main` is the approval. The entry format, the wheel rules and the
update steps are in the [catalogue README](https://github.com/zfouts/opencatalog#listing-a-plugin).

## Security

openHop plugins aren't sandboxed. A plugin runs with the repeater's
privileges, and so does openCatalog. Keep this in mind:

- Whoever controls the catalogue repository's `main` branch decides what you can install. Only use catalogues you trust.
- A custom **Catalogue URL** shows a warning banner on every view, because it can point anywhere on the web.
- The SHA-256 pins the top-level wheel. It doesn't pin the Python packages that wheel depends on, which pip resolves when openHop installs it.
- The page never sends a URL, version or checksum. It asks the service to install a plugin id, and the service uses the entry in the catalogue it fetched itself.
- openCatalog's own updates come only from `zfouts/openhop-opencatalog-plugin`'s GitHub releases. That repository is built in: no setting or catalogue can change it. A catalogue that lists openCatalog is used only for fresh installs.
- Automatic updates are off by default. A catalogue you use with **Update managed plugins automatically** on can update the plugins openCatalog manages without asking, within the same rules as the **Update** button. Switching to another catalogue pauses it until you turn it on again.
- A release's SHA-256 is published with the release, so it checks the download, not who made it: whoever can publish a release of the repository can ship code. Automatic self-updates therefore wait 24 hours after a release is published. Releases aren't signed yet.

The design and the full list of checks are in [docs/DESIGN.md](docs/DESIGN.md).

## Development

```
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
```

## License

MIT, see `LICENSE`.
Licenses and attribution, outside services and what leaves the repeater: [docs/ATTRIBUTION.md](docs/ATTRIBUTION.md).
