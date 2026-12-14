"""Constants for the Marstek integration."""

from datetime import timedelta
from typing import Final

# Re-exported from the library: the DOD bounds feed the number entity so its
# limits cannot drift apart from the library's own DOD.SET validation. The
# port default is re-exported for external callers; the config flow and the
# coordinator import it from ``aiomarstek`` directly.
from aiomarstek import (
    DEFAULT_UDP_PORT as DEFAULT_UDP_PORT,
)
from aiomarstek import (
    DOD_MAX as DOD_MAX,
)
from aiomarstek import (
    DOD_MIN as DOD_MIN,
)
from aiomarstek import (
    power_versions_for,
)

DOMAIN: Final = "marstek"

# Set.Ver and Set.MaxChargePower both take a bare watt figure, and the Open API
# documents a per-model top tier. A firmware can accept more than the documented
# figure: a Venus D on EMS 1511 takes and reports 2500 W for both settings while
# the documented Set.Ver top tier for the model is 2200 W. These overrides are
# measured on the device, not guessed, and only add a tier the model keeps its
# documented ones for.
POWER_TOP_TIER_OVERRIDES: Final[dict[str, int]] = {
    "VNSD-0": 2500,
    "VenusD": 2500,
    "Venus D": 2500,
}


def power_version_options(device_type: str) -> tuple[int, ...]:
    """Return the documented power tiers plus any firmware-verified top tier."""
    documented = power_versions_for(device_type)
    top = POWER_TOP_TIER_OVERRIDES.get(device_type)
    if top is None or top in documented:
        return documented
    return (*documented, top)


# Normal polling interval. The rebind cooldown slows a device that ignores every
# new source port to REBIND_BACKOFF_INTERVAL; a successful poll restores this.
SCAN_INTERVAL: Final = timedelta(seconds=30)

CONF_BLE_MAC: Final = "ble_mac"
CONF_DEVICE_TYPE: Final = "device_type"
CONF_PORT: Final = "port"
CONF_TIME_SYNC: Final = "time_sync"
CONF_VERSION: Final = "version"
CONF_WIFI_MAC: Final = "wifi_mac"
CONF_WIFI_NAME: Final = "wifi_name"

# How the device reports its modes and PV state, in the order the select and
# the sensors expose them. The device model tables (supported types, per-model
# power versions, PV models) live in aiomarstek.
PV_STATE_OPTIONS: Final = ("standby", "working")
DEVICE_MODE_OPTIONS: Final = ("auto", "ai", "manual", "passive", "ups")
# Modes offered in the operating-mode select: the work modes the panel
# switches between. AI and Passive are configured in the Marstek app. Every
# mode can still be read from the device (see DEVICE_MODE_OPTIONS).
#
# Switching to Manual sends the mode on its own, leaving the device's time
# slots untouched; the panel edits them through the set_manual_schedule
# service, which writes one ES.SetMode per slot. UPS is a mode of its own in
# the select; ES.SetMode carries ups_cfg enable=1 with it.
SELECTABLE_MODE_OPTIONS: Final = ("auto", "manual", "ups")
BATTERY_STATUS_OPTIONS: Final = ("selling", "charging", "idle")
BLE_STATE_OPTIONS: Final = ("connect", "disconnect")

# DOD_MIN / DOD_MAX (30-88 %) are imported from aiomarstek above.

# Minimum quiet time (seconds) a control is held before its write is sent.
# Rapid toggling of a control queues many writes; only the latest within
# this window is sent, so back-and-forth toggling fires one command, not
# every intermediate one.
WRITE_DEBOUNCE_DELAY: Final = 0.4

# The device-side quiet time (DEVICE_QUIET_GAP) is imported from aiomarstek:
# it describes how the hardware handles back-to-back requests, so it belongs
# with the other protocol timings.

# --- Device clock ----------------------------------------------------------
# The device schedules its Manual time slots and rolls its Energy.GetData day
# counters over on its own clock, so a wrong clock moves both. The clocks are
# only corrected when the user opts in: the command overwrites the device's
# wall clock and has no timezone field, so writing it while Home Assistant and
# the device sit in different time zones would move the device *away* from the
# time its schedules are meant for.
TIME_SYNC_OFF: Final = "off"
TIME_SYNC_SETUP: Final = "setup"
TIME_SYNC_DAILY: Final = "daily"
TIME_SYNC_OPTIONS: Final = (TIME_SYNC_OFF, TIME_SYNC_SETUP, TIME_SYNC_DAILY)

# A drift below this is indistinguishable from the second-level truncation of
# the reply and is not worth a write.
TIME_SYNC_THRESHOLD: Final = 60

# An offset that is a whole number of hours and at least this large almost
# certainly means the two clocks run in different time zones rather than that
# the device drifted: drift of exactly 2 h or more is implausible, while a
# daylight-saving slip is 30 or 60 min and stays below this bound. Automatic
# correction skips such an offset and logs it; the manual button still writes
# it, because there the user has asked explicitly.
TIME_ZONE_MISMATCH_MIN: Final = 7200

# How often the device clock is read for the diagnostic sensor. One request
# per hour against ~120 polls is negligible, and it keeps the offset fresh
# enough to show a trend.
TIME_READ_INTERVAL: Final = 3600

# Local hour at which the "daily" option checks and corrects the clock, so a
# daylight-saving change on either side is picked up the same day.
TIME_DAILY_SYNC_HOUR: Final = 3

# --- Sidebar panel ---------------------------------------------------------
# The panel is a vanilla custom element (no build step; third-party libraries
# are vendored), registered via panel_custom. HA injects `hass` into the
# element; the panel reads marstek entities from hass.entities (filtered by
# platform) and matches them by translation_key so it survives entity renames /
# language changes.
PANEL_TITLE: Final = "Marstek"
PANEL_ICON: Final = "mdi:home-battery"
# URL path the panel is served at in the frontend (#/marstek-panel).
PANEL_URL_PATH: Final = "marstek-panel"
# Name of the custom element; must match customElements.define() in panel.js.
PANEL_COMPONENT_NAME: Final = "marstek-panel"
# Static URL under which panel.js / echarts are served. Every browser asset
# lives in the frontend/ subpackage, so the URL mirrors the real location and
# the component root stays readable (Python modules + brand/ + translations/).
STATIC_URL_PATH: Final = "/marstek_static"
PANEL_JS_URL: Final = f"{STATIC_URL_PATH}/frontend/panel.js"
ECHARTS_JS_URL: Final = f"{STATIC_URL_PATH}/frontend/echarts.min.js"
LITEPICKER_JS_URL: Final = f"{STATIC_URL_PATH}/frontend/litepicker.js"
LITEPICKER_CSS_URL: Final = f"{STATIC_URL_PATH}/frontend/litepicker.css"
# The panel is written as native ES modules plus plain CSS files, so both
# subtrees are served as directories: panel.js imports ./src/*.js and links
# ./styles/*.css relative to its own URL.
PANEL_SRC_URL: Final = f"{STATIC_URL_PATH}/frontend/src"
PANEL_STYLES_URL: Final = f"{STATIC_URL_PATH}/frontend/styles"
# Device product images (one static directory; files resolved per device type).
MARSTEK_IMG_URL: Final = f"{STATIC_URL_PATH}/frontend/img"
# Panel wordmark: served from the brand asset shipped for HACS, so the
# repository holds a single copy. The URL mirrors the real location.
MARSTEK_LOGO_URL: Final = f"{STATIC_URL_PATH}/brand/logo@2x.png"
