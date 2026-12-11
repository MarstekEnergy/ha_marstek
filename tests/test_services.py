"""Behaviour tests for the Marstek services.

The service handlers used to raise AttributeError on every call, because the
target-expansion helper was imported from ``config_validation`` instead of
``helpers.target``, so these tests call the registered services through
``hass.services`` rather than inspecting the source. Area/device targets are
covered too: an area that also contains another integration's entities must
still work, while an explicitly named non-Marstek entity must be rejected.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
import yaml
from aiomarstek import (
    MarstekDeviceInfo,
    MarstekDeviceStatus,
    MarstekManualSlot,
    MarstekSetError,
)
from homeassistant.auth import models as auth_models
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
)

from custom_components.marstek import _async_options_updated
from custom_components.marstek.const import CONF_TIME_SYNC, DOMAIN
from custom_components.marstek.coordinator import (
    MARSTEK_UDP_CLIENT,
    MARSTEK_UDP_MANAGER,
    MarstekDataUpdateCoordinator,
)
from custom_components.marstek.write_queue import DebouncedWriteQueue

COMPONENT_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "marstek"
DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


async def _noop_refresh() -> None:
    """A refresh callback that does nothing."""


@pytest.fixture
async def udp_client(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Load the integration shell (services + shared client) for one test."""
    client = MagicMock()
    client.set_dod = AsyncMock()
    client.set_device_mode = AsyncMock()
    client.set_manual_schedule = AsyncMock()
    client.set_power_version = AsyncMock()
    # The integration registers a HA-stop listener that closes the client.
    client.async_cleanup = AsyncMock()
    monkeypatch.setattr(
        "custom_components.marstek.async_create_udp_client",
        AsyncMock(return_value=client),
    )
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.data[MARSTEK_UDP_CLIENT] is client
    return client


async def _loaded_entry(
    hass: HomeAssistant,
    client: MagicMock,
    unique_id: str = "stable-1",
    host: str = DEVICE_IP,
) -> tuple[MockConfigEntry, MarstekDataUpdateCoordinator]:
    """Create a loaded config entry with a coordinator, without polling."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=unique_id,
        data={CONF_HOST: host, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)

    coordinator = MarstekDataUpdateCoordinator(hass, entry, client)
    coordinator.device_info = MagicMock(device_type="Venus E")
    # Short debounce and an inert post-write refresh keep the test fast and
    # leave no timer behind.
    coordinator.write_pipeline._queue = DebouncedWriteQueue(0.01, _noop_refresh)
    entry.runtime_data = coordinator
    return entry, coordinator


def _register_entity(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    unique_id: str = "stable-1_device_mode_select",
    object_id: str = "marstek_operating_mode",
) -> str:
    """Put an entity in the registry the way a platform does.

    ``domain`` is the entity domain (select/sensor/...) and becomes the prefix
    of the entity_id; ``platform`` is the owning integration. Registering them
    the other way round would produce ``marstek.marstek_operating_mode`` and
    hide a domain/platform mix-up in the resolver.
    """
    entity_entry = er.async_get(hass).async_get_or_create(
        domain="select",
        platform=DOMAIN,
        unique_id=unique_id,
        suggested_object_id=object_id,
        config_entry=entry,
    )
    assert entity_entry.entity_id.startswith("select.")
    assert entity_entry.domain == "select"
    assert entity_entry.platform == DOMAIN
    return entity_entry.entity_id


async def test_all_documented_services_are_registered(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Every service declared in services.yaml is registered at runtime."""
    services_yaml = yaml.safe_load(
        (COMPONENT_DIR / "services.yaml").read_text(encoding="utf-8")
    )
    registered = {
        name for name in services_yaml if hass.services.has_service(DOMAIN, name)
    }
    assert registered == set(services_yaml)


async def test_set_time_sync_mode_persists_and_applies(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The panel writes the clock option through the service, in place."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(
        hass,
        entry,
        unique_id="stable-1_device_time_offset",
        object_id="marstek_device_time_offset",
    )
    coordinator.async_set_time_sync_mode = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_time_sync_mode",
        {"entity_id": entity_id, "mode": "daily"},
        blocking=True,
    )

    coordinator.async_set_time_sync_mode.assert_awaited_once_with("daily")
    assert entry.options[CONF_TIME_SYNC] == "daily"


async def test_set_time_sync_mode_rejects_an_unknown_mode(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The service schema only accepts the three documented modes."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(
        hass,
        entry,
        unique_id="stable-1_device_time_offset",
        object_id="marstek_device_time_offset",
    )
    coordinator.async_set_time_sync_mode = AsyncMock()

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "set_time_sync_mode",
            {"entity_id": entity_id, "mode": "sometimes"},
            blocking=True,
        )

    assert entry.options.get(CONF_TIME_SYNC) is None
    coordinator.async_set_time_sync_mode.assert_not_awaited()


async def test_options_listener_applies_without_reloading(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A stored option change rebuilds the timers instead of reloading the entry."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    coordinator.async_set_time_sync_mode = AsyncMock()
    reload = AsyncMock()
    with patch.object(hass.config_entries, "async_reload", reload):
        await _async_options_updated(hass, entry)

    reload.assert_not_awaited()
    assert coordinator.async_set_time_sync_mode.await_args is not None


async def test_options_listener_reloads_an_entry_without_runtime_data(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """An option change during setup still falls back to a reload."""
    entry, _coordinator = await _loaded_entry(hass, udp_client)
    entry.runtime_data = None
    reload = AsyncMock()
    with patch.object(hass.config_entries, "async_reload", reload):
        await _async_options_updated(hass, entry)

    reload.assert_awaited_once_with(entry.entry_id)


async def test_service_writes_go_through_the_coordinator_queue(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A service queues the command instead of writing the client directly.

    Queuing keeps a service call ordered against a queued entity write; writing
    the client straight from the handler would let the older request land last.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_dod",
        {"entity_id": entity_id, "value": 55},
        blocking=True,
    )

    coordinator.async_write.assert_awaited_once()
    key, action = coordinator.async_write.await_args.args
    assert key == "dod"
    assert callable(action)
    # Nothing is sent directly by the handler; the queue owns the action.
    udp_client.set_dod.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_set_manual_schedule_queues_the_schedule(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A schedule is queued as one write on the manual_slots key."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [
                {
                    "time_num": 0,
                    "start_time": "08:00",
                    "end_time": "10:00",
                    "week_set": 127,
                    "power": -300,
                    "enable": 1,
                }
            ],
        },
        blocking=True,
    )

    coordinator.async_write.assert_awaited_once()
    key, action = coordinator.async_write.await_args.args
    assert key == "manual_slots"
    assert callable(action)
    # The handler validates and queues; the queue sends one ES.SetMode per slot.
    udp_client.set_manual_schedule.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_set_manual_schedule_rejects_discharge_above_grid_power(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A discharge slot is capped by Maximum Grid Power, 800 W by default."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    coordinator.device_info = MagicMock(device_type="Venus A")
    entity_id = _register_entity(hass, entry)
    coordinator.async_write = AsyncMock()

    with pytest.raises(ServiceValidationError, match="Maximum Grid Power is 800"):
        await hass.services.async_call(
            DOMAIN,
            "set_manual_schedule",
            {
                "entity_id": entity_id,
                "slots": [
                    {
                        "time_num": 0,
                        "start_time": "08:00",
                        "end_time": "10:00",
                        "week_set": 127,
                        "power": 2500,
                        "enable": 1,
                    }
                ],
            },
            blocking=True,
        )

    coordinator.async_write.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_set_manual_schedule_allows_charge_up_to_2500(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A charge slot may use the Maximum Charge Power default of 2500 W."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [
                {
                    "time_num": 0,
                    "start_time": "08:00",
                    "end_time": "10:00",
                    "week_set": 127,
                    "power": -2500,
                    "enable": 1,
                }
            ],
        },
        blocking=True,
    )

    coordinator.async_write.assert_awaited_once()
    await coordinator.async_shutdown()


def _manual_slot(
    time_num: int,
    start: str,
    end: str,
    *,
    week_set: int = 127,
    power: int = -300,
    enable: bool = True,
) -> MarstekManualSlot:
    """Build one slot the way a Manual readback or a service call carries it."""
    return MarstekManualSlot(
        time_num=time_num,
        start_time=start,
        end_time=end,
        week_set=week_set,
        power=power,
        enable=enable,
    )


def _device_schedule(*slots: MarstekManualSlot) -> SimpleNamespace:
    """Coordinator data as a Manual poll reports it."""
    return SimpleNamespace(device_mode="manual", manual_slots=slots)


def _slot_payload(
    time_num: int,
    start: str,
    end: str,
    *,
    week_set: int = 127,
    power: int = -300,
    enable: int = 1,
) -> dict[str, object]:
    """The service payload for one row, in the panel's own shape."""
    return {
        "time_num": time_num,
        "start_time": start,
        "end_time": end,
        "week_set": week_set,
        "power": power,
        "enable": enable,
    }


async def _queued_action(coordinator: MarstekDataUpdateCoordinator):
    """Return the action the handler queued, without running it."""
    key, action = coordinator.async_write.await_args.args
    assert key == "manual_slots"
    return action


async def test_set_manual_schedule_writes_only_the_rows_that_changed(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Rows the device already holds are not sent again.

    Every slot is its own ES.SetMode, so re-sending an unchanged row is a
    needless device write; only the row whose power moved is sent.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = _device_schedule(
        _manual_slot(0, "08:00", "10:00"),
        _manual_slot(1, "10:00", "12:00", power=-200),
    )
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [
                _slot_payload(0, "08:00", "10:00"),
                _slot_payload(1, "10:00", "12:00", power=-500),
            ],
        },
        blocking=True,
    )

    action = await _queued_action(coordinator)
    await action()

    udp_client.set_manual_schedule.assert_awaited_once()
    _, written = udp_client.set_manual_schedule.await_args.args
    assert [slot.time_num for slot in written] == [1]
    assert written[0].power == -500
    await coordinator.async_shutdown()


async def test_set_manual_schedule_queues_nothing_when_nothing_changed(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A call that matches the readback must not touch the device at all."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = _device_schedule(_manual_slot(0, "08:00", "10:00"))
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [_slot_payload(0, "08:00", "10:00")],
        },
        blocking=True,
    )

    coordinator.async_write.assert_not_awaited()
    udp_client.set_manual_schedule.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_set_manual_schedule_tombstones_a_deleted_row(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A row the table no longer has is overwritten with an empty slot.

    ES.SetMode has no delete command, so the row is disabled and its window
    zeroed; the slot identity (time_num), the weekday mask and the power stay
    as the device already accepted them.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = _device_schedule(
        _manual_slot(0, "08:00", "10:00", week_set=31, power=-300),
        _manual_slot(1, "10:00", "12:00", power=250),
    )
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            # Row 0 is gone; row 1 is unchanged.
            "slots": [_slot_payload(1, "10:00", "12:00", power=250)],
        },
        blocking=True,
    )

    action = await _queued_action(coordinator)
    await action()

    _, written = udp_client.set_manual_schedule.await_args.args
    assert len(written) == 1
    tombstone = written[0]
    assert tombstone.time_num == 0
    assert tombstone.start_time == tombstone.end_time == "00:00"
    assert tombstone.enable is False
    assert tombstone.week_set == 31
    assert tombstone.power == -300
    await coordinator.async_shutdown()


async def test_set_manual_schedule_does_not_rewrite_an_existing_tombstone(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Rows deleted earlier stay deleted without a second tombstone write."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = _device_schedule(
        _manual_slot(0, "08:00", "10:00"),
        _manual_slot(2, "00:00", "00:00", enable=False),
    )
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [_slot_payload(0, "08:00", "10:00")],
        },
        blocking=True,
    )

    coordinator.async_write.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_set_manual_schedule_writes_every_row_without_a_known_schedule(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Without any known schedule the table is written as sent.

    A device this integration has never seen a slot for gives no baseline, so
    everything is written and nothing can be deleted.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = SimpleNamespace(device_mode="auto", manual_slots=None)
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [
                _slot_payload(0, "08:00", "10:00"),
                _slot_payload(1, "10:00", "12:00", power=200),
            ],
        },
        blocking=True,
    )

    action = await _queued_action(coordinator)
    await action()

    _, written = udp_client.set_manual_schedule.await_args.args
    assert [slot.time_num for slot in written] == [0, 1]
    await coordinator.async_shutdown()


async def test_set_manual_schedule_deletes_while_running_another_mode(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A deletion works while the unit runs Auto, as long as slots are known.

    The panel edits the stored schedule before the mode switch is sent, so the
    deleted row has to be tombstoned here; otherwise it would be back the next
    time the unit runs Manual.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    coordinator.data = SimpleNamespace(
        device_mode="auto",
        manual_slots=(
            _manual_slot(0, "08:00", "10:00"),
            _manual_slot(1, "10:00", "12:00", power=200),
        ),
    )
    coordinator.async_write = AsyncMock()

    await hass.services.async_call(
        DOMAIN,
        "set_manual_schedule",
        {
            "entity_id": entity_id,
            "slots": [_slot_payload(1, "10:00", "12:00", power=200)],
        },
        blocking=True,
    )

    action = await _queued_action(coordinator)
    await action()

    _, written = udp_client.set_manual_schedule.await_args.args
    assert [(slot.time_num, slot.start_time, slot.enable) for slot in written] == [
        (0, "00:00", False)
    ]
    await coordinator.async_shutdown()


async def test_manual_slots_attribute_hides_deleted_rows(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A tombstone in the readback must never become a table row."""
    _entry, coordinator = await _loaded_entry(hass, udp_client)
    live = _manual_slot(0, "08:00", "10:00")
    deleted = _manual_slot(1, "00:00", "00:00", enable=False)
    coordinator.data = _device_schedule(live, deleted)

    assert coordinator.manual_slots == (live,)
    await coordinator.async_shutdown()


async def test_manual_slots_attribute_hides_the_spare_slot(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The spare ``tim_9`` must never become a table row.

    A VenusE 3.0 reports ``tim_9`` even when the user configured only the nine
    series; the app never shows it, so the table, the attributes and the write
    baseline all leave it out, whatever window it carries.
    """
    _entry, coordinator = await _loaded_entry(hass, udp_client)
    live = _manual_slot(3, "00:00", "00:30", week_set=64)
    spare = _manual_slot(9, "00:00", "23:59", power=-800, enable=False)
    coordinator.data = _device_schedule(live, spare)

    assert coordinator.manual_slots == (live,)
    await coordinator.async_shutdown()


async def test_manual_slots_attribute_drops_an_enabled_spare_slot(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """An enabled spare is hidden too: the spare is never a row of the table."""
    _entry, coordinator = await _loaded_entry(hass, udp_client)
    live = _manual_slot(2, "06:30", "07:00", power=-800)
    spare = _manual_slot(9, "20:00", "21:00", power=-800, enable=True)
    coordinator.data = _device_schedule(live, spare)

    assert coordinator.manual_slots == (live,)
    await coordinator.async_shutdown()


async def test_service_targets_a_real_platform_created_entity(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """End-to-end: the resolver must accept an entity HA itself created.

    The registry tests above build entries by hand, so they can accidentally
    agree with a wrong field check. Here the config entry is set up for real,
    the entity comes from the select platform, and ``entity.platform`` /
    ``entity.domain`` have exactly the values production sees.
    """
    device_info = MarstekDeviceInfo(
        id=1,
        device_type="Venus E",
        version="1.2.3",
        wifi_name="HomeWiFi",
        ip=DEVICE_IP,
        wifi_mac="11:22:33:44:55:66",
        ble_mac="66:55:44:33:22:11",
        mac="AA:BB:CC:DD:EE:FF",
    )
    status = MagicMock(device_mode="auto")
    status.get_value = MagicMock(return_value=None)
    udp_client.get_device_info = AsyncMock(return_value=device_info)
    udp_client.get_device_status = AsyncMock(return_value=status)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=device_info.stable_id,
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = next(
        id_ for id_ in hass.states.async_entity_ids("select") if "mode" in id_
    )
    registry_entry = er.async_get(hass).async_get(entity_id)
    assert registry_entry is not None
    assert registry_entry.platform == DOMAIN
    assert registry_entry.domain == "select"

    await hass.services.async_call(
        DOMAIN,
        "set_dod",
        {"entity_id": entity_id, "value": 55},
        blocking=True,
    )

    udp_client.set_dod.assert_awaited_once_with(DEVICE_IP, 55, port=DEVICE_PORT)
    await hass.config_entries.async_unload(entry.entry_id)


class _FakeDevice:
    """A device that remembers the controls it was told to set.

    The integration reads DOD, LED, the Bluetooth lock and the power version
    back through ``Sys.GetInfo``, so a fake that forgot each write would make
    every control look like it never moved.
    """

    def __init__(self) -> None:
        """Start with nothing configured, like a device that never answered."""
        self.status = MarstekDeviceStatus(device_ip=DEVICE_IP, device_mode="auto")
        self.set_dod = AsyncMock(side_effect=self._set_dod)

    def record(self, **fields: object) -> None:
        """Pretend the device now holds these Sys.GetInfo values."""
        self.status = self.status.with_sys_info_response(fields)

    async def _set_dod(self, _ip: str, value: int, *, port: int | None = None) -> None:
        self.record(dod=value)


async def _setup_real_entry(
    hass: HomeAssistant, udp_client: MagicMock
) -> tuple[MockConfigEntry, _FakeDevice]:
    """Set up a config entry with its real platforms and a fake device."""
    device_info = MarstekDeviceInfo(
        id=1,
        device_type="Venus E",
        version="1.2.3",
        wifi_name="HomeWiFi",
        ip=DEVICE_IP,
        wifi_mac="11:22:33:44:55:66",
        ble_mac="66:55:44:33:22:11",
        mac="AA:BB:CC:DD:EE:FF",
    )
    device = _FakeDevice()
    udp_client.get_device_info = AsyncMock(return_value=device_info)
    # Read the status at call time: a write replaces it.
    udp_client.get_device_status = AsyncMock(side_effect=lambda *_, **__: device.status)
    udp_client.set_dod = device.set_dod

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=device_info.stable_id,
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, device


async def test_set_dod_service_updates_the_entity(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A service write is followed by a readback that moves the entity.

    The entity shows what the device reports, so the write only becomes
    visible once the poll it triggers has answered with the new depth.
    """
    entry, _device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))
    assert hass.states.get(entity_id).state == "unknown"

    await hass.services.async_call(
        DOMAIN,
        "set_dod",
        {"entity_id": entity_id, "value": 70},
        blocking=True,
    )
    # The readback runs as a task so the service call does not wait for it.
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state.state == "70"
    # The card renders "70 %" from this, not from the description.
    assert state.attributes["unit_of_measurement"] == "%"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_concurrent_service_calls_show_the_actually_sent_value(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A coalesced service call must not claim the value it asked for.

    Both calls report success, but the queue only sends the later one, so the
    device only ever holds 60 and the readback shows that.
    """
    entry, _device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))

    first = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 50}, blocking=True
        )
    )
    # Let the first call enter the debounce window so the second supersedes it.
    await asyncio.sleep(0.1)
    second = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 60}, blocking=True
        )
    )
    await asyncio.gather(first, second)
    await hass.async_block_till_done()

    udp_client.set_dod.assert_awaited_once_with(DEVICE_IP, 60, port=DEVICE_PORT)
    assert hass.states.get(entity_id).state == "60"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_older_service_write_does_not_override_a_newer_entity_value(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The device's last accepted value wins over an older write.

    Sequence: ``set_dod`` with 50 already left the queue, the user then drags
    the slider to 60, and both writes succeed, so the device holds 60 and the
    readback after the second write shows 60.
    """
    entry, device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))

    sent: list[int] = []
    service_sending = asyncio.Event()
    release_service = asyncio.Event()

    async def set_dod(_ip: str, value: int, *, port: int) -> None:
        sent.append(value)
        device.record(dod=value)
        if len(sent) == 1:
            # Hold the 50 on the wire while the slider move is queued behind it.
            service_sending.set()
            await release_service.wait()

    udp_client.set_dod = AsyncMock(side_effect=set_dod)

    service = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 50}, blocking=True
        )
    )
    await service_sending.wait()
    entity_write = asyncio.create_task(
        hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 60}, blocking=True
        )
    )
    # Let the entity's write queue behind the in-flight one.
    await asyncio.sleep(0.1)
    release_service.set()
    await asyncio.gather(service, entity_write)
    await hass.async_block_till_done()

    assert sent == [50, 60]
    # The device holds 60, so the control must show 60, not the older 50.
    assert hass.states.get(entity_id).state == "60"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_rejected_service_write_leaves_no_unsent_click_value(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A rejected service write must not strand a click's value on screen.

    Sequence: the user sets the slider to 60, ``set_dod`` (50) lands inside the
    debounce window and coalesces that write away, and the device rejects the
    50. Nothing reached the device, so the readback still has no depth and the
    control must stay unknown instead of keeping the 60 the queue dropped.
    """
    entry, _device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))
    udp_client.set_dod = AsyncMock(
        side_effect=MarstekSetError(DEVICE_IP, "Set.DOD", "rejected")
    )

    click = asyncio.create_task(
        hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 60}, blocking=True
        )
    )
    # Still inside the debounce window, so the service call supersedes the
    # click's write instead of queueing behind it.
    await asyncio.sleep(0.1)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 50}, blocking=True
        )
    # The coalesced click inherits the failure instead of reporting success.
    await asyncio.gather(click, return_exceptions=True)

    udp_client.set_dod.assert_awaited_once_with(DEVICE_IP, 50, port=DEVICE_PORT)
    assert hass.states.get(entity_id).state == "unknown"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_failed_second_service_write_keeps_the_first_confirmed_value(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A failed later call must not hide the value an earlier call wrote.

    Sequence: ``set_dod`` (50) is already on the wire, ``set_dod`` (60) queues
    behind it and the device rejects the 60. The device holds the 50, so the
    control must show 50 even though 60 was the newest request.
    """
    entry, device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))

    first_sent = asyncio.Event()
    release_first = asyncio.Event()
    sent: list[int] = []

    async def set_dod(_ip: str, value: int, *, port: int) -> None:
        sent.append(value)
        if len(sent) == 1:
            device.record(dod=value)
            first_sent.set()
            await release_first.wait()
            return
        raise MarstekSetError(DEVICE_IP, "Set.DOD", "rejected")

    udp_client.set_dod = AsyncMock(side_effect=set_dod)

    first = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 50}, blocking=True
        )
    )
    await first_sent.wait()
    second = asyncio.create_task(
        hass.services.async_call(
            DOMAIN, "set_dod", {"entity_id": entity_id, "value": 60}, blocking=True
        )
    )
    # Let the 60 queue behind the in-flight 50.
    await asyncio.sleep(0.1)
    release_first.set()
    outcomes = await asyncio.gather(first, second, return_exceptions=True)
    await hass.async_block_till_done()

    assert outcomes[0] is None
    assert isinstance(outcomes[1], HomeAssistantError)
    assert sent == [50, 60]
    # The device holds 50, so the failed 60 must not blank the control.
    assert hass.states.get(entity_id).state == "50"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_cancelled_number_write_still_shows_the_earlier_success(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A cancelled slider move must not hide the write that did reach the device.

    Sequence: the 50 write is on the wire, the 60 write is queued inside the
    debounce window and then cancelled, and the 50 finally succeeds. The device
    holds 50, so the control must show 50 rather than the value it fell back to
    when the cancelled move was undone.
    """
    entry, device = await _setup_real_entry(hass, udp_client)
    entity_id = next(iter(hass.states.async_entity_ids("number")))

    first_sent = asyncio.Event()
    release_first = asyncio.Event()
    sent: list[int] = []

    async def set_dod(_ip: str, value: int, *, port: int) -> None:
        sent.append(value)
        device.record(dod=value)
        if len(sent) == 1:
            first_sent.set()
            await release_first.wait()

    udp_client.set_dod = AsyncMock(side_effect=set_dod)

    first = asyncio.create_task(
        hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 50}, blocking=True
        )
    )
    await first_sent.wait()
    second = asyncio.create_task(
        hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 60}, blocking=True
        )
    )
    # The 60 is still inside the debounce window, so cancelling it removes it
    # from the queue before it is ever sent.
    await asyncio.sleep(0.1)
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)
    assert sent == [50]

    release_first.set()
    await first
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "50"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_power_version_precheck_blocks_every_target(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A model that cannot take the version stops the whole call, pre-write."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    coordinator.device_info = MagicMock(device_type="Venus A")
    entity_id = _register_entity(hass, entry)
    coordinator.async_write = AsyncMock()

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_power_version",
            {"entity_id": entity_id, "power_version": 2500},
            blocking=True,
        )

    coordinator.async_write.assert_not_awaited()
    udp_client.set_power_version.assert_not_awaited()
    await coordinator.async_shutdown()


async def test_power_version_precheck_allows_the_venus_d_override(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The firmware-verified 2500 W tier passes the per-model check on a VD."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    coordinator.device_info = MagicMock(device_type="Venus D")
    entity_id = _register_entity(hass, entry)

    await hass.services.async_call(
        DOMAIN,
        "set_power_version",
        {"entity_id": entity_id, "power_version": 2500},
        blocking=True,
    )

    udp_client.set_power_version.assert_awaited_once_with(
        DEVICE_IP, 2500, port=DEVICE_PORT
    )
    await coordinator.async_shutdown()


async def test_set_dod_service_reaches_the_device(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A service call must actually run and send the command."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)

    await hass.services.async_call(
        DOMAIN,
        "set_dod",
        {"entity_id": entity_id, "value": 55},
        blocking=True,
    )

    udp_client.set_dod.assert_awaited_once_with(DEVICE_IP, 55, port=DEVICE_PORT)
    await coordinator.async_shutdown()


async def test_set_mode_service_reaches_the_device(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """set_mode builds the library config and sends it."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)

    await hass.services.async_call(
        DOMAIN,
        "set_mode",
        {"entity_id": entity_id, "mode": "ups", "config": {"enable": False}},
        blocking=True,
    )

    udp_client.set_device_mode.assert_awaited_once()
    mode_config = udp_client.set_device_mode.await_args.args[1]
    assert mode_config.mode == "ups"
    assert mode_config.ups_enabled is False
    await coordinator.async_shutdown()


async def test_area_target_skips_other_integrations_entities(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """An area holding another integration's entities must still work."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    reg = er.async_get(hass)
    marstek_entity_id = _register_entity(hass, entry)
    foreign = reg.async_get_or_create(
        domain="light",
        platform="demo",
        unique_id="foreign-entity",
        suggested_object_id="foreign_light",
    )

    area = ar.async_get(hass).async_create("Kitchen")
    reg.async_update_entity(marstek_entity_id, area_id=area.id)
    reg.async_update_entity(foreign.entity_id, area_id=area.id)

    await hass.services.async_call(
        DOMAIN,
        "set_dod",
        {"area_id": area.id, "value": 55},
        blocking=True,
    )

    udp_client.set_dod.assert_awaited_once_with(DEVICE_IP, 55, port=DEVICE_PORT)
    await coordinator.async_shutdown()


async def test_explicitly_targeted_foreign_entity_is_rejected(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Naming a non-Marstek entity directly is a user error, not a no-op."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    foreign = er.async_get(hass).async_get_or_create(
        domain="switch",
        platform="demo",
        unique_id="foreign-entity-2",
        suggested_object_id="foreign_switch",
    )

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_dod",
            {"entity_id": foreign.entity_id, "value": 55},
            blocking=True,
        )

    udp_client.set_dod.assert_not_awaited()
    await coordinator.async_shutdown()
    assert entry.state is ConfigEntryState.LOADED


async def test_entity_of_an_unloaded_entry_is_rejected(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """runtime_data is absent for an entry that never finished setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="stable-2",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    entity_id = _register_entity(
        hass, entry, unique_id="stable-2_device_mode_select", object_id="other_mode"
    )

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "set_dod",
            {"entity_id": entity_id, "value": 55},
            blocking=True,
        )

    udp_client.set_dod.assert_not_awaited()


async def test_one_device_error_does_not_skip_the_other_targets(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A device-level failure must not abort a multi-device service call.

    Only ``MarstekSetError`` used to be caught, so an unreachable device
    (``OSError``) or a queue that closed mid-call (``RuntimeError``) aborted the
    loop and left the remaining devices unwritten, contradicting the documented
    "run every target" behaviour.
    """
    entry_a, coordinator_a = await _loaded_entry(
        hass, udp_client, unique_id="stable-a", host="192.168.1.50"
    )
    entry_b, coordinator_b = await _loaded_entry(
        hass, udp_client, unique_id="stable-b", host="192.168.1.51"
    )
    entity_a = _register_entity(
        hass, entry_a, unique_id="a_device_mode_select", object_id="mode_a"
    )
    entity_b = _register_entity(
        hass, entry_b, unique_id="b_device_mode_select", object_id="mode_b"
    )

    written: list[str] = []

    async def unreachable(key: str, action, *, expect: object = None) -> bool:
        raise OSError("network unreachable")

    async def written_ok(key: str, action, *, expect: object = None) -> bool:
        written.append(coordinator_b.device_ip)
        return True

    coordinator_a.async_write = unreachable
    coordinator_b.async_write = written_ok

    with pytest.raises(HomeAssistantError, match="network unreachable"):
        await hass.services.async_call(
            DOMAIN,
            "set_dod",
            {"entity_id": [entity_a, entity_b], "value": 55},
            blocking=True,
        )

    # The second device was still written despite the first one failing.
    assert written == ["192.168.1.51"]
    await coordinator_a.async_shutdown()
    await coordinator_b.async_shutdown()


async def test_reconnect_replaces_the_socket_and_resets_the_entry(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A manual reconnect rebinds once, then re-reads the targeted device.

    It is the escape hatch after the device was power-cycled, so it must not be
    bound by the automatic budget and must refresh the entity straight away.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    manager = MagicMock()
    manager.async_rebind = AsyncMock(return_value=True)
    hass.data[MARSTEK_UDP_MANAGER] = manager
    coordinator.async_request_refresh = AsyncMock()

    await hass.services.async_call(
        DOMAIN, "reconnect", {"entity_id": entity_id}, blocking=True
    )

    manager.async_rebind.assert_awaited_once()
    assert "manual" in manager.async_rebind.await_args.args[0]
    coordinator.async_request_refresh.assert_awaited_once()


async def test_reconnect_reports_a_socket_it_cannot_open(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A failed rebind surfaces the socket error instead of failing silently."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    manager = MagicMock()
    manager.async_rebind = AsyncMock(return_value=False)
    manager.last_rebind_error = "OSError: nope"
    hass.data[MARSTEK_UDP_MANAGER] = manager
    coordinator.async_request_refresh = AsyncMock()

    with pytest.raises(HomeAssistantError, match="OSError: nope"):
        await hass.services.async_call(
            DOMAIN, "reconnect", {"entity_id": entity_id}, blocking=True
        )

    coordinator.async_request_refresh.assert_not_awaited()


async def test_restricted_user_cannot_set_mode(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A policy without control rights is refused before any device write.

    The service handlers are plain ``async_register`` actions, so the
    framework's entity permission checks do not reach them; a read-only
    account must still be denied here.
    """
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    user = MockUser(id="limited", name="Limited").add_to_hass(hass)
    user.mock_policy({"entities": {"all": {"read": True}}})

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_mode",
            {"entity_id": entity_id, "mode": "ups", "config": {"enable": False}},
            context=Context(user_id=user.id),
            blocking=True,
        )

    udp_client.set_device_mode.assert_not_called()
    await coordinator.async_shutdown()


async def test_scoped_user_controls_only_the_granted_entity(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A scoped policy passes on the granted device and fails on another."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    granted = _register_entity(hass, entry)
    other_entry, other_coordinator = await _loaded_entry(
        hass, udp_client, unique_id="stable-2", host="192.168.1.51"
    )
    denied = _register_entity(
        hass,
        other_entry,
        unique_id="stable-2_device_mode_select",
        object_id="marstek_operating_mode_2",
    )
    user = MockUser(id="scoped", name="Scoped").add_to_hass(hass)
    user.mock_policy(
        {"entities": {"entity_ids": {granted: {"read": True, "control": True}}}}
    )

    await hass.services.async_call(
        DOMAIN,
        "set_mode",
        {"entity_id": granted, "mode": "ups", "config": {"enable": False}},
        context=Context(user_id=user.id),
        blocking=True,
    )

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_mode",
            {"entity_id": denied, "mode": "ups", "config": {"enable": False}},
            context=Context(user_id=user.id),
            blocking=True,
        )

    udp_client.set_device_mode.assert_awaited_once()
    await coordinator.async_shutdown()
    await other_coordinator.async_shutdown()


async def test_restricted_user_area_target_denied_on_marstek_entities(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """An area target is checked on the Marstek entities, not its neighbours."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    marstek_entity_id = _register_entity(hass, entry)
    foreign = er.async_get(hass).async_get_or_create(
        domain="light",
        platform="demo",
        unique_id="foreign-entity",
        suggested_object_id="foreign_light",
    )
    area = ar.async_get(hass).async_create("Kitchen")
    er.async_get(hass).async_update_entity(marstek_entity_id, area_id=area.id)
    er.async_get(hass).async_update_entity(foreign.entity_id, area_id=area.id)
    user = MockUser(id="limited", name="Limited").add_to_hass(hass)
    user.mock_policy({"entities": {"all": {"read": True}}})

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_dod",
            {"area_id": area.id, "value": 55},
            context=Context(user_id=user.id),
            blocking=True,
        )

    udp_client.set_dod.assert_not_called()
    await coordinator.async_shutdown()


async def test_userless_automation_calls_stay_trusted(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Automations carry no user context and keep working unchanged."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)

    await hass.services.async_call(
        DOMAIN,
        "set_mode",
        {"entity_id": entity_id, "mode": "ups", "config": {"enable": False}},
        blocking=True,
    )

    udp_client.set_device_mode.assert_awaited_once()
    await coordinator.async_shutdown()


async def test_reconnect_requires_an_admin_user(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """Full entity rights do not help: the shared socket rebind is admin-only."""
    entry, _coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    manager = MagicMock()
    manager.async_rebind = AsyncMock(return_value=True)
    hass.data[MARSTEK_UDP_MANAGER] = manager
    user = MockUser(id="user", name="User").add_to_hass(hass)
    user.mock_policy({"entities": True})

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "reconnect",
            {"entity_id": entity_id},
            context=Context(user_id=user.id),
            blocking=True,
        )

    manager.async_rebind.assert_not_called()


async def test_reconnect_allows_admins_and_automations(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """An admin user passes the gate and a user-less automation is trusted."""
    entry, coordinator = await _loaded_entry(hass, udp_client)
    entity_id = _register_entity(hass, entry)
    manager = MagicMock()
    manager.async_rebind = AsyncMock(return_value=True)
    hass.data[MARSTEK_UDP_MANAGER] = manager
    coordinator.async_request_refresh = AsyncMock()
    admin = MockUser(
        id="admin",
        name="Admin",
        groups=[
            auth_models.Group(
                id=GROUP_ID_ADMIN, name="Admins", policy={"entities": True}
            )
        ],
    ).add_to_hass(hass)

    await hass.services.async_call(
        DOMAIN,
        "reconnect",
        {"entity_id": entity_id},
        context=Context(user_id=admin.id),
        blocking=True,
    )
    manager.async_rebind.assert_called_once()

    manager.async_rebind.reset_mock()
    coordinator.async_request_refresh.reset_mock()
    await hass.services.async_call(
        DOMAIN, "reconnect", {"entity_id": entity_id}, blocking=True
    )
    manager.async_rebind.assert_called_once()
