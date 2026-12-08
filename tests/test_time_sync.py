"""Behaviour tests for the device clock read, correction and option.

The Time.Get / Time.Set commands live in the client library, so these tests
drive the coordinator's clock path against the client's clock methods and check
what it sends, when it refuses to send, and what the entities expose.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiomarstek import (
    MarstekDeviceInfo,
    MarstekMethodNotSupported,
    MarstekSetError,
    MarstekTimeError,
)
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek import button as button_platform
from custom_components.marstek import sensor as sensor_platform
from custom_components.marstek.button import MarstekSyncTimeButton
from custom_components.marstek.const import (
    CONF_TIME_SYNC,
    DOMAIN,
    TIME_SYNC_DAILY,
    TIME_SYNC_OFF,
    TIME_SYNC_SETUP,
)
from custom_components.marstek.coordinator import MarstekDataUpdateCoordinator
from custom_components.marstek.sensor import SENSOR_DESCRIPTIONS, MarstekSensor
from custom_components.marstek.time_sync import _looks_like_time_zone_offset

DEVICE_IP = "192.168.1.50"
DEVICE_PORT = 30000
FIXED_NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _device_info() -> MarstekDeviceInfo:
    return MarstekDeviceInfo(
        id=1,
        device_type="Venus E",
        version="1.2.3",
        wifi_name="HomeWiFi",
        ip=DEVICE_IP,
        wifi_mac="11:22:33:44:55:66",
        ble_mac="66:55:44:33:22:11",
        mac="AA:BB:CC:DD:EE:FF",
    )


def _make_coordinator(
    hass: HomeAssistant, *, options: dict[str, object] | None = None
) -> MarstekDataUpdateCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="stable-1",
        data={CONF_HOST: DEVICE_IP, CONF_PORT: DEVICE_PORT},
        options=options or {},
    )
    coordinator = MarstekDataUpdateCoordinator(hass, entry, MagicMock())
    coordinator.device_info = _device_info()
    coordinator.data = SimpleNamespace()
    return coordinator


@pytest.fixture
def local_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Pin Home Assistant local time so offsets are exact."""
    monkeypatch.setattr(dt_util, "now", lambda: FIXED_NOW)
    monkeypatch.setattr(dt_util, "utcnow", lambda: FIXED_NOW)
    return FIXED_NOW


async def test_offset_is_device_time_minus_local_time(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """A device 90 s ahead reports +90 and is not written without a request."""
    coordinator = _make_coordinator(hass)
    device_time = datetime(2026, 12, 2, 12, 1, 30)
    coordinator.udp_client.get_device_time = AsyncMock(return_value=device_time)
    coordinator.udp_client.set_device_time = AsyncMock()
    offset = await coordinator.async_check_device_time()

    assert offset == 90
    assert coordinator.device_time == device_time
    assert coordinator.device_time_offset == 90
    assert coordinator.time_method_supported is True
    coordinator.udp_client.set_device_time.assert_not_awaited()


async def test_drift_below_the_threshold_is_not_written(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """30 s of drift is reply truncation, not a clock to correct."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_SETUP})
    coordinator.udp_client.get_device_time = AsyncMock(
        return_value=datetime(2026, 12, 2, 12, 0, 30)
    )
    coordinator.udp_client.set_device_time = AsyncMock()
    offset = await coordinator.async_check_device_time(correct=True)

    assert offset == 30
    coordinator.udp_client.set_device_time.assert_not_awaited()


async def test_automatic_sync_writes_local_time_when_drifted(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """A drifted clock is set to HA local time and read back."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_DAILY})
    set_time = AsyncMock()
    coordinator.udp_client.get_device_time = AsyncMock(
        side_effect=[
            datetime(2026, 12, 2, 12, 5, 0),
            datetime(2026, 12, 2, 12, 0, 0),
        ]
    )
    coordinator.udp_client.set_device_time = set_time
    offset = await coordinator.async_check_device_time(correct=True)

    assert offset == 0
    set_time.assert_awaited_once()
    written = set_time.await_args.args[1]
    # Naive HA local wall clock, not the aware datetime and not UTC.
    assert written == datetime(2026, 12, 2, 12, 0, 0)
    assert written.tzinfo is None


async def test_whole_hour_offset_is_left_to_the_user(
    hass: HomeAssistant,
    local_now: datetime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 2 h offset looks like a time-zone difference and is not auto-written."""
    coordinator = _make_coordinator(hass)
    coordinator.udp_client.get_device_time = AsyncMock(
        return_value=datetime(2026, 12, 2, 14, 0, 0)
    )
    coordinator.udp_client.set_device_time = AsyncMock()
    offset = await coordinator.async_check_device_time(correct=True)

    assert offset == 7200
    coordinator.udp_client.set_device_time.assert_not_awaited()
    assert "time-zone difference" in caplog.text


async def test_manual_sync_forces_the_write(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """The button path ignores the heuristic because the user asked."""
    coordinator = _make_coordinator(hass)
    set_time = AsyncMock()
    coordinator.udp_client.get_device_time = AsyncMock(
        return_value=datetime(2026, 12, 2, 14, 0, 0)
    )
    coordinator.udp_client.set_device_time = set_time
    await coordinator.async_sync_device_time()

    set_time.assert_awaited_once()


async def test_firmware_without_time_method_is_marked_unsupported(
    hass: HomeAssistant,
) -> None:
    """A -32601 reply disables the clock entities instead of retrying forever."""
    coordinator = _make_coordinator(hass)
    coordinator.udp_client.get_device_time = AsyncMock(
        side_effect=MarstekMethodNotSupported(DEVICE_IP, "Time.Get")
    )
    assert await coordinator.async_check_device_time() is None

    assert coordinator.time_method_supported is False


async def test_silent_device_keeps_the_previous_offset(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """A timeout is not 'unsupported'; the last reading stays on screen."""
    coordinator = _make_coordinator(hass)
    coordinator.clock._device_time_offset = 12.0
    coordinator.udp_client.get_device_time = AsyncMock(side_effect=TimeoutError)
    offset = await coordinator.async_check_device_time()

    assert offset == 12.0
    assert coordinator.time_method_supported is None


def test_time_zone_heuristic_bounds() -> None:
    """Only whole hours from 2 h up count as a time-zone offset."""
    assert not _looks_like_time_zone_offset(3600)
    assert _looks_like_time_zone_offset(7200)
    assert _looks_like_time_zone_offset(-28800)
    assert not _looks_like_time_zone_offset(5400)
    assert not _looks_like_time_zone_offset(90)


async def test_button_is_created_until_the_firmware_says_no(
    hass: HomeAssistant,
) -> None:
    """Unknown support keeps the button; a confirmed lack of it removes it."""
    coordinator = _make_coordinator(hass)
    added: list = []
    entry = SimpleNamespace(runtime_data=coordinator)
    await button_platform.async_setup_entry(MagicMock(), entry, added.extend)
    assert [type(entity).__name__ for entity in added] == [
        "MarstekRestartButton",
        "MarstekSyncTimeButton",
    ]

    coordinator.clock._supported = False
    added.clear()
    await button_platform.async_setup_entry(MagicMock(), entry, added.extend)
    assert [type(entity).__name__ for entity in added] == ["MarstekRestartButton"]


async def test_button_reports_an_unsupported_firmware(
    hass: HomeAssistant,
) -> None:
    """Pressing sync on an old firmware raises a readable error."""
    coordinator = _make_coordinator(hass)
    coordinator.clock._supported = False
    button = MarstekSyncTimeButton(coordinator)

    with pytest.raises(HomeAssistantError, match="does not support"):
        await button.async_press()


async def test_sensor_value_and_attributes_come_from_the_coordinator(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """The diagnostic sensor shows the offset and the raw device clock."""
    coordinator = _make_coordinator(hass)
    coordinator.clock._device_time = datetime(2026, 12, 2, 12, 1, 30)
    coordinator.clock._device_time_offset = 90.0
    coordinator.clock._device_time_checked_at = FIXED_NOW
    description = next(
        item for item in SENSOR_DESCRIPTIONS if item.key == "device_time_offset"
    )
    sensor = MarstekSensor(coordinator, description)

    assert sensor.native_value == 90.0
    attributes = sensor.extra_state_attributes
    assert attributes is not None
    assert attributes["device_time"] == "2026-12-02T12:01:30"
    assert attributes["time_sync_mode"] == TIME_SYNC_OFF
    assert "checked_at" in attributes


async def test_time_sensor_is_dropped_without_firmware_support(
    hass: HomeAssistant,
) -> None:
    """A firmware without Time.Get must not leave an unknown sensor forever."""
    coordinator = _make_coordinator(hass)
    coordinator.clock._supported = False
    added: list = []
    await sensor_platform.async_setup_entry(
        MagicMock(), SimpleNamespace(runtime_data=coordinator), added.extend
    )

    assert not any(entity.translation_key == "device_time_offset" for entity in added)


async def test_mode_change_rebuilds_the_clock_timers(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """The panel's mode change reschedules in place and corrects right away."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_OFF})
    coordinator.udp_client.get_device_time = AsyncMock(
        return_value=datetime(2026, 12, 2, 12, 5, 0)
    )
    set_time = AsyncMock()
    coordinator.udp_client.set_device_time = set_time
    old_unsub = MagicMock()
    coordinator.clock._unsubs.append(old_unsub)

    with (
        patch(
            "custom_components.marstek.time_sync.async_track_time_interval",
            MagicMock(return_value=MagicMock()),
        ) as interval,
        patch(
            "custom_components.marstek.time_sync.async_track_time_change",
            MagicMock(return_value=MagicMock()),
        ) as change,
    ):
        await coordinator.async_set_time_sync_mode(TIME_SYNC_DAILY)

    old_unsub.assert_called_once()
    assert coordinator.time_sync_mode == TIME_SYNC_DAILY
    assert interval.call_count == 1
    assert change.call_count == 1
    # Switching the correction on applies it immediately, so the panel does not
    # keep showing the old drift until the next scheduled tick.
    set_time.assert_awaited_once()
    assert len(coordinator.clock._unsubs) == 2


async def test_same_mode_is_a_no_op(hass: HomeAssistant) -> None:
    """Re-selecting the stored mode must not touch the device or the timers."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_DAILY})
    coordinator.udp_client.get_device_time = AsyncMock()

    await coordinator.async_set_time_sync_mode(TIME_SYNC_DAILY)

    coordinator.udp_client.get_device_time.assert_not_awaited()
    assert coordinator.clock._unsubs == []


async def test_unknown_mode_is_rejected(hass: HomeAssistant) -> None:
    """An unknown value never reaches the timers."""
    coordinator = _make_coordinator(hass)

    with pytest.raises(ValueError):
        await coordinator.async_set_time_sync_mode("sometimes")


async def test_coordinator_reads_the_mode_from_the_entry(
    hass: HomeAssistant,
) -> None:
    """The coordinator owns the option, so entities can report it."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_SETUP})
    assert coordinator.time_sync_mode == TIME_SYNC_SETUP


async def test_read_back_failure_still_reports_a_synced_clock(
    hass: HomeAssistant, local_now: datetime
) -> None:
    """An acknowledged write is the result even when the read-back is lost."""
    coordinator = _make_coordinator(hass)
    set_time = AsyncMock()
    coordinator.udp_client.get_device_time = AsyncMock(
        side_effect=[datetime(2026, 12, 2, 12, 5, 0), TimeoutError]
    )
    coordinator.udp_client.set_device_time = set_time
    offset = await coordinator.async_check_device_time(correct=True)

    assert offset == 0.0
    set_time.assert_awaited_once()


async def test_unusable_reply_is_not_treated_as_unsupported(
    hass: HomeAssistant,
) -> None:
    """A malformed Time.Get reply keeps the read path enabled."""
    coordinator = _make_coordinator(hass)
    coordinator.udp_client.get_device_time = AsyncMock(
        side_effect=MarstekTimeError("bad reply")
    )
    assert await coordinator.async_check_device_time() is None

    assert coordinator.time_method_supported is None


async def test_shutdown_cancels_the_clock_timers(hass: HomeAssistant) -> None:
    """An unloaded entry must not keep reading the clock."""
    coordinator = _make_coordinator(hass)
    unsub = MagicMock()
    coordinator.clock._unsubs.append(unsub)

    await coordinator.async_shutdown()

    unsub.assert_called_once()
    assert coordinator.clock._unsubs == []


async def test_daily_mode_registers_a_daily_timer_and_setup_mode_does_not(
    hass: HomeAssistant,
) -> None:
    """Only the daily option adds the fixed-time correction."""
    daily = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_DAILY})
    setup = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_SETUP})

    with (
        patch(
            "custom_components.marstek.time_sync.async_track_time_interval",
            MagicMock(return_value=MagicMock()),
        ) as interval,
        patch(
            "custom_components.marstek.time_sync.async_track_time_change",
            MagicMock(return_value=MagicMock()),
        ) as change,
        patch.object(
            daily, "async_check_device_time", AsyncMock(return_value=None)
        ) as daily_check,
        patch.object(
            setup, "async_check_device_time", AsyncMock(return_value=None)
        ) as setup_check,
    ):
        await daily.clock.async_setup()
        assert interval.call_count == 1
        assert change.call_count == 1
        daily_check.assert_awaited_once_with(correct=True)

        interval.reset_mock()
        change.reset_mock()
        await setup.clock.async_setup()
        assert interval.call_count == 1
        assert change.call_count == 0
        setup_check.assert_awaited_once_with(correct=True)

    await daily.async_shutdown()
    await setup.async_shutdown()


async def test_setup_read_asks_for_a_correction_only_when_opted_in(
    hass: HomeAssistant,
) -> None:
    """The read that runs during setup leaves an unconfigured clock alone."""
    coordinator = _make_coordinator(hass, options={CONF_TIME_SYNC: TIME_SYNC_OFF})
    with (
        patch.object(
            coordinator, "async_check_device_time", AsyncMock(return_value=0.0)
        ) as check,
        patch(
            "custom_components.marstek.time_sync.async_track_time_interval",
            MagicMock(return_value=MagicMock()),
        ),
    ):
        await coordinator.clock.async_setup()

    check.assert_awaited_once_with(correct=False)
    await coordinator.async_shutdown()


def test_timer_constants_are_sane() -> None:
    """The daily correction must be inside a day and the read interval nonzero."""
    from custom_components.marstek.const import (
        TIME_DAILY_SYNC_HOUR,
        TIME_READ_INTERVAL,
        TIME_SYNC_THRESHOLD,
    )

    assert 0 <= TIME_DAILY_SYNC_HOUR <= 23
    assert timedelta(seconds=TIME_READ_INTERVAL) > timedelta(0)
    assert TIME_SYNC_THRESHOLD == 60


async def test_sync_button_maps_a_rejected_write_and_a_silence(
    hass: HomeAssistant,
) -> None:
    """Both failure modes of the button produce a readable HomeAssistantError."""
    coordinator = _make_coordinator(hass)
    button = MarstekSyncTimeButton(coordinator)

    with (
        patch.object(
            coordinator,
            "async_sync_device_time",
            AsyncMock(side_effect=MarstekSetError(DEVICE_IP, "Time.Set", "rejected")),
        ),
        pytest.raises(HomeAssistantError, match="Setting the device clock failed"),
    ):
        await button.async_press()

    with (
        patch.object(
            coordinator, "async_sync_device_time", AsyncMock(side_effect=TimeoutError)
        ),
        pytest.raises(HomeAssistantError, match="did not answer"),
    ):
        await button.async_press()
