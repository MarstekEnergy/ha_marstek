"""Constants for the Marstek Telegram notifications."""

from __future__ import annotations

from typing import Final

from ..const import DOMAIN

CONF_DEVICE_ID: Final = "device_id"

# Store. The Telegram settings live in their own file next to the config so a
# token never has to be written into a config entry or options.
STORAGE_KEY: Final = f"{DOMAIN}.telegram"
STORAGE_VERSION: Final = 1

DATA_RUNTIME: Final = f"{DOMAIN}_telegram_runtime"

# One level by default, matching the panel's single-value slider. Settings files
# written before the slider may still hold several rows; parse_thresholds keeps
# them so an existing install keeps alerting where it used to.
DEFAULT_THRESHOLDS: Final = (20,)
DEFAULT_REPEAT_MINUTES: Final = 15
MIN_SOC: Final = 1
MAX_SOC: Final = 100
REARM_MARGIN: Final = 2
MAX_REPEAT_MINUTES: Final = 1440

# Unauthorised chats: the panel lists them for approval, but a flood of
# stranger messages must not grow the store forever or spam replies.
MAX_PENDING_CHATS: Final = 50
PENDING_CHAT_TTL_DAYS: Final = 7
UNAUTH_REPLY_INTERVAL: Final = 60
# Per-chat throttling alone still lets one request per distinct chat through,
# so the polling loop caps total stranger replies per minute as well.
MAX_UNAUTH_REPLIES_PER_MINUTE: Final = 10
# Background stranger tasks are merged per chat and capped in total, so a
# flood cannot queue unbounded writes (and their fsyncs) ahead of a save.
MAX_STRANGER_TASKS: Final = 50
# In-memory per-chat trackers are attacker-sized too: cap and prune them.
TRACKED_CHAT_LIMIT: Final = 1000
TRACKED_CHAT_MAX_AGE: Final = 600

TELEGRAM_API: Final = "https://api.telegram.org"
POLL_TIMEOUT_SECONDS: Final = 25
REQUEST_TIMEOUT_SECONDS: Final = 35
MIN_SEND_INTERVAL: Final = 1.1
CHART_CACHE_SECONDS: Final = 60
CHART_RETENTION_DAYS: Final = 7
CHART_MAX_FILES: Final = 50

# Entity keys resolved from the Marstek device
ENTITY_KEYS: Final = (
    "battery_soc",
    "battery_power",
    "bat_power",
    "battery_status",
    "battery_remaining_capacity",
    "energy_day_charge",
    "energy_day_discharge",
    "energy_total_charge",
    "energy_total_discharge",
    "ongrid_power",
    "offgrid_power",
)

# Chart colours, matching the panel palette.
COLOR_CHARGE: Final = "#21c1d7"
COLOR_DISCHARGE: Final = "#147481"
COLOR_SOC: Final = "#3b7ff2"
COLOR_TEXT: Final = "#3e3e3e"
COLOR_MUTED: Final = "#777777"
COLOR_FAINT: Final = "#92979e"
COLOR_GRID: Final = "#f0f0f2"
COLOR_AXIS: Final = "#e5e5ea"
