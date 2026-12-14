"""Data update coordinator for Marstek devices."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import Any, Final, override

from aiomarstek import (
    CMD_TIME_GET,
    DEFAULT_UDP_PORT,
    PV_DEVICE_TYPES,
    SUPPORTED_DEVICE_TYPES,
    MarstekDeviceInfo,
    MarstekDeviceStatus,
    MarstekManualSlot,
    MarstekNoResponse,
    MarstekSetError,
    MarstekUDPClient,
    normalize_ip_address,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.hass_dict import HassKey

from .capability_watch import CapabilityWatch
from .connection_recovery import ConnectionRecovery
from .const import (
    CONF_PORT,
    CONF_TIME_SYNC,
    DOMAIN,
    SCAN_INTERVAL,
    TIME_SYNC_OFF,
)
from .helpers import (
    MarstekUDPClientManager,
    async_get_device_info,
)
from .manual_schedule import ManualSchedule
from .session import DeviceSession
from .time_sync import DeviceClock
from .write_pipeline import WritePipeline

_LOGGER = logging.getLogger(__name__)

# Consecutive fully silent polls tolerated before the entities are marked
# unavailable. The first MAX_SILENT_POLLS - 1 silent polls keep the last
# reading so a single glitch does not flip the entities; the MAX_SILENT_POLLS-th
# one raises UpdateFailed so a real outage surfaces.
MAX_SILENT_POLLS = 3


# After a user restart, wait this long past the first successful poll before
# reloading the entry: the reload rebuilds the entity set from the verdicts the
# poll just refreshed, and must not race the update that scheduled it.
RESTART_RELOAD_DELAY: Final = 5.0

MARSTEK_UDP_CLIENT: HassKey[MarstekUDPClient] = HassKey(DOMAIN)
MARSTEK_UDP_MANAGER: HassKey[MarstekUDPClientManager] = HassKey(f"{DOMAIN}_udp")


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
        # The device UDP port is configurable per device; the local API
        # documents 49152-65535 as the recommended custom range. The shared
        # client binds its own local port, so only the target port here changes
        # between devices. The session owns the client, the address, the
        # exchange lock and the quiet-gap clock; everything else reaches them
        # through it.
        self.session = DeviceSession(
            udp_client,
            client_manager,
            normalize_ip_address(config_entry.data[CONF_HOST]),
            config_entry.data.get(CONF_PORT, DEFAULT_UDP_PORT),
        )
        # One object owns the rebind/rediscovery budget, the outage verdict and
        # the Repairs issues that report them; the poll loop only asks it what
        # to try.
        self.recovery = ConnectionRecovery(
            hass,
            self.session,
            config_entry,
            set_update_interval=self._set_update_interval,
            get_update_interval=lambda: self.update_interval,
        )
        self._silent_polls = 0
        # The write path owns the debounce queue, the post-write readback
        # retries and the value a control shows while that readback catches up.
        # The pipeline reads the cached reading and asks for a refresh through
        # these callbacks instead of reaching back into the coordinator.
        self.write_pipeline = WritePipeline(
            hass,
            self.session,
            config_entry,
            get_data=lambda: self.data,
            on_refresh=self.async_refresh,
            on_update=self.async_update_listeners,
        )
        # Last Manual schedule the device reported (or the panel wrote). Kept
        # on disk because GetMode only includes manual_cfg in Manual mode, so
        # otherwise the panel loses the table on every restart and shows an
        # empty one whenever the device runs Auto.
        self.manual_schedule = ManualSchedule(
            hass,
            config_entry,
            get_data=lambda: self.data,
            get_pending=self._pending_manual_slots,
            get_device_ip=lambda: self.device_ip,
        )
        # Device clock. It is read for the diagnostic sensor and for the opt-in
        # correction, and never written unless the user picked a sync option:
        # Time.Set overwrites a wall clock that the device's schedules and its
        # daily energy counters are built on.
        self.clock = DeviceClock(
            hass,
            self.session,
            mode=config_entry.options.get(CONF_TIME_SYNC, TIME_SYNC_OFF),
            on_update=self.async_update_listeners,
            on_check=self._async_clock_check,
        )
        # Capability recovery after a user restart: the flag arms the one-shot
        # entry reload, and the other keeps it from being scheduled twice.
        self._capability_reload_due = False
        self._capability_reload_started = False
        # One background rewrite of the Manual rows the firmware disabled when
        # the device entered UPS; any later readback of the same wipe waits for
        # this one instead of queueing another (see manual_schedule).
        self._manual_repair_task: asyncio.Task[None] | None = None
        # A firmware swapped or rolled back from the Marstek app never presses
        # Restart; the watch notices the verdict a poll brings back and
        # re-confirms the version (see capability_watch).
        self.capability_watch = CapabilityWatch(
            hass,
            self.session,
            config_entry,
            get_verdicts=lambda: self.unsupported_methods,
            get_device_info=lambda: self.device_info,
            on_firmware_change=self._adopt_rechecked_firmware,
        )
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
    def device_ip(self) -> str:
        """Return the address the session currently polls."""
        return self.session.device_ip

    @device_ip.setter
    def device_ip(self, value: str) -> None:
        """Move the session to the address a discovery found."""
        self.session.device_ip = value

    @property
    def device_port(self) -> int:
        """Return the configured device UDP port."""
        return self.session.device_port

    @property
    def udp_client(self) -> MarstekUDPClient:
        """Return the client the session exchanges through."""
        return self.session.client

    @udp_client.setter
    def udp_client(self, client: MarstekUDPClient) -> None:
        """Swap in a client without touching the session's other state."""
        self.session.adopt(client)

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
        return self.recovery.rebind_attempts

    @property
    def rebind_total(self) -> int:
        """Return how many automatic rebinds this device has triggered."""
        return self.recovery.rebind_total

    @property
    def last_rebind_at(self) -> datetime | None:
        """Return when the automatic rebind last ran, if it ever did."""
        return self.recovery.last_rebind_at

    @property
    def last_rebind_reason(self) -> str | None:
        """Return why the automatic rebind last ran."""
        return self.recovery.last_rebind_reason

    @property
    def next_rebind_at(self) -> datetime | None:
        """Return when the next automatic rebind is due, if one is pending."""
        return self.recovery.next_rebind_at

    @property
    def rebind_cooldown_until(self) -> datetime | None:
        """Return when automatic rebinding is allowed again after a pause."""
        return self.recovery.rebind_cooldown_until

    @property
    def connection_health(self) -> dict[str, Any] | None:
        """Return the last outage verdict, or None while the device answers."""
        return self.recovery.health

    @connection_health.setter
    def connection_health(self, value: dict[str, Any] | None) -> None:
        """Keep the diagnostics consumers working while the verdict moves."""
        self.recovery.health = value

    @property
    def source_port(self) -> int | None:
        """Return the UDP source port the device currently answers."""
        return self.session.source_port

    @property
    def source_port_history(self) -> tuple[int, ...]:
        """Return the source ports used by the shared client, oldest first."""
        return self.session.source_port_history

    def _pending_manual_slots(self) -> tuple[MarstekManualSlot, ...] | None:
        """The schedule a just-acknowledged write asked for, while it leads.

        Used the same way as :meth:`display_value` for the single-value
        controls: the panel reopens before the readback lands, so it must see
        what was written rather than the previous table.
        """
        pending = self.write_pipeline.pending_value("manual_slots")
        if pending is None:
            return None
        return tuple(pending)

    @property
    def manual_slots(self) -> tuple[MarstekManualSlot, ...] | None:
        """Last known Manual schedule, device reading first then the cache.

        ``None`` means no schedule has been seen at all; an empty tuple is a
        device reply that reported no slots. The cache keeps the table
        available while the device runs Auto and across restarts. A schedule
        the device just acknowledged leads until the readback catches up.
        """
        return self.manual_schedule.slots

    @property
    def manual_schedule_source(self) -> str | None:
        """Where :attr:`manual_slots` came from: pending, device or cache."""
        return self.manual_schedule.source

    def manual_schedule_attributes(self) -> dict[str, Any] | None:
        """Return the Manual schedule as sensor attributes."""
        return self.manual_schedule.attributes()

    @property
    def device_time(self) -> datetime | None:
        """Last clock reading of the device, as a naive local datetime."""
        return self.clock.device_time

    @property
    def device_time_offset(self) -> float | None:
        """Device clock minus Home Assistant local time, in seconds.

        Positive means the device is ahead. ``None`` until a Time.Get has
        answered (or when the firmware does not implement it).
        """
        return self.clock.offset

    @property
    def time_method_supported(self) -> bool | None:
        """Whether the firmware answers Time.Get, or None while unknown."""
        return self.clock.supported

    @property
    def time_sync_mode(self) -> str:
        """Return the configured clock sync mode."""
        return self.clock.mode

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
        if self.clock.supported is False:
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
        self.write_pipeline.force_extras = True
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
        self.clock.reset_verdict()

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

    @callback
    def _adopt_rechecked_firmware(self, device_info: MarstekDeviceInfo) -> None:
        """Take the firmware a recheck read and rebuild the entity set for it.

        The reload is what makes the entity set match the firmware that is
        actually running; the watch already rewrote the registry's sw_version.
        """
        self.device_info = device_info
        self._schedule_capability_reload()

    def device_time_attributes(self) -> dict[str, Any] | None:
        """Return the clock reading and its timestamp as sensor attributes."""
        return self.clock.attributes()

    async def _async_clock_check(self, *, correct: bool = False) -> float | None:
        """Run the public clock check, resolved late so a patch intercepts it."""
        return await self.async_check_device_time(correct=correct)

    async def async_check_device_time(self, *, correct: bool = False) -> float | None:
        """Read the device clock and optionally correct it; never raises."""
        return await self.clock.async_check(correct=correct)

    async def async_sync_device_time(self) -> float | None:
        """Force the device clock to Home Assistant local time."""
        return await self.clock.async_sync()

    async def async_set_time_sync_mode(self, mode: str) -> None:
        """Apply a clock sync mode chosen from the panel."""
        await self.clock.async_set_mode(mode)

    @override
    async def _async_setup(self) -> None:
        """Validate device availability and cache its device information."""
        await self.manual_schedule.async_load()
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
            recovered = await self.recovery.async_rediscover_address()
            if recovered and recovered != self.device_ip:
                self.recovery.apply_discovered_address(recovered)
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
            self.session.note_exchange()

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
        await self.clock.async_setup()

    def adopt_client(self, client: MarstekUDPClient) -> None:
        """Poll through a newly bound client after the manager rebound it.

        Called by :class:`MarstekUDPClientManager` before the previous socket
        is released, so the next poll never starts on a closed client.
        """
        self.udp_client = client
        # Counters belong to the client instance, so the previous baseline no
        # longer applies to the fresh socket.
        self.recovery.reset_reply_stats()
        # The client's own "method not found" verdicts died with the old
        # client, so this coordinator's clock verdict must not outlive it
        # either: keep the panel from saying "Not supported" about a firmware
        # whose verdicts were just forgotten. The next clock read decides it
        # again.
        self.clock.reset_verdict()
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
        self.recovery.note_recovery(confirmed=True)

    def _set_update_interval(self, interval: timedelta) -> None:
        """Set the poll interval; the recovery cooldown slows it down."""
        self.update_interval = interval

    async def _async_try_address_recovery(self) -> bool:
        """Recover a moved device and reset the silence count on success."""
        if not await self.recovery.async_try_address_recovery():
            return False
        self._silent_polls = 0
        return True

    async def _async_maybe_rebind(self, silent_polls: int) -> bool:
        """Replace the UDP socket when the device ignored this session."""
        return await self.recovery.async_maybe_rebind(silent_polls)

    def reply_stats(self) -> dict[str, Any] | None:
        """Return the UDP client's reply counters for this device."""
        return self.recovery.reply_stats()

    @callback
    def async_clear_issues(self) -> None:
        """Withdraw both Repairs issues, e.g. when the entry unloads."""
        self.recovery.clear_issues()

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
        force_extras = self.write_pipeline.force_extras or previous is None

        try:
            async with self.session.locked():
                data = await self.session.request(
                    self.udp_client.get_device_status,
                    self.device_ip,
                    port=self.device_port,
                    previous_data=previous,
                    include_pv=self.device_info.device_type in PV_DEVICE_TYPES,
                    force_extras=force_extras,
                )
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
                first_report = self.recovery.health is None
                if first_report:
                    health = await self.recovery.async_diagnose(silent_polls)
                    self.recovery.health = health
                    _LOGGER.warning(
                        "Device %s connection lost (%s): %s",
                        self.device_ip,
                        health["layer"],
                        health["summary"],
                    )
                    self.recovery.raise_connection_issue(health)
                # The first crossing already warned and raised the Repairs
                # issue; every later poll repeats the same state, so keep it
                # at debug instead of one warning per interval for a device
                # that stays offline.
                _LOGGER.log(
                    logging.WARNING if first_report else logging.DEBUG,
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
            self.write_pipeline.schedule_readback_retry()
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
        self.recovery.reset_rediscovery()
        self.recovery.snapshot_reply_stats()
        self.recovery.note_recovery(confirmed=True)
        # A method that answered on the last poll and is refused now means the
        # firmware changed without a restart; the watch re-confirms the version
        # and asks for the reload itself.
        self.capability_watch.note_poll()
        # A user restart asked for a capability refresh. This poll has just
        # re-asked the optional methods, so rebuild the entity set from the new
        # verdicts (a firmware that gained Sys.GetInfo/Err.Get needs entities
        # only a fresh setup creates).
        if self._capability_reload_due:
            self._capability_reload_due = False
            self._schedule_capability_reload()
        # A Manual reply carries the schedule; keep the copy the panel reads
        # and persists it for the Auto periods and restarts that cannot.
        await self.manual_schedule.async_remember(
            data,
            previous_mode=(
                None if previous is None else getattr(previous, "device_mode", None)
            ),
        )
        # A reply that shows the UPS wipe keeps the stored table; write the
        # active rows back once, outside this poll (a write inside it would
        # wait on the very refresh this cycle belongs to).
        repair = self.manual_schedule.take_repair_request()
        if repair is not None:
            self._schedule_manual_repair(repair)
        # The reading that follows a write decides whether the controls can drop
        # the forced extras group: while the written control still reports the
        # value it had before the command, the device has not published the
        # change yet, so keep asking instead of waiting for the extras cadence.
        if self.write_pipeline.readback_still_stale(data):
            self.write_pipeline.schedule_readback_retry()
            return data

        self.write_pipeline.clear_readback()
        return data

    def _schedule_manual_repair(self, slots: tuple[MarstekManualSlot, ...]) -> None:
        """Rewrite the Manual rows the firmware disabled on its way into UPS.

        Runs as a background task: the refresh that noticed the wipe is the
        one this poll belongs to, so awaiting the write here would deadlock
        the coordinator. One task at a time; a later readback of the same wipe
        is ignored while it is still running.
        """
        if self._manual_repair_task is not None and not self._manual_repair_task.done():
            return
        self._manual_repair_task = self.hass.async_create_background_task(
            self._async_repair_manual_slots(slots),
            f"Marstek manual repair {self.device_ip}",
        )

    async def _async_repair_manual_slots(
        self, slots: tuple[MarstekManualSlot, ...]
    ) -> None:
        """Write the enabled rows back once (the poll sees them restored)."""
        table = self.manual_slots or slots
        try:
            await self.async_write(
                "manual_slots",
                lambda: self.udp_client.set_manual_schedule(
                    self.device_ip, slots, port=self.device_port
                ),
                # The pending table is what the panel shows while the readback
                # catches up; it must keep the rows the user switched off too.
                expect=table,
            )
        except (MarstekSetError, RuntimeError, OSError) as err:
            # A shut-down queue or an unreachable device: keep the flag so the
            # next Manual switch (or restart) writes the rows again.
            _LOGGER.warning(
                "Could not restore the Manual schedule of %s: %s",
                self.device_ip,
                _failure_reason(err),
            )
            return
        finally:
            self._manual_repair_task = None

    async def async_write(
        self,
        key: str,
        action: Callable[[], Coroutine[Any, Any, None]],
        *,
        expect: Any = None,
    ) -> bool:
        """Queue a write on this device's debounce queue.

        See :meth:`.write_pipeline.WritePipeline.async_write` for the ordering,
        quiet-gap and pending-value rules; the pipeline owns the queue and the
        readback, so the coordinator only forwards the call.
        """
        return await self.write_pipeline.async_write(key, action, expect=expect)

    def display_value(self, key: str, reported: Any) -> Any:
        """The value a control should show for ``key``: pending, else reported.

        See :meth:`.write_pipeline.WritePipeline.display_value`: a value the
        device acknowledged leads the reading until the two agree or the
        pending window expires.
        """
        return self.write_pipeline.display_value(key, reported)

    @override
    async def async_shutdown(self) -> None:
        """Stop the write queue, the clock timers and the coordinator on unload.

        Cancels any queued write and the background drain task so a pending
        command cannot fire (and refresh) after the integration is gone, stops
        the clock read / daily sync timers, then lets the base class cancel the
        scheduled/debounced refresh -- otherwise a queued refresh could still
        poll the device after the entry unloaded.
        """
        await self.clock.async_stop()
        if self._manual_repair_task is not None:
            self._manual_repair_task.cancel()
            self._manual_repair_task = None
        await self.write_pipeline.async_shutdown()
        await super().async_shutdown()


type MarstekConfigEntry = ConfigEntry[MarstekDataUpdateCoordinator]
