"""Shared constants. See docs/DESIGN.md for where each one comes from."""

import re

PLUGIN_ID = "opencatalog"  # must equal openhop-plugin.json "id"
# openCatalog's own repository (security reqs C3, S1). The repos moved from github.com/zfouts
# to github.com/texasmesh (2026-12; GitHub redirects the old names), so both names are
# accepted for the catalogue's opencatalog entry and for self-update wheels.
# Compared exactly, as before: GitHub names are case-insensitive, but the catalogue and
# GitHub's asset URLs spell these in lowercase.
SELF_REPOSITORIES: tuple[str, ...] = (
    "texasmesh/openhop-opencatalog-plugin",
    # Still accepted: older catalogue entries and wheel URLs name it. Retire after the
    # field has updated.
    "zfouts/openhop-opencatalog-plugin",
)
# The canonical name: the release-list URL and the page.
SELF_REPOSITORY = SELF_REPOSITORIES[0]
# A managed plugin's repository moved by a GitHub transfer (2026-12; names unchanged, and
# GitHub redirects the old names): old owner -> new owner. A plugin installed from
# zfouts/<repo> keeps updating when its catalogue entry moves to texasmesh/<repo>; never
# the reverse, never another repo name or owner pair (catalogue.same_source).
MOVED_OWNERS: dict[str, str] = {"zfouts": "texasmesh"}
DEFAULT_CATALOGUE_URL = (
    "https://raw.githubusercontent.com/texasmesh/opencatalog/main/catalogue.json")
# The default before the move (1.2.2 and older). Repeaters saved it as catalogue_repo, and as
# auto_update_plugins_source; exactly these still count as the default (DESIGN.md
# § Resolving the catalogue source; S5). Any other zfouts/ value is a custom source.
LEGACY_DEFAULT_CATALOGUE_URL = (
    "https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json")
USER_AGENT = "openhop-opencatalog"

SUPPORTED_SCHEMA = 2

# Network (N1-N3)
MAX_JSON_BYTES = 4 * 1024 * 1024
JSON_DEADLINE_S = 30.0
MAX_WHEEL_BYTES = 100 * 1024 * 1024
WHEEL_DEADLINE_S = 120.0
GITHUB_ORIGIN = "https://github.com"
GITHUB_ASSET_HOST = "release-assets.githubusercontent.com"
CACHE_TTL_S = 600.0
MIN_FORCED_REFRESH_S = 60.0
REFRESH_HOURS_MIN, REFRESH_HOURS_MAX = 1, 168
BACKOFF_START_S = 300.0

# Self-update from openCatalog's own GitHub releases (S1-S6)
GITHUB_API_ORIGIN = "https://api.github.com"
SELF_RELEASES_URL = f"{GITHUB_API_ORIGIN}/repos/{SELF_REPOSITORY}/releases?per_page=30"
SELF_WHEEL_PREFIX = "openhop_opencatalog_plugin-"  # the wheel name of our distribution
MAX_RELEASES_JSON_BYTES = 2 * 1024 * 1024
MAX_SHA_FILE_BYTES = 1024
SELF_CHECK_INTERVAL_S = 6 * 3600.0
AUTO_SELF_DELAY_S = 24 * 3600.0   # S7: a release installs automatically 24 h after publishing
# A failed automatic update of one (plugin id, version) waits 1 h, then 6 h, then 24 h for
# every later failure (S5).
AUTO_RETRY_STEPS_S = (3600.0, 6 * 3600.0, 24 * 3600.0)
AUTO_LIST_RETRY_S = 60.0       # an automatic run that couldn't list plugins tries again
HANDOFF_WAIT_S = 5.0           # an automatic self-update waits this long for running commands

# Catalogue caps (C2)
MAX_NAME = 64
MAX_DESCRIPTION = 2000
MAX_CATEGORY = 32
MAX_TAGS = 16
MAX_TAG = 32
MAX_REPOSITORY = 100
MAX_URL = 500
# Not in C2; added by the catalogue parser for fields C2 leaves unbounded.
MAX_VERSION = 64
MAX_DISTRIBUTION = 100
MAX_CATALOGUE_WARNINGS = 50  # warnings kept per parse; the rest are counted

# Wheel (W1-W2)
MAX_ZIP_MEMBERS = 10_000
MAX_MANIFEST_BYTES = 64 * 1024
MANIFEST_FILENAME = "openhop-plugin.json"

# Mailbox (M1-M5)
CMD_MAX_AGE_S = 600.0
CMD_MAX_FUTURE_S = 120.0
MAILBOX_RESULTS_KEPT = 50
MAILBOX_PROCESSED_KEPT = 200
CONFIG_POLL_S = 2.0
RUNTIME_HEARTBEAT_S = 5.0

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
CMD_ID_RE = re.compile(r"^c-([0-9]{13})-[a-z0-9]{1,16}$")  # [0-9]: \d is Unicode
WHEEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.+-]+\.whl$")
RELEASE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")  # wheel_url's tag segment
SOURCE_REVISION_RE = re.compile(r"^[a-f0-9]{40}$")
DISTRIBUTION_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")  # PEP 508 name

# Catalogue source (DESIGN.md § Resolving the catalogue source)
DEFAULT_CATALOGUE_REPO = "texasmesh/opencatalog"
LEGACY_DEFAULT_CATALOGUE_REPO = "zfouts/opencatalog"  # see LEGACY_DEFAULT_CATALOGUE_URL
DEFAULT_CATALOGUE_REF = "main"
CATALOGUE_RAW_TEMPLATE = "https://raw.githubusercontent.com/{repo}/{ref}/catalogue.json"
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
# Refs that can name content outside the repo's own branches and tags: GitHub serves pull
# request refs and commit SHAs from forks through the parent repo.
COMMIT_LIKE_REF_RE = re.compile(r"^[0-9A-Fa-f]{7,40}$")
