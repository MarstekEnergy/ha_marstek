"""Behaviour tests for the platforms: what they create and how they write.

These replace the previous source-text assertions ("does this module contain
``coordinator.async_write``?"), which broke on every refactor and never proved
anything about runtime behaviour. Everything here drives the real platform
setup functions and real entities against a coordinator.

The translation-coverage test is the refactor-proof version of the old AST scan:
it collects ``translation_key`` from the entities the platforms actually create
and compares them with ``strings.json``.
"""

from __future__ import annotations

import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiomarstek import (
    MarstekDeviceInfo,
    MarstekDeviceStatus,
    MarstekNoResponse,
)
from aiomarstek.udp_client import MarstekSetError
from homeassistant.components.number import NumberMode
from homeassistant.const import CONF_HOST, CONF_PORT, PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek import PLATFORMS, async_unload_entry
from custom_components.marstek import binary_sensor as binary_sensor_platform
from custom_components.marstek import button as button_platform
from custom_components.marstek import number as number_platform
from custom_components.marstek import select as select_platform
from custom_components.marstek import sensor as sensor_platform
from custom_components.marstek import switch as switch_platform
from custom_components.marstek.binary_sensor import (
    MarstekConnectedBinarySensor,
    MarstekCtStateBinarySensor,
)
from custom_components.marstek.const import (
    DOD_MAX,
    DOD_MIN,
    DOMAIN,
    SELECTABLE_MODE_OPTIONS,
)
from custom_components.marstek.coordinator import (
    SCAN_INTERVAL,
    MarstekDataUpdateCoordinator,
)
from custom_components.marstek.number import MarstekDODNumber
from custom_components.marstek.select import (
    MarstekMaxChargePowerSelect,
    MarstekModeSelect,
    MarstekPowerVersionSelect,
)
from custom_components.marstek.switch import MarstekBluetoothSwitch, MarstekLedSwitch
from custom_components.marstek.write_pipeline import (
    PENDING_VALUE_TIMEOUT,
    READBACK_RETRY_DELAYS,
)

COMPONENT_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "marstek"
DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000


def _device_info(device_type: str = "Venus E") -> MarstekDeviceInfo:
    return MarstekDeviceInfo(
        id=1,
        device_type=device_type,
        version="1.2.3",
        wifi_name="HomeWiFi",
        ip=DEVICE_IP,
        wifi_mac="11:22:33:44:55:66",
        ble_mac="66:55:44:33:22:11",
        mac="AA:BB:CC:DD:EE:FF",
    )


@pytest.fixture
async def coordinator(hass: HomeAssistant):
    """A real coordinator with a fake UDP client; torn down after the test."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="stable-1",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
    )
    coordinator = MarstekDataUpdateCoordinator(hass, entry, MagicMock())
    coordinator.udp_client.is_polling_paused = MagicMock(return_value=False)
    coordinator.device_info = _device_info()
    coordinator.data = SimpleNamespace(
        device_mode="auto",
        power_version=None,
        max_charge_power=None,
        get_value=lambda key: None,
    )
    yield coordinator
    await coordinator.async_shutdown()


async def _setup_platform(module, coordinator) -> list:
    """Run a platform's setup and return the entities it created."""
    added: list = []
    entry = SimpleNamespace(runtime_data=coordinator)
    await module.async_setup_entry(MagicMock(), entry, added.extend)
    return added


def _class_names(entities: list) -> list[str]:
    return [type(entity).__name__ for entity in entities]


async def test_platforms_create_the_documented_entities(coordinator) -> None:
    """Each platform creates exactly the controls the README promises."""
    assert _class_names(await _setup_platform(select_platform, coordinator)) == [
        "MarstekModeSelect",
        "MarstekPowerVersionSelect",
        "MarstekMaxChargePowerSelect",
    ]
    assert _class_names(await _setup_platform(number_platform, coordinator)) == [
        "MarstekDODNumber"
    ]
    # The UPS switch is deliberately not created: UPS is a mode, not a switch.
    assert _class_names(await _setup_platform(switch_platform, coordinator)) == [
        "MarstekBluetoothSwitch",
        "MarstekLedSwitch",
    ]
    assert _class_names(await _setup_platform(binary_sensor_platform, coordinator)) == [
        "MarstekChargePermissionBinarySensor",
        "MarstekDischargePermissionBinarySensor",
        "MarstekConnectedBinarySensor",
        "MarstekCtStateBinarySensor",
    ]


async def test_device_name_never_contains_the_firmware_version(coordinator) -> None:
    """The firmware version belongs in sw_version, never in the device name.

    Entities use ``has_entity_name``, so Home Assistant derives their entity_id
    from "<device name> <entity name>". A version in the device name is
    therefore frozen into the entity_id of every entity created at that
    firmware, and the next upgrade starts a second set of entity_ids.
    """
    modules = (
        sensor_platform,
        binary_sensor_platform,
        select_platform,
        number_platform,
        switch_platform,
        button_platform,
    )
    for module in modules:
        entities = await _setup_platform(module, coordinator)
        assert entities
        for entity in entities:
            device_info = entity.device_info
            assert device_info["name"] == "Marstek Venus E"
            assert "1.2.3" not in device_info["name"]
            assert device_info["sw_version"] == "1.2.3"
            assert "1.2.3" not in entity.unique_id


async def test_pv_sensors_only_exist_for_models_with_pv_inputs(
    coordinator, hass: HomeAssistant
) -> None:
    """Venus A gets per-input PV sensors; Venus E does not."""
    coordinator.device_info = _device_info("Venus E")
    no_pv = await _setup_platform(sensor_platform, coordinator)

    coordinator.device_info = _device_info("Venus A")
    with_pv = await _setup_platform(sensor_platform, coordinator)

    per_input = {"pv_power", "pv_voltage", "pv_current", "pv_state"}
    assert not any(e.translation_key in per_input for e in no_pv)
    assert sum(e.translation_key in per_input for e in with_pv) == 16


async def test_err_sensors_only_exist_when_err_get_is_supported(
    coordinator,
) -> None:
    """A firmware that rejects Err.Get gets no error sensors at all."""
    coordinator.udp_client.unsupported_methods = lambda _ip: frozenset({"Err.Get"})
    without = await _setup_platform(sensor_platform, coordinator)

    coordinator.udp_client.unsupported_methods = lambda _ip: frozenset()
    with_err = await _setup_platform(sensor_platform, coordinator)

    error_keys = {"ems_error", "bms_error", "inv_error"}
    assert not error_keys & {e.entity_description.key for e in without}
    assert error_keys <= {e.entity_description.key for e in with_err}
    # MPPT is PV-only, so this Venus E fixture never gets it either way.
    assert not any(e.entity_description.key == "mppt_error" for e in with_err)


async def test_every_created_entity_has_translations(coordinator) -> None:
    """Every entity the platforms create has a strings.json entry."""
    strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
    modules = {
        "select": select_platform,
        "number": number_platform,
        "switch": switch_platform,
        "binary_sensor": binary_sensor_platform,
        "sensor": sensor_platform,
    }
    assert {platform.value for platform in PLATFORMS} >= set(modules)

    for platform, module in modules.items():
        known = set(strings["entity"][platform])
        for entity in await _setup_platform(module, coordinator):
            assert entity.translation_key in known, (
                f"{platform}.{type(entity).__name__} uses translation_key "
                f"{entity.translation_key!r}, missing from strings.json"
            )


async def test_mode_select_options_come_from_the_constant(coordinator) -> None:
    """Auto, Manual and UPS are selectable; AI/Passive are not."""
    entity = MarstekModeSelect(coordinator)

    assert entity.options == list(SELECTABLE_MODE_OPTIONS)
    assert entity.options == ["auto", "manual", "ups"]


async def test_power_version_options_are_baseline_and_top_tier(coordinator) -> None:
    """Each model offers only 800 W and its own highest tier."""
    # Select options are strings in Home Assistant.
    # Venus D is the exception: its firmware takes 2500 W even though the
    # Open API documents a 2200 W top tier for the model.
    for device_type, expected in (
        ("Venus A", ["800", "1500"]),
        ("Venus D", ["800", "2500"]),
        ("Venus E", ["800", "2500"]),
        ("Unknown Model", ["800", "2500"]),
    ):
        coordinator.device_info = _device_info(device_type)
        assert MarstekPowerVersionSelect(coordinator).options == expected


async def test_max_charge_power_options_are_baseline_and_top_tier(coordinator) -> None:
    """The charge cap offers the baseline and the model's top charge cap."""
    # Venus D is the exception: its firmware takes a 2500 W charge cap even
    # though its Set.Ver top tier stays 2200 W.
    for device_type, expected in (
        ("Venus A", ["800", "1500"]),
        ("Venus D", ["800", "2500"]),
        ("Venus E", ["800", "2500"]),
        ("Unknown Model", ["800", "2500"]),
    ):
        coordinator.device_info = _device_info(device_type)
        assert MarstekMaxChargePowerSelect(coordinator).options == expected


async def test_venus_d_offers_2500_for_both_power_controls(coordinator) -> None:
    """A Venus D on EMS 1511 takes the 2500 W charge cap and Set.Ver tier."""
    coordinator.device_info = _device_info("Venus D")
    coordinator.data = SimpleNamespace(max_charge_power=2500, power_version=2500)

    for entity in (
        MarstekMaxChargePowerSelect(coordinator),
        MarstekPowerVersionSelect(coordinator),
    ):
        assert entity.options == ["800", "2500"]
        assert entity.current_option == "2500"


async def test_controls_report_unknown_before_the_device_answers(
    coordinator,
) -> None:
    """A poll that has not reported these settings yet means unknown, not off."""
    assert MarstekDODNumber(coordinator).native_value is None
    assert MarstekBluetoothSwitch(coordinator).is_on is None
    assert MarstekLedSwitch(coordinator).is_on is None
    assert MarstekPowerVersionSelect(coordinator).current_option is None
    assert MarstekMaxChargePowerSelect(coordinator).current_option is None


@pytest.mark.parametrize(
    ("raw", "locked"),
    [
        # Sys.GetInfo's ble_adv_en: 0 while Bluetooth is locked, 1 while
        # advertising (the same value Ble.Adv is written with).
        (False, True),
        (True, False),
        (None, None),
    ],
)
async def test_bluetooth_switch_reads_the_device_flag(
    coordinator, raw: bool | None, locked: bool | None
) -> None:
    """The lock position is the flag read back from the device, not a memory."""
    coordinator.data = SimpleNamespace(
        get_value=lambda key: raw if key == "bluetooth_advertising" else None
    )

    assert MarstekBluetoothSwitch(coordinator).is_on is locked


async def test_controls_read_their_state_from_the_device(coordinator) -> None:
    """DOD, LED, the power version and the charge cap show the polled reading."""
    coordinator.data = SimpleNamespace(
        power_version=800,
        max_charge_power=2500,
        get_value=lambda key: {"dod": 55, "led": True, "bluetooth_advertising": False}[
            key
        ],
    )

    assert MarstekDODNumber(coordinator).native_value == 55
    assert MarstekLedSwitch(coordinator).is_on is True
    assert MarstekPowerVersionSelect(coordinator).current_option == "800"
    assert MarstekMaxChargePowerSelect(coordinator).current_option == "2500"


async def test_power_version_outside_the_model_options_is_unknown(
    coordinator,
) -> None:
    """A version this model does not offer must not be published as an option."""
    # The default fixture is a Venus E, whose options are 800 / 2500 W.
    coordinator.data = SimpleNamespace(power_version=1200)

    assert MarstekPowerVersionSelect(coordinator).current_option is None


async def test_max_charge_power_outside_the_offered_options_is_unknown(
    coordinator,
) -> None:
    """A charge cap the control does not offer must not be published either."""
    # The default fixture is a Venus E, whose options are 800 / 2500 W.
    coordinator.data = SimpleNamespace(max_charge_power=1200)

    assert MarstekMaxChargePowerSelect(coordinator).current_option is None


@pytest.mark.parametrize(
    ("factory", "key", "reported"),
    [
        (lambda c: MarstekPowerVersionSelect(c), "power_version", 1200),
        (lambda c: MarstekMaxChargePowerSelect(c), "max_charge_power", 900),
    ],
)
async def test_power_selects_show_the_acknowledged_value_over_an_off_list_reading(
    coordinator, factory, key: str, reported: int
) -> None:
    """A value just written shows even when the device's own reading is not an option.

    Venus A stores the charge cap verbatim and can report 900 W between its
    800 W baseline and 1500 W top tier; the option check must not hide the
    write the device already acknowledged.
    """
    coordinator.device_info = _device_info("Venus A")
    coordinator.data = SimpleNamespace(**{key: reported})
    coordinator.write_pipeline._pending_values[key] = ("1500", monotonic() + 30)

    assert factory(coordinator).current_option == "1500"


@pytest.mark.parametrize("cap", [800, 2500])
async def test_max_charge_power_reads_the_sys_info_value(coordinator, cap: int) -> None:
    """The control reads the cap from the Sys.GetInfo reply, not from a memory."""
    coordinator.data = MarstekDeviceStatus(device_ip=DEVICE_IP).with_sys_info_response(
        {"id": 0, "max_charge_power": cap}
    )

    assert MarstekMaxChargePowerSelect(coordinator).current_option == str(cap)


async def test_dod_is_rendered_as_a_percentage(coordinator) -> None:
    """DOD is a slider over the documented range, shown with a percent unit."""
    dod = MarstekDODNumber(coordinator)

    assert dod.native_unit_of_measurement == PERCENTAGE
    assert dod.mode is NumberMode.SLIDER
    assert dod.native_min_value == DOD_MIN
    assert dod.native_max_value == DOD_MAX


@pytest.mark.parametrize(
    ("factory", "action", "expected_key"),
    [
        (lambda c: MarstekDODNumber(c), "number", "dod"),
        (lambda c: MarstekBluetoothSwitch(c), "turn_on", "bluetooth"),
        (lambda c: MarstekLedSwitch(c), "turn_on", "led"),
        (lambda c: MarstekModeSelect(c), "select", "device_mode"),
        (lambda c: MarstekPowerVersionSelect(c), "select_power", "power_version"),
        (lambda c: MarstekMaxChargePowerSelect(c), "select_power", "max_charge_power"),
    ],
)
async def test_control_entities_queue_under_their_own_key(
    coordinator, factory, action: str, expected_key: str
) -> None:
    """Every control queues its write under the device state it changes.

    Same-key repeats coalesce, different keys queue; so two controls changing
    different state must not share a key, and the mode select and the UPS mode
    must not be split across two keys.
    """
    coordinator.async_write = AsyncMock()
    entity = factory(coordinator)

    with patch.object(type(entity), "async_write_ha_state"):
        if action == "number":
            await entity.async_set_native_value(50)
        elif action == "turn_on":
            await entity.async_turn_on()
        elif action == "select":
            await entity.async_select_option("auto")
        elif action == "select_power":
            await entity.async_select_option("2500")
        else:
            await entity.async_press()

    coordinator.async_write.assert_awaited_once()
    assert coordinator.async_write.await_args.args[0] == expected_key


async def test_failed_write_raises_home_assistant_error(
    hass: HomeAssistant, coordinator
) -> None:
    """A rejected command raises and must not look successful."""
    coordinator.async_write = AsyncMock(
        side_effect=MarstekSetError(DEVICE_IP, "DOD.Set", "out of range")
    )
    entity = MarstekDODNumber(coordinator)
    # A confirmed write publishes a state, so the entity has to look added to
    # hass like a real one.
    entity.hass = hass
    entity.entity_id = "number.marstek_discharge_depth"
    entity.async_write_ha_state = MagicMock()

    with pytest.raises(HomeAssistantError):
        await entity.async_set_native_value(50)
    assert entity.native_value is None


async def test_display_value_leads_with_the_acknowledged_value(coordinator) -> None:
    """A write the device acknowledged leads the reading until it catches up.

    Every control renders through :meth:`display_value`, so an entity click and
    a service call behave the same way: the acknowledged value shows while the
    readback lags, and the reading wins as soon as the two agree.
    """
    coordinator.write_pipeline._pending_values["dod"] = (55.0, monotonic() + 30)

    # The readback still reports the old depth.
    assert coordinator.display_value("dod", 40.0) == 55.0

    # The readback lands: pending steps aside and is dropped for good.
    assert coordinator.display_value("dod", 55.0) == 55.0
    assert "dod" not in coordinator.write_pipeline._pending_values

    # A device that never publishes the value cannot leave it on screen.
    coordinator.write_pipeline._pending_values["dod"] = (55.0, monotonic() - 1)
    assert coordinator.display_value("dod", 40.0) == 40.0
    assert "dod" not in coordinator.write_pipeline._pending_values


async def test_number_renders_the_acknowledged_depth(
    hass: HomeAssistant, coordinator
) -> None:
    """The DoD number shows the acknowledged depth, not only the reading."""
    coordinator.data.get_value = lambda _key: 40
    coordinator.write_pipeline._pending_values["dod"] = (55.0, monotonic() + 30)

    entity = MarstekDODNumber(coordinator)
    entity.hass = hass
    entity.entity_id = "number.marstek_discharge_depth"

    assert entity.native_value == 55.0


async def test_connectivity_sensor_reports_the_coordinator_state(
    coordinator,
) -> None:
    """The connectivity sensor stays available so it can report a disconnect."""
    sensor = MarstekConnectedBinarySensor(coordinator)
    coordinator.udp_client.unsupported_methods = lambda _ip: frozenset()

    coordinator.last_update_success = True
    assert sensor.available is True
    assert sensor.is_on is True

    coordinator.last_update_success = False
    assert sensor.available is True
    assert sensor.is_on is False

    # The panel words the outage from these attributes instead of printing
    # "Offline" for every failure mode.
    coordinator.connection_health = {
        "layer": "protocol",
        "summary": "Replies arrive but are unmatched.",
        "checked_at": "2026-12-07T00:00:00+00:00",
    }
    attributes = sensor.extra_state_attributes
    assert attributes["connection_layer"] == "protocol"
    assert attributes["connection_summary"] == "Replies arrive but are unmatched."
    assert attributes["silent_polls"] == coordinator.silent_polls
    assert attributes["unsupported_methods"] == []


async def test_ct_state_sensor_follows_the_devices_report(coordinator) -> None:
    """The CT sensor mirrors EM.GetStatus.ct_state and stays unknown before it."""
    sensor = MarstekCtStateBinarySensor(coordinator)
    assert sensor.is_on is None

    coordinator.data.get_value = lambda key: True
    assert sensor.is_on is True

    coordinator.data.get_value = lambda key: False
    assert sensor.is_on is False


async def test_first_poll_forces_the_slow_group(coordinator) -> None:
    """A cold start asks for Sys.GetInfo/EM.GetStatus so nothing shows unknown.

    Without the forced round the extras counter delays those entities by up to
    EXTRAS_INTERVAL polls, which is the gap seen right after a restart.
    """
    status = coordinator.data
    coordinator.data = None
    coordinator.udp_client.get_device_status = AsyncMock(return_value=status)

    assert await coordinator._async_update_data() is status
    assert (
        coordinator.udp_client.get_device_status.await_args.kwargs["force_extras"]
        is True
    )

    # Once a reading exists the regular cadence takes over again.
    coordinator.data = status
    await coordinator._async_update_data()
    assert (
        coordinator.udp_client.get_device_status.await_args.kwargs["force_extras"]
        is False
    )


async def test_coordinator_keeps_last_data_until_the_silence_threshold(
    coordinator,
) -> None:
    """A couple of dropped responses keep the readings; a real outage surfaces."""
    previous = coordinator.data
    coordinator.udp_client.get_device_status = AsyncMock(
        side_effect=MarstekNoResponse("no answer")
    )

    assert await coordinator._async_update_data() is previous
    assert await coordinator._async_update_data() is previous
    assert coordinator.silent_polls == 2

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.silent_polls == 3


async def test_shutdown_closes_the_write_queue(coordinator) -> None:
    """After unload, no queued command may still fire."""
    await coordinator.async_write("dod", AsyncMock())
    await coordinator.async_shutdown()

    with pytest.raises(RuntimeError):
        await coordinator.async_write("dod", AsyncMock())


async def test_failed_platform_unload_keeps_the_coordinator_alive(
    hass: HomeAssistant, coordinator
) -> None:
    """A failed unload must not leave the still-loaded entities frozen.

    The platforms (and the entry) stay loaded when unloading fails, so the
    coordinator has to keep polling: shutting it down first cancels the
    scheduled and debounced refresh, and no public API restarts them.
    """
    entry = MockConfigEntry(domain=DOMAIN, unique_id="unload-failure")
    entry.runtime_data = coordinator
    coordinator.async_shutdown = AsyncMock()

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        assert await async_unload_entry(hass, entry) is False

    coordinator.async_shutdown.assert_not_awaited()
    # The entities stayed loaded: polling may continue and controls still queue.
    assert coordinator._shutdown_requested is False
    assert coordinator.write_pipeline._queue._closed is False


async def test_successful_unload_shuts_the_coordinator_down(
    hass: HomeAssistant, coordinator
) -> None:
    """A complete unload stops polling and the write queue."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="unload-success")
    entry.runtime_data = coordinator
    coordinator.async_shutdown = AsyncMock()

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry) is True

    coordinator.async_shutdown.assert_awaited_once()


async def test_mode_sensor_shows_the_acknowledged_mode(coordinator) -> None:
    """The mode sensor leads with the acknowledged mode, like the select does.

    The panel reads the sensor for its Work Mode row, so a switch the device has
    acknowledged but not reported yet has to show there too; otherwise the row
    keeps reading the mode the unit is leaving for the whole transition.
    """
    description = next(
        d for d in sensor_platform.SENSOR_DESCRIPTIONS if d.key == "device_mode"
    )
    sensor = sensor_platform.MarstekSensor(coordinator, description)
    coordinator.data.get_value = lambda _key: "auto"
    coordinator.write_pipeline._pending_values["device_mode"] = (
        "ups",
        monotonic() + 30,
    )

    assert sensor.native_value == "ups"

    # The device reports the mode the command asked for: the reading stays.
    coordinator.data.get_value = lambda _key: "ups"
    assert sensor.native_value == "ups"
    assert "device_mode" not in coordinator.write_pipeline._pending_values


def test_readback_schedule_outlasts_a_mode_switch() -> None:
    """The retries and the pending window have to cover a mode transition.

    A Venus E reports the new work mode about 30 s after acknowledging the
    switch. Stopping the re-reads (or the pending value) before that leaves the
    control showing the old mode between the last retry and the next poll.
    """
    retries = sum(READBACK_RETRY_DELAYS)
    assert retries >= 30
    assert retries + SCAN_INTERVAL.total_seconds() <= PENDING_VALUE_TIMEOUT


def test_readback_giving_up_drops_the_pending_value(coordinator) -> None:
    """A device that never publishes the new value does not keep it on screen."""
    coordinator.write_pipeline._readback_key = "device_mode"
    coordinator.write_pipeline._readback_attempts = len(READBACK_RETRY_DELAYS)
    coordinator.write_pipeline._pending_values["device_mode"] = (
        "ups",
        monotonic() + 60,
    )

    coordinator.write_pipeline.schedule_readback_retry()

    assert "device_mode" not in coordinator.write_pipeline._pending_values


def test_readback_stale_check_compares_the_pre_write_value(coordinator) -> None:
    """Staleness is defined against what the control reported before the write."""
    coordinator.write_pipeline._readback_key = "dod"
    coordinator.write_pipeline._readback_before = 40.0
    reported = SimpleNamespace(get_value=lambda _key: 40.0)

    assert coordinator.write_pipeline.readback_still_stale(reported) is True

    reported.get_value = lambda _key: 55.0
    assert coordinator.write_pipeline.readback_still_stale(reported) is False

    # A status the key cannot be read from must not look stale forever.
    reported.get_value = MagicMock(side_effect=KeyError("dod"))
    assert coordinator.write_pipeline.readback_still_stale(reported) is False

    coordinator.write_pipeline._readback_key = None
    assert coordinator.write_pipeline.readback_still_stale(reported) is False


def test_readback_retry_schedules_the_next_delay(coordinator) -> None:
    """Each attempt spends the next delay and keeps the extras group forced."""
    coordinator.write_pipeline._readback_key = "dod"
    coordinator.write_pipeline._readback_attempts = 0
    coordinator.write_pipeline.force_extras = False
    coordinator.write_pipeline._async_read_back = MagicMock()
    coordinator.config_entry.async_create_background_task = MagicMock()

    coordinator.write_pipeline.schedule_readback_retry()

    assert coordinator.write_pipeline._readback_attempts == 1
    assert coordinator.write_pipeline.force_extras is True
    coordinator.write_pipeline._async_read_back.assert_called_once_with(
        READBACK_RETRY_DELAYS[0]
    )
    task_name = coordinator.config_entry.async_create_background_task.call_args.args[2]
    assert task_name == f"Marstek readback retry {DEVICE_IP}"


def test_readback_retry_without_a_pending_write_is_a_noop(coordinator) -> None:
    """A poll that answers nothing must not schedule a readback by itself."""
    coordinator.write_pipeline._readback_key = None
    coordinator.config_entry.async_create_background_task = MagicMock()

    coordinator.write_pipeline.schedule_readback_retry()

    assert coordinator.write_pipeline._readback_attempts == 0
    coordinator.config_entry.async_create_background_task.assert_not_called()


async def test_poll_with_the_old_value_keeps_the_readback_alive(coordinator) -> None:
    """A poll that still reports the old value keeps the retries going."""
    status = SimpleNamespace(
        manual_slots=None, device_mode="auto", get_value=lambda _key: 40
    )
    coordinator.udp_client.get_device_status = AsyncMock(return_value=status)
    coordinator.udp_client.unsupported_methods = lambda _ip: frozenset()
    coordinator.write_pipeline._readback_key = "dod"
    coordinator.write_pipeline._readback_before = 40
    coordinator.write_pipeline.schedule_readback_retry = MagicMock()

    data = await coordinator._async_update_data()

    assert data is status
    coordinator.write_pipeline.schedule_readback_retry.assert_called_once_with()
    assert coordinator.write_pipeline._readback_key == "dod"


async def test_poll_that_lands_the_new_value_clears_the_readback(coordinator) -> None:
    """The first poll that reports the new value ends the retry schedule."""
    status = SimpleNamespace(
        manual_slots=None, device_mode="auto", get_value=lambda _key: 55
    )
    coordinator.udp_client.get_device_status = AsyncMock(return_value=status)
    coordinator.udp_client.unsupported_methods = lambda _ip: frozenset()
    coordinator.write_pipeline._readback_key = "dod"
    coordinator.write_pipeline._readback_before = 40
    coordinator.write_pipeline.force_extras = True

    data = await coordinator._async_update_data()

    assert data is status
    assert coordinator.write_pipeline._readback_key is None
    assert coordinator.write_pipeline.force_extras is False


async def test_poll_reports_a_network_error(coordinator) -> None:
    """A socket error names the layer instead of looking like silence."""
    coordinator.udp_client.get_device_status = AsyncMock(side_effect=OSError("boom"))

    with pytest.raises(UpdateFailed) as err:
        await coordinator._async_update_data()

    assert err.value.translation_placeholders["reason"] == "network error"
