"""Sensor platform for Marstek devices."""

import logging
from dataclasses import dataclass
from typing import Any, override

from aiomarstek import (
    CMD_ERR_GET,
    CMD_TIME_GET,
    ERR_FLAGS,
    PV_DEVICE_TYPES,
    decode_flags,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import (
    BATTERY_STATUS_OPTIONS,
    BLE_STATE_OPTIONS,
    DEVICE_MODE_OPTIONS,
    PV_STATE_OPTIONS,
)
from .coordinator import MarstekConfigEntry
from .entity import MarstekEntity

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class MarstekSensorEntityDescription(SensorEntityDescription):
    """Describe a Marstek sensor entity."""

    requires_pv: bool = False
    # Local API methods this sensor is useless without. A method the firmware
    # answered with "method not found" keeps the entity from being created;
    # an unknown or silent method does not (see coordinator.unsupported_methods).
    requires: tuple[str, ...] = ()


def _pv_input_sensor_descriptions() -> tuple[MarstekSensorEntityDescription, ...]:
    """Build sensors for each of the device's four PV inputs."""
    descriptions: list[MarstekSensorEntityDescription] = []
    for pv_input in range(1, 5):
        for metric, device_class, unit in (
            (
                "power",
                SensorDeviceClass.POWER,
                UnitOfPower.WATT,
            ),
            (
                "voltage",
                SensorDeviceClass.VOLTAGE,
                UnitOfElectricPotential.VOLT,
            ),
            (
                "current",
                SensorDeviceClass.CURRENT,
                UnitOfElectricCurrent.AMPERE,
            ),
            (
                "state",
                SensorDeviceClass.ENUM,
                None,
            ),
        ):
            key = f"pv{pv_input}_{metric}"
            descriptions.append(
                MarstekSensorEntityDescription(
                    key=key,
                    translation_key=f"pv_{metric}",
                    translation_placeholders={"input": str(pv_input)},
                    device_class=device_class,
                    native_unit_of_measurement=unit,
                    state_class=(
                        SensorStateClass.MEASUREMENT if metric != "state" else None
                    ),
                    options=list(PV_STATE_OPTIONS) if metric == "state" else None,
                    requires_pv=True,
                )
            )
    return tuple(descriptions)


SENSOR_DESCRIPTIONS: tuple[MarstekSensorEntityDescription, ...] = (
    MarstekSensorEntityDescription(
        key="battery_soc",
        translation_key="battery_soc",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="battery_power",
        translation_key="battery_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="bat_power",
        translation_key="bat_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="battery_temperature",
        translation_key="battery_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="battery_remaining_capacity",
        translation_key="battery_remaining_capacity",
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="battery_rated_capacity",
        translation_key="battery_rated_capacity",
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        entity_registry_enabled_default=False,
    ),
    MarstekSensorEntityDescription(
        key="device_mode",
        translation_key="device_mode",
        device_class=SensorDeviceClass.ENUM,
        options=list(DEVICE_MODE_OPTIONS),
    ),
    MarstekSensorEntityDescription(
        key="battery_status",
        translation_key="battery_status",
        device_class=SensorDeviceClass.ENUM,
        options=list(BATTERY_STATUS_OPTIONS),
    ),
    MarstekSensorEntityDescription(
        key="ble_state",
        translation_key="ble_state",
        device_class=SensorDeviceClass.ENUM,
        options=list(BLE_STATE_OPTIONS),
    ),
    MarstekSensorEntityDescription(
        key="ongrid_power",
        translation_key="ongrid_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="offgrid_power",
        translation_key="offgrid_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="pv_power",
        translation_key="pv_total_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        requires_pv=True,
    ),
    MarstekSensorEntityDescription(
        key="total_pv_energy",
        translation_key="total_pv_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        requires_pv=True,
    ),
    MarstekSensorEntityDescription(
        key="total_grid_output_energy",
        translation_key="total_grid_output_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="total_grid_input_energy",
        translation_key="total_grid_input_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="total_load_energy",
        translation_key="total_load_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="a_power",
        translation_key="phase_a_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="b_power",
        translation_key="phase_b_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="c_power",
        translation_key="phase_c_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    MarstekSensorEntityDescription(
        key="total_power",
        translation_key="total_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    # CT energy counters from EM.GetStatus (0.1 Wh in the reply, normalized to
    # Wh by FIELD_UNITS). They only grow, like the other lifetime totals.
    MarstekSensorEntityDescription(
        key="ct_input_energy",
        translation_key="ct_input_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="ct_output_energy",
        translation_key="ct_output_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    # Energy.GetData: the battery's own charge / discharge counters, sent in
    # 0.01 kWh steps and normalized to Wh by FIELD_UNITS. These are the device's
    # accounting of its energy, so nothing has to be integrated from power
    # samples. The day pair resets at midnight and the month pair at rollover,
    # which is exactly what TOTAL_INCREASING describes: a drop starts a new
    # period instead of being read as a meter reset.
    MarstekSensorEntityDescription(
        key="energy_day_charge",
        translation_key="energy_day_charge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="energy_day_discharge",
        translation_key="energy_day_discharge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="energy_month_charge",
        translation_key="energy_month_charge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="energy_month_discharge",
        translation_key="energy_month_discharge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="energy_total_charge",
        translation_key="energy_total_charge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="energy_total_discharge",
        translation_key="energy_total_discharge",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    MarstekSensorEntityDescription(
        key="wifi_rssi",
        translation_key="wifi_rssi",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="wifi_ssid",
        translation_key="wifi_ssid",
        icon="mdi:wifi",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="wifi_ip",
        translation_key="wifi_ip",
        icon="mdi:ip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Time.Get: device clock minus Home Assistant local time. Positive means
    # the device is ahead. Enabled by default because the panel's Device Time
    # row reads it; the row and the opt-in sync do not depend on the sensor
    # being visible outside the panel.
    MarstekSensorEntityDescription(
        key="device_time_offset",
        translation_key="device_time_offset",
        icon="mdi:clock-check-outline",
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        requires=(CMD_TIME_GET,),
    ),
    # Sys.GetInfo reports four firmware versions plus the power-version code.
    # They are diagnostics (nothing to act on), but the panel's Firmware card
    # lists them, so they stay enabled.
    MarstekSensorEntityDescription(
        key="ems_version",
        translation_key="ems_version",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="bms_version",
        translation_key="bms_version",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="inverter_version",
        translation_key="inverter_version",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    MarstekSensorEntityDescription(
        key="boot_version",
        translation_key="boot_version",
        icon="mdi:chip",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    # Err.Get bitmasks, one per subsystem. The firmware sends them as hex
    # strings ("0x800"); the library parses them to integers, so the entity
    # value is decimal and the panel formats it back to 0x800 for display.
    # 0 means "no flag raised" for that subsystem; a firmware without Err.Get
    # never reports any of them, so the sensors are not created at all.
    MarstekSensorEntityDescription(
        key="ems_error",
        translation_key="ems_error",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        requires=(CMD_ERR_GET,),
    ),
    MarstekSensorEntityDescription(
        key="bms_error",
        translation_key="bms_error",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        requires=(CMD_ERR_GET,),
    ),
    MarstekSensorEntityDescription(
        key="inv_error",
        translation_key="inv_error",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        requires=(CMD_ERR_GET,),
    ),
    MarstekSensorEntityDescription(
        key="mppt_error",
        translation_key="mppt_error",
        icon="mdi:alert-circle-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        requires_pv=True,
        requires=(CMD_ERR_GET,),
    ),
    *_pv_input_sensor_descriptions(),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek sensors based on a config entry."""
    coordinator = config_entry.runtime_data
    device_ip = coordinator.device_ip
    _LOGGER.debug("Setting up Marstek sensors: %s", device_ip)

    has_pv = coordinator.device_info.device_type in PV_DEVICE_TYPES
    unsupported = coordinator.unsupported_methods
    sensors: list[SensorEntity] = [
        MarstekSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
        if (has_pv or not description.requires_pv)
        and not unsupported.intersection(description.requires)
    ]

    _LOGGER.debug("Device %s sensors set up, total %d", device_ip, len(sensors))
    async_add_entities(sensors)


class MarstekSensor(MarstekEntity, SensorEntity):
    """Representation of a Marstek sensor."""

    entity_description: MarstekSensorEntityDescription

    @property
    @override
    def native_value(self) -> StateType | None:
        """Return the state of the sensor."""
        key = self.entity_description.key
        # ``device_time_offset`` is not part of the polled status: it comes
        # from the coordinator's own Time.Get read.
        if key == "device_time_offset":
            return self.coordinator.device_time_offset
        if key == "bat_power" and not hasattr(self.coordinator.data, key):
            return None
        value = self.coordinator.data.get_value(key)
        # The mode sensor, not the select, is what the panel and automations
        # read for the work mode. A switch is acknowledged well before the unit
        # reports the new mode (a couple of seconds against ~30 s), so it has
        # to lead with the acknowledged value the way every control does;
        # otherwise the mode reads as the old one for the whole transition.
        if key == "device_mode":
            mode = self.coordinator.display_value("device_mode", value)
            # display_value() is shared with the slots schedule, so keep the
            # number/str readings and drop anything a sensor state cannot hold.
            return mode if isinstance(mode, (str, int, float)) else None
        return value

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose the Manual schedule and the readable fault flags.

        The mode sensor carries ``manual_slots`` so the panel can prefill its
        time table from the device's own readback (or the persisted copy).
        Only the fault-code sensors and the mode sensor produce attributes;
        every other sensor keeps the default empty set.
        """
        key = self.entity_description.key
        if key == "device_mode":
            return self.coordinator.manual_schedule_attributes()
        if key == "device_time_offset":
            return self.coordinator.device_time_attributes()
        if key not in ERR_FLAGS:
            return None
        # A firmware that answers the fault code as a string would make
        # decode_flags compare str <= int; only an int carries bit flags.
        code = self.coordinator.data.get_value(key)
        return {"flags": decode_flags(key, code if isinstance(code, int) else None)}
