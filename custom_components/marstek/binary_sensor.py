"""Binary sensor platform for Marstek devices."""

import logging
from typing import Any, override

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.binary_sensor.const import BinarySensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator
from .entity import MarstekEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek binary sensor entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            MarstekChargePermissionBinarySensor(coordinator),
            MarstekDischargePermissionBinarySensor(coordinator),
            MarstekConnectedBinarySensor(coordinator),
            MarstekCtStateBinarySensor(coordinator),
        ]
    )


class MarstekPermissionBinarySensor(MarstekEntity, BinarySensorEntity):
    """Representation of a Marstek charge/discharge permission flag."""

    entity_description: BinarySensorEntityDescription

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True if the permission flag is set."""
        value = self.coordinator.data.get_value(self.entity_description.key)
        return None if value is None else bool(value)


class MarstekChargePermissionBinarySensor(MarstekPermissionBinarySensor):
    """Charging permission flag from Bat.GetStatus."""

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the charge-permission binary sensor."""
        super().__init__(
            coordinator,
            BinarySensorEntityDescription(
                key="charge_permission",
                translation_key="charge_permission",
                name="Charge permission",
                icon="mdi:battery-charging",
            ),
        )


class MarstekDischargePermissionBinarySensor(MarstekPermissionBinarySensor):
    """Discharge permission flag from Bat.GetStatus."""

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the discharge-permission binary sensor."""
        super().__init__(
            coordinator,
            BinarySensorEntityDescription(
                key="discharge_permission",
                translation_key="discharge_permission",
                name="Discharge permission",
                icon="mdi:battery-minus",
            ),
        )


class MarstekCtStateBinarySensor(MarstekEntity, BinarySensorEntity):
    """Whether the CT clamp is wired to the device.

    ``EM.GetStatus.ct_state`` is reported by the device itself, so this answers
    "is a CT attached?" independently of whether readings happen to be
    non-zero -- the panel shows it next to the CT power rows.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the CT state binary sensor."""
        super().__init__(
            coordinator,
            BinarySensorEntityDescription(
                key="ct_state",
                translation_key="ct_state",
                name="CT connected",
            ),
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True while the device reports an attached CT clamp."""
        value = self.coordinator.data.get_value("ct_state")
        return None if value is None else bool(value)


class MarstekConnectedBinarySensor(MarstekEntity, BinarySensorEntity):
    """Device connectivity derived from coordinator update success.

    The coordinator keeps the last reading for a couple of silent polls
    and only reports failure once the device has been silent long enough
    that the data is no longer trustworthy (``MAX_SILENT_POLLS``), so this
    sensor turns off roughly that many poll intervals after the device
    stopped answering. Hard transport errors (timeout/OSError/TypeError)
    have no such grace period and turn the sensor off on the first failed
    poll. ``available`` is overridden so the sensor can report "off" while
    the device's other entities are unavailable.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the connectivity binary sensor."""
        super().__init__(
            coordinator,
            BinarySensorEntityDescription(
                key="connected",
                translation_key="connected",
                name="Connected",
            ),
        )

    @property
    @override
    def available(self) -> bool:
        """Stay available so the sensor itself can report the disconnect."""
        return True

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True while the coordinator's last update succeeded."""
        return self.coordinator.last_update_success

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose firmware capabilities and the last outage diagnosis.

        The panel reads ``unsupported_methods`` to explain an absent feature
        (fault list, clock) instead of guessing from missing entities. That
        matters for entities an older install already registered: they stay in
        the registry, so their absence alone cannot tell a panel whether the
        firmware supports the feature.

        While the device is unavailable, ``connection_layer`` and
        ``connection_summary`` carry the coordinator's verdict, so the panel
        can say why it is offline instead of showing the same word for a
        device that is off, a host path fault and a reply-id mismatch.
        """
        attributes: dict[str, Any] = {
            "unsupported_methods": sorted(self.coordinator.unsupported_methods),
            "silent_polls": self.coordinator.silent_polls,
        }
        health = self.coordinator.connection_health
        if health is not None:
            attributes["connection_layer"] = health.get("layer")
            attributes["connection_summary"] = health.get("summary")
            attributes["connection_checked_at"] = health.get("checked_at")
        return attributes
