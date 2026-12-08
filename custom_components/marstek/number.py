"""Number platform for Marstek devices."""

from typing import override

from aiomarstek import MarstekSetError
from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOD_MAX, DOD_MIN
from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator
from .entity import MarstekEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek number entities."""
    coordinator = entry.runtime_data
    async_add_entities([MarstekDODNumber(coordinator)])


class MarstekNumber(MarstekEntity, NumberEntity):
    """Representation of a Marstek number entity."""

    entity_description: NumberEntityDescription


class MarstekDODNumber(MarstekNumber):
    """Discharge depth (DOD) configuration entity.

    ``Sys.GetInfo`` reports the depth the device holds, so the slider shows a
    reading rather than a remembered write; a value set in the Marstek app
    moves it too. The poll runs the sys-info group on its own interval, and a
    write forces the next poll to include it (see the coordinator), so the
    slider catches up right after a change.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the DOD number entity."""
        super().__init__(
            coordinator,
            NumberEntityDescription(
                key="dod",
                translation_key="dod",
                name="Discharge depth (DOD)",
                native_min_value=DOD_MIN,
                native_max_value=DOD_MAX,
                native_step=1,
                mode=NumberMode.SLIDER,
            ),
        )
        # The unit lives on the entity so the card renders "50 %" even when the
        # number platform stops falling back to the description for it.
        self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    @override
    def native_value(self) -> float | None:
        """Return the depth the device reports, or the one it just acknowledged.

        The acknowledged depth leads the reading until the readback agrees; see
        ``MarstekDataUpdateCoordinator.display_value``.
        """
        coordinator = self.coordinator
        value = coordinator.data.get_value(self.entity_description.key)
        # ``display_value`` also answers while the device has not reported the
        # depth yet, so an acknowledged write moves the slider even before the
        # first readback: pass the missing reading through as ``None``.
        reported = None if value is None else float(value)
        shown = coordinator.display_value(self.entity_description.key, reported)
        # The depth is a whole percentage, so hand HA an int and the state reads
        # "70" rather than "70.0" in the card and in automations.
        return None if shown is None else round(shown)

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Set the discharge depth on the device."""
        depth = int(value)
        coordinator = self.coordinator
        try:
            await coordinator.async_write(
                "dod",
                lambda: coordinator.udp_client.set_dod(
                    coordinator.device_ip, depth, port=coordinator.device_port
                ),
                expect=float(depth),
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Setting the discharge depth failed: {err.reason}"
            ) from err
