"""Device clock reading and correction.

The device runs its schedules and its daily energy counters on its own wall
clock, so the integration only reads it for the diagnostic sensor and writes it
when the user opted in. ``Time.Set`` carries no timezone field: the device
stores exactly the local fields it is given, which is why a whole-hour offset is
treated as a time-zone mismatch rather than drift.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from aiomarstek import (
    MarstekMethodNotSupported,
    MarstekSetError,
    MarstekTimeError,
    MarstekUDPClient,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import (
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .const import (
    TIME_DAILY_SYNC_HOUR,
    TIME_READ_INTERVAL,
    TIME_SYNC_DAILY,
    TIME_SYNC_OPTIONS,
    TIME_SYNC_SETUP,
    TIME_SYNC_THRESHOLD,
    TIME_ZONE_MISMATCH_MIN,
)
from .session import DeviceSession

_LOGGER = logging.getLogger(__name__)

CheckClock = Callable[..., Awaitable[float | None]]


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


class DeviceClock:
    """The device clock: last reading, verdict and the sync timers."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DeviceSession,
        *,
        mode: str,
        on_update: Callable[[], None],
        on_check: CheckClock,
    ) -> None:
        """Track one device's clock with the configured sync mode."""
        self._hass = hass
        self._session = session
        # ``on_update`` redraws the clock entities after a reading; ``on_check``
        # is the coordinator's public check, so a tick or a mode switch runs the
        # same tolerant path as the rest of the integration (and tests can
        # intercept it).
        self._on_update = on_update
        self._on_check = on_check
        self.mode = mode
        self._device_time: datetime | None = None
        self._device_time_offset: float | None = None
        self._device_time_checked_at: datetime | None = None
        # None until a Time.Get has answered: a firmware may lack the method,
        # and a silent first read must not count as "unsupported".
        self._supported: bool | None = None
        self._unsubs: list[Callable[[], None]] = []

    @property
    def device_time(self) -> datetime | None:
        """Last clock reading of the device, as a naive local datetime."""
        return self._device_time

    @property
    def offset(self) -> float | None:
        """Device clock minus Home Assistant local time, in seconds.

        Positive means the device is ahead. ``None`` until a Time.Get has
        answered (or when the firmware does not implement it).
        """
        return self._device_time_offset

    @property
    def supported(self) -> bool | None:
        """Whether the firmware answers Time.Get, or None while unknown."""
        return self._supported

    def reset_verdict(self) -> None:
        """Forget the firmware verdict so the next read decides it again."""
        self._supported = None

    def attributes(self) -> dict[str, object] | None:
        """Return the raw clock reading and its timestamp as sensor attributes.

        Keys and order are fixed so an unchanged reading compares equal and
        the recorder does not write a row on every poll.
        """
        if self._device_time is None:
            return None
        attributes: dict[str, object] = {
            "device_time": self._device_time.isoformat(timespec="seconds"),
            "time_sync_mode": self.mode,
        }
        if self._device_time_checked_at is not None:
            attributes["checked_at"] = self._device_time_checked_at.isoformat(
                timespec="seconds"
            )
        return attributes

    async def async_check(self, *, correct: bool = False) -> float | None:
        """Read the device clock and optionally correct it; never raises.

        This is what the periodic read and the opt-in sync call. A device
        that stays silent, a firmware without Time.Get and a rejected write
        all leave the previous reading in place instead of disturbing the
        poll loop.
        """
        try:
            return await self._async_check(correct=correct, force=False)
        except MarstekMethodNotSupported:
            self._mark_unsupported()
            return None
        except MarstekSetError as err:
            _LOGGER.warning(
                "Device %s rejected the clock update: %s",
                self._session.device_ip,
                err.reason,
            )
            return self._device_time_offset
        except (TimeoutError, OSError, TypeError, MarstekTimeError) as err:
            _LOGGER.debug(
                "Could not read the clock of %s: %s", self._session.device_ip, err
            )
            return self._device_time_offset

    async def async_sync(self) -> float | None:
        """Force the device clock to Home Assistant local time.

        The "Sync time" button calls this: unlike the automatic path it skips
        the time-zone heuristic, because the user asked for the write. Errors
        propagate so the button can report them.
        """
        return await self._async_check(correct=True, force=True)

    async def _async_check(self, *, correct: bool, force: bool) -> float | None:
        """Read the device clock, and write it when a correction is due.

        Both exchanges are serialised against polls with the session's lock
        and the quiet gap, exactly like a control write, so a poll cannot land
        inside the round or right before the command.
        """
        if self._supported is False:
            raise MarstekMethodNotSupported(self._session.device_ip, "Time.Get")
        async with self._session.locked():
            device_time = await self._session.request(
                self._client.get_device_time,
                self._session.device_ip,
                port=self._session.device_port,
            )
            self._supported = True
            offset = self._store_device_time(device_time)

            if not correct or not (force or self._needs_correction(offset)):
                self._on_update()
                return offset

            # Naive local wall clock: Time.Set has no timezone field, so the
            # device stores exactly these fields and schedules against them.
            local_now = dt_util.now().replace(tzinfo=None)
            await self._session.request(
                self._client.set_device_time,
                self._session.device_ip,
                local_now,
                port=self._session.device_port,
            )
            _LOGGER.info(
                "Set the clock of %s to %s (was %+.0f s off)",
                self._session.device_ip,
                local_now.isoformat(timespec="seconds"),
                offset,
            )

            # Read the clock back: the reply is the ground truth, and the
            # second between measuring the offset and sending the command
            # shows up here.
            try:
                device_time = await self._session.request(
                    self._client.get_device_time,
                    self._session.device_ip,
                    port=self._session.device_port,
                )
            except (TimeoutError, OSError, TypeError, MarstekTimeError) as err:
                # The write was acknowledged, so the clock is correct within
                # the second it took to send it.
                _LOGGER.debug(
                    "Could not read the clock of %s back after setting it: %s",
                    self._session.device_ip,
                    err,
                )
                self._device_time = local_now
                self._device_time_offset = 0.0
                self._device_time_checked_at = dt_util.utcnow()
                self._on_update()
                return 0.0

            offset = self._store_device_time(device_time)
            self._on_update()
            return offset

    @property
    def _client(self) -> MarstekUDPClient:
        """Return the client the session currently exchanges through."""
        return self._session.client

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
                self._session.device_ip,
                offset,
            )
            return False
        return True

    def _mark_unsupported(self) -> None:
        """Remember that this firmware lacks Time.Get / Time.Set."""
        if self._supported is False:
            return
        self._supported = False
        _LOGGER.info(
            "Device %s does not implement Time.Get/Time.Set (firmware older "
            "than Open API 4.0); clock sync is unavailable",
            self._session.device_ip,
        )

    async def async_setup(self) -> None:
        """Read the clock once, then schedule the periodic reads/corrections.

        The first read runs before the platforms are created, so an old
        firmware (no Time.Get) is known by then and its clock entities never
        enter the registry. It is one status request; a device that does not
        answer only costs the read timeout and setup still succeeds.
        """
        await self._on_check(
            correct=self.mode in (TIME_SYNC_SETUP, TIME_SYNC_DAILY)
        )
        self._unsubs.append(
            async_track_time_interval(
                self._hass,
                self._async_time_read_tick,
                timedelta(seconds=TIME_READ_INTERVAL),
            )
        )
        if self.mode == TIME_SYNC_DAILY:
            self._unsubs.append(
                async_track_time_change(
                    self._hass,
                    self._async_daily_time_sync,
                    hour=TIME_DAILY_SYNC_HOUR,
                    minute=0,
                    second=0,
                )
            )

    async def _async_time_read_tick(self, _now: datetime) -> None:
        """Refresh the diagnostic offset every TIME_READ_INTERVAL."""
        await self._on_check()

    async def _async_daily_time_sync(self, _now: datetime) -> None:
        """Run the once-a-day correction."""
        await self._on_check(correct=True)

    async def async_set_mode(self, mode: str) -> None:
        """Apply a clock sync mode chosen from the panel.

        The config entry option is the source of truth and the caller persists
        it; this rebuilds the timers in place so the change lands without a
        reload, and checks the clock right away when the new mode corrects it,
        so the panel does not show the old drift until the next tick.
        """
        if mode not in TIME_SYNC_OPTIONS:
            raise ValueError(f"unknown time sync mode: {mode!r}")
        if mode == self.mode:
            return
        self.mode = mode
        await self.async_stop()
        await self.async_setup()
        self._on_update()

    async def async_stop(self) -> None:
        """Cancel the clock timers."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
