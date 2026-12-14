"""Behaviour tests for the cached Manual schedule.

``ES.GetMode`` only carries ``manual_cfg`` while the device runs Manual, and the
panel needs the table in Auto too and across restarts, so the integration keeps
its own copy. These tests cover the paths that used to be untested: the stored
payload's shape, a corrupt store, the pending schedule that leads the readback,
and where the displayed table came from.
"""

from __future__ import annotations

from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiomarstek import MarstekManualSlot
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek.const import DOMAIN
from custom_components.marstek.coordinator import MarstekDataUpdateCoordinator
from custom_components.marstek.manual_schedule import (
    manual_slot_payload,
    slot_from_stored,
)

DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


def _slot(
    time_num: int = 1,
    start: str = "08:00",
    end: str = "09:00",
    week_set: int = 127,
    power: int = 100,
    enable: bool = True,
) -> MarstekManualSlot:
    return MarstekManualSlot(
        time_num=time_num,
        start_time=start,
        end_time=end,
        week_set=week_set,
        power=power,
        enable=enable,
    )


@pytest.fixture
async def coordinator(hass: HomeAssistant):
    """A real coordinator with the store replaced by mocks."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="stable-1",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    coordinator = MarstekDataUpdateCoordinator(hass, entry, MagicMock())
    coordinator.manual_schedule._store = MagicMock()
    coordinator.manual_schedule._store.async_load = AsyncMock(return_value=None)
    coordinator.manual_schedule._store.async_save = AsyncMock()
    yield coordinator
    await coordinator.async_shutdown()


def test_a_stored_slot_round_trips_through_the_payload() -> None:
    """The persisted shape is exactly what the panel attributes use."""
    slot = _slot()
    assert slot_from_stored(manual_slot_payload(slot)) == slot


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("false", False),
        ("0", False),
        ("", False),
        ("true", True),
        ("1", True),
        ("yes", True),
        (0, False),
        (1, True),
    ],
)
def test_stored_slot_accepts_both_flag_encodings(
    stored: object, expected: bool
) -> None:
    """An older store may hold a string; a broken one must not flip it."""
    payload = manual_slot_payload(_slot(enable=True))
    payload["enable"] = stored
    slot = slot_from_stored(payload)
    assert slot is not None
    assert slot.enable is expected


@pytest.mark.parametrize(
    "stored",
    [
        "not a dict",
        None,
        {},
        {"time_num": "x"},
        {"time_num": 1, "start_time": "08:00", "end_time": "09:00"},
        {
            "time_num": 1,
            "start_time": "08:00",
            "end_time": "09:00",
            "week_set": 127,
            "power": float("inf"),
        },
    ],
)
def test_stored_slot_rejects_bad_entries(stored: object) -> None:
    """One bad row is dropped instead of breaking the whole table."""
    assert slot_from_stored(stored) is None


async def test_load_sorts_deduplicates_and_skips_tombstones(coordinator) -> None:
    """Restoring a table applies the same normalisation as a device reply."""
    later = _slot(time_num=3, start="10:00", end="11:00")
    duplicate = _slot(time_num=4, start="10:00", end="11:00")
    earlier = _slot(time_num=2, start="08:00", end="09:00")
    tombstone = _slot(time_num=1, start="00:00", end="00:00", enable=False)
    coordinator.manual_schedule._store.async_load = AsyncMock(
        return_value={
            "slots": [
                manual_slot_payload(later),
                manual_slot_payload(duplicate),
                manual_slot_payload(earlier),
                manual_slot_payload(tombstone),
            ],
            "updated": "2026-12-01T10:00:00+00:00",
        }
    )

    await coordinator.manual_schedule.async_load()

    # Sorted by the device slot number, one copy of the duplicate window, and
    # the tombstone the panel left behind is not a rule.
    assert [slot.time_num for slot in coordinator.manual_slots or ()] == [2, 3]
    assert coordinator.manual_schedule._updated == "2026-12-01T10:00:00+00:00"


async def test_load_drops_the_spare_slot(coordinator) -> None:
    """The spare ``tim_9`` is never part of the table, whatever it holds."""
    spare = _slot(time_num=9, start="00:00", end="23:59", power=-800, enable=False)
    rule = _slot(time_num=3, start="10:00", end="11:00")
    coordinator.manual_schedule._store.async_load = AsyncMock(
        return_value={
            "slots": [manual_slot_payload(spare), manual_slot_payload(rule)],
            "updated": "2026-12-01T10:00:00+00:00",
        }
    )

    await coordinator.manual_schedule.async_load()

    assert coordinator.manual_slots == (rule,)


async def test_load_survives_a_corrupt_store(coordinator) -> None:
    """A store that cannot be read leaves the table unknown, not broken."""
    coordinator.manual_schedule._store.async_load = AsyncMock(
        side_effect=OSError("gone")
    )

    await coordinator.manual_schedule.async_load()

    assert coordinator.manual_slots is None
    assert coordinator.manual_schedule._cache is None


async def test_load_ignores_a_payload_without_a_slot_list(coordinator) -> None:
    """A store written by another version must not raise."""
    coordinator.manual_schedule._store.async_load = AsyncMock(
        return_value={"slots": "nope"}
    )

    await coordinator.manual_schedule.async_load()

    assert coordinator.manual_slots is None


def test_pending_schedule_leads_and_then_expires(coordinator) -> None:
    """The acknowledged table shows until the readback or the timeout."""
    cached = _slot(time_num=2)
    pending = _slot(time_num=1, start="06:00", end="07:00")
    coordinator.manual_schedule._cache = (cached,)

    coordinator.write_pipeline._pending_values["manual_slots"] = (
        (pending,),
        monotonic() + 30,
    )
    assert coordinator.manual_slots == (pending,)
    assert coordinator.manual_schedule_source == "pending"

    coordinator.write_pipeline._pending_values["manual_slots"] = (
        (pending,),
        monotonic() - 1,
    )
    assert coordinator.manual_slots == (cached,)
    assert "manual_slots" not in coordinator.write_pipeline._pending_values


def test_source_names_pending_device_and_cache(coordinator) -> None:
    """The panel needs to know whether the table came from the device."""
    slot = _slot()
    coordinator.manual_schedule._cache = (slot,)
    assert coordinator.manual_schedule_source == "cache"

    coordinator.data = SimpleNamespace(manual_slots=(slot,), device_mode="manual")
    assert coordinator.manual_schedule_source == "device"

    coordinator.data = SimpleNamespace(manual_slots=(slot,), device_mode="auto")
    assert coordinator.manual_schedule_source == "cache"

    coordinator.manual_schedule._cache = None
    coordinator.data = SimpleNamespace(manual_slots=None, device_mode="auto")
    assert coordinator.manual_schedule_source is None


async def test_remember_persists_only_when_the_schedule_changes(coordinator) -> None:
    """A poll that repeats the same table must not rewrite the store."""
    slot = _slot()
    data = SimpleNamespace(manual_slots=(slot,), device_mode="manual")

    await coordinator.manual_schedule.async_remember(data)
    await coordinator.manual_schedule.async_remember(data)

    assert coordinator.manual_schedule._store.async_save.await_count == 1
    payload = coordinator.manual_schedule._store.async_save.await_args.args[0]
    assert payload["slots"] == [manual_slot_payload(slot)]
    assert payload["updated"] == coordinator.manual_schedule._updated


async def test_remember_keeps_the_table_when_the_store_fails(coordinator) -> None:
    """A failed write must not cost the in-memory copy the panel reads."""
    slot = _slot()
    coordinator.manual_schedule._store.async_save = AsyncMock(
        side_effect=OSError("disk")
    )

    await coordinator.manual_schedule.async_remember(
        SimpleNamespace(manual_slots=(slot,), device_mode="manual")
    )

    assert coordinator.manual_slots == (slot,)


async def test_attributes_keep_a_stable_shape(coordinator) -> None:
    """Fixed key order keeps the recorder from writing a row every poll."""
    slot = _slot()
    coordinator.manual_schedule._cache = (slot,)
    coordinator.manual_schedule._updated = "2026-12-01T10:00:00+00:00"

    attributes = coordinator.manual_schedule_attributes()

    assert attributes is not None
    assert list(attributes) == [
        "manual_slots",
        "manual_slots_source",
        "manual_slots_updated",
    ]
    assert attributes["manual_slots"] == [manual_slot_payload(slot)]
    assert list(attributes["manual_slots"][0]) == [
        "time_num",
        "start_time",
        "end_time",
        "week_set",
        "power",
        "enable",
    ]


async def test_ups_flag_is_persisted_and_restored(coordinator) -> None:
    """Entering UPS records the wipe without touching the stored table."""
    slot = _slot()
    coordinator.manual_schedule._cache = (slot,)
    coordinator.manual_schedule._updated = "2026-12-01T10:00:00+00:00"

    await coordinator.manual_schedule.async_mark_disabled_by_ups()

    assert coordinator.manual_schedule.disabled_by_ups is True
    payload = coordinator.manual_schedule._store.async_save.await_args.args[0]
    assert payload["disabled_by_ups"] is True
    assert payload["slots"] == [manual_slot_payload(slot)]

    coordinator.manual_schedule._store.async_load = AsyncMock(return_value=payload)
    await coordinator.manual_schedule.async_load()
    assert coordinator.manual_schedule.disabled_by_ups is True
    assert coordinator.manual_slots == (slot,)


async def test_a_reply_after_ups_keeps_the_stored_table(coordinator) -> None:
    """The wipe is absorbed instead of replacing the table the panel edits."""
    active = _slot(time_num=1, start="08:00", end="09:00")
    off = _slot(time_num=2, start="10:00", end="11:00", enable=False)
    coordinator.manual_schedule._cache = (active, off)
    wiped = (
        _slot(time_num=1, start="08:00", end="09:00", enable=False),
        _slot(time_num=2, start="10:00", end="11:00", enable=False),
    )
    data = SimpleNamespace(manual_slots=wiped, device_mode="manual")

    await coordinator.manual_schedule.async_remember(data, previous_mode="ups")
    # The coordinator assigns the poll result only after async_remember.
    coordinator.data = data

    assert coordinator.manual_slots == (active, off)
    assert coordinator.manual_schedule_source == "cache"
    assert coordinator.manual_schedule.disabled_by_ups is True
    assert coordinator.manual_schedule.take_repair_request() == (active,)


async def test_a_partial_reply_on_entry_requests_the_missing_rows(coordinator) -> None:
    """A row that stayed enabled does not hide the rows still disabled."""
    active = _slot(time_num=1, start="08:00", end="09:00")
    coordinator.manual_schedule._cache = (active,)
    added = _slot(time_num=5, start="18:00", end="19:00")
    partial = (
        _slot(time_num=1, start="08:00", end="09:00", enable=False),
        added,
    )
    data = SimpleNamespace(manual_slots=partial, device_mode="manual")

    await coordinator.manual_schedule.async_remember(data, previous_mode="auto")

    assert coordinator.manual_schedule.disabled_by_ups is True
    assert coordinator.manual_schedule.take_repair_request() == (active,)


async def test_a_partial_readback_does_not_clear_the_ups_flag(coordinator) -> None:
    """Only a reply with every active row back clears the flag."""
    first = _slot(time_num=1, start="08:00", end="09:00")
    second = _slot(time_num=3, start="12:00", end="13:00")
    coordinator.manual_schedule._cache = (first, second)
    await coordinator.manual_schedule.async_mark_disabled_by_ups()

    added = _slot(time_num=5, start="18:00", end="19:00")
    coordinator.write_pipeline._pending_values["manual_slots"] = (
        (first, second, added),
        monotonic() + 30,
    )
    partial = (
        _slot(time_num=1, start="08:00", end="09:00", enable=False),
        _slot(time_num=3, start="12:00", end="13:00", enable=False),
        added,
    )
    data = SimpleNamespace(manual_slots=partial, device_mode="manual")

    await coordinator.manual_schedule.async_remember(data, previous_mode="manual")
    coordinator.data = data

    assert coordinator.manual_schedule.disabled_by_ups is True
    # Not a transition, so no second repair request is queued.
    assert coordinator.manual_schedule.take_repair_request() is None
    # The pending table still leads the display, with the rows the user added.
    assert coordinator.manual_slots == (first, second, added)


async def test_an_all_disabled_reply_while_manual_is_the_users_edit(
    coordinator,
) -> None:
    """Staying in Manual, an all-disabled reply is accepted as the new table."""
    active = _slot(time_num=1, start="08:00", end="09:00")
    coordinator.manual_schedule._cache = (active,)
    off = _slot(time_num=1, start="08:00", end="09:00", enable=False)
    data = SimpleNamespace(manual_slots=(off,), device_mode="manual")

    await coordinator.manual_schedule.async_remember(data, previous_mode="manual")
    coordinator.data = data

    assert coordinator.manual_slots == (off,)
    assert coordinator.manual_schedule.disabled_by_ups is False
    assert coordinator.manual_schedule.take_repair_request() is None


async def test_an_enabled_reply_clears_the_ups_flag(coordinator) -> None:
    """The flag stays until the device reports the rows active again."""
    active = _slot(time_num=1, start="08:00", end="09:00")
    off = _slot(time_num=2, start="10:00", end="11:00", enable=False)
    coordinator.manual_schedule._cache = (active, off)
    await coordinator.manual_schedule.async_mark_disabled_by_ups()

    await coordinator.manual_schedule.async_remember(
        SimpleNamespace(manual_slots=(active, off), device_mode="manual"),
        previous_mode="manual",
    )

    assert coordinator.manual_schedule.disabled_by_ups is False
    payload = coordinator.manual_schedule._store.async_save.await_args.args[0]
    assert payload["disabled_by_ups"] is False
    assert payload["slots"] == [manual_slot_payload(active), manual_slot_payload(off)]


async def test_attributes_expose_the_ups_flag(coordinator) -> None:
    """Automations can tell that the device rows are waiting for a rewrite."""
    coordinator.manual_schedule._cache = (_slot(),)
    await coordinator.manual_schedule.async_mark_disabled_by_ups()

    attributes = coordinator.manual_schedule_attributes()

    assert attributes is not None
    assert attributes["manual_slots_disabled_by_ups"] is True
