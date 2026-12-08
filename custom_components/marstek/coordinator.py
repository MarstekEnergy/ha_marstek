"""Data update coordinator for Marstek devices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Final, override

from aiomarstek import (
    CMD_TIME_GET,
    DEFAULT_UDP_PORT,
    DEVICE_QUIET_GAP,
    PV_DEVICE_TYPES,
    SUPPORTED_DEVICE_TYPES,
    MarstekDeviceInfo,
    MarstekDeviceStatus,
    MarstekManualSlot,
    MarstekMethodNotSupported,
    MarstekNoResponse,
    MarstekSetError,
    MarstekStatusValue,
    MarstekTimeError,
    MarstekUDPClient,
    normalize_ip_address,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import (
    CONF_PORT,
    CONF_TIME_SYNC,
    DOMAIN,
    TIME_DAILY_SYNC_HOUR,
    TIME_READ_INTERVAL,
    TIME_SYNC_DAILY,
    TIME_SYNC_OFF,
    TIME_SYNC_OPTIONS,
    TIME_SYNC_SETUP,
    TIME_SYNC_THRESHOLD,
    TIME_ZONE_MISMATCH_MIN,
    WRITE_DEBOUNCE_DELAY,
)
from .helpers import (
    FAST_DISCOVERY_TIMEOUT,
    MarstekUDPClientManager,
    async_find_device_ip,
    async_get_device_info,
    async_ping_host,
)
from .service_schema import is_tombstone, slot_key
from .write_queue import DebouncedWriteQueue

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=30)

# Persisted last-known Manual schedule. ES.GetMode only carries manual_cfg while
# the device runs Manual, so without a copy the panel would show an empty table
# whenever the device is in Auto and after every Home Assistant restart.
MANUAL_SCHEDULE_STORE_VERSION = 1

# Consecutive fully silent polls tolerated before the entities are marked
# unavailable. The first MAX_SILENT_POLLS - 1 silent polls keep the last
# reading so a single glitch does not flip the entities; the MAX_SILENT_POLLS-th
# one raises UpdateFailed so a real outage surfaces.
MAX_SILENT_POLLS = 3

# Address recovery. A device that switches between Ethernet and Wi-Fi gets a
# new DHCP lease while its hardware id stays the same, so the cached address
# goes silent although the device is online. One broadcast finds it by stable
# id. The backoff keeps a device that is really offline from triggering a scan
# on every poll; a successful poll resets it.
REDISCOVERY_BACKOFF = (60.0, 300.0, 900.0)

# Automatic UDP socket rebinding. A Marstek device can stop answering one
# (source IP, source port) session for hours while it answers every other
# source port, and ping keeps succeeding: the device is up, it just ignores
# that session. Nothing inside Home Assistant detects that, so the integration
# replaces its socket with one on a new port after the device has ignored a
# few polls in a row. The budget is deliberately small: the failure is a
# firmware bug, so repeated rebinds only hide it. Any successful poll resets
# the whole budget.
#
# 6 silent polls at the 30 s interval is ~3 minutes of silence: long enough to
# rule out a dropped datagram, short enough that a user notices the recovery
# instead of waiting for a restart.
REBIND_AFTER_SILENT_POLLS = 6
# Three attempts per episode, at most six in any 24 hours.
REBIND_MAX_ATTEMPTS = 3
REBIND_DAILY_LIMIT = 6
REBIND_DAILY_WINDOW = timedelta(hours=24)
# Wait this long after the first and second failed attempt before the next one.
REBIND_RETRY_DELAYS = (timedelta(minutes=30), timedelta(hours=2))
# After the third failed attempt: stop rebinding, slow the polling down and ask
# the user to power-cycle the device.
REBIND_COOLDOWN = timedelta(hours=6)
REBIND_BACKOFF_INTERVAL = timedelta(minutes=5)
# One request, matching the timeout every other single request uses. Rebinding
# must not run the whole five-method status round just to see if it worked.
# It is repeated because a single UDP datagram is regularly lost (the field
# report measured 10-33 % loss), and letting one dropped probe decide the next
# 30-minute backoff would turn a healthy device into a long outage.
REBIND_PROBE_TIMEOUT = 5.0
REBIND_PROBE_ATTEMPTS = 3
REBIND_PING_TIMEOUT = 2.0

# A write is acknowledged before the firmware persists it, and the readback that
# follows the command can also land in the device's quiet gap and come back
# empty. Either way the control would keep the old value until the extras group
# came round again (EXTRAS_INTERVAL polls, minutes away), so the readback is
# retried with these gaps and the extras group stays forced in between. The
# list is the schedule itself: ~32 s of coverage, after which the regular 30 s
# poll owns the value again. A work-mode switch reports the new mode only after
# the unit finishes the transition (measured at ~30 s on a Venus E), so the
# schedule has to reach past that rather than stop while the mode is still old.
READBACK_RETRY_DELAYS = (1.0, 2.0, 3.0, 5.0, 8.0, 13.0)

# How long a value the device acknowledged is shown while the readback catches
# up. Past this the controls show the reading again, so a firmware that accepts
# a command and keeps the old setting cannot leave a wrong value on screen.
# It covers the whole retry schedule plus one regular poll, so a slow device is
# never shown as its old value in the gap between the last retry and the next
# poll. When the retries run out early (see _schedule_readback_retry) the
# pending value is dropped straight away instead of waiting for this.
PENDING_VALUE_TIMEOUT: Final = (
    sum(READBACK_RETRY_DELAYS) + SCAN_INTERVAL.total_seconds()
)

# After a user restart, wait this long past the first successful poll before
# reloading the entry: the reload rebuilds the entity set from the verdicts the
# poll just refreshed, and must not race the update that scheduled it.
RESTART_RELOAD_DELAY: Final = 5.0

MARSTEK_UDP_CLIENT: HassKey[MarstekUDPClient] = HassKey(DOMAIN)
MARSTEK_UDP_MANAGER: HassKey[MarstekUDPClientManager] = HassKey(f"{DOMAIN}_udp")


def manual_slot_payload(slot: MarstekManualSlot) -> dict[str, object]:
    """Return one slot in the shape the panel and the store both use.

    Keys are fixed and the order is stable so an unchanged schedule produces
    an identical attribute dict -- otherwise Home Assistant would record a new
    state row on every poll and grow the recorder database.
    """
    return {
        "time_num": slot.time_num,
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "week_set": slot.week_set,
        "power": slot.power,
        "enable": slot.enable,
    }


def _unique_slots(slots: Iterable[MarstekManualSlot]) -> tuple[MarstekManualSlot, ...]:
    """Drop deleted rows, then slots that repeat another slot's content.

    The device never forgets a slot: writing a row whose ``time_num`` changed
    leaves the old one behind, and a table that numbers rows by position used
    to do exactly that, so the readback can hold two identical windows (e.g.
    ``tim_2`` and ``tim_9``). They are one rule; keep the first so the table
    shows it once.

    A row the panel deleted is left on the device as an empty, disabled slot
    (``is_tombstone``). The readback reports it like any other slot, so it is
    filtered here -- before the table, the attributes and the persisted copy
    see it -- and it never counts towards the eight rules either.
    """
    unique: list[MarstekManualSlot] = []
    seen: set[tuple[str, str, int, int, bool]] = set()
    for slot in slots:
        if is_tombstone(slot):
            continue
        key = slot_key(slot)
        if key in seen:
            continue
        seen.add(key)
        unique.append(slot)
    return tuple(unique)


def _slot_from_stored(raw: object) -> MarstekManualSlot | None:
    """Rebuild one slot from the persisted schedule, dropping bad entries."""
    if not isinstance(raw, dict):
        return None
    try:
        enable = raw.get("enable", True)
        if isinstance(enable, str):
            enable = enable.strip().lower() not in ("0", "false", "")
        else:
            enable = bool(enable)
        return MarstekManualSlot(
            time_num=int(raw["time_num"]),
            start_time=str(raw["start_time"]),
            end_time=str(raw["end_time"]),
            week_set=int(raw["week_set"]),
            power=int(raw["power"]),
            enable=enable,
        )
    except KeyError, TypeError, ValueError, OverflowError:
        return None


def _looks_like_time_zone_offset(offset: float) -> bool:
    """True when an offset looks like a time-zone difference, not drift.

    Clock drift of two hours or more is implausible, while a whole-hour offset
    of that size is what two clocks in different zones (or one that missed a
    daylight-saving switch) produce. A 30/60 min DST slip stays below the bound
    and is corrected normally. The reply is truncated to whole seconds, so a
    minute of slack on either side of the hour is accepted.
    """
    magnitude = abs(offset)
    if magnitude < TIME_ZONE_MISMATCH_MIN:
        return False
    remainder = magnitude % 3600
    return remainder <= 60 or remainder >= 3540


def _failure_reason(err: Exception) -> str:
    """Return a short, user-facing cause for a failed device exchange.

    The exception text itself stays out of the message (it can carry socket
    details), but the class tells a silent device from a network error or a
    reply that was not a Marstek response.
    """
    if isinstance(err, TimeoutError):
        return "no response"
    if isinstance(err, OSError):
        return "network error"
    if isinstance(err, TypeError):
        return "invalid response"
    return type(err).__name__


# What the user should try once the silent device has a layer attributed to
# it. A protocol drop is explicitly NOT an offline device, so the advice must
# not send the user to the power switch.
_CONNECTION_HINTS: Final[dict[str, str]] = {
    "device_offline": (
        "The device is not reachable at all. Power it on and check that it is "
        "connected to Wi-Fi."
    ),
    "ha_network": (
        "No UDP reply reached Home Assistant. Check both the host network "
        "path and that the device's local API is still enabled."
    ),
    "protocol": (
        "Replies are arriving but are dropped before they can be matched, so "
        "the fault is in the request/reply protocol rather than an offline "
        "device."
    ),
    "device_silent": (
        "The device answers ping but ignores this UDP session. Reload the "
        "integration to open a new socket before treating it as offline."
    ),
    "unknown": (
        "The available checks could not settle the cause. Reload the "
        "integration to open a new UDP socket, then download diagnostics if "
        "the device stays silent."
    ),
}

# Repairs issues, one of each per config entry. The issue registry keys issues
# by (domain, issue_id), so the entry id keeps two devices from sharing -- and
# clearing -- one another's issue. Both are persistent: a restart keeps them
# visible until the device answers again, even though the in-memory per-episode
# flags are gone by then.
ISSUE_CONNECTION_LOST: Final = "connection_lost"
ISSUE_REBIND_EXHAUSTED: Final = "rebind_exhausted"


def entry_issue_id(entry_id: str, kind: str) -> str:
    """Return the Repairs issue id of one config entry for one issue kind."""
    return f"{kind}_{entry_id}"


class MarstekDataUpdateCoordinator(DataUpdateCoordinator[MarstekDeviceStatus]):
    """Per-device data update coordinator."""

    config_entry: MarstekConfigEntry
    device_info: MarstekDeviceInfo

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: MarstekConfigEntry,
        udp_client: MarstekUDPClient,
        client_manager: MarstekUDPClientManager | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.device_ip = normalize_ip_address(config_entry.data[CONF_HOST])
        # The device UDP port is configurable per device; the local API
        # documents 49152-65535 as the recommended custom range. The shared
        # client binds its own local port, so only the target port here changes
        # between devices.
        self.device_port = config_entry.data.get(CONF_PORT, DEFAULT_UDP_PORT)
        self.udp_client = udp_client
        # Owns the shared client and can replace it with a socket on a new
        # local port; None in unit tests and when the integration was set up
        # without its manager, which disables automatic rebinding.
        self._client_manager = client_manager
        # Automatic rebind budget for this device. Nothing here is persisted:
        # a restart starts a fresh budget, which is correct because a restart
        # also creates a new socket and therefore a new session.
        self._rebind_attempts = 0
        self._rebind_total = 0
        self._rebind_times: list[datetime] = []
        self._next_rebind_at: datetime | None = None
        self._rebind_cooldown_until: datetime | None = None
        self._last_rebind_at: datetime | None = None
        self._last_rebind_reason: str | None = None
        # Repairs issue ids are derived from the entry id, so a reload or a
        # restart addresses the same issue this device created before. The
        # flags only remember that this episode already raised it: the issue
        # itself outlives the process, so deletion never depends on them.
        self._connection_issue_id = entry_issue_id(
            config_entry.entry_id, ISSUE_CONNECTION_LOST
        )
        self._rebind_issue_id = entry_issue_id(
            config_entry.entry_id, ISSUE_REBIND_EXHAUSTED
        )
        self._connection_issue_raised = False
        self._rebind_issue_raised = False
        # Serialises this device's whole poll round against writes, and carries
        # the moment the device last answered. The client library serialises
        # individual requests, which is not enough: a write that starts right
        # after a poll round ends is sent inside the device's quiet gap and is
        # dropped without an error. Holding this lock across the round and
        # waiting DEVICE_QUIET_GAP after the last exchange removes that race.
        self._device_lock = asyncio.Lock()
        self._last_exchange_at: float | None = None
        self._silent_polls = 0
        # Address recovery budget: see _async_rediscover_address.
        self._rediscover_attempts = 0
        self._next_rediscover_at: float | None = None
        # Conclusion of the last outage check: which layer stopped answering
        # and the counters that say so. None while the device answers; also
        # what diagnostics exposes so a report can name the layer.
        self.connection_health: dict[str, Any] | None = None
        # Reply counters as of the last successful poll, so an outage check
        # measures the silent episode rather than the client's lifetime.
        self._stats_baseline: dict[str, int] = {}
        # All writes go through one debounce queue; see write_queue for the
        # coalescing, ordering and cancellation rules.
        self._write_queue = DebouncedWriteQueue(
            WRITE_DEBOUNCE_DELAY, self._async_read_back
        )
        # The controls (DOD, LED, Bluetooth lock, power version) report the
        # value the device holds, and Sys.GetInfo is only polled every
        # EXTRAS_INTERVAL polls, so the refresh that follows a confirmed write
        # runs the extras group early. Otherwise a control would keep showing
        # the old value for minutes after it was changed.
        self._force_extras = False
        # Post-write readback bookkeeping: which control was just written, what
        # it reported before the command, and how many re-reads have been spent
        # waiting for the device to report the new value (see READBACK_RETRY_DELAYS).
        self._readback_key: str | None = None
        self._readback_before: MarstekStatusValue | None = None
        self._readback_attempts = 0
        # Values the device acknowledged but has not reported back yet, keyed by
        # the same control key the write queue uses: (value, expiry). Read by
        # the entities through :meth:`display_value`.
        self._pending_values: dict[str, tuple[Any, float]] = {}
        # Last Manual schedule the device reported (or the panel wrote). Kept
        # on disk because GetMode only includes manual_cfg in Manual mode, so
        # otherwise the panel loses the table on every restart and shows an
        # empty one whenever the device runs Auto.
        self._manual_store: Store[dict[str, Any]] = Store(
            hass,
            MANUAL_SCHEDULE_STORE_VERSION,
            f"{DOMAIN}.{config_entry.entry_id}.manual_schedule",
        )
        self._manual_cache: tuple[MarstekManualSlot, ...] | None = None
        self._manual_cache_updated: str | None = None
        # Device clock. It is read for the diagnostic sensor and for the opt-in
        # correction, and never written unless the user picked a sync option:
        # Time.Set overwrites a wall clock that the device's schedules and its
        # daily energy counters are built on.
        self.time_sync_mode: str = config_entry.options.get(
            CONF_TIME_SYNC, TIME_SYNC_OFF
        )
        self._device_time: datetime | None = None
        self._device_time_offset: float | None = None
        self._device_time_checked_at: datetime | None = None
        # None until a Time.Get has answered: a firmware may lack the method,
        # and a silent first read must not count as "unsupported".
        self._time_method_supported: bool | None = None
        self._time_unsubs: list[Callable[[], None]] = []
        # Capability recovery after a user restart: the flag arms the one-shot
        # entry reload, and the other keeps it from being scheduled twice.
        self._capability_reload_due = False
        self._capability_reload_started = False
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"Marstek {self.device_ip}",
            update_interval=SCAN_INTERVAL,
        )
        _LOGGER.debug(
            "Device %s polling coordinator started (port %s), interval: %ss",
            self.device_ip,
            self.device_port,
            SCAN_INTERVAL.total_seconds(),
        )

    @property
    def silent_polls(self) -> int:
        """Number of consecutive polls the device did not answer.

        Reset to zero on the next poll that returns data. Exposed for
        diagnostics so a download can distinguish a single dropped response
        (``silent_polls < MAX_SILENT_POLLS``) from an outage that has crossed
        the availability threshold, without the diagnostics module reaching
        into a private counter.
        """
        return self._silent_polls

    @property
    def rebind_attempts(self) -> int:
        """Return how many rebinds this silent episode has spent."""
        return self._rebind_attempts

    @property
    def rebind_total(self) -> int:
        """Return how many automatic rebinds this device has triggered."""
        return self._rebind_total

    @property
    def last_rebind_at(self) -> datetime | None:
        """Return when the automatic rebind last ran, if it ever did."""
        return self._last_rebind_at

    @property
    def last_rebind_reason(self) -> str | None:
        """Return why the automatic rebind last ran."""
        return self._last_rebind_reason

    @property
    def next_rebind_at(self) -> datetime | None:
        """Return when the next automatic rebind is due, if one is pending."""
        return self._next_rebind_at

    @property
    def rebind_cooldown_until(self) -> datetime | None:
        """Return when automatic rebinding is allowed again after a pause."""
        return self._rebind_cooldown_until

    @property
    def source_port(self) -> int | None:
        """Return the UDP source port the device currently answers."""
        manager = self._client_manager
        return manager.source_port if manager is not None else None

    @property
    def source_port_history(self) -> tuple[int, ...]:
        """Return the source ports used by the shared client, oldest first."""
        manager = self._client_manager
        return manager.source_port_history if manager is not None else ()

    def _pending_manual_slots(self) -> tuple[MarstekManualSlot, ...] | None:
        """The schedule a just-acknowledged write asked for, while it leads.

        Used the same way as :meth:`display_value` for the single-value
        controls: the panel reopens before the readback lands, so it must see
        what was written rather than the previous table.
        """
        pending = self._pending_values.get("manual_slots")
        if pending is None:
            return None
        expected, expires = pending
        if monotonic() >= expires:
            del self._pending_values["manual_slots"]
            return None
        return tuple(expected)

    @property
    def manual_slots(self) -> tuple[MarstekManualSlot, ...] | None:
        """Last known Manual schedule, device reading first then the cache.

        ``None`` means no schedule has been seen at all; an empty tuple is a
        device reply that reported no slots. The cache keeps the table
        available while the device runs Auto and across restarts. A schedule
        the device just acknowledged leads until the readback catches up.
        """
        pending = self._pending_manual_slots()
        if pending is not None:
            return pending
        if self.data is not None:
            reported = getattr(self.data, "manual_slots", None)
            if reported is not None:
                return _unique_slots(reported)
        if self._manual_cache is None:
            return None
        return _unique_slots(self._manual_cache)

    @property
    def manual_schedule_source(self) -> str | None:
        """Where :attr:`manual_slots` came from: pending, device or cache."""
        if self._pending_manual_slots() is not None:
            return "pending"
        if self.manual_slots is None:
            return None
        if (
            self.data is not None
            and getattr(self.data, "manual_slots", None) is not None
            and getattr(self.data, "device_mode", None) == "manual"
        ):
            return "device"
        return "cache"

    def manual_schedule_attributes(self) -> dict[str, Any] | None:
        """Return the Manual schedule as sensor attributes.

        The list and every dict in it are rebuilt in the same order every
        time, so an unchanged schedule compares equal and the recorder does
        not write a row on each poll. ``manual_slots_updated`` only moves when
        the slots themselves change.
        """
        slots = self.manual_slots
        if slots is None:
            return None
        attributes: dict[str, Any] = {
            "manual_slots": [manual_slot_payload(slot) for slot in slots],
            "manual_slots_source": self.manual_schedule_source,
        }
        if self._manual_cache_updated is not None:
            attributes["manual_slots_updated"] = self._manual_cache_updated
        return attributes

    @property
    def device_time(self) -> datetime | None:
        """Last clock reading of the device, as a naive local datetime."""
        return self._device_time

    @property
    def device_time_offset(self) -> float | None:
        """Device clock minus Home Assistant local time, in seconds.

        Positive means the device is ahead. ``None`` until a Time.Get has
        answered (or when the firmware does not implement it).
        """
        return self._device_time_offset

    @property
    def time_method_supported(self) -> bool | None:
        """Whether the firmware answers Time.Get, or None while unknown."""
        return self._time_method_supported

    @property
    def unsupported_methods(self) -> frozenset[str]:
        """Commands the device answered with "method not found".

        The client records an explicit -32601/424/425 reply per method, from
        status queries as well as writes. A library without that API or a
        test double reports nothing, which keeps the entity set optimistic --
        a silent device must never look like an old firmware. ``Time.Get``
        is folded in from this coordinator's own verdict so the entity gate
        and the clock logic cannot disagree.
        """
        lookup = getattr(self.udp_client, "unsupported_methods", None)
        methods = lookup(self.device_ip) if callable(lookup) else ()
        unsupported = set(methods) if isinstance(methods, (set, frozenset)) else set()
        if self._time_method_supported is False:
            unsupported.add(CMD_TIME_GET)
        return frozenset(unsupported)

    @callback
    def async_note_restart(self) -> None:
        """Treat a user restart as the follow-up capability probe.

        The user restarts the unit when they know it was upgraded, and that is
        the only moment a firmware can change behind Home Assistant's back (an
        OTA installed from the Marstek app). Deliberately the only trigger:
        forget the verdicts the client cached, re-test the clock, ask the
        optional components again, and reload once the device answers so
        entities the old firmware never created are registered.

        Called only after the restart write reported that it ran; a superseded
        write never reached the device and must not clear anything.
        """
        self._forget_capability_verdicts()
        # The write's own refresh usually dies in the reboot; force the extras
        # group so the first poll that answers re-queries Sys.GetInfo/Err.Get.
        self._force_extras = True
        self._capability_reload_due = True

    def _forget_capability_verdicts(self) -> None:
        """Drop the verdicts that described the previous firmware."""
        clear = getattr(self.udp_client, "clear_unsupported_methods", None)
        if callable(clear):
            clear(self.device_ip)
        else:
            # The integration pins a fixed aiomarstek release; without the
            # method on that release the verdicts outlive the restart and the
            # panel keeps saying "Not supported" until Home Assistant restarts.
            _LOGGER.warning(
                "The installed aiomarstek library has no "
                "clear_unsupported_methods(); the capability verdicts for %s "
                "will not be re-probed until Home Assistant restarts",
                self.device_ip,
            )
        # The clock has its own verdict (see time_method_supported); let the
        # next clock read decide it again instead of keeping the old "no".
        self._time_method_supported = None

    def _schedule_capability_reload(self) -> None:
        """Reload the entry once so entities match the new firmware.

        Only a fresh setup adds the Err.Get sensors and the clock entities an
        older firmware never registered; clearing the verdicts alone would
        leave the panel working with a half-empty entity set.
        """
        if self._capability_reload_started:
            return
        self._capability_reload_started = True
        # Deliberately not ``config_entry.async_create_background_task``: a
        # reload waits for the entry's own tasks to finish before unloading, so
        # a task owned by the entry and awaiting the reload would deadlock the
        # entry in UNLOAD_IN_PROGRESS.
        self.hass.async_create_background_task(
            self._async_reload_after_restart(),
            f"Marstek restart reload {self.device_ip}",
        )

    async def _async_reload_after_restart(self) -> None:
        """Reload the config entry after the post-restart poll settles."""
        await asyncio.sleep(RESTART_RELOAD_DELAY)
        # The user may have removed or reloaded the entry while the timer ran;
        # reloading it now would act on an entry that is gone or mid-teardown.
        entry = self.hass.config_entries.async_get_entry(self.config_entry.entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            _LOGGER.debug(
                "Skipping the restart reload of Marstek entry %s: the entry is %s",
                self.config_entry.entry_id,
                getattr(entry, "state", "gone"),
            )
            return
        try:
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
        except Exception:  # a reload failure must not kill the poll
            _LOGGER.exception(
                "Could not reload Marstek entry %s after a restart",
                self.config_entry.entry_id,
            )

    def device_time_attributes(self) -> dict[str, Any] | None:
        """Return the raw clock reading and its timestamp as sensor attributes.

        Keys and order are fixed so an unchanged reading compares equal and
        the recorder does not write a row on every poll.
        """
        if self._device_time is None:
            return None
        attributes: dict[str, Any] = {
            "device_time": self._device_time.isoformat(timespec="seconds"),
            "time_sync_mode": self.time_sync_mode,
        }
        if self._device_time_checked_at is not None:
            attributes["checked_at"] = self._device_time_checked_at.isoformat(
                timespec="seconds"
            )
        return attributes

    async def async_check_device_time(self, *, correct: bool = False) -> float | None:
        """Read the device clock and optionally correct it; never raises.

        This is what the periodic read and the opt-in sync call. A device
        that stays silent, a firmware without Time.Get and a rejected write
        all leave the previous reading in place instead of disturbing the
        poll loop.
        """
        try:
            return await self._async_check_device_time(correct=correct, force=False)
        except MarstekMethodNotSupported:
            self._mark_time_unsupported()
            return None
        except MarstekSetError as err:
            _LOGGER.warning(
                "Device %s rejected the clock update: %s",
                self.device_ip,
                err.reason,
            )
            return self._device_time_offset
        except (TimeoutError, OSError, TypeError, MarstekTimeError) as err:
            _LOGGER.debug("Could not read the clock of %s: %s", self.device_ip, err)
            return self._device_time_offset

    async def async_sync_device_time(self) -> float | None:
        """Force the device clock to Home Assistant local time.

        The "Sync time" button calls this: unlike the automatic path it skips
        the time-zone heuristic, because the user asked for the write. Errors
        propagate so the button can report them.
        """
        return await self._async_check_device_time(correct=True, force=True)

    async def _async_check_device_time(
        self, *, correct: bool, force: bool
    ) -> float | None:
        """Read the device clock, and write it when a correction is due.

        Both exchanges are serialised against polls with the coordinator's
        device lock and the quiet gap, exactly like a control write, so a poll
        cannot land inside the round or right before the command.
        """
        if self._time_method_supported is False:
            raise MarstekMethodNotSupported(self.device_ip, "Time.Get")
        async with self._device_lock:
            await self._async_wait_quiet_gap()
            try:
                device_time = await self.udp_client.get_device_time(
                    self.device_ip, port=self.device_port
                )
            finally:
                self._last_exchange_at = monotonic()
            self._time_method_supported = True
            offset = self._store_device_time(device_time)

            if not correct or not (force or self._needs_correction(offset)):
                self.async_update_listeners()
                return offset

            await self._async_wait_quiet_gap()
            # Naive local wall clock: Time.Set has no timezone field, so the
            # device stores exactly these fields and schedules against them.
            local_now = dt_util.now().replace(tzinfo=None)
            try:
                await self.udp_client.set_device_time(
                    self.device_ip,
                    local_now,
                    port=self.device_port,
                )
            finally:
                self._last_exchange_at = monotonic()
            _LOGGER.info(
                "Set the clock of %s to %s (was %+.0f s off)",
                self.device_ip,
                local_now.isoformat(timespec="seconds"),
                offset,
            )

            # Read the clock back: the reply is the ground truth, and the
            # second between measuring the offset and sending the command
            # shows up here.
            try:
                await self._async_wait_quiet_gap()
                try:
                    device_time = await self.udp_client.get_device_time(
                        self.device_ip, port=self.device_port
                    )
                finally:
                    self._last_exchange_at = monotonic()
            except (TimeoutError, OSError, TypeError, MarstekTimeError) as err:
                # The write was acknowledged, so the clock is correct within
                # the second it took to send it.
                _LOGGER.debug(
                    "Could not read the clock of %s back after setting it: %s",
                    self.device_ip,
                    err,
                )
                self._device_time = local_now
                self._device_time_offset = 0.0
                self._device_time_checked_at = dt_util.utcnow()
                self.async_update_listeners()
                return 0.0

            offset = self._store_device_time(device_time)
            self.async_update_listeners()
            return offset

    def _store_device_time(self, device_time: datetime) -> float:
        """Record a clock reading and return its offset from HA local time.

        ``device_time`` is the device's naive wall clock and the comparison is
        against Home Assistant's local wall clock (not UTC): Time.Set carries
        no timezone, so wall-clock equality is what keeps schedules aligned.
        """
        offset = (device_time - dt_util.now().replace(tzinfo=None)).total_seconds()
        self._device_time = device_time
        self._device_time_offset = offset
        self._device_time_checked_at = dt_util.utcnow()
        return offset

    def _needs_correction(self, offset: float) -> bool:
        """Whether an automatic sync should write this offset."""
        if abs(offset) < TIME_SYNC_THRESHOLD:
            return False
        if _looks_like_time_zone_offset(offset):
            _LOGGER.warning(
                "The clock of %s is %+.0f s from Home Assistant, close to a "
                "whole number of hours. That is usually a time-zone difference "
                "or a missed daylight-saving switch rather than drift, so the "
                "automatic sync leaves it alone. Check the time zone in the "
                "Marstek app, or press the sync button to force the write",
                self.device_ip,
                offset,
            )
            return False
        return True

    def _mark_time_unsupported(self) -> None:
        """Remember that this firmware lacks Time.Get / Time.Set."""
        if self._time_method_supported is False:
            return
        self._time_method_supported = False
        _LOGGER.info(
            "Device %s does not implement Time.Get/Time.Set (firmware older "
            "than Open API 4.0); clock sync is unavailable",
            self.device_ip,
        )

    async def _async_setup_time_sync(self) -> None:
        """Read the clock once, then schedule the periodic reads/corrections.

        The first read runs before the platforms are created, so an old
        firmware (no Time.Get) is known by then and its clock entities never
        enter the registry. It is one status request; a device that does not
        answer only costs the read timeout and setup still succeeds.
        """
        await self.async_check_device_time(
            correct=self.time_sync_mode in (TIME_SYNC_SETUP, TIME_SYNC_DAILY)
        )
        self._time_unsubs.append(
            async_track_time_interval(
                self.hass,
                self._async_time_read_tick,
                timedelta(seconds=TIME_READ_INTERVAL),
            )
        )
        if self.time_sync_mode == TIME_SYNC_DAILY:
            self._time_unsubs.append(
                async_track_time_change(
                    self.hass,
                    self._async_daily_time_sync,
                    hour=TIME_DAILY_SYNC_HOUR,
                    minute=0,
                    second=0,
                )
            )

    async def _async_time_read_tick(self, _now: datetime) -> None:
        """Refresh the diagnostic offset every TIME_READ_INTERVAL."""
        await self.async_check_device_time()

    async def _async_daily_time_sync(self, _now: datetime) -> None:
        """Run the once-a-day correction."""
        await self.async_check_device_time(correct=True)

    async def async_set_time_sync_mode(self, mode: str) -> None:
        """Apply a clock sync mode chosen from the panel.

        The config entry option is the source of truth and the caller persists
        it; this rebuilds the timers in place so the change lands without a
        reload, and checks the clock right away when the new mode corrects it,
        so the panel does not show the old drift until the next tick.
        """
        if mode not in TIME_SYNC_OPTIONS:
            raise ValueError(f"unknown time sync mode: {mode!r}")
        if mode == self.time_sync_mode:
            return
        self.time_sync_mode = mode
        for unsub in self._time_unsubs:
            unsub()
        self._time_unsubs.clear()
        await self._async_setup_time_sync()
        self.async_update_listeners()

    async def _async_load_manual_schedule(self) -> None:
        """Restore the persisted schedule before the first poll."""
        try:
            stored = await self._manual_store.async_load()
        except (OSError, ValueError) as err:
            _LOGGER.debug(
                "Could not read the stored Manual schedule of %s: %s",
                self.device_ip,
                err,
            )
            return
        if not isinstance(stored, dict):
            return
        raw_slots = stored.get("slots")
        if not isinstance(raw_slots, list):
            return
        slots = [slot for slot in map(_slot_from_stored, raw_slots) if slot]
        self._manual_cache = _unique_slots(
            sorted(slots, key=lambda slot: slot.time_num)
        )
        updated = stored.get("updated")
        self._manual_cache_updated = updated if isinstance(updated, str) else None
        _LOGGER.debug(
            "Restored %d Manual slot(s) for %s", len(self._manual_cache), self.device_ip
        )

    async def _remember_manual_slots(self, data: MarstekDeviceStatus) -> None:
        """Cache and persist the schedule a poll just reported.

        Only called for a device that actually reported slots; a mode reply
        without manual_cfg leaves the previous schedule in place, which is what
        keeps it available while the device runs Auto.
        """
        reported = getattr(data, "manual_slots", None)
        if reported is None:
            return
        slots = _unique_slots(reported)
        if slots == self._manual_cache:
            return
        self._manual_cache = slots
        self._manual_cache_updated = datetime.now(UTC).isoformat(timespec="seconds")
        payload = {
            "slots": [manual_slot_payload(slot) for slot in slots],
            "updated": self._manual_cache_updated,
        }
        try:
            await self._manual_store.async_save(payload)
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Could not persist the Manual schedule of %s: %s",
                self.device_ip,
                err,
            )

    @override
    async def _async_setup(self) -> None:
        """Validate device availability and cache its device information."""
        await self._async_load_manual_schedule()
        device_info: MarstekDeviceInfo | None = None
        try:
            device_info = await async_get_device_info(
                self.udp_client, self.device_ip, port=self.device_port
            )
        except (TimeoutError, OSError, TypeError) as err:
            setup_error: Exception = err
            # The entry may point at the address the device had before it
            # switched between Ethernet and Wi-Fi. Broadcast discovery finds
            # it by stable id, so setup can recover without the user editing
            # the address by hand.
            recovered = await self._async_rediscover_address()
            if recovered and recovered != self.device_ip:
                self._apply_discovered_address(recovered)
                try:
                    device_info = await async_get_device_info(
                        self.udp_client, self.device_ip, port=self.device_port
                    )
                except (TimeoutError, OSError, TypeError) as retry_err:
                    setup_error = retry_err
                else:
                    _LOGGER.warning(
                        "Device recovered at %s during setup", self.device_ip
                    )
            if device_info is None:
                reason = _failure_reason(setup_error)
                if isinstance(setup_error, TimeoutError):
                    reason = f"{reason} after 3 attempts"
                _LOGGER.warning(
                    "Device %s:%s did not answer during setup: %s (%s)",
                    self.device_ip,
                    self.device_port,
                    reason,
                    type(setup_error).__name__,
                )
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="device_connection_failed",
                    translation_placeholders={
                        "host": self.device_ip,
                        "port": str(self.device_port),
                        "reason": reason,
                    },
                ) from setup_error
        finally:
            # The first refresh follows setup immediately; without this it
            # would send its first request inside the quiet gap.
            self._last_exchange_at = monotonic()

        if not device_info.stable_id:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="missing_stable_id",
                translation_placeholders={"host": self.device_ip},
            )

        # Guard against an IP reassigned to a different Marstek device:
        # the entry was created for a specific stable id, so the device
        # answering now must still match it. A mismatch means this entry
        # would otherwise silently read and control another device.
        configured_unique_id = self.config_entry.unique_id
        if configured_unique_id and device_info.stable_id != configured_unique_id:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="device_identity_mismatch",
                translation_placeholders={
                    "host": self.device_ip,
                    "expected": configured_unique_id,
                    "actual": device_info.stable_id,
                },
            )

        if device_info.device_type not in SUPPORTED_DEVICE_TYPES:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="unsupported_device",
                translation_placeholders={"device_type": device_info.device_type},
            )

        self.device_info = device_info
        await self._async_setup_time_sync()

    async def _async_wait_quiet_gap(self) -> None:
        """Wait out the device's quiet gap before the next request.

        The device handles one request at a time and silently drops a request
        that arrives while the previous one is still being completed, so every
        exchange has to be at least :data:`DEVICE_QUIET_GAP` after the previous
        one. Callers hold :attr:`_device_lock`, which is what makes the check
        and the request that follows it atomic: no poll can slip in between.
        """
        if self._last_exchange_at is None:
            return
        remaining = DEVICE_QUIET_GAP - (monotonic() - self._last_exchange_at)
        if remaining > 0:
            await asyncio.sleep(remaining)

    def adopt_client(self, client: MarstekUDPClient) -> None:
        """Poll through a newly bound client after the manager rebound it.

        Called by :class:`MarstekUDPClientManager` before the previous socket
        is released, so the next poll never starts on a closed client.
        """
        self.udp_client = client
        # Counters belong to the client instance, so the previous baseline no
        # longer applies to the fresh socket.
        self._stats_baseline = {}
        # The client's own "method not found" verdicts died with the old
        # client, so this coordinator's clock verdict must not outlive it
        # either: keep the panel from saying "Not supported" about a firmware
        # whose verdicts were just forgotten. The next clock read decides it
        # again.
        self._time_method_supported = None
        _LOGGER.debug(
            "Device %s now polls through UDP source port %s",
            self.device_ip,
            self.source_port,
        )

    def async_note_manual_reconnect(self) -> None:
        """Reset the rebind budget after a manual ``marstek.reconnect``.

        A manual reconnect is allowed to run outside the automatic budget
        (a user watching the device may know it was just power-cycled), so it
        also clears the pause, the slowed poll interval and the Repairs issue.
        """
        self._silent_polls = 0
        self._note_recovery(confirmed=True)

    async def _async_rediscover_address(self) -> str | None:
        """Broadcast once and return the address the device answers from now.

        Only runs when the cached address went silent: the device may have
        moved (Ethernet/Wi-Fi switch, new DHCP lease) while its hardware id
        stayed the same. Rate-limited because a device that is really offline
        answers nothing and must not trigger a broadcast on every poll.
        """
        if not self.config_entry.unique_id:
            return None
        now = monotonic()
        if self._next_rediscover_at is not None and now < self._next_rediscover_at:
            return None

        discovered = await async_find_device_ip(
            self.udp_client,
            self.config_entry.unique_id,
            timeout=FAST_DISCOVERY_TIMEOUT,
        )
        if discovered is None or discovered == self.device_ip:
            delay = REDISCOVERY_BACKOFF[
                min(self._rediscover_attempts, len(REDISCOVERY_BACKOFF) - 1)
            ]
            self._next_rediscover_at = now + delay
            self._rediscover_attempts += 1
            return discovered
        self._rediscover_attempts = 0
        self._next_rediscover_at = None
        return discovered

    def _apply_discovered_address(self, new_ip: str) -> None:
        """Persist a recovered address so reloads and restarts use it too."""
        old_ip = self.device_ip
        if new_ip == old_ip:
            return
        title = self.config_entry.title
        if old_ip and old_ip in title:
            title = title.replace(old_ip, new_ip)
        self.device_ip = new_ip
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_HOST: new_ip},
            title=title,
        )
        _LOGGER.warning(
            "Device %s now answers at %s; updating the config entry",
            old_ip,
            new_ip,
        )

    async def _async_try_address_recovery(self) -> bool:
        """Recover a moved device during polling.

        Returns True when the entry was updated; the caller then leaves the
        poll with the previous reading and the scheduled reload points every
        component at the new address.
        """
        discovered = await self._async_rediscover_address()
        if not discovered or discovered == self.device_ip:
            return False
        self._apply_discovered_address(discovered)
        self._silent_polls = 0
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return True

    async def _async_maybe_rebind(self, silent_polls: int) -> bool:
        """Replace the UDP socket when the device has ignored this session.

        Returns True when a rebind ran and the device answered the single
        probe request, which means the caller can treat the failed poll as
        recovered. The policy and its numbers are documented on the
        ``REBIND_*`` constants.
        """
        manager = self._client_manager
        if manager is None or silent_polls < REBIND_AFTER_SILENT_POLLS:
            return False

        now = dt_util.utcnow()
        if self._rebind_cooldown_until is not None:
            if now < self._rebind_cooldown_until:
                return False
            # The pause is over: allow a fresh episode, within the daily cap.
            self._rebind_cooldown_until = None
            self._rebind_attempts = 0
            self._next_rebind_at = None

        if self._next_rebind_at is not None and now < self._next_rebind_at:
            return False

        self._rebind_times = [
            stamp for stamp in self._rebind_times if now - stamp < REBIND_DAILY_WINDOW
        ]
        if len(self._rebind_times) >= REBIND_DAILY_LIMIT:
            self._enter_rebind_cooldown(
                f"{REBIND_DAILY_LIMIT} automatic rebinds within 24 hours"
            )
            return False

        # A device that does not answer ping is off or rebooting: a new source
        # port cannot help, and rebinding it would only churn sockets.
        if await async_ping_host(self.device_ip, timeout=REBIND_PING_TIMEOUT) is False:
            _LOGGER.warning(
                "Device %s does not answer ping; not rebinding the UDP socket "
                "(%d silent polls)",
                self.device_ip,
                silent_polls,
            )
            return False

        reason = f"no response for {silent_polls} consecutive polls"
        self._rebind_attempts += 1
        self._rebind_total += 1
        self._rebind_times.append(now)
        self._last_rebind_at = now
        self._last_rebind_reason = reason
        if not await manager.async_rebind(f"{self.device_ip}: {reason}"):
            self._schedule_next_rebind(now)
            return False

        if await self._async_probe_device():
            _LOGGER.warning(
                "Device %s answered again after the rebind (source port %s)",
                self.device_ip,
                self.source_port,
            )
            self._note_recovery(confirmed=False)
            return True

        self._schedule_next_rebind(now)
        return False

    async def _async_probe_device(self) -> bool:
        """Probe the new socket until it answers or the attempts are spent.

        A single GetDevice request, not the five-method status round: the point
        is to learn whether the device answers the new source port at all.
        The request is repeated because a single dropped datagram would
        otherwise schedule the next rebind 30 minutes out even though the new
        socket works.
        """
        for attempt in range(1, REBIND_PROBE_ATTEMPTS + 1):
            try:
                async with self._device_lock:
                    await self._async_wait_quiet_gap()
                    try:
                        await self.udp_client.get_device_info(
                            self.device_ip,
                            port=self.device_port,
                            timeout=REBIND_PROBE_TIMEOUT,
                        )
                    finally:
                        self._last_exchange_at = monotonic()
            except (TimeoutError, OSError, TypeError) as err:
                _LOGGER.log(
                    logging.WARNING
                    if attempt == REBIND_PROBE_ATTEMPTS
                    else logging.INFO,
                    "Device %s still silent after the UDP rebind "
                    "(attempt %d/%d, %s: %s)",
                    self.device_ip,
                    attempt,
                    REBIND_PROBE_ATTEMPTS,
                    type(err).__name__,
                    err,
                )
                continue
            return True
        return False

    def _schedule_next_rebind(self, now: datetime) -> None:
        """Plan the next attempt, or pause rebinding after the last one."""
        if self._rebind_attempts >= REBIND_MAX_ATTEMPTS:
            self._enter_rebind_cooldown(
                f"{self._rebind_attempts} rebinds without an answer"
            )
            return
        delay = REBIND_RETRY_DELAYS[self._rebind_attempts - 1]
        self._next_rebind_at = now + delay
        _LOGGER.warning(
            "Next automatic rebind for %s in %d minutes (attempt %d/%d failed)",
            self.device_ip,
            int(delay.total_seconds() // 60),
            self._rebind_attempts,
            REBIND_MAX_ATTEMPTS,
        )

    def _enter_rebind_cooldown(self, reason: str) -> None:
        """Stop rebinding for a while and slow polling down.

        The device stopped answering even a brand-new source port, so the
        integration cannot recover it on its own; polling continues at a slow
        rate so the entity recovers by itself once the device is power-cycled.
        """
        self._rebind_cooldown_until = dt_util.utcnow() + REBIND_COOLDOWN
        self._next_rebind_at = None
        self.update_interval = REBIND_BACKOFF_INTERVAL
        _LOGGER.error(
            "Device %s ignores new UDP source ports (%s); pausing automatic "
            "rebinding until %s and polling every %d minutes",
            self.device_ip,
            reason,
            self._rebind_cooldown_until.isoformat(timespec="seconds"),
            int(REBIND_BACKOFF_INTERVAL.total_seconds() // 60),
        )
        self._raise_rebind_issue(reason)

    def reply_stats(self) -> dict[str, Any] | None:
        """Return the UDP client's reply counters for this device.

        Returns None when the installed library predates ``get_stats`` or
        reports something other than counters, so the health check can still
        run on an older dependency.
        """
        getter = getattr(self.udp_client, "get_stats", None)
        if not callable(getter):
            return None
        try:
            stats = getter(self.device_ip)
        except Exception:  # noqa: BLE001 - diagnostics must never break a poll
            return None
        counters = ("received", "matched", "unmatched", "id_mismatch")
        if not isinstance(stats, dict) or not all(
            isinstance(stats.get(key), int) for key in counters
        ):
            return None
        return stats

    def _snapshot_reply_stats(self) -> None:
        """Remember the counters a successful poll ended on."""
        stats = self.reply_stats()
        if stats is None:
            self._stats_baseline = {}
            return
        self._stats_baseline = {
            key: stats[key]
            for key in ("received", "matched", "unmatched", "id_mismatch")
        }

    def _episode_reply_stats(self) -> dict[str, Any] | None:
        """Return how many replies arrived since the last successful poll."""
        stats = self.reply_stats()
        if stats is None:
            return None
        # A rebound client starts its counters at zero; clamp rather than
        # report a negative delta if the baseline was not cleared in time.
        episode = {
            key: max(0, stats[key] - self._stats_baseline.get(key, 0))
            for key in ("received", "matched", "unmatched", "id_mismatch")
        }
        episode["last_sent_id"] = stats.get("last_sent_id")
        episode["last_echoed_id"] = stats.get("last_echoed_id")
        return episode

    async def _async_diagnose_connection(self, silent_polls: int) -> dict[str, Any]:
        """Attribute one silent episode to a layer using three signals.

        ICMP reachability, whether any UDP packet arrived during the episode,
        and whether such packets were dropped as unmatched separate a device
        that is off from a broken host path and from a protocol mismatch.
        """
        stats = self._episode_reply_stats()
        ping = await async_ping_host(self.device_ip)
        # The verdict is stored in diagnostics, where the device IP is
        # redacted, so the summaries name the layer without repeating it.
        if ping is False:
            layer = "device_offline"
            summary = (
                "The device does not answer ICMP either, so it is off or off "
                "the network."
            )
        elif stats is not None and stats["unmatched"] > 0:
            layer = "protocol"
            if stats["id_mismatch"] > 0:
                summary = (
                    "Replies arrive but are dropped before matching: the "
                    f"firmware echoed request id {stats['last_sent_id']} as "
                    f"{stats['last_echoed_id']} (low 16 bits only)."
                )
            else:
                summary = (
                    f"{stats['unmatched']} replies arrived but none matched a "
                    "request, so the fault is in the reply handling rather "
                    "than an offline device."
                )
        elif stats is not None and stats["received"] == 0:
            layer = "ha_network"
            summary = (
                "No UDP reply reached Home Assistant during this outage "
                "although the device answers ICMP, so either the host path "
                "or the device's own UDP service is at fault."
            )
        elif stats is not None:
            layer = "device_silent"
            summary = (
                "The device answers ICMP and sent packets, but none of them "
                "answered a request on this UDP session."
            )
        elif ping is True:
            # Without the reply counters an unmatched reply is possible too,
            # so naming a layer here would be a guess. Keep the verdict open.
            layer = "unknown"
            summary = (
                "The device answers ICMP, but the installed library cannot "
                "report reply counters, so a silent device, a protocol "
                "mismatch and a host path fault cannot be told apart."
            )
        else:
            layer = "unknown"
            summary = (
                "The ICMP check was unavailable and the installed library "
                "cannot report reply counters."
            )
        return {
            "checked_at": dt_util.utcnow().isoformat(timespec="seconds"),
            "layer": layer,
            "summary": summary,
            "silent_polls": silent_polls,
            "ping": ping,
            "episode_replies": stats,
        }

    def _raise_connection_issue(self, health: dict[str, Any]) -> None:
        """Report the lost device in Repairs, once per outage.

        Repairs carries the whole diagnosis in the issue description, keeps the
        entry across restarts and removes it as soon as the device answers, so
        it replaces the persistent notification the integration used to raise.
        """
        if self._connection_issue_raised or self._rebind_issue_raised:
            # The power-cycle issue already names this outage and the action
            # that ends it; a second entry would only repeat the diagnosis.
            return
        self._connection_issue_raised = True
        layer = str(health["layer"])
        stats = health.get("episode_replies")
        replies = (
            ", ".join(f"{key}={stats[key]}" for key in sorted(stats))
            if isinstance(stats, dict)
            else "not reported by the installed library"
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._connection_issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_CONNECTION_LOST,
            translation_placeholders={
                "host": self.device_ip,
                "layer": layer,
                "silent_polls": str(health["silent_polls"]),
                "checked_at": str(health["checked_at"]),
                "summary": str(health["summary"]),
                "hint": _CONNECTION_HINTS.get(layer, ""),
                "replies": replies,
            },
            data={
                "host": self.device_ip,
                "layer": layer,
                "silent_polls": int(health["silent_polls"]),
                "checked_at": str(health["checked_at"]),
            },
        )

    def _withdraw_connection_issue(self) -> None:
        """Delete the connection issue but keep its diagnosis for diagnostics."""
        self._connection_issue_raised = False
        ir.async_delete_issue(self.hass, DOMAIN, self._connection_issue_id)

    def _clear_connection_health(self) -> None:
        """Forget the outage verdict once the device answers again."""
        self.connection_health = None
        self._withdraw_connection_issue()

    def _raise_rebind_issue(self, reason: str) -> None:
        """Ask the user to power-cycle the device, once per cooldown.

        Withdraws the connection issue first: this entry describes the same
        outage and adds the action that clears it, so showing both would only
        give conflicting advice.
        """
        if self._rebind_issue_raised:
            return
        self._rebind_issue_raised = True
        self._withdraw_connection_issue()
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._rebind_issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=ISSUE_REBIND_EXHAUSTED,
            translation_placeholders={
                "host": self.device_ip,
                "reason": reason,
                "cooldown_hours": str(int(REBIND_COOLDOWN.total_seconds() // 3600)),
                "poll_minutes": str(int(REBIND_BACKOFF_INTERVAL.total_seconds() // 60)),
            },
            data={
                "host": self.device_ip,
                "rebind_attempts": self._rebind_attempts,
                "rebind_total": self._rebind_total,
                "last_rebind_at": self._last_rebind_at.isoformat(timespec="seconds")
                if self._last_rebind_at is not None
                else None,
            },
        )

    @callback
    def async_clear_issues(self) -> None:
        """Withdraw both Repairs issues, e.g. when the entry unloads.

        A removed integration must not leave a repair behind that nothing can
        clear any more.
        """
        self.connection_health = None
        self._withdraw_connection_issue()
        self._rebind_issue_raised = False
        ir.async_delete_issue(self.hass, DOMAIN, self._rebind_issue_id)

    def _note_recovery(self, *, confirmed: bool) -> None:
        """Clear the rebind budget after the device answered again.

        ``confirmed`` is True when a full poll answered: then even the guard
        window is dropped. A probe answers with a single request, so the next
        scheduled poll still has to confirm it; keeping a guard window stops a
        device that answers a probe but not a full round from rebinding every
        30 seconds.
        """
        paused = self._rebind_cooldown_until is not None
        self._rebind_attempts = 0
        self._rebind_times.clear()
        self._rebind_cooldown_until = None
        self._next_rebind_at = (
            None if confirmed else dt_util.utcnow() + REBIND_RETRY_DELAYS[0]
        )
        if self.update_interval != SCAN_INTERVAL:
            self.update_interval = SCAN_INTERVAL
        if paused:
            _LOGGER.warning(
                "Device %s answered again; automatic UDP rebinding re-enabled",
                self.device_ip,
            )
        # Not gated on ``_rebind_issue_raised``: a persistent issue raised
        # before a restart must still disappear on the first good poll.
        self._rebind_issue_raised = False
        ir.async_delete_issue(self.hass, DOMAIN, self._rebind_issue_id)
        self._clear_connection_health()

    def _polling_paused(self) -> bool:
        """Return whether the client holds polls for an in-flight write.

        The library raises ``MarstekNoResponse`` for a skipped poll, the same
        exception it uses for a silent device. A skipped poll sent no request,
        so it says nothing about reachability and must not be counted as
        silence.
        """
        checker = getattr(self.udp_client, "is_polling_paused", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(self.device_ip))
        except Exception:  # noqa: BLE001 - a guard must never break a poll
            return False

    @override
    async def _async_update_data(self) -> MarstekDeviceStatus:
        """Fetch device data from the Marstek client library.

        A fully silent poll (MarstekNoResponse) keeps the last successful
        reading rather than immediately marking the entities unavailable,
        matching the client library contract. The silence is counted, and
        after ``MAX_SILENT_POLLS`` consecutive silent polls the entities are
        marked unavailable via UpdateFailed, so a prolonged outage does not
        keep showing stale-but-plausible data forever. A single successful
        poll clears the counter.

        A poll skipped because a write holds polling is not counted: no
        request was sent, so it is not evidence of silence.

        Silence past ``REBIND_AFTER_SILENT_POLLS`` first tries to escape a
        device session that is stuck on this socket's source port (see
        :meth:`_async_maybe_rebind`); only if that fails does the poll report
        the outage to the coordinator.
        """
        _LOGGER.debug("Start polling device: %s", self.device_ip)
        previous = self.data
        # A write sets this so its own readback (Sys.GetInfo) lands now rather
        # than on the next extras cycle. It is only cleared once a poll has
        # actually answered, so a silent device keeps the request pending.
        # A cold start (nothing cached yet) forces the same slow group: after a
        # Home Assistant restart the entities would otherwise stay "unknown"
        # until the extras counter comes round, which is up to EXTRAS_INTERVAL
        # polls (~2.5 minutes at the 30 s scan interval). The library resets its
        # counter after a forced round, so the regular cadence resumes intact.
        force_extras = self._force_extras or previous is None

        try:
            async with self._device_lock:
                await self._async_wait_quiet_gap()
                try:
                    data = await self.udp_client.get_device_status(
                        self.device_ip,
                        port=self.device_port,
                        previous_data=previous,
                        include_pv=self.device_info.device_type in PV_DEVICE_TYPES,
                        force_extras=force_extras,
                    )
                finally:
                    # Measured from the end of the exchange: the round's last
                    # reply is the one the device's quiet gap counts from.
                    self._last_exchange_at = monotonic()
        except MarstekNoResponse:
            if self._polling_paused():
                # The client raises before sending anything while a write
                # holds polling, so this poll says nothing about the device.
                _LOGGER.debug(
                    "Device %s poll skipped: a write is in flight",
                    self.device_ip,
                )
                if self._silent_polls == 0 and previous is not None:
                    # Stay available: the previous reading is still the one
                    # this poll would have confirmed. The write's own refresh
                    # runs once it releases polling.
                    return previous
                # An outage is already in progress (or there is no reading
                # yet); a skipped poll must not make it look recovered.
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="device_update_failed",
                    translation_placeholders={
                        "host": self.device_ip,
                        "reason": "polling paused for an in-flight write",
                    },
                ) from None
            self._silent_polls += 1
            silent_polls = self._silent_polls
            # A device that switched between Ethernet and Wi-Fi answers at a
            # new address while this entry still polls the old one. One
            # broadcast finds it by stable id; do that before the socket-based
            # escape below, which cannot fix a wrong target address.
            if (
                silent_polls == 1
                and previous is not None
                and await self._async_try_address_recovery()
            ):
                return previous
            # The device may be up (ping answers) but stuck on this socket's
            # source port; a rebound socket is the only thing that recovers it
            # without restarting Home Assistant.
            if await self._async_maybe_rebind(silent_polls):
                self._silent_polls = 0
                return previous
            if previous is None or silent_polls >= MAX_SILENT_POLLS:
                # No data yet, or the device has been silent long enough that
                # the last reading is no longer trustworthy.
                if self.connection_health is None:
                    self.connection_health = await self._async_diagnose_connection(
                        silent_polls
                    )
                    _LOGGER.warning(
                        "Device %s connection lost (%s): %s",
                        self.device_ip,
                        self.connection_health["layer"],
                        self.connection_health["summary"],
                    )
                    self._raise_connection_issue(self.connection_health)
                _LOGGER.warning(
                    "Device %s silent for %d polls; marking unavailable",
                    self.device_ip,
                    silent_polls,
                )
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="device_update_failed",
                    translation_placeholders={
                        "host": self.device_ip,
                        "reason": (f"no response for {silent_polls} consecutive polls"),
                    },
                ) from None
            _LOGGER.warning(
                "Device %s did not answer; keeping last data (silent %d/%d)",
                self.device_ip,
                silent_polls,
                MAX_SILENT_POLLS,
            )
            # A readback can be the poll that lands in the device's quiet gap
            # right after the command; retry it instead of waiting a full
            # interval for the next scheduled poll.
            self._schedule_readback_retry()
            return previous
        except (TimeoutError, OSError, TypeError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="device_update_failed",
                translation_placeholders={
                    "host": self.device_ip,
                    "reason": _failure_reason(err),
                },
            ) from err

        self._silent_polls = 0
        self._rediscover_attempts = 0
        self._next_rediscover_at = None
        self._snapshot_reply_stats()
        self._note_recovery(confirmed=True)
        # A user restart asked for a capability refresh. This poll has just
        # re-asked the optional methods, so rebuild the entity set from the new
        # verdicts (a firmware that gained Sys.GetInfo/Err.Get needs entities
        # only a fresh setup creates).
        if self._capability_reload_due:
            self._capability_reload_due = False
            self._schedule_capability_reload()
        # A Manual reply carries the schedule; keep the copy the panel reads
        # and persists it for the Auto periods and restarts that cannot.
        await self._remember_manual_slots(data)
        # The reading that follows a write decides whether the controls can drop
        # the forced extras group: while the written control still reports the
        # value it had before the command, the device has not published the
        # change yet, so keep asking instead of waiting for the extras cadence.
        if self._readback_still_stale(data):
            self._schedule_readback_retry()
            return data

        self._readback_key = None
        self._force_extras = False
        return data

    def _schedule_readback_retry(self) -> None:
        """Re-read the device while a written control has not caught up.

        Used both when the readback answered with the pre-write value and when
        it answered with nothing at all. Each attempt keeps the extras group
        forced, so the retry is a ``Sys.GetInfo`` round and not a plain poll.
        Returns after the schedule is spent, handing the value back to the
        regular poll rather than polling forever.
        """
        if self._readback_key is None:
            return
        if self._readback_attempts >= len(READBACK_RETRY_DELAYS):
            _LOGGER.debug(
                "Device %s never published the new %s after %d re-reads; "
                "falling back to the regular poll",
                self.device_ip,
                self._readback_key,
                len(READBACK_RETRY_DELAYS),
            )
            # The device has had the whole schedule and still reports its old
            # value, so it is not going to adopt the command: drop the pending
            # value now rather than leave it on screen until PENDING_VALUE_TIMEOUT.
            self._pending_values.pop(self._readback_key, None)
            self._readback_key = None
            self._force_extras = False
            return
        delay = READBACK_RETRY_DELAYS[self._readback_attempts]
        self._readback_attempts += 1
        self._force_extras = True
        _LOGGER.debug(
            "Device %s still reports the old %s after a write; re-reading in %.1fs (%d/%d)",
            self.device_ip,
            self._readback_key,
            delay,
            self._readback_attempts,
            len(READBACK_RETRY_DELAYS),
        )
        self.config_entry.async_create_background_task(
            self.hass,
            self._async_read_back(delay),
            f"Marstek readback retry {self.device_ip}",
        )

    def _control_value(self, key: str) -> Any:
        """What a control currently reports, or None when it is not in the data."""
        # Home Assistant declares ``data: _DataT`` and only widens it at
        # runtime (``None`` until the first poll answers), so mypy believes the
        # return below cannot happen.
        if self.data is None:
            return None  # type: ignore[unreachable]
        try:
            return self.data.get_value(key)
        except Exception:  # noqa: BLE001 - keys the status does not carry
            return None

    def _readback_still_stale(self, data: MarstekDeviceStatus) -> bool:
        """True while the control a write just changed has not moved yet."""
        if self._readback_key is None or self._readback_before is None:
            return False
        try:
            return data.get_value(self._readback_key) == self._readback_before
        except Exception:  # noqa: BLE001 - nothing to compare against
            return False

    async def async_write(
        self,
        key: str,
        action: Callable[[], Coroutine[Any, Any, None]],
        *,
        expect: Any = None,
    ) -> bool:
        """Queue a write on this device's debounce queue.

        ``key`` identifies the *device state* being changed, not the entity:
        controls that write the same state share one key so the latest request
        wins, and unrelated controls keep separate keys so one is never
        coalesced away behind another. Ordering, coalescing and cancellation
        are the queue's (see :mod:`.write_queue`); one refresh follows each
        executed write.

        The command is held back until :data:`DEVICE_QUIET_GAP` has passed
        since the device last answered, and the poll round is kept out while it
        is sent. Without that the write could leave the moment a poll's last
        reply landed -- exactly where the device drops a request silently.

        The refresh that follows a write runs the slow extras group, so the
        value the device now reports reaches the entities that display it.
        The flag is set inside the action: the queue refreshes as soon as the
        action returns, so setting it afterwards would be too late.

        ``expect`` is the value the control should show from now on, in the
        entity's own units (a depth, an option string, a switch position). It is
        only honoured once the device has acknowledged the command, and it is
        what makes a control move immediately instead of waiting for the
        readback -- see :meth:`display_value`.

        Returns ``True`` when this action ran on the device, ``False`` when a
        later same-key write superseded it.
        """

        async def write_and_read_back() -> None:
            async with self._device_lock:
                # The gap and the command are one critical section: a poll that
                # ends mid-wait would otherwise reset the clock and the write
                # would leave right after its last reply, inside the device's
                # quiet gap, where it is dropped without an error.
                await self._async_wait_quiet_gap()
                before = self._control_value(key)
                try:
                    await action()
                finally:
                    self._last_exchange_at = monotonic()
            self._readback_key = key
            self._readback_before = before
            self._readback_attempts = 0
            self._force_extras = True

        wrote = await self._write_queue.async_write(key, write_and_read_back)
        if wrote and expect is not None:
            self._pending_values[key] = (expect, monotonic() + PENDING_VALUE_TIMEOUT)
            # Redraw the controls now: the entities read display_value() while
            # HA writes their state, so this is what puts the acknowledged value
            # on screen before the readback arrives.
            self.async_update_listeners()
        return wrote

    def display_value(self, key: str, reported: Any) -> Any:
        """The value a control should show for ``key``: pending, else reported.

        A write the device acknowledged leads the reading until the two agree or
        :data:`PENDING_VALUE_TIMEOUT` runs out. Every control goes through this,
        so an entity click and a service call behave the same way, and the value
        always falls back to what the device actually holds.
        """
        pending = self._pending_values.get(key)
        if pending is None:
            return reported
        expected, expires = pending
        if reported == expected or monotonic() >= expires:
            del self._pending_values[key]
            return reported
        return expected

    async def _async_read_back(self, delay: float = 0.0) -> None:
        """Poll once after a write so the controls show the new device value.

        Scheduled as a background task rather than awaited: the readback needs
        a full poll round trip, and a service call should not wait for that.
        Tying the task to the config entry means an unload cancels it instead
        of leaving a poll running against a removed device. The forced extras
        group makes the poll include ``Sys.GetInfo``, which is otherwise only
        read every ``EXTRAS_INTERVAL`` polls.

        ``delay`` spaces out the retries a device needs when it publishes a new
        value a moment after acknowledging the command.
        """

        async def refresh() -> None:
            if delay:
                await asyncio.sleep(delay)
            await self.async_refresh()

        self.config_entry.async_create_background_task(
            self.hass, refresh(), f"Marstek readback {self.device_ip}"
        )

    @override
    async def async_shutdown(self) -> None:
        """Stop the write queue, the clock timers and the coordinator on unload.

        Cancels any queued write and the background drain task so a pending
        command cannot fire (and refresh) after the integration is gone, stops
        the clock read / daily sync timers, then lets the base class cancel the
        scheduled/debounced refresh -- otherwise a queued refresh could still
        poll the device after the entry unloaded.
        """
        for unsub in self._time_unsubs:
            unsub()
        self._time_unsubs.clear()
        await self._write_queue.async_shutdown()
        await super().async_shutdown()


type MarstekConfigEntry = ConfigEntry[MarstekDataUpdateCoordinator]
