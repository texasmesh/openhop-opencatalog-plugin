# Licenses and attribution

openCatalog is free software under the [MIT License](../LICENSE).
Copyright (c) 2026 openhop-opencatalog-plugin contributors.

The plugin page shows the same information on its **About** tab, from
[`about/about.toml`](../about/about.toml).

## Data and services

openCatalog talks to these services. Each has its own terms.

| Service | Used for | License and terms |
|---|---|---|
| [GitHub](https://github.com/) | The catalogue (raw.githubusercontent.com), plugin wheels (GitHub Releases), openCatalog's own release list (api.github.com), and the plugin logos the catalogue lists | GitHub's raw file hosting, REST API, release downloads and image hosts, under [GitHub's terms](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service). |
| A catalogue you choose (optional) | The plugin list, when Settings names another GitHub repo or a catalogue URL | Under its operator's terms. Whoever runs a catalogue decides what this repeater can install. |

The default catalogue is [texasmesh/opencatalog](https://github.com/texasmesh/opencatalog),
open source under the MIT license.

## What leaves the repeater

Nothing is sent anywhere unless a feature that needs it is in use. No
telemetry.

| To | What is sent | When |
|---|---|---|
| GitHub (raw.githubusercontent.com) | A GET for `catalogue.json` from `texasmesh/opencatalog` on `main`, or the repo and branch or tag set in Settings. User-Agent `openhop-opencatalog`. Nothing about this repeater or its plugins is sent. | At start, every `refresh_hours` (default 6), on **Refresh catalogue now** (at most once a minute), when the source changes, and before an install or update if the copy is over 10 minutes old |
| A catalogue URL you set (optional) | The same GET, to that HTTPS URL instead of GitHub | As above, only while `catalogue_url` is set |
| GitHub's API (api.github.com) | A GET for the list of openCatalog's own releases (`repos/texasmesh/openhop-opencatalog-plugin/releases`), unauthenticated. User-Agent `openhop-opencatalog`. Nothing about this repeater or its plugins is sent. | At start, every 6 hours, on **Check now** (at most once a minute), when you open the page and the last check is over 10 minutes old, and before updating openCatalog if the last check is over 10 minutes old |
| GitHub Releases (github.com, redirected to release-assets.githubusercontent.com) | A GET for the plugin's release wheel at the `wheel_url` the catalogue lists, or for openCatalog's own release wheel and its `.sha256` file. User-Agent `openhop-opencatalog`. | When you install or update a plugin on the page, or hand one to openCatalog and it has to be reinstalled; when an automatic update you turned on runs; the `.sha256` file when a release check finds a newer openCatalog |
| openHop's plugin manager on this repeater (local socket `plugin-manager.sock`) | Requests to list plugins and read one's status, and to install a downloaded wheel (its local path), enable, disable, restart or uninstall a plugin. Stays on this machine. | Every 5 seconds for the plugin list; the rest when you ask for them on the page, or when an automatic update you turned on runs |
| From your browser: GitHub image hosts (raw.githubusercontent.com, github.com, avatars.githubusercontent.com, user-images.githubusercontent.com) | Requests for the plugin logos the catalogue lists, sent with no Referer. Other hosts are never loaded. | While the page shows a plugin that has a logo |

Nothing else; no telemetry.

## Software

openCatalog's service uses the Python standard library and one package
(installed by openHop's plugin manager):

| Package | License | Notes |
|---|---|---|
| [packaging](https://github.com/pypa/packaging) | Apache-2.0 OR BSD-2-Clause | Comparing plugin versions (PEP 440) |

The full list, with versions and licenses, is in the SBOM (`sbom.cdx.json`,
CycloneDX) attached to each [release](https://github.com/texasmesh/openhop-opencatalog-plugin/releases)
and summarised on the About tab.

openCatalog runs as a plugin of openHop Repeater ([openhop-dev](https://github.com/openhop-dev)).

## Fonts

The page and panel titles use [Michroma](https://github.com/googlefonts/Michroma-font)
(`ui/fonts/Michroma-Regular.ttf`), Copyright 2011 The Michroma Project
Authors, under the [SIL Open Font License 1.1](../ui/fonts/OFL.txt). The page
loads no web fonts or scripts from other sites.

## Logo

The openCatalog logo (`assets/logo.png`, and `ui/logo.png` and `ui/icon.png`)
was provided by the project owner. It is part of this project, under its
license.

## Acknowledgements

- [openHop's plugin catalogue](https://github.com/openhop-dev/openhop-plugin-catalogue):
  openCatalog reads the same schema-2 format, so an entry works in both, and
  its checks on catalogue entries and wheel URLs follow openHop's.
- [openHop Repeater](https://github.com/openhop-dev), whose plugin manager does
  the installing. openCatalog is one of its plugins.
- [OpenBot](https://github.com/texasmesh/openhop-openbot-plugin), whose page and
  service set the pattern openCatalog follows: commands through the plugin's
  settings, state through `runtime.json`, and updates through openHop's plugin
  manager.

## Disclaimer

openCatalog and every plugin it installs are open-source software with no
warranty, and we aren't responsible for what happens when you run them. That
includes plugins from our own catalogue. We do everything we can to make sure
nothing malicious gets in, and we test and run what we list ourselves, but
we're human: mistakes happen, and any software can have bugs or security holes
nobody has found yet.

openHop plugins aren't sandboxed. They run with your repeater's full
permissions, so do your own checks before you install anything. That goes
double for other catalogues: if you point openCatalog at a fork of ours or
someone else's, we haven't looked at what it lists. Whoever controls a
catalogue decides what your repeater installs, so only use one run by someone
you trust.

openCatalog and the opencatalog catalogue are open source under the MIT
license, provided as is, with no warranty. We're not affiliated with or
endorsed by the openHop project.
