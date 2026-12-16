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
- **Settings:** the catalogue to read, and how often to refresh it. Point it at your own catalogue, or leave the default.
- **Pinned installs only:** a catalogue entry carries an exact version, wheel URL and SHA-256. openCatalog installs that file and nothing else, and refuses the install if the checksum or the wheel's own manifest doesn't match.
- **Updates when you click:** nothing updates by itself in 1.0. It never downgrades.
- **Takes over plugins you installed by hand:** **Manage with openCatalog** adopts a plugin in place when it is byte-for-byte the catalogue's release, with no reinstall and no restart. Otherwise it reinstalls it from the catalogue, keeping its settings and data, after you type its id to confirm.
- **Looks like openHop:** follows the theme you picked in openHop (all ten), with openHop's fonts, panels and controls.

The default catalogue is [zfouts/opencatalog](https://github.com/zfouts/opencatalog).

## Install

1. Download `openhop_opencatalog_plugin-<version>-py3-none-any.whl` from the [Releases page](https://github.com/zfouts/openhop-opencatalog-plugin/releases).
2. On the repeater's **Plugins** page, choose **Install** and upload the wheel.
3. Enable **openCatalog** and open its page.

From then on, update openCatalog the same way as any other plugin: **Installed**, then **Update**. Step-by-step instructions are in [docs/SETUP.md](docs/SETUP.md).

openCatalog can't disable or remove itself. Use openHop's **Plugins** page for that.

## Guide

Setting it up, every setting, and what it stores and sends: [docs/USING.md](docs/USING.md), also at [openbot.party/plugins/opencatalog/guide](https://openbot.party/plugins/opencatalog/guide).

## Development

```
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
```

## License

MIT, see `LICENSE`.
Licenses and attribution, outside services and what leaves the repeater: [docs/ATTRIBUTION.md](docs/ATTRIBUTION.md).
