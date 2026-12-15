# Changelog

Each release's section here is copied into its GitHub release notes, which
openHop's update card shows before you update.

## 1.0.1

### Changed

- **Settings** now ends with **Read this first**: openCatalog and the plugins it installs come with no warranty; openHop plugins aren't sandboxed, so check what you install; whoever controls a catalogue decides what your repeater installs. The same disclaimer as on openbot.party.
- The page header says what openCatalog is for: installing and updating openHop plugins from a custom catalogue.

## 1.0.0

The first release. Browse a GitHub-hosted plugin catalogue and install,
update, enable, disable or remove plugins from one page on your repeater.
Needs openHop Repeater 1.1.4 or newer.

### Added

- **Browse:** search the catalogue, filter by category, and install a plugin with one click. Tap a plugin for its full description, logo, tags and links.
- **Installed:** every plugin on the repeater. Plugins with updates come first, with **Update** (showing from → to) and **Update all**. Enable, disable and remove are in each plugin's menu.
- **Take over plugins you installed by hand:** **Manage with openCatalog** adopts a plugin in place when it is byte-for-byte the catalogue's release (no reinstall, no restart). Otherwise it reinstalls it from the catalogue, keeping its settings and data.
- **Settings:** choose the catalogue by GitHub repository and branch (default `zfouts/opencatalog` on `main`), or by an advanced URL override, and set the refresh interval. A new source is fetched as soon as you save.
- **Pinned installs:** only catalogue entries with a version, wheel URL and SHA-256 can be installed. The checksum and the wheel's manifest id and version are checked before anything is installed. Updates never downgrade, and never switch a plugin to a different repository.
- **Self-update:** openCatalog updates itself from the catalogue, and reports the result after openHop restarts it. It can't disable or remove itself.
- **Clear progress and recovery:** a progress meter for each install or update, plain-language errors with **Try again**, and a way back when the service or openHop's plugin manager isn't answering.
- **Looks like openHop:** follows the theme you picked in openHop (all ten), with openHop's fonts, panels and controls, on desktop and phone.
- **Updates on request:** nothing updates automatically.
