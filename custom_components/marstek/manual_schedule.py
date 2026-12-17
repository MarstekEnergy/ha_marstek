"""The last known Manual schedule of one Marstek device.

``ES.GetMode`` only carries ``manual_cfg`` while the device runs Manual, so
without a copy the panel would show an empty table whenever the device is in
Auto and after every Home Assistant restart. This module keeps that copy: the
device reading first, the persisted cache when the device reports none, and the
schedule a just-acknowledged write asked for while the readback catches up.

The firmware disables every Manual slot when the device enters UPS. That is a
side effect of the mode change, not a schedule the user wrote, so it is not
folded into the table: the table stays the user's intent and a persisted flag
records that the device still holds those rows disabled. Switching back to
Manual then rewrites the enabled rows (see ``MarstekModeSelect``), and a Manual
readback that arrives all-disabled right after another mode is treated as the
same wipe instead of overwriting the table.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from aiomarstek import MarstekDeviceStatus, MarstekManualSlot, MarstekSetError
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .helpers import describe_exchange_error
from .service_schema import is_spare_slot, is_tombstone, slot_key

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Bumped only when the persisted payload changes shape in a way an older
# payload cannot be read as; an added optional key (disabled_by_ups) does not
# need a bump, because a payload without it simply means "not disabled".
MANUAL_SCHEDULE_STORE_VERSION = 1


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


def unique_slots(slots: Iterable[MarstekManualSlot]) -> tuple[MarstekManualSlot, ...]:
    """Drop deleted rows, then slots that repeat another slot's content.

    The device never forgets a slot: writing a row whose ``time_num`` changed
    leaves the old one behind, and a table that numbers rows by position used
    to do exactly that, so the readback can hold two identical windows (e.g.
    ``tim_2`` and ``tim_9``). They are one rule; keep the first so the table
    shows it once.

    A row the panel deleted is left on the device as an empty, disabled slot
    (``is_tombstone``). The readback reports it like any other slot, so it is
    filtered here -- before the table, the attributes and the persisted copy
    see it -- and it never counts towards the nine rules either.

    The device's spare ``tim_9`` slot is dropped as well: the app never shows
    it, so it is not part of the table, and filtering it here keeps it out of
    the attributes, the persisted copy and the write baseline too. It stays on
    the device untouched.
    """
    unique: list[MarstekManualSlot] = []
    seen: set[tuple[str, str, int, int, bool]] = set()
    for slot in slots:
        if is_tombstone(slot) or is_spare_slot(slot):
            continue
        key = slot_key(slot)
        if key in seen:
            continue
        seen.add(key)
        unique.append(slot)
    return tuple(unique)


def slot_from_stored(raw: object) -> MarstekManualSlot | None:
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


class ManualSchedule:
    """Persisted copy of one device's Manual schedule."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        *,
        get_data: Callable[[], MarstekDeviceStatus | None],
        get_pending: Callable[[], tuple[MarstekManualSlot, ...] | None],
        get_device_ip: Callable[[], str],
        write_slots: Callable[
            [tuple[MarstekManualSlot, ...], tuple[MarstekManualSlot, ...]],
            Awaitable[bool],
        ],
    ) -> None:
        """Bind the cache to one device and the coordinator that polls it."""
        self._hass = hass
        self._get_data = get_data
        # The write pipeline holds the schedule a just-acknowledged write asked
        # for; the cache only borrows it while it leads the readback.
        self._get_pending = get_pending
        self._get_device_ip = get_device_ip
        # The coordinator owns the write queue; this module only asks it to
        # rewrite the rows after a UPS wipe.
        self._write_slots = write_slots
        self._store: Store[dict[str, Any]] = Store(
            hass,
            MANUAL_SCHEDULE_STORE_VERSION,
            f"{DOMAIN}.{config_entry.entry_id}.manual_schedule",
        )
        self._cache: tuple[MarstekManualSlot, ...] | None = None
        self._updated: str | None = None
        # Entering UPS disables every slot on the device. The table keeps the
        # user's intent, so the fact is stored here until the next Manual
        # switch writes the enabled rows back.
        self._disabled_by_ups = False
        # Rows a Manual readback reported disabled while the stored table says
        # they are active; the poll hands them to :meth:`schedule_repair` once
        # (see ``take_repair_request``).
        self._repair_slots: tuple[MarstekManualSlot, ...] | None = None
        self._repair_task: asyncio.Task[None] | None = None

    async def async_load(self) -> None:
        """Restore the persisted schedule before the first poll."""
        try:
            stored = await self._store.async_load()
        except (OSError, ValueError) as err:
            _LOGGER.debug(
                "Could not read the stored Manual schedule of %s: %s",
                self._get_device_ip(),
                err,
            )
            return
        if not isinstance(stored, dict):
            return
        raw_slots = stored.get("slots")
        if not isinstance(raw_slots, list):
            return
        slots = [slot for slot in map(slot_from_stored, raw_slots) if slot]
        self._cache = unique_slots(sorted(slots, key=lambda slot: slot.time_num))
        updated = stored.get("updated")
        self._updated = updated if isinstance(updated, str) else None
        self._disabled_by_ups = bool(stored.get("disabled_by_ups", False))
        _LOGGER.debug(
            "Restored %d Manual slot(s) for %s",
            len(self._cache),
            self._get_device_ip(),
        )

    async def async_remember(
        self, data: MarstekDeviceStatus, *, previous_mode: str | None = None
    ) -> None:
        """Cache and persist the schedule a poll just reported.

        Only called for a device that actually reported slots; a mode reply
        without manual_cfg leaves the previous schedule in place, which is what
        keeps it available while the device runs Auto.

        A reply that arrives without the rows the table calls active right
        after the device left Manual is the UPS wipe, not a table the user
        wrote: it is absorbed while the stored schedule is kept, and the
        enabled rows are handed to the coordinator so it can write them back
        once (see ``take_repair_request``). While the device is already in
        Manual and the flag is unset, the same reply is accepted -- the user
        may have switched the rows off in the Marstek app.
        """
        reported = getattr(data, "manual_slots", None)
        if reported is None:
            return
        slots = unique_slots(reported)
        if await self._async_absorb_ups_wipe(slots, previous_mode):
            return
        # The write-back landed once every row the table calls active is
        # reported active again. Comparing slot numbers (not content) keeps a
        # row the user edited in the same confirm from leaving the flag set,
        # and a partial readback from clearing it too early.
        restored = self._disabled_by_ups and not self._ignore_reported(slots)
        if restored:
            self._disabled_by_ups = False
        if slots == self._cache and not restored:
            return
        self._cache = slots
        if not restored:
            self._updated = datetime.now(UTC).isoformat(timespec="seconds")
        await self._async_save(slots)

    def _known_slots(self) -> tuple[MarstekManualSlot, ...]:
        """The table the panel edits: the pending write, else the stored copy."""
        known = self._get_pending() or self._cache
        return unique_slots(known or ())

    def _ignore_reported(self, slots: tuple[MarstekManualSlot, ...]) -> bool:
        """Whether a reply still shows the UPS wipe rather than the table.

        With the flag set the device is known to hold some rows disabled until
        they are written back; a reply that still misses any of them must not
        replace the table the panel edits, nor clear the flag.
        """
        if not self._disabled_by_ups:
            return False
        wanted = {slot.time_num for slot in self._known_slots() if slot.enable}
        if not wanted:
            return False
        active = {slot.time_num for slot in slots if slot.enable}
        return not wanted <= active

    async def _async_absorb_ups_wipe(
        self,
        slots: tuple[MarstekManualSlot, ...],
        previous_mode: str | None,
    ) -> bool:
        """Keep the stored table when a Manual readback shows the UPS wipe.

        Returns True when the reply was absorbed, i.e. it must not reach the
        cache, the attributes or the persisted copy.
        """
        known = self._known_slots()
        enabled = tuple(slot for slot in known if slot.enable)
        if not enabled:
            return False
        active = {slot.time_num for slot in slots if slot.enable}
        if all(slot.time_num in active for slot in enabled):
            return False
        if previous_mode == "manual" and not self._disabled_by_ups:
            # Still in Manual: rows the table does not call active are the
            # user's own edit (the app can switch rows off).
            return False
        if previous_mode != "manual":
            # The first reply after leaving Manual: remember the wipe and hand
            # the active rows to the coordinator, which writes them back once.
            self._repair_slots = enabled
            self._disabled_by_ups = True
            await self._async_save(known)
        # While the flag is set, a later reply that still misses active rows is
        # the same wipe (the write-back has not landed yet); it must not reach
        # the cache, and it must not ask for a repair on every poll.
        return True

    async def _async_save(
        self, slots: tuple[MarstekManualSlot, ...] | None = None
    ) -> None:
        """Persist the table and the UPS-disable flag as one payload.

        ``slots`` is passed by :meth:`async_remember`, whose reply is not yet
        the coordinator's ``data``; the other callers persist the table the
        panel currently reads.
        """
        if slots is None:
            slots = unique_slots(self.slots or ())
        payload = {
            "slots": [manual_slot_payload(slot) for slot in slots],
            "updated": self._updated,
            "disabled_by_ups": self._disabled_by_ups,
        }
        try:
            await self._store.async_save(payload)
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Could not persist the Manual schedule of %s: %s",
                self._get_device_ip(),
                err,
            )

    async def async_mark_disabled_by_ups(self) -> None:
        """Remember that entering UPS disabled the rows the table calls active."""
        if self._disabled_by_ups:
            return
        self._disabled_by_ups = True
        await self._async_save()

    def take_repair_request(self) -> tuple[MarstekManualSlot, ...] | None:
        """Return the rows to write back once, or None when there is none."""
        slots = self._repair_slots
        self._repair_slots = None
        return slots

    def schedule_repair(self, slots: tuple[MarstekManualSlot, ...]) -> None:
        """Rewrite the given rows in the background, once at a time.

        Runs outside the poll that noticed the wipe: a write refreshes the
        coordinator, so awaiting it inside that poll would deadlock the refresh
        this cycle belongs to.
        """
        if self._repair_task is not None and not self._repair_task.done():
            return
        self._repair_task = self._hass.async_create_background_task(
            self._async_write_repair(slots),
            f"Marstek manual repair {self._get_device_ip()}",
        )

    async def _async_write_repair(self, slots: tuple[MarstekManualSlot, ...]) -> None:
        """Write the enabled rows back once (the next poll sees them restored)."""
        # The pending table is what the panel shows while the readback catches
        # up; it must keep the rows the user switched off too.
        table = self.slots or slots
        try:
            await self._write_slots(slots, table)
        except (MarstekSetError, RuntimeError, OSError) as err:
            # A shut-down queue or an unreachable device: keep the flag so the
            # next Manual switch (or restart) writes the rows again.
            _LOGGER.warning(
                "Could not restore the Manual schedule of %s: %s",
                self._get_device_ip(),
                describe_exchange_error(err),
            )
        finally:
            self._repair_task = None

    def cancel_repair(self) -> None:
        """Cancel a pending repair when the entry unloads."""
        task = self._repair_task
        self._repair_task = None
        if task is not None:
            task.cancel()

    @property
    def disabled_by_ups(self) -> bool:
        """Whether the device may still hold the Manual rows disabled (UPS)."""
        return self._disabled_by_ups

    @property
    def slots(self) -> tuple[MarstekManualSlot, ...] | None:
        """Last known Manual schedule, device reading first then the cache.

        ``None`` means no schedule has been seen at all; an empty tuple is a
        device reply that reported no slots. The cache keeps the table
        available while the device runs Auto and across restarts. A schedule
        the device just acknowledged leads until the readback catches up.
        """
        pending = self._get_pending()
        if pending is not None:
            return pending
        data = self._get_data()
        if data is not None:
            reported = getattr(data, "manual_slots", None)
            if reported is not None:
                slots = unique_slots(reported)
                if not self._ignore_reported(slots):
                    return slots
        if self._cache is None:
            return None
        return unique_slots(self._cache)

    @property
    def source(self) -> str | None:
        """Where :attr:`slots` came from: pending, device or cache."""
        if self._get_pending() is not None:
            return "pending"
        if self.slots is None:
            return None
        data = self._get_data()
        if data is not None:
            reported = getattr(data, "manual_slots", None)
            if (
                reported is not None
                and not self._ignore_reported(unique_slots(reported))
                and getattr(data, "device_mode", None) == "manual"
            ):
                return "device"
        return "cache"

    def attributes(self) -> dict[str, Any] | None:
        """Return the Manual schedule as sensor attributes.

        The list and every dict in it are rebuilt in the same order every
        time, so an unchanged schedule compares equal and the recorder does
        not write a row on each poll. ``manual_slots_updated`` only moves when
        the slots themselves change.
        """
        slots = self.slots
        if slots is None:
            return None
        attributes: dict[str, Any] = {
            "manual_slots": [manual_slot_payload(slot) for slot in slots],
            "manual_slots_source": self.source,
        }
        if self._disabled_by_ups:
            attributes["manual_slots_disabled_by_ups"] = True
        if self._updated is not None:
            attributes["manual_slots_updated"] = self._updated
        return attributes
