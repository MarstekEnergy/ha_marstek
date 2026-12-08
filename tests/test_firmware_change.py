"""Behaviour tests for the capability refresh.

Clicking Restart is the signal: the user says the unit may have been upgraded.
The restart write's follow-up clears the client's "method not found" verdicts,
re-tests the clock, forces the optional components into the next poll, and
reloads the entry once so entities the old firmware lacked are registered.

The other signal is a capability that stops answering on its own: the client
only ever adds verdicts, so a method that worked on the previous poll and is
refused now means the firmware changed without a restart. That poll re-reads
Marstek.GetDevice, and only a version that actually moved updates the device
registry and reloads the entry. Nothing is probed without such a change.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiomarstek import MarstekDeviceInfo
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek.button import MarstekRestartButton
from custom_components.marstek.const import DOMAIN
from custom_components.marstek.coordinator import MarstekDataUpdateCoordinator

DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


def _device_info(version: int | str) -> MarstekDeviceInfo:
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
def coordinator(hass: HomeAssistant) -> MarstekDataUpdateCoordinator:
    """A coordinator whose client still carries the old firmware's verdicts."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="stable-1",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    client = MagicMock()
    client.get_device_info = AsyncMock(return_value=_device_info(1513))
    client.unsupported_methods = lambda _ip: frozenset({"Sys.GetInfo", "Err.Get"})
    client.clear_unsupported_methods = MagicMock()
    coordinator = MarstekDataUpdateCoordinator(hass, entry, client)
    coordinator.device_info = _device_info(1513)
    coordinator.data = SimpleNamespace()
    # No quiet-gap sleep: these tests are about the follow-up, not the wire.
    coordinator.session.last_exchange_at = None
    return coordinator


def _status() -> SimpleNamespace:
    return SimpleNamespace(manual_slots=None, device_mode="auto")


async def test_a_restart_write_requests_the_refresh(coordinator) -> None:
    """The restart button treats the refresh as its post-write step."""
    coordinator.async_write = AsyncMock(return_value=True)
    button = MarstekRestartButton(coordinator)

    await button.async_press()

    coordinator.udp_client.clear_unsupported_methods.assert_called_once_with(DEVICE_IP)
    assert coordinator.time_method_supported is None
    assert coordinator.write_pipeline.force_extras is True
    assert coordinator._capability_reload_due is True


async def test_a_superseded_restart_write_does_not_refresh(coordinator) -> None:
    """A coalesced write never reached the device, so there was no reboot."""
    coordinator.async_write = AsyncMock(return_value=False)
    button = MarstekRestartButton(coordinator)

    await button.async_press()

    coordinator.udp_client.clear_unsupported_methods.assert_not_called()
    assert coordinator._capability_reload_due is False


async def test_a_plain_poll_does_not_probe_on_its_own(coordinator) -> None:
    """No timer, no silence heuristic: the same verdicts keep it quiet.

    The first poll only records the baseline; the second one sees the very
    same set and must not ask the device for anything beyond its status.
    """
    coordinator.data = None
    coordinator.udp_client.get_device_status = AsyncMock(return_value=_status())
    coordinator._schedule_capability_reload = MagicMock()

    await coordinator._async_update_data()
    await coordinator._async_update_data()

    coordinator.udp_client.get_device_info.assert_not_awaited()
    coordinator.udp_client.clear_unsupported_methods.assert_not_called()
    coordinator._schedule_capability_reload.assert_not_called()


async def test_a_lost_capability_reconfirms_the_firmware(
    coordinator, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A method that stops answering re-reads the name plate and reloads.

    The firmware was changed from the Marstek app while Home Assistant kept
    polling, so no verdict was cleared and no restart was pressed: the only
    evidence is the verdict that appeared on this poll.
    """
    monkeypatch.setattr("custom_components.marstek.session.DEVICE_QUIET_GAP", 0.0)
    coordinator.data = None
    verdicts = {"Sys.GetInfo", "Err.Get"}
    client = coordinator.udp_client
    client.unsupported_methods = lambda _ip: frozenset(verdicts)
    client.get_device_status = AsyncMock(return_value=_status())
    client.get_device_info = AsyncMock(return_value=_device_info(151))
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=coordinator.config_entry.entry_id,
        identifiers={(DOMAIN, _device_info(0).stable_id)},
        sw_version="1513",
    )
    coordinator._schedule_capability_reload = MagicMock()

    await coordinator._async_update_data()
    client.get_device_info.assert_not_awaited()

    verdicts.add("Energy.GetData")
    await coordinator._async_update_data()
    await hass.async_block_till_done(wait_background_tasks=True)

    client.get_device_info.assert_awaited_once_with(DEVICE_IP, port=DEVICE_PORT)
    assert coordinator.device_info.version == 151
    assert registry.async_get(device.id).sw_version == "151"
    coordinator._schedule_capability_reload.assert_called_once_with()


async def test_a_refusal_on_the_same_firmware_keeps_the_entry_loaded(
    coordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version decides: a refusal with an unchanged name plate is noise."""
    monkeypatch.setattr("custom_components.marstek.session.DEVICE_QUIET_GAP", 0.0)
    coordinator.data = None
    verdicts = {"Sys.GetInfo"}
    client = coordinator.udp_client
    client.unsupported_methods = lambda _ip: frozenset(verdicts)
    client.get_device_status = AsyncMock(return_value=_status())
    client.get_device_info = AsyncMock(return_value=_device_info(1513))
    coordinator._schedule_capability_reload = MagicMock()

    await coordinator._async_update_data()
    verdicts.add("Err.Get")
    await coordinator._async_update_data()
    await coordinator.hass.async_block_till_done(wait_background_tasks=True)

    client.get_device_info.assert_awaited_once()
    assert coordinator.device_info.version == 1513
    coordinator._schedule_capability_reload.assert_not_called()


async def test_a_failed_recheck_points_at_the_restart_button(
    coordinator, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A device that cannot be read back must not leave the user guessing."""
    monkeypatch.setattr("custom_components.marstek.session.DEVICE_QUIET_GAP", 0.0)
    coordinator.data = None
    verdicts = {"Sys.GetInfo"}
    client = coordinator.udp_client
    client.unsupported_methods = lambda _ip: frozenset(verdicts)
    client.get_device_status = AsyncMock(return_value=_status())
    client.get_device_info = AsyncMock(side_effect=TimeoutError)
    coordinator._schedule_capability_reload = MagicMock()

    await coordinator._async_update_data()
    verdicts.add("Err.Get")
    with caplog.at_level(logging.WARNING):
        await coordinator._async_update_data()
        await coordinator.hass.async_block_till_done(wait_background_tasks=True)

    assert "Could not re-read the firmware version" in caplog.text
    coordinator._schedule_capability_reload.assert_not_called()


async def test_the_reload_waits_for_a_poll_that_answers(coordinator) -> None:
    """The reboot itself does not schedule anything; the recovery poll does."""
    coordinator._schedule_capability_reload = MagicMock()
    coordinator.data = None
    coordinator.udp_client.get_device_status = AsyncMock(return_value=_status())

    coordinator.async_note_restart()
    coordinator._schedule_capability_reload.assert_not_called()

    await coordinator._async_update_data()

    coordinator._schedule_capability_reload.assert_called_once_with()
    assert coordinator._capability_reload_due is False


async def test_an_old_library_says_why_the_verdicts_survive(
    coordinator, caplog: pytest.LogCaptureFixture
) -> None:
    """The pinned release may predate the API; that must not fail silently."""
    coordinator.udp_client = SimpleNamespace()

    with caplog.at_level(logging.WARNING):
        coordinator.async_note_restart()

    assert "clear_unsupported_methods" in caplog.text
    assert coordinator.time_method_supported is None
    assert coordinator._capability_reload_due is True


async def test_a_rebind_reopens_the_clock_verdict(coordinator) -> None:
    """The client's verdicts die with the old socket; the clock's must too."""
    coordinator.clock._supported = False

    coordinator.adopt_client(MagicMock())

    assert coordinator.time_method_supported is None


async def test_the_delayed_reload_skips_an_entry_that_is_gone(
    coordinator, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The timer can outlive the entry; reloading a removed entry would raise."""
    monkeypatch.setattr(
        "custom_components.marstek.coordinator.RESTART_RELOAD_DELAY", 0.0
    )
    monkeypatch.setattr(
        coordinator.hass.config_entries, "async_get_entry", lambda _entry_id: None
    )
    reloader = AsyncMock()
    monkeypatch.setattr(coordinator.hass.config_entries, "async_reload", reloader)

    await coordinator._async_reload_after_restart()

    reloader.assert_not_awaited()


async def test_a_user_restart_recovers_the_missing_entities_end_to_end(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end, driven through the restart's follow-up step.

    The old firmware rejects Err.Get, so the three error sensors were never
    created. Restarting clears the verdicts; only the reload adds the entities.
    This drives the real setup, a real poll, the real reload and the real
    entity registry.
    """
    firmware: dict[str, object] = {"version": 1513, "verdicts": {"Err.Get"}}

    client = MagicMock()
    client.async_cleanup = AsyncMock()
    client.get_device_info = AsyncMock(
        side_effect=lambda *_, **__: _device_info(firmware["version"])
    )
    status = MagicMock(device_mode="auto")
    status.get_value = MagicMock(return_value=None)
    client.get_device_status = AsyncMock(return_value=status)
    client.unsupported_methods = lambda _ip: frozenset(firmware["verdicts"])
    client.clear_unsupported_methods = lambda _ip: firmware["verdicts"].clear()

    monkeypatch.setattr(
        "custom_components.marstek.async_create_udp_client",
        AsyncMock(return_value=client),
    )
    monkeypatch.setattr(
        "custom_components.marstek.coordinator.RESTART_RELOAD_DELAY", 0.0
    )
    assert await async_setup_component(hass, DOMAIN, {})

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=_device_info(0).stable_id,
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    before = {
        row.unique_id for row in registry.entities.values() if row.platform == DOMAIN
    }
    assert not any(unique_id.endswith("_ems_error") for unique_id in before)

    reloads: list[str] = []
    original_reload = hass.config_entries.async_reload

    async def counting_reload(entry_id: str) -> bool:
        reloads.append(entry_id)
        return await original_reload(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_reload", counting_reload)

    # The upgrade is installed and the user presses Restart. The next poll
    # answers on the new firmware and its optional methods are asked again.
    firmware["version"] = 1517
    firmware["verdicts"] = set()
    coordinator = entry.runtime_data
    coordinator.async_note_restart()
    await coordinator.async_refresh()
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=True)

    assert reloads == [entry.entry_id], "exactly one reload per restart"
    after = {
        row.unique_id for row in registry.entities.values() if row.platform == DOMAIN
    }
    assert after > before
    assert len(after - before) == 3
    assert all(
        any(unique_id.endswith(f"_{key}") for unique_id in after)
        for key in ("ems_error", "bms_error", "inv_error")
    )
    assert entry.state is ConfigEntryState.LOADED

    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, _device_info(0).stable_id), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "1517"


async def test_a_silent_firmware_change_is_reconfirmed_end_to_end(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A firmware swapped from the app, without a restart, is re-confirmed.

    Nobody presses Restart and nothing clears the verdicts: the poll that
    finds a method it read a minute ago refused re-reads Marstek.GetDevice,
    rewrites the name plate in the device registry and reloads the entry once
    so the entity set matches the firmware that is actually running.
    """
    firmware: dict[str, object] = {"version": 1517, "verdicts": set()}

    client = MagicMock()
    client.async_cleanup = AsyncMock()
    client.get_device_info = AsyncMock(
        side_effect=lambda *_, **__: _device_info(firmware["version"])
    )
    status = MagicMock(device_mode="auto")
    status.get_value = MagicMock(return_value=None)
    client.get_device_status = AsyncMock(return_value=status)
    client.unsupported_methods = lambda _ip: frozenset(firmware["verdicts"])
    client.clear_unsupported_methods = lambda _ip: firmware["verdicts"].clear()

    monkeypatch.setattr(
        "custom_components.marstek.async_create_udp_client",
        AsyncMock(return_value=client),
    )
    monkeypatch.setattr(
        "custom_components.marstek.coordinator.RESTART_RELOAD_DELAY", 0.0
    )
    monkeypatch.setattr("custom_components.marstek.session.DEVICE_QUIET_GAP", 0.0)
    assert await async_setup_component(hass, DOMAIN, {})

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=_device_info(0).stable_id,
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    reloads: list[str] = []
    original_reload = hass.config_entries.async_reload

    async def counting_reload(entry_id: str) -> bool:
        reloads.append(entry_id)
        return await original_reload(entry_id)

    monkeypatch.setattr(hass.config_entries, "async_reload", counting_reload)

    # The unit was rolled back from the Marstek app: its reboot was never
    # announced, so the only evidence is the verdicts the next poll learns.
    firmware["version"] = 151
    firmware["verdicts"].update({"Sys.GetInfo", "Err.Get"})
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    for _ in range(3):
        await hass.async_block_till_done(wait_background_tasks=True)

    assert reloads == [entry.entry_id], "exactly one reload per firmware change"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, _device_info(0).stable_id), entry.entry_id
    )
    assert device is not None
    assert device.sw_version == "151"
    assert entry.state is ConfigEntryState.LOADED
