# Changelog

## Unreleased

### Changed

- New logo and icon, cut out on a transparent background so they sit on
  light and dark pages alike.

## 1.2.3

### Changed

- The default catalogue is now [texasmesh/opencatalog](https://github.com/texasmesh/opencatalog), and openCatalog checks its own releases at [texasmesh/openhop-opencatalog-plugin](https://github.com/texasmesh/openhop-opencatalog-plugin/releases): the repos moved from github.com/zfouts. Links on the page and in the docs point there too.
- A repeater set to the old default (`zfouts/opencatalog` on `main`) uses the new default with no change on your part: it isn't shown as a custom catalogue, and automatic plugin updates you turned on for it keep running. Any other `zfouts/…` catalogue setting keeps working through GitHub's redirect.
- openCatalog still accepts its own updates, and its catalogue entry, from `zfouts/openhop-opencatalog-plugin`; that name will be retired in a later release.

## 1.2.2

### Changed

- A plugin openCatalog installed from github.com/zfouts keeps getting updates when its catalogue entry moves to the same repository under [github.com/texasmesh](https://github.com/texasmesh) (the repos are being transferred). After the first such update openCatalog records the texasmesh repository. Any other change of repository is still refused, including texasmesh back to zfouts.

## 1.2.1

### Changed

- openCatalog accepts its own catalogue entry, and its own updates, from [github.com/texasmesh](https://github.com/texasmesh) as well as github.com/zfouts: the repos are moving. Nothing else changes.

## 1.2.0

### Added

- **openCatalog updates itself from its own GitHub releases.** It checks [zfouts/openhop-opencatalog-plugin](https://github.com/zfouts/openhop-opencatalog-plugin/releases) every 6 hours and when you open the page, picks the newest stable release (never the rolling `edge` build), and installs it only after checking the wheel against the SHA-256 published with the release (this checks the download, not who made it). The repository is built in: no setting or catalogue can change it. The catalogue's openCatalog entry is now only for fresh installs. **1.1.x installs reach 1.2.0 through the catalogue once, as before; from 1.2.0 on, openCatalog updates from GitHub.**
- **Settings → Updates:** the version running, the newest release found and when openCatalog last checked, with **Update now** and **Check now** (at most once a minute). openCatalog's row on **Installed** shows **Update** when GitHub has a newer release.
- **Automatic updates, off by default.** **Update openCatalog automatically** installs a newer openCatalog release 24 hours after it (or any of its files) was last published or changed, so a bad release can be pulled before it spreads; **Update now** installs at once. **Update managed plugins automatically** installs a newer stable catalogue version of each plugin openCatalog manages, for the catalogue it was turned on for: change the catalogue and it pauses until you turn it on again. Plugins installed some other way are never touched, and a disabled plugin stays disabled. They run after a catalogue refresh or release check, plugins first and openCatalog last, one at a time, with the same progress meter as a manual update. They follow the same rules as **Update**: never a downgrade, never a different repository. A version that fails is tried again after 1 hour, then 6 hours, then once a day. The page shows automatic jobs as they run, and tells you when openCatalog updated itself.

### Changed

- openCatalog never downgrades itself: it installs a release only when it is newer than the version running.

## 1.1.2

Docs only; the plugin itself is unchanged.

- The user guide moved from the README to `docs/USING.md`. `docs/site.json` publishes it, with the licenses and data page, as this plugin's wiki on [openbot.party](https://openbot.party/plugins/opencatalog/), pinned to this release.
- CI checks `docs/site.json` and the pages it lists (`scripts/check_site_docs.py`).

## 1.1.1

### Fixed

- **Manage no longer downgrades a plugin.** Taking over a plugin installed some other way reinstalled whatever version the catalogue listed, even an older one. A plugin that updates itself (OpenBot) could be ahead of the catalogue, or GitHub's cache could still serve the catalogue from before a release, so Manage could put an older version in place. Now openCatalog refuses, and the row says **Newer than catalogue** instead of offering **Manage**.

## 1.1.0

- **About tab:** version, licence, what leaves the repeater, attribution and the software bill of materials (SBOM).
- **Fresh list when you open the page:** if the catalogue openCatalog has is more than 10 minutes old, opening the page re-reads it, so new plugins and versions show up without waiting for the next scheduled refresh.
- **Sortable tables.** Click a column heading to sort by it, and again to reverse; on a phone, use the **Sort by** menu above the table. The order stays while the page refreshes.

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
