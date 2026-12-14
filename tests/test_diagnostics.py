"""Behaviour tests for the diagnostics download."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.marstek.const import DOMAIN
from custom_components.marstek.diagnostics import async_get_config_entry_diagnostics


async def test_diagnostics_work_before_the_coordinator_exists(
    hass: HomeAssistant,
) -> None:
    """An entry stuck in setup retry has no runtime_data yet.

    ``ConfigEntry.runtime_data`` is only an annotation until
    ``async_setup_entry`` stores a coordinator, so reading it directly would
    raise AttributeError and fail the download exactly when it is most useful
    (device offline, setup failing). The handler guards against that, so the
    download still succeeds with ``None`` placeholders.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.50"})
    entry.add_to_hass(hass)

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["entry"]["domain"] == DOMAIN
    assert result["device_info"] is None
    assert result["status"] is None
    assert result["polling"] is None
    assert result["capabilities"] is None
    assert "versions" in result


async def test_diagnostics_report_what_the_firmware_does_not_support(
    hass: HomeAssistant,
) -> None:
    """A download names the methods the device answered as unknown.

    The fault sensors and the clock entity are only created when their method
    answered, so a user reporting a missing entity needs to see which commands
    the firmware rejected without digging into the log.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.50"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        device_info=None,
        data=None,
        last_exception=None,
        last_update_success=True,
        silent_polls=0,
        update_interval=None,
        device_time=None,
        device_time_offset=0.0,
        time_sync_mode="off",
        time_method_supported=False,
        unsupported_methods=frozenset({"Time.Get", "Err.Get"}),
        source_port=30005,
        source_port_history=(30005,),
        rebind_attempts=0,
        rebind_total=0,
        last_rebind_at=None,
        last_rebind_reason=None,
        next_rebind_at=None,
        rebind_cooldown_until=None,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["capabilities"] == {
        "unsupported_methods": ["Err.Get", "Time.Get"],
    }


async def test_diagnostics_explain_a_stuck_udp_session(hass: HomeAssistant) -> None:
    """The udp section shows the source port and the rebind budget.

    A "device is up but silent" report is only diagnosable with the local
    source port the device stopped answering and how often Home Assistant
    already replaced it.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.50"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        device_info=None,
        data=None,
        last_exception=None,
        last_update_success=False,
        silent_polls=6,
        update_interval=None,
        device_time=None,
        device_time_offset=None,
        time_sync_mode="off",
        time_method_supported=None,
        unsupported_methods=frozenset(),
        source_port=41234,
        source_port_history=(30005, 41234),
        rebind_attempts=1,
        rebind_total=2,
        last_rebind_at=datetime(2026, 12, 3, 1, 2, 3, tzinfo=UTC),
        last_rebind_reason="no response for 6 consecutive polls",
        next_rebind_at=None,
        rebind_cooldown_until=None,
        connection_health={
            "checked_at": "2026-12-03T01:02:03+00:00",
            "layer": "protocol",
            "summary": "Replies arrive but are dropped before matching.",
            "silent_polls": 6,
            "ping": True,
            "episode_replies": {
                "received": 17,
                "matched": 0,
                "unmatched": 17,
                "id_mismatch": 17,
                "last_sent_id": 68949,
                "last_echoed_id": 3413,
            },
        },
        reply_stats=lambda: {
            "received": 17,
            "matched": 0,
            "unmatched": 17,
            "id_mismatch": 17,
            "last_sent_id": 68949,
            "last_echoed_id": 3413,
        },
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["udp"] == {
        "source_port": 41234,
        "source_port_history": [30005, 41234],
        "rebind_attempts": 1,
        "rebind_total": 2,
        "last_rebind_at": "2026-12-03T01:02:03+00:00",
        "last_rebind_reason": "no response for 6 consecutive polls",
        "next_rebind_at": None,
        "cooldown_until": None,
    }
    assert result["connection_health"]["last_check"]["layer"] == "protocol"
    assert result["connection_health"]["reply_stats"]["id_mismatch"] == 17


async def test_diagnostics_keep_the_documented_snapshot_shape(
    hass: HomeAssistant,
) -> None:
    """The section and key order stays fixed so reports stay comparable.

    Every section is built from the coordinator's read-only view, so the
    download cannot start a poll, a rebind or a write; these keys are the
    contract support reads back.
    """
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.50"})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        device_info=None,
        data=None,
        last_exception=None,
        last_update_success=True,
        silent_polls=0,
        update_interval=timedelta(seconds=30),
        source_port=None,
        source_port_history=(),
        rebind_attempts=0,
        rebind_total=0,
        last_rebind_at=None,
        last_rebind_reason=None,
        next_rebind_at=None,
        rebind_cooldown_until=None,
        connection_health=None,
        time_sync_mode="off",
        time_method_supported=None,
        device_time=None,
        device_time_offset=None,
        unsupported_methods=frozenset(),
        reply_stats=lambda: None,
    )

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert list(result) == [
        "entry",
        "device_info",
        "status",
        "polling",
        "udp",
        "connection_health",
        "clock",
        "capabilities",
        "versions",
    ]
    assert list(result["polling"]) == [
        "last_update_success",
        "silent_polls",
        "max_silent_polls",
        "update_interval_seconds",
        "last_exception_type",
        "last_exception_translation_key",
    ]
    assert list(result["udp"]) == [
        "source_port",
        "source_port_history",
        "rebind_attempts",
        "rebind_total",
        "last_rebind_at",
        "last_rebind_reason",
        "next_rebind_at",
        "cooldown_until",
    ]
    assert list(result["clock"]) == [
        "sync_mode",
        "time_method_supported",
        "device_time",
        "offset_seconds",
    ]
    assert list(result["capabilities"]) == ["unsupported_methods"]
    assert result["polling"]["update_interval_seconds"] == 30.0
    assert result["connection_health"] is None
