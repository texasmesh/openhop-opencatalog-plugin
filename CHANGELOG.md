# Changelog

Each release's section here is copied into its GitHub release notes, which
openHop's update card shows before you update.

## 1.0.0

The first release. Browse a GitHub-hosted plugin catalogue and install,
update, enable, disable or remove plugins from one page on your repeater.
Needs openHop Repeater 1.1.4 or newer.

### Added

- **Browse:** search the catalogue and install a plugin with one click.
- **Installed:** every plugin on the repeater, with an **Update** button when the catalogue has a newer version, and enable, disable and remove.
- **Settings:** choose the catalogue by GitHub repository and branch (default `zfouts/opencatalog` on `main`), or by an advanced URL override, and set the refresh interval.
- **Pinned installs:** only catalogue entries with a version, wheel URL and SHA-256 can be installed. The checksum and the wheel's manifest id and version are checked before anything is installed.
- **Safe replacement:** installing over a plugin from another source needs you to type its id to confirm **Replace**. Updates never downgrade.
- **Self-update:** openCatalog updates itself from the catalogue. It can't disable or remove itself.
- **Updates on request:** nothing updates automatically.
