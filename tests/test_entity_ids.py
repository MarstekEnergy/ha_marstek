"""Device name and entity_id stability across firmware upgrades.

Entities are created with ``has_entity_name``, so Home Assistant builds the
entity_id of a *new* entity from "<device name> <entity name>". The device name
used to end in the firmware version ("Marstek Venus E v1513"), which froze the
firmware of the day into the registry of every entity added at that version:
one device ended up with entity_ids prefixed ``_v1513_``, ``_v1515_`` and
``_v1517_``, and statistics and dashboards keyed off the old names break as
soon as the firmware adds an entity.

These tests drive a real config entry through the real platforms and pin the
contract: the device name carries the firmware only in ``sw_version``, and an
entity added after a firmware upgrade gets the same prefix as the ones added
before it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import attr
import pytest
from aiomarstek import MarstekDeviceInfo
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek.const import DOMAIN
from custom_components.marstek.coordinator import MARSTEK_UDP_CLIENT

DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


def _device_info(version: int) -> MarstekDeviceInfo:
    """Build the device record a Marstek Venus E answers with."""
    return MarstekDeviceInfo(
        id=1,
        device_type="Venus E",
        version=version,
        wifi_name="HomeWiFi",
        ip=DEVICE_IP,
        wifi_mac="11:22:33:44:55:66",
        ble_mac="66:55:44:33:22:11",
        mac="AA:BB:CC:DD:EE:FF",
    )


@pytest.fixture
def firmware() -> dict[str, object]:
    """The firmware state a test mutates to simulate an upgrade.

    ``version`` is what the device reports; ``unsupported`` is the set of
    commands it rejects, which is how the integration models an older
    firmware: a newer one answers ``Err.Get`` and therefore gains the three
    error sensors.
    """
    return {"version": 1513, "unsupported": {"Err.Get"}}


@pytest.fixture
async def udp_client(
    hass: HomeAssistant, firmware: dict, monkeypatch: pytest.MonkeyPatch
) -> MagicMock:
    """Load the integration shell and point it at a fake device."""
    client = MagicMock()
    client.async_cleanup = AsyncMock()
    client.get_device_info = AsyncMock(
        side_effect=lambda *_, **__: _device_info(int(firmware["version"]))
    )
    status = MagicMock(device_mode="auto")
    status.get_value = MagicMock(return_value=None)
    client.get_device_status = AsyncMock(return_value=status)
    client.unsupported_methods = lambda _ip: frozenset(firmware["unsupported"])

    monkeypatch.setattr(
        "custom_components.marstek.async_create_udp_client",
        AsyncMock(return_value=client),
    )
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.data[MARSTEK_UDP_CLIENT] is client
    return client


async def _setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Set up one config entry with its platforms."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=_device_info(0).stable_id,
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _marstek_entity_ids(hass: HomeAssistant) -> list[str]:
    """Every registry entity this integration owns."""
    return [
        entry.entity_id
        for entry in er.async_get(hass).entities.values()
        if entry.platform == DOMAIN
    ]


async def test_device_name_keeps_the_firmware_out_of_the_entity_ids(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """The device shows the firmware in sw_version only, never in its name."""
    await _setup_entry(hass)
    entity_entry = next(
        entry
        for entry in er.async_get(hass).entities.values()
        if entry.platform == DOMAIN
    )
    device = dr.async_get(hass).async_get(entity_entry.device_id)
    assert device is not None

    assert device.name == "Marstek Venus E"
    assert device.sw_version == "1513"

    entity_ids = _marstek_entity_ids(hass)
    assert entity_ids
    # The version must not leak into any entity_id, whatever the domain.
    assert all("1513" not in entity_id for entity_id in entity_ids)


async def test_an_entity_added_after_an_upgrade_reuses_the_same_prefix(
    hass: HomeAssistant, udp_client: MagicMock, firmware: dict
) -> None:
    """A firmware upgrade must not start a second, version-tagged set of ids."""
    entry = await _setup_entry(hass)
    before = set(_marstek_entity_ids(hass))

    # The upgrade answers Err.Get, so the three error sensors appear now.
    firmware["version"] = 1517
    firmware["unsupported"] = set()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    after = set(_marstek_entity_ids(hass))
    assert after > before, "the upgrade should add the error sensors"
    added = after - before
    assert len(added) == 3

    assert all(
        "1513" not in entity_id and "1517" not in entity_id for entity_id in after
    )
    # Every entity, old or new, is prefixed with the same device name.
    for entity_id in after:
        assert entity_id.split(".", 1)[1].startswith("marstek_venus_e_")


# --- Mechanism experiments, driven through Home Assistant's own registries. --
#
# These do not import the integration: they reproduce the old device name
# ("... v1513") directly so the behaviour the fix relies on is pinned even if
# the integration code changes again.


def _probe_device(hass: HomeAssistant, name: str) -> str:
    """Register a device under the given name and return its device id."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=f"probe-{name}", data={})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"probe-{name}")},
        name=name,
        manufacturer="Marstek",
    )
    return device.id


def _probe_entity(hass: HomeAssistant, device_id: str, key: str, name: str):
    """Create one has_entity_name registry row the way a platform does."""
    return er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        key,
        device_id=device_id,
        has_entity_name=True,
        object_id_base=name,
    )


async def test_ha_prefixes_a_new_entity_id_with_the_device_name(
    hass: HomeAssistant,
) -> None:
    """The device name is the prefix of every entity_id registered while it holds."""
    device_id = _probe_device(hass, "Marstek Venus E v1513")
    first = _probe_entity(hass, device_id, "probe_soc", "Battery SOC")
    assert first.entity_id == "sensor.marstek_venus_e_v1513_battery_soc"

    dr.async_get(hass).async_update_device(device_id, name="Marstek Venus E")
    second = _probe_entity(hass, device_id, "probe_power", "Battery Power")
    assert second.entity_id == "sensor.marstek_venus_e_battery_power"

    # The row registered under the old name is not recomputed.
    assert (
        er.async_get(hass).async_get("sensor.marstek_venus_e_v1513_battery_soc")
        is not None
    )


async def test_a_recreated_entity_takes_its_old_id_back_from_the_tombstone(
    hass: HomeAssistant,
) -> None:
    """Within the 30 day window Home Assistant restores the entity_id it removed."""
    device_id = _probe_device(hass, "Marstek Venus E v1513")
    first = _probe_entity(hass, device_id, "probe_soc", "Battery SOC")

    registry = er.async_get(hass)
    dr.async_get(hass).async_update_device(device_id, name="Marstek Venus E v1517")
    registry.async_remove(first.entity_id)

    again = _probe_entity(hass, device_id, "probe_soc", "Battery SOC")
    assert again.entity_id == first.entity_id
    assert again.entity_id == "sensor.marstek_venus_e_v1513_battery_soc"


async def test_after_the_tombstone_expires_the_same_entity_returns_with_a_new_id(
    hass: HomeAssistant,
) -> None:
    """Once the tombstone is purged, the id is rebuilt from the *current* name."""
    device_id = _probe_device(hass, "Marstek Venus E v1513")
    first = _probe_entity(hass, device_id, "probe_soc", "Battery SOC")

    registry = er.async_get(hass)
    dr.async_get(hass).async_update_device(device_id, name="Marstek Venus E v1517")
    registry.async_remove(first.entity_id)

    # Expire the tombstone the way ORPHANED_ENTITY_KEEP_SECONDS (30 days) does.
    key = ("sensor", DOMAIN, "probe_soc")
    registry.deleted_entities[key] = attr.evolve(
        registry.deleted_entities[key], orphaned_timestamp=0
    )
    registry.async_purge_expired_orphaned_entities()
    assert key not in registry.deleted_entities

    again = _probe_entity(hass, device_id, "probe_soc", "Battery SOC")
    assert again.entity_id == "sensor.marstek_venus_e_v1517_battery_soc"
    assert again.entity_id != first.entity_id


async def test_the_device_name_rewrites_entity_friendly_names_and_heals_on_reload(
    hass: HomeAssistant, udp_client: MagicMock
) -> None:
    """A device rename drags every friendly name; the integration name heals it."""
    entry = await _setup_entry(hass)
    entity_id = next(
        entity.entity_id
        for entity in er.async_get(hass).entities.values()
        if entity.platform == DOMAIN and entity.unique_id.endswith("_battery_soc")
    )
    assert entity_id == "sensor.marstek_venus_e_soc"
    assert (
        hass.states.get(entity_id).attributes["friendly_name"] == "Marstek Venus E SOC"
    )

    device_id = er.async_get(hass).async_get(entity_id).device_id
    dr.async_get(hass).async_update_device(device_id, name="Marstek Venus E v1517")
    await hass.async_block_till_done()
    assert (
        hass.states.get(entity_id).attributes["friendly_name"]
        == "Marstek Venus E v1517 SOC"
    )

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get(device_id).name == "Marstek Venus E"
    assert (
        hass.states.get(entity_id).attributes["friendly_name"] == "Marstek Venus E SOC"
    )
