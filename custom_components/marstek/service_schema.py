"""Service schemas and pure helpers for the Marstek integration.

This module deliberately depends only on voluptuous, the aiomarstek library and
the integration's constants, never on the Home Assistant runtime, so its
validation and configuration-building logic can be unit-tested without a
running HA instance.

The schemas here validate only the *business* fields of a service call.
The integration wraps them with ``cv.make_entity_service_schema`` at
registration time so Home Assistant can inject the ``entity_id`` /
``area_id`` / ``device_id`` keys produced by the ``target:`` selector.
"""

from __future__ import annotations

import re
from typing import Any, Final

import voluptuous as vol
from aiomarstek import (
    DOD_MAX,
    DOD_MIN,
    MANUAL_SLOT_MAX,
    POWER_VERSIONS,
    MarstekManualSlot,
    MarstekModeConfig,
)

from .const import TIME_SYNC_OPTIONS

# Field names used in service call data.
ATTR_MODE = "mode"
ATTR_CONFIG = "config"
ATTR_VALUE = "value"
ATTR_POWER_VERSION = "power_version"
ATTR_SLOTS = "slots"

# Manual time slots hold a charge/discharge power in watts. A charge slot is
# bounded by the Maximum Charge Power setting, a discharge slot by Maximum Grid
# Power; these are the defaults the panel uses until the device reports its
# caps (2500 W is the top charge option, 800 W the documented baseline for grid
# output). The schema has to accept either figure and the service handler
# narrows it per target, because the two limits differ by the sign of the slot.
MANUAL_POWER_MIN = 100
DEFAULT_CHARGE_POWER_MAX = 2500
DEFAULT_DISCHARGE_POWER_MAX = 800
MANUAL_POWER_MAX = max(DEFAULT_CHARGE_POWER_MAX, DEFAULT_DISCHARGE_POWER_MAX)

# The device numbers its Manual slots 0-9, ten in all. The app displays nine
# of them: ``tim_9`` is never shown and is the spare, so the schedule holds at
# most nine series (time_num 0-8) and the spare must not count towards it.
MANUAL_MAX_RULES = 9

# ``hh:mm``, 24-hour, exactly as ES.SetMode expects it.
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# A row the panel deleted cannot be removed from the device: ES.SetMode has no
# delete command and simply omitting a slot leaves it running. The row is
# therefore overwritten with an empty window, switched off -- the shape the
# Marstek app leaves behind. The readback keeps reporting that slot, so the
# same predicate is what hides it from the table, from the persisted copy and
# from the nine-series limit.
TOMBSTONE_TIME: Final = "00:00"


def is_tombstone(slot: MarstekManualSlot) -> bool:
    """True for the disabled empty-window slot a deleted row leaves behind."""
    return (
        slot.start_time == TOMBSTONE_TIME
        and slot.end_time == TOMBSTONE_TIME
        and not slot.enable
    )


# The last time_num is the device's spare slot: the app never shows ``tim_9``,
# so it is never a row of the table. It is left on the device untouched -- not
# displayed, not counted towards the limit and not written back.
SPARE_SLOT: Final = MANUAL_SLOT_MAX


def is_spare_slot(slot: MarstekManualSlot) -> bool:
    """True for the device's spare ``tim_9`` slot."""
    return slot.time_num == SPARE_SLOT


def tombstone_for(slot: MarstekManualSlot) -> MarstekManualSlot:
    """Return the slot that deletes ``slot`` from the device.

    ``time_num`` is carried over because it is the device's slot identity.
    The weekday mask and the signed power stay as they were: the device has
    already accepted them for this slot, and keeping them means two deleted
    rows with different windows stay distinguishable instead of collapsing
    into one identical-content entry on the readback.
    """
    return MarstekManualSlot(
        time_num=slot.time_num,
        start_time=TOMBSTONE_TIME,
        end_time=TOMBSTONE_TIME,
        week_set=slot.week_set,
        power=slot.power,
        enable=False,
    )


def slot_key(slot: MarstekManualSlot) -> tuple[str, str, int, int, bool]:
    """Return what two slots have to share to be the same rule.

    ``time_num`` is the device's bookkeeping, not part of the schedule, so it
    is left out: a write can be skipped when these fields already match.
    """
    return (slot.start_time, slot.end_time, slot.week_set, slot.power, slot.enable)


# Modes the set_mode service accepts. AI, Manual and Passive are deliberately
# absent: AI and Passive are configured in the Marstek app, and Manual has its
# own set_manual_schedule service because its payload is a time-slot list.
# All three can still be *read* from the device (the mode sensor reports them).
DOCUMENTED_MODES = ["auto", "ups"]


def _strict_bool(value: object) -> bool:
    """Coerce a service value to bool, rejecting ambiguous truthiness.

    A non-empty string like "false" is truthy under ``bool()``, so it
    would silently enable UPS instead of disabling it; only actual
    booleans and the integers 0/1 are accepted.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    raise vol.Invalid(f"expected true/false or 0/1, got {value!r}")


def _strict_int(value: object) -> int:
    """Coerce a service value to int, rejecting non-integer values.

    ``int(1200.9)`` would silently truncate to 1200; a non-integer float
    or string is rejected instead, so a typo cannot pick a different
    power version or discharge depth.
    """
    if isinstance(value, bool):
        raise vol.Invalid(f"expected an integer, got {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise vol.Invalid(f"expected an integer, got {value!r}")
    if not isinstance(value, str):
        raise vol.Invalid(f"expected an integer, got {value!r}")
    try:
        parsed = float(value)
    except ValueError as err:
        raise vol.Invalid(f"expected an integer, got {value!r}") from err
    if not parsed.is_integer():
        raise vol.Invalid(f"expected an integer, got {value!r}")
    return int(parsed)


# Per-mode nested schemas. Validating the inner structure here means a
# missing field or wrong type raises a clear voluptuous Invalid instead
# of a KeyError/TypeError from the builder.
_UPS_CFG_SCHEMA = vol.Schema(
    {
        vol.Optional("enable", default=True): _strict_bool,
    }
)


def _strict_time(value: object) -> str:
    """Accept only a zero-padded 24-hour ``hh:mm`` string."""
    if not isinstance(value, str) or not _TIME_RE.match(value):
        raise vol.Invalid(f"expected a 24-hour hh:mm time, got {value!r}")
    return value


# One Manual time slot: the shape ES.SetMode takes as ``manual_cfg``. Power is
# signed (negative charges, positive discharges), matching the device readback;
# the panel's Charge/Discharge choice is what decides the sign before the call.
_MANUAL_SLOT_SCHEMA = vol.Schema(
    {
        vol.Required("time_num"): vol.All(
            _strict_int, vol.Range(min=0, max=MANUAL_SLOT_MAX)
        ),
        vol.Required("start_time"): _strict_time,
        vol.Required("end_time"): _strict_time,
        vol.Required("week_set"): vol.All(_strict_int, vol.Range(min=0, max=127)),
        vol.Required("power"): vol.All(
            _strict_int, vol.Range(min=-MANUAL_POWER_MAX, max=MANUAL_POWER_MAX)
        ),
        vol.Optional("enable", default=True): _strict_bool,
    }
)

# Business-field definitions. The integration combines each with the
# entity-service target keys via cv.make_entity_service_schema, so the
# target fields are not (and must not be) listed here.
SET_MODE_FIELDS = {
    vol.Required(ATTR_MODE): vol.In(DOCUMENTED_MODES),
    vol.Optional(ATTR_CONFIG, default={}): dict,
}
SET_DOD_FIELDS = {
    vol.Required(ATTR_VALUE): vol.All(_strict_int, vol.Range(min=DOD_MIN, max=DOD_MAX)),
}
SET_POWER_VERSION_FIELDS = {
    vol.Required(ATTR_POWER_VERSION): vol.All(
        _strict_int, vol.In(list(POWER_VERSIONS))
    ),
}
# A full Manual schedule: one to nine series plus the spare tim_9 slot.
SET_MANUAL_SCHEDULE_FIELDS = {
    vol.Required(ATTR_SLOTS): vol.All(
        [_MANUAL_SLOT_SCHEMA], vol.Length(min=1, max=MANUAL_MAX_RULES + 1)
    ),
}
# When Home Assistant may correct the device clock. The values are the same
# ones the config entry option stores, so the service is the only writer.
SET_TIME_SYNC_MODE_FIELDS = {
    vol.Required(ATTR_MODE): vol.In(TIME_SYNC_OPTIONS),
}
# Standalone schemas (business fields only) used by the unit tests.
SET_MODE_SCHEMA = vol.Schema(SET_MODE_FIELDS)
SET_DOD_SCHEMA = vol.Schema(SET_DOD_FIELDS)
SET_POWER_VERSION_SCHEMA = vol.Schema(SET_POWER_VERSION_FIELDS)
SET_MANUAL_SCHEDULE_SCHEMA = vol.Schema(SET_MANUAL_SCHEDULE_FIELDS)
SET_TIME_SYNC_MODE_SCHEMA = vol.Schema(SET_TIME_SYNC_MODE_FIELDS)


def build_mode_config(data: dict[str, Any]) -> MarstekModeConfig:
    """Build a MarstekModeConfig from a validated service call payload.

    Auto and UPS are the only writable modes; UPS reads ``enable``
    (optionally wrapped in ``ups_cfg``). AI, Manual and Passive are rejected by
    ``SET_MODE_FIELDS`` before reaching this builder.
    """
    mode = str(data[ATTR_MODE]).casefold()
    config_data = data.get(ATTR_CONFIG) or {}

    ups_enabled = True
    if mode == "ups":
        ups_cfg = config_data.get("ups_cfg", config_data)
        try:
            validated = _UPS_CFG_SCHEMA(ups_cfg)
        except vol.Invalid as err:
            raise vol.Invalid(f"ups mode config is invalid: {err.msg}") from err
        ups_enabled = validated["enable"]

    return MarstekModeConfig(
        mode=mode,
        ups_enabled=ups_enabled,
    )


def _minutes(time: str) -> int:
    """Return minutes since midnight for a validated ``hh:mm`` string."""
    hours, minutes = time.split(":")
    return int(hours) * 60 + int(minutes)


def build_manual_slots(data: dict[str, Any]) -> tuple[MarstekManualSlot, ...]:
    """Build the Manual time slots from a validated service call payload.

    The schema checks types and per-field ranges; the checks below are the
    cross-slot ones: a ``time_num`` may appear once, a slot may not end before
    it starts (the panel offers no overnight window), and a slot that selects
    no weekday can never run. Power stays signed: the caller sends a negative
    value to charge and a positive one to discharge. At most nine slots may
    count towards the schedule; the spare ``tim_9`` slot does not.

    The result is ordered by ``time_num``. The device writes one slot per
    ES.SetMode, and the caller's row order is the table's, not the slot order
    (a row added into a gap gets the lowest free number but stays at the
    bottom), so sorting here keeps the tim_0 … tim_9 sequence deterministic.
    At least one non-spare slot must be enabled: the firmware disables the
    whole table when the device enters UPS and the integration restores the
    enabled rows on the next Manual switch, so an all-disabled table would
    leave nothing to restore.
    """
    try:
        validated = SET_MANUAL_SCHEDULE_SCHEMA({ATTR_SLOTS: data[ATTR_SLOTS]})
    except KeyError as err:
        raise vol.Invalid(f"{ATTR_SLOTS} is required") from err
    except vol.Invalid as err:
        raise vol.Invalid(f"manual schedule is invalid: {err.msg}") from err

    slots: list[MarstekManualSlot] = []
    seen: set[int] = set()
    for raw in validated[ATTR_SLOTS]:
        time_num = raw["time_num"]
        if time_num in seen:
            raise vol.Invalid(f"time_num {time_num} is used more than once")
        seen.add(time_num)

        start_time = raw["start_time"]
        end_time = raw["end_time"]
        if _minutes(end_time) <= _minutes(start_time):
            raise vol.Invalid(
                f"slot {time_num}: end_time must be later than start_time"
            )
        if raw["week_set"] == 0:
            raise vol.Invalid(f"slot {time_num}: week_set must select a weekday")
        if abs(raw["power"]) < MANUAL_POWER_MIN:
            raise vol.Invalid(
                f"slot {time_num}: power must be at least {MANUAL_POWER_MIN} W"
            )

        slots.append(
            MarstekManualSlot(
                time_num=time_num,
                start_time=start_time,
                end_time=end_time,
                week_set=raw["week_set"],
                power=raw["power"],
                enable=raw["enable"],
            )
        )

    counted = [slot for slot in slots if slot.time_num != MANUAL_SLOT_MAX]
    if len(counted) > MANUAL_MAX_RULES:
        raise vol.Invalid(
            f"a manual schedule holds at most {MANUAL_MAX_RULES} series; "
            f"slot {MANUAL_SLOT_MAX} is the spare and is not counted"
        )
    if not any(slot.enable for slot in counted):
        # The firmware disables every row when the device enters UPS; the
        # integration writes the active rows back on the next Manual switch,
        # so a table with no active series could never be restored.
        raise vol.Invalid("a manual schedule needs at least one enabled series")
    return tuple(sorted(slots, key=lambda slot: slot.time_num))
