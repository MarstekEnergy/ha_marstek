"""The last known Manual schedule of one Marstek device.

``ES.GetMode`` only carries ``manual_cfg`` while the device runs Manual, so
without a copy the panel would show an empty table whenever the device is in
Auto and after every Home Assistant restart. This module keeps that copy: the
device reading first, the persisted cache when the device reports none, and the
schedule a just-acknowledged write asked for while the readback catches up.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from aiomarstek import MarstekDeviceStatus, MarstekManualSlot
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .service_schema import is_spare_slot, is_tombstone, slot_key

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Bumped only when the persisted payload changes shape.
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
    ) -> None:
        """Bind the cache to one device and the coordinator that polls it."""
        self._get_data = get_data
        # The write pipeline holds the schedule a just-acknowledged write asked
        # for; the cache only borrows it while it leads the readback.
        self._get_pending = get_pending
        self._get_device_ip = get_device_ip
        self._store: Store[dict[str, Any]] = Store(
            hass,
            MANUAL_SCHEDULE_STORE_VERSION,
            f"{DOMAIN}.{config_entry.entry_id}.manual_schedule",
        )
        self._cache: tuple[MarstekManualSlot, ...] | None = None
        self._updated: str | None = None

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
        _LOGGER.debug(
            "Restored %d Manual slot(s) for %s",
            len(self._cache),
            self._get_device_ip(),
        )

    async def async_remember(self, data: MarstekDeviceStatus) -> None:
        """Cache and persist the schedule a poll just reported.

        Only called for a device that actually reported slots; a mode reply
        without manual_cfg leaves the previous schedule in place, which is what
        keeps it available while the device runs Auto.
        """
        reported = getattr(data, "manual_slots", None)
        if reported is None:
            return
        slots = unique_slots(reported)
        if slots == self._cache:
            return
        self._cache = slots
        self._updated = datetime.now(UTC).isoformat(timespec="seconds")
        payload = {
            "slots": [manual_slot_payload(slot) for slot in slots],
            "updated": self._updated,
        }
        try:
            await self._store.async_save(payload)
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Could not persist the Manual schedule of %s: %s",
                self._get_device_ip(),
                err,
            )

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
                return unique_slots(reported)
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
        if (
            data is not None
            and getattr(data, "manual_slots", None) is not None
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
        if self._updated is not None:
            attributes["manual_slots_updated"] = self._updated
        return attributes
