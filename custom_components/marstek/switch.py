"""Switch platform for Marstek devices."""

from typing import Any, Final, override

from aiomarstek import MarstekSetError
from homeassistant.components.switch import (
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator
from .entity import MarstekEntity

# The firmware stores the Ble.Adv value as given and Sys.GetInfo reports it
# back as ``ble_adv_en``, so both ends of the lock share one value. Field
# testing puts the lock on 0 and advertising on 1: sending 0 stops the
# broadcast, and the readback reports 0 while the device is locked. The local
# API's Ble.Adv parameter table says the opposite ("0: enable; 1: disable"),
# which is the odd line out; if a device ever locks on 1, flip this constant
# and both ends of the control move together.
BLE_LOCKED_VALUE: Final = False


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek switch entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [MarstekBluetoothSwitch(coordinator), MarstekLedSwitch(coordinator)]
    )


class MarstekSwitch(MarstekEntity, SwitchEntity):
    """Representation of a Marstek switch entity."""

    entity_description: SwitchEntityDescription


class MarstekBluetoothSwitch(MarstekSwitch):
    """Bluetooth lock switch.

    On locks Bluetooth, which stops advertising; off unlocks it and resumes
    advertising. The position is the flag the device reports through
    ``Sys.GetInfo``, so a change made in the Marstek app shows up here too.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the Bluetooth switch."""
        super().__init__(
            coordinator,
            SwitchEntityDescription(
                key="bluetooth_advertising",
                translation_key="bluetooth_advertising",
                name="Bluetooth lock",
                icon="mdi:bluetooth",
            ),
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True when the device reports Bluetooth as locked."""
        coordinator = self.coordinator
        value = coordinator.data.get_value(self.entity_description.key)
        if value is None:
            return None
        locked = bool(value) == BLE_LOCKED_VALUE
        # A lock the device acknowledged leads the reading until it reports back.
        return bool(coordinator.display_value("bluetooth", locked))

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Lock Bluetooth, stopping advertising."""
        await self._set_lock(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Unlock Bluetooth, resuming advertising."""
        await self._set_lock(False)

    async def _set_lock(self, locked: bool) -> None:
        coordinator = self.coordinator
        try:
            await coordinator.async_write(
                "bluetooth",
                lambda: coordinator.udp_client.set_bluetooth_advertising(
                    coordinator.device_ip,
                    BLE_LOCKED_VALUE if locked else not BLE_LOCKED_VALUE,
                    port=coordinator.device_port,
                ),
                expect=locked,
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Toggling the Bluetooth lock failed: {err.reason}"
            ) from err


class MarstekLedSwitch(MarstekSwitch):
    """Front-panel LED switch.

    The position is ``led_state`` from ``Sys.GetInfo``, so the switch follows
    the device instead of only remembering the last write.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the LED switch."""
        super().__init__(
            coordinator,
            SwitchEntityDescription(
                key="led",
                translation_key="led",
                name="Front-panel LED",
                icon="mdi:led-on",
            ),
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return True when the device reports the LED as on."""
        coordinator = self.coordinator
        value = coordinator.data.get_value(self.entity_description.key)
        if value is None:
            return None
        # A state the device acknowledged leads the reading until it reports back.
        return bool(coordinator.display_value("led", bool(value)))

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the LED on."""
        await self._set_led(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the LED off."""
        await self._set_led(False)

    async def _set_led(self, on: bool) -> None:
        coordinator = self.coordinator
        try:
            await coordinator.async_write(
                "led",
                lambda: coordinator.udp_client.set_led(
                    coordinator.device_ip, on, port=coordinator.device_port
                ),
                expect=on,
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Toggling the front-panel LED failed: {err.reason}"
            ) from err
