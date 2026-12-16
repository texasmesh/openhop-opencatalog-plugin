# Setup

For openHop Repeater 1.1.4 or newer, which has the Plugins page.

## What you need

- An openHop Repeater 1.1.4+.
- The wheel `openhop_opencatalog_plugin-<version>-py3-none-any.whl` from the
  [latest release](https://github.com/texasmesh/openhop-opencatalog-plugin/releases).
- Internet from the repeater host: `raw.githubusercontent.com` for the
  catalogue and `github.com` for the plugin wheels.

## Step 1. Install the wheel

On **Plugins**, choose **Install** and upload the wheel. Creating the
environment takes a minute or two on a Raspberry Pi. **openCatalog** then
appears as `DISABLED`.

## Step 2. Enable it and open its page

Press **Enable**, then open the plugin's page. The status at the top says
when the service is running and has read the catalogue. If it says the
service isn't running, enable or restart the plugin on the **Plugins** page.

## Step 3. Install a plugin

On **Browse**, find a plugin and press **Install**. openCatalog downloads the
pinned wheel, checks its SHA-256 and manifest, installs it through openHop
and enables it. Progress shows on the page.

If a plugin with that id is already installed from somewhere else (for
example you uploaded it yourself), its row says it isn't managed by openCatalog
and offers **Manage with openCatalog**:

- If the installed copy is byte-for-byte the release the catalogue lists (the
  checksums match), openCatalog just takes it over. Nothing is reinstalled and
  the plugin keeps running.
- Otherwise it offers to reinstall it from the catalogue. The plugin's settings
  and data are kept, it is offline briefly, and you type its id to confirm.

## Step 4. Update plugins, and openCatalog

**Installed** lists every plugin on the repeater. When the catalogue has a
newer version of one, it shows **Update to** and the new version number. Press it. A running
plugin is restarted. A version that isn't newer than the installed one is refused.

openCatalog is in that list too, but it updates from its own
[GitHub releases](https://github.com/texasmesh/openhop-opencatalog-plugin/releases),
not from the catalogue. It checks for a new release every 6 hours and when you
open the page; **Settings → Updates** shows what it found, with **Update now**
and **Check now**. The page reconnects when the service restarts.

Updates happen when you press the button, unless you turn on automatic updates
in **Settings → Updates**: **Update openCatalog automatically** and **Update
managed plugins automatically** are separate, and both start off. Automatic
updates follow the same rules (never a downgrade, never a different
repository), never touch a plugin openCatalog doesn't manage, and a version
that failed is tried again after 1 hour, then 6 hours, then once a day.
openCatalog installs its own new release automatically only 24 hours after it
(or any of its files) was published or last changed; **Update now** doesn't wait. Plugin updates are allowed
for the catalogue you turned them on with: change the catalogue and they pause
until you turn them on again.

Only plugins installed by openCatalog can be updated from it, and only from
the repository they were installed from. **Enable**, **Disable** and
**Remove...** work on every plugin except openCatalog itself, which you
manage on openHop's **Plugins** page. **Remove...** can also delete the
plugin's data, after you type its id.

## Run your own catalogue

A catalogue is a GitHub repository with a `catalogue.json` at its root.
Run your own to offer a private set of plugins, or to control which versions
get installed.

1. **Fork** [texasmesh/opencatalog](https://github.com/texasmesh/opencatalog). The fork keeps the schema, the validator and the CI workflow.
2. **Edit `catalogue.json` through pull requests.** Add or change an entry on a branch and open a PR to `main`. The entry format and the wheel rules are in the [catalogue README](https://github.com/texasmesh/opencatalog#listing-a-plugin). Every entry must be pinned: `version`, `wheel_url` and `sha256`.
3. **Keep the CI.** It validates every PR and rejects a bad entry, and for new or changed entries it downloads the wheel and checks its SHA-256 and manifest. openCatalog itself would only drop the bad entry with a warning.
4. **Protect `main`:** require a pull request, require the `validate` check to pass, require review, and don't allow direct pushes or force-pushes, admins included. Whoever can write to `main` decides what your repeaters install.
5. **Point openCatalog at it.** In openCatalog's **Settings**, set **Catalogue repository** to `your-name/your-fork` and **Branch or tag** to `main` (or another branch or tag). Save, then press **Refresh catalogue now**. The page shows a warning that plugins come from your repository, as a reminder that whoever controls it decides what this repeater can install. Use a branch or tag name: `refs/…` refs and bare commit SHAs are refused, because GitHub serves commits from forks under the parent repository's name.

The catalogue and the plugins moved from github.com/zfouts to github.com/texasmesh.
A repeater set to `zfouts/opencatalog` on `main` (the old default) uses the default catalogue,
automatic updates included; any other `zfouts/…` setting keeps working through GitHub's redirect.

Keep the `opencatalog` entry, if you list it, on repository
`texasmesh/openhop-opencatalog-plugin`. openCatalog drops an entry for itself
with any other repository, so it can't be redirected to a different source.

GitHub's `raw.githubusercontent.com` caches files, so a merged change can take
a few minutes to show up. **Refresh catalogue now** can't skip that cache. It
only re-reads the file, and at most once a minute.

A **Catalogue URL** (any HTTPS address of a schema-2 file) overrides the
repository. It shows a warning banner on every view. Prefer a repository.
