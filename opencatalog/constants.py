"""Shared constants. See docs/DESIGN.md for where each one comes from."""

import re

PLUGIN_ID = "opencatalog"  # must equal openhop-plugin.json "id"
SELF_REPOSITORY = "zfouts/openhop-opencatalog-plugin"  # security req C3
DEFAULT_CATALOGUE_URL = "https://raw.githubusercontent.com/zfouts/opencatalog/main/catalogue.json"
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

# Catalogue caps (C2)
MAX_NAME = 64
MAX_DESCRIPTION = 2000
MAX_CATEGORY = 32
MAX_TAGS = 16
MAX_TAG = 32
MAX_REPOSITORY = 100
MAX_URL = 500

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
CMD_ID_RE = re.compile(r"^c-(\d{13})-[a-z0-9]{1,16}$")
WHEEL_NAME_RE = re.compile(r"^[A-Za-z0-9_.+-]+\.whl$")
