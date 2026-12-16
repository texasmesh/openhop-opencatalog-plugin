# Using openCatalog

How to set up and run openCatalog. What it does and how to install it are in the
[README](../README.md).

## Settings

| Setting | Default | Meaning |
|---|---|---|
| Catalogue repository | `zfouts/opencatalog` | A GitHub `owner/repo` that holds a `catalogue.json` |
| Branch or tag | `main` | The ref to read |
| Catalogue URL | empty | Advanced: any HTTPS URL to a schema-2 catalogue file. When set, it overrides the repository and branch. |
| Refresh every (hours) | `6` | How often to re-read the catalogue, from 1 to 168 |

openCatalog reads `https://raw.githubusercontent.com/<repository>/<branch>/catalogue.json`.
**Refresh catalogue now** re-reads it at once, at most once a minute. Opening the page also re-reads it if the copy openCatalog has is more than 10 minutes old, so new plugins and versions show up without waiting for the next scheduled refresh.

### Use your own catalogue

Fork [zfouts/opencatalog](https://github.com/zfouts/opencatalog), then set
**Catalogue repository** to `your-name/your-fork` and **Branch or tag** to the
branch you list plugins on. Save, and press **Refresh catalogue now**. While a
custom repository is in use, the page shows a warning naming it. Use a branch
or tag name: pull-request refs and bare commit SHAs are refused. See
[docs/SETUP.md](SETUP.md#run-your-own-catalogue) for the full steps.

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

The design and the full list of checks are in [docs/DESIGN.md](DESIGN.md).
