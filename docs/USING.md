# Using openCatalog

How to set up and run openCatalog. What it does and how to install it are in the
[README](../README.md).

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Catalogue repository | `texasmesh/opencatalog` | A GitHub `owner/repo` that holds a `catalogue.json` |
| Branch or tag | `main` | The ref to read |
| Catalogue URL | empty | Advanced: any HTTPS URL to a schema-2 catalogue file. When set, it overrides the repository and branch. |
| Refresh every (hours) | `6` | How often to re-read the catalogue, from 1 to 168 |
| Update openCatalog automatically | off | Install a newer openCatalog release from GitHub 24 hours after it, or any of its files, was published or last changed |
| Update managed plugins automatically | off | Install a newer stable catalogue version of each plugin openCatalog manages, from the catalogue it was turned on for (changing the catalogue pauses it). Plugins installed some other way are never touched. |

openCatalog reads `https://raw.githubusercontent.com/<repository>/<branch>/catalogue.json`.
**Refresh catalogue now** re-reads it at once, at most once a minute. Opening the page also re-reads it if the copy openCatalog has is more than 10 minutes old, so new plugins and versions show up without waiting for the next scheduled refresh.

### Use your own catalogue

Fork [texasmesh/opencatalog](https://github.com/texasmesh/opencatalog), then set
**Catalogue repository** to `your-name/your-fork` and **Branch or tag** to the
branch you list plugins on. Save, and press **Refresh catalogue now**. While a
custom repository is in use, the page shows a warning naming it. Use a branch
or tag name: pull-request refs and bare commit SHAs are refused. See
[docs/SETUP.md](SETUP.md#run-your-own-catalogue) for the full steps.

## Listing a plugin

A plugin is listed by a pull request to the catalogue's `catalogue.json`.
Merging to `main` is the approval. The entry format, the wheel rules and the
update steps are in the [catalogue README](https://github.com/texasmesh/opencatalog#listing-a-plugin).

## Security

openHop plugins aren't sandboxed. A plugin runs with the repeater's
privileges, and so does openCatalog. Keep this in mind:

- Whoever controls the catalogue repository's `main` branch decides what you can install. Only use catalogues you trust.
- A custom **Catalogue URL** shows a warning banner on every view, because it can point anywhere on the web.
- The SHA-256 pins the top-level wheel. It doesn't pin the Python packages that wheel depends on, which pip resolves when openHop installs it.
- The page never sends a URL, version or checksum. It asks the service to install a plugin id, and the service uses the entry in the catalogue it fetched itself.
- openCatalog's own updates come only from `texasmesh/openhop-opencatalog-plugin`'s GitHub releases. That repository is built in: no setting or catalogue can change it. A catalogue that lists openCatalog is used only for fresh installs.
- Automatic updates are off by default. A catalogue you use with **Update managed plugins automatically** on can update the plugins openCatalog manages without asking, within the same rules as the **Update** button. Switching to another catalogue pauses it until you turn it on again.
- A release's SHA-256 is published with the release, so it checks the download, not who made it: whoever can publish a release of the repository can ship code. Automatic self-updates therefore wait 24 hours after a release, or any of its files, is published or changed. Releases aren't signed yet.

The design and the full list of checks are in [docs/DESIGN.md](DESIGN.md).
