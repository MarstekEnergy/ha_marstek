"""Write path of one Marstek device.

A control write is a command the device acknowledges before it persists it, and
the readback that follows can land inside the device's quiet gap. The pipeline
therefore owns three things that only make sense together: the debounce queue
that coalesces same-key writes, the readback retries that wait for the device to
publish the new value, and the pending value that keeps a control on the
acknowledged value while that happens.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from time import monotonic
from typing import TYPE_CHECKING, Any

from aiomarstek import MarstekDeviceStatus, MarstekStatusValue

from .const import SCAN_INTERVAL, WRITE_DEBOUNCE_DELAY
from .session import DeviceSession
from .write_queue import DebouncedWriteQueue

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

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
PENDING_VALUE_TIMEOUT: float = (
    sum(READBACK_RETRY_DELAYS) + SCAN_INTERVAL.total_seconds()
)


class WritePipeline:
    """Queue, read back and display the writes of one device."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DeviceSession,
        config_entry: ConfigEntry,
        *,
        get_data: Callable[[], MarstekDeviceStatus | None],
        on_refresh: Callable[[], Awaitable[None]],
        on_update: Callable[[], None],
    ) -> None:
        """Bind the pipeline to one device and its coordinator."""
        self._hass = hass
        self._session = session
        self._entry = config_entry
        # The coordinator owns the cached status and the refresh; the pipeline
        # only reads the one and asks for the other.
        self._get_data = get_data
        self._on_refresh = on_refresh
        self._on_update = on_update
        # All writes go through one debounce queue; see write_queue for the
        # coalescing, ordering and cancellation rules.
        self._queue = DebouncedWriteQueue(WRITE_DEBOUNCE_DELAY, self._async_read_back)
        # The controls (DOD, LED, Bluetooth lock, power version) report the
        # value the device holds, and Sys.GetInfo is only polled every
        # EXTRAS_INTERVAL polls, so the refresh that follows a confirmed write
        # runs the extras group early. Otherwise a control would keep showing
        # the old value for minutes after it was changed.
        self.force_extras = False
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
            async with self._session.locked():
                # The gap and the command are one critical section: a poll that
                # ends mid-wait would otherwise reset the clock and the write
                # would leave right after its last reply, inside the device's
                # quiet gap, where it is dropped without an error.
                before = self._control_value(key)
                await self._session.request(action)
            self._readback_key = key
            self._readback_before = before
            self._readback_attempts = 0
            self.force_extras = True

        wrote = await self._queue.async_write(key, write_and_read_back)
        if wrote and expect is not None:
            self._pending_values[key] = (expect, monotonic() + PENDING_VALUE_TIMEOUT)
            # Redraw the controls now: the entities read display_value() while
            # HA writes their state, so this is what puts the acknowledged value
            # on screen before the readback arrives.
            self._on_update()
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

    def pending_value(self, key: str) -> Any:
        """Return a pending value, dropping it once the timeout passed."""
        pending = self._pending_values.get(key)
        if pending is None:
            return None
        expected, expires = pending
        if monotonic() >= expires:
            del self._pending_values[key]
            return None
        return expected

    def schedule_readback_retry(self) -> None:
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
                self._session.device_ip,
                self._readback_key,
                len(READBACK_RETRY_DELAYS),
            )
            # The device has had the whole schedule and still reports its old
            # value, so it is not going to adopt the command: drop the pending
            # value now rather than leave it on screen until PENDING_VALUE_TIMEOUT.
            self._pending_values.pop(self._readback_key, None)
            self._readback_key = None
            self.force_extras = False
            return
        delay = READBACK_RETRY_DELAYS[self._readback_attempts]
        self._readback_attempts += 1
        self.force_extras = True
        _LOGGER.debug(
            "Device %s still reports the old %s after a write; re-reading in %.1fs (%d/%d)",
            self._session.device_ip,
            self._readback_key,
            delay,
            self._readback_attempts,
            len(READBACK_RETRY_DELAYS),
        )
        self._entry.async_create_background_task(
            self._hass,
            self._async_read_back(delay),
            f"Marstek readback retry {self._session.device_ip}",
        )

    def readback_still_stale(self, data: MarstekDeviceStatus) -> bool:
        """True while the control a write just changed has not moved yet."""
        if self._readback_key is None or self._readback_before is None:
            return False
        try:
            return data.get_value(self._readback_key) == self._readback_before
        except Exception:  # noqa: BLE001 - nothing to compare against
            return False

    def clear_readback(self) -> None:
        """Drop the readback bookkeeping once the new value arrived."""
        self._readback_key = None
        self._readback_before = None
        self._readback_attempts = 0
        self.force_extras = False

    def _control_value(self, key: str) -> Any:
        """What a control currently reports, or None when it is not in the data."""
        # The coordinator's data is None until the first poll answers, which is
        # exactly the case a write can arrive in.
        data = self._get_data()
        if data is None:
            return None
        try:
            return data.get_value(key)
        except Exception:  # noqa: BLE001 - keys the status does not carry
            return None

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
            await self._on_refresh()

        self._entry.async_create_background_task(
            self._hass, refresh(), f"Marstek readback {self._session.device_ip}"
        )

    async def async_shutdown(self) -> None:
        """Stop the queue so no command fires after the entry unloaded."""
        await self._queue.async_shutdown()
