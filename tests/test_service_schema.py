"""Behavioral tests for the service schemas and mode-config builder.

These tests cover the pure logic behind the service handlers: schema
validation and the translation from a service payload to an aiomarstek
MarstekModeConfig. They import the module through its package, so the tests run
in the same environment as the rest of the integration suite.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import voluptuous as vol

from custom_components.marstek import service_schema

COMPONENT = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "marstek"
    / "service_schema.py"
)


def test_dod_schema_accepts_inclusive_bounds() -> None:
    """Discharge depth accepts 30 and 88, the documented bounds."""
    assert service_schema.SET_DOD_SCHEMA({"value": 30})["value"] == 30
    assert service_schema.SET_DOD_SCHEMA({"value": 88})["value"] == 88


def test_dod_schema_rejects_out_of_range() -> None:
    """Values below 30 or above 88 raise before reaching the device."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_DOD_SCHEMA({"value": 29})
    with pytest.raises(vol.Invalid):
        service_schema.SET_DOD_SCHEMA({"value": 89})
    with pytest.raises(vol.Invalid):
        service_schema.SET_DOD_SCHEMA({"value": 0})


def test_dod_schema_rejects_non_integer() -> None:
    """Non-numeric values are rejected cleanly."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_DOD_SCHEMA({"value": "fifty"})


def test_power_version_schema_only_accepts_documented_values() -> None:
    """Only 800/1200/1500/2200/2500 are valid power versions."""
    for version in (800, 1200, 1500, 2200, 2500):
        assert (
            service_schema.SET_POWER_VERSION_SCHEMA({"power_version": version})[
                "power_version"
            ]
            == version
        )

    with pytest.raises(vol.Invalid):
        service_schema.SET_POWER_VERSION_SCHEMA({"power_version": 1000})
    with pytest.raises(vol.Invalid):
        service_schema.SET_POWER_VERSION_SCHEMA({"power_version": 2600})


def test_set_mode_schema_only_accepts_documented_modes() -> None:
    """Unknown operating modes are rejected at the schema level."""
    for mode in ("auto", "ups"):
        assert service_schema.SET_MODE_SCHEMA({"mode": mode})["mode"] == mode
    with pytest.raises(vol.Invalid):
        service_schema.SET_MODE_SCHEMA({"mode": "ecp"})


def test_set_mode_schema_rejects_ai() -> None:
    """AI is configured in the Marstek app, so HA never writes it."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_MODE_SCHEMA({"mode": "ai"})


def test_set_mode_schema_rejects_manual() -> None:
    """Manual is not writable until its schedule payload is verified on hardware."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_MODE_SCHEMA({"mode": "manual"})


def test_set_mode_schema_rejects_passive() -> None:
    """Passive is not writable from HA at all."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_MODE_SCHEMA({"mode": "passive"})
    with pytest.raises(vol.Invalid):
        service_schema.SET_MODE_SCHEMA(
            {"mode": "passive", "config": {"power": 100, "cd_time": 300}}
        )


def test_build_mode_config_auto() -> None:
    """Auto mode emits the documented auto_cfg payload."""
    config = service_schema.build_mode_config({"mode": "auto"})
    assert config.to_payload() == {"mode": "Auto", "auto_cfg": {"enable": 1}}


def test_build_mode_config_ups_toggle() -> None:
    """UPS mode reads enable from config, defaulting to enabled."""
    on = service_schema.build_mode_config({"mode": "ups"})
    assert on.to_payload() == {"mode": "UPS", "ups_cfg": {"enable": 1}}

    off = service_schema.build_mode_config({"mode": "ups", "config": {"enable": False}})
    assert off.to_payload() == {"mode": "UPS", "ups_cfg": {"enable": 0}}


def test_build_mode_config_normalizes_case() -> None:
    """Mode is case-insensitive at the service layer."""
    config = service_schema.build_mode_config({"mode": "AUTO"})
    assert config.to_payload()["mode"] == "Auto"


def test_service_schema_module_has_no_homeassistant_import() -> None:
    """service_schema must stay free of Home Assistant runtime imports."""
    source = COMPONENT.read_text(encoding="utf-8")
    assert "from homeassistant" not in source
    assert "import homeassistant" not in source


def test_strict_int_rejects_non_integer_floats() -> None:
    """A non-integer like 1200.9 is rejected, not truncated to 1200."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_POWER_VERSION_SCHEMA({"power_version": 1200.9})
    with pytest.raises(vol.Invalid):
        service_schema.SET_DOD_SCHEMA({"value": 50.5})
    with pytest.raises(vol.Invalid):
        service_schema.build_mode_config(
            {
                "mode": "ups",
                "config": {"enable": 1.5},
            }
        )


def test_strict_int_accepts_integer_valued_floats() -> None:
    """An integer-valued float is accepted and normalized to int."""
    assert (
        service_schema.SET_POWER_VERSION_SCHEMA({"power_version": 1200.0})[
            "power_version"
        ]
        == 1200
    )


# A valid two-slot Manual schedule. Power is signed: negative charges.
MANUAL_SLOTS = {
    "slots": [
        {
            "time_num": 0,
            "start_time": "08:00",
            "end_time": "10:00",
            "week_set": 127,
            "power": -300,
            "enable": 1,
        },
        {
            "time_num": 9,
            "start_time": "18:00",
            "end_time": "20:30",
            "week_set": 1,
            "power": 800,
            "enable": 0,
        },
    ]
}


def test_build_manual_slots_maps_every_field() -> None:
    """A validated payload becomes MarstekManualSlot objects, sign intact."""
    slots = service_schema.build_manual_slots(MANUAL_SLOTS)
    assert len(slots) == 2
    assert slots[0].time_num == 0
    assert slots[0].start_time == "08:00"
    assert slots[0].end_time == "10:00"
    assert slots[0].week_set == 127
    assert slots[0].power == -300
    assert slots[0].enable is True
    assert slots[1].time_num == 9
    assert slots[1].power == 800
    assert slots[1].enable is False


def test_manual_slot_enable_defaults_to_true() -> None:
    """Omitting enable keeps the slot active, like the device's own default."""
    payload = {"slots": [dict(MANUAL_SLOTS["slots"][0])]}
    del payload["slots"][0]["enable"]
    slots = service_schema.build_manual_slots(payload)
    assert slots[0].enable is True


def test_build_manual_slots_rejects_duplicate_time_num() -> None:
    """Two slots cannot claim the same time_num."""
    payload = {"slots": [MANUAL_SLOTS["slots"][0], dict(MANUAL_SLOTS["slots"][0])]}
    with pytest.raises(vol.Invalid, match="used more than once"):
        service_schema.build_manual_slots(payload)


def test_build_manual_slots_rejects_overnight_window() -> None:
    """The panel offers no overnight window, so end must follow start."""
    payload = {
        "slots": [
            {
                "time_num": 1,
                "start_time": "22:00",
                "end_time": "06:00",
                "week_set": 127,
                "power": 500,
            }
        ]
    }
    with pytest.raises(vol.Invalid, match="later than start_time"):
        service_schema.build_manual_slots(payload)


def test_build_manual_slots_requires_a_weekday() -> None:
    """week_set 0 would select no day and can never run."""
    payload = {
        "slots": [
            {
                "time_num": 1,
                "start_time": "08:00",
                "end_time": "09:00",
                "week_set": 0,
                "power": 500,
            }
        ]
    }
    with pytest.raises(vol.Invalid, match="week_set"):
        service_schema.build_manual_slots(payload)


def test_build_manual_slots_rejects_power_below_minimum() -> None:
    """A slot below 100 W is a typo, not a schedule."""
    payload = {
        "slots": [
            {
                "time_num": 1,
                "start_time": "08:00",
                "end_time": "09:00",
                "week_set": 127,
                "power": 99,
            }
        ]
    }
    with pytest.raises(vol.Invalid, match="at least 100 W"):
        service_schema.build_manual_slots(payload)


def test_manual_schedule_schema_rejects_bad_time_and_range() -> None:
    """Time format and week_set bounds are enforced per field."""
    for slot in (
        {
            "time_num": 0,
            "start_time": "8:00",
            "end_time": "10:00",
            "week_set": 127,
            "power": 300,
        },
        {
            "time_num": 0,
            "start_time": "08:00",
            "end_time": "10:00",
            "week_set": 128,
            "power": 300,
        },
        {
            "time_num": 10,
            "start_time": "08:00",
            "end_time": "10:00",
            "week_set": 127,
            "power": 300,
        },
    ):
        with pytest.raises(vol.Invalid):
            service_schema.SET_MANUAL_SCHEDULE_SCHEMA({"slots": [slot]})


def test_build_manual_slots_orders_writes_by_time_num() -> None:
    """The device receives tim_0 … tim_9 in order, whatever the caller's row order."""
    slots = [
        {
            "time_num": time_num,
            "start_time": "08:00",
            "end_time": "09:00",
            "week_set": 127,
            "power": 300,
        }
        for time_num in (2, 0, 9, 1)
    ]
    built = service_schema.build_manual_slots({"slots": slots})
    assert [slot.time_num for slot in built] == [0, 1, 2, 9]


def test_manual_schedule_schema_rejects_empty_and_too_many() -> None:
    """A Manual schedule holds at most eight series plus the spare tim_9 slot."""
    with pytest.raises(vol.Invalid):
        service_schema.SET_MANUAL_SCHEDULE_SCHEMA({"slots": []})
    slots = [
        {
            "time_num": index % 10,
            "start_time": "08:00",
            "end_time": "09:00",
            "week_set": 127,
            "power": 300,
        }
        for index in range(11)
    ]
    with pytest.raises(vol.Invalid):
        service_schema.SET_MANUAL_SCHEDULE_SCHEMA({"slots": slots})


def test_manual_schedule_allows_eight_series_plus_spare_slot() -> None:
    """The tim_9 spare is written back but does not count as a series."""
    slots = [
        {
            "time_num": index,
            "start_time": "08:00",
            "end_time": "09:00",
            "week_set": 127,
            "power": 300,
        }
        for index in range(8)
    ] + [
        {
            "time_num": 9,
            "start_time": "10:00",
            "end_time": "11:00",
            "week_set": 127,
            "power": 300,
        }
    ]
    validated = service_schema.SET_MANUAL_SCHEDULE_SCHEMA({"slots": slots})
    assert len(validated["slots"]) == 9
    assert len(service_schema.build_manual_slots({"slots": slots})) == 9


def test_manual_schedule_rejects_a_ninth_counted_series() -> None:
    """Only slot 9 is exempt, so nine other rows are one series too many."""
    slots = [
        {
            "time_num": index,
            "start_time": "08:00",
            "end_time": "09:00",
            "week_set": 127,
            "power": 300,
        }
        for index in range(9)
    ]
    with pytest.raises(vol.Invalid, match="at most 8"):
        service_schema.build_manual_slots({"slots": slots})
