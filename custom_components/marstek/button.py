"""Button platform for Marstek devices."""

from typing import Final, override

from aiomarstek import MarstekMethodNotSupported, MarstekSetError, MarstekTimeError
from homeassistant.components.button import (
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.components.button.const import ButtonDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator
from .entity import MarstekEntity

# Sys.Reboot target: "ems" is the controller the local API talks to, i.e. what a
# user means by restarting the device. The inverter and BMS can be restarted on
# their own (targets "inv" and "bms"), but leaving them out keeps the control to
# the one action the panel offers.
REBOOT_TARGET: Final = "ems"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek button entities."""
    coordinator = entry.runtime_data
    entities: list[ButtonEntity] = [MarstekRestartButton(coordinator)]
    # A firmware without Time.Set cannot be synced, so the button would only
    # ever raise. `None` means the first read has not answered yet; keep the
    # button in that case, pressing it retries the command.
    if coordinator.time_method_supported is not False:
        entities.append(MarstekSyncTimeButton(coordinator))
    async_add_entities(entities)


class MarstekRestartButton(MarstekEntity, ButtonEntity):
    """Restart the device with Sys.Reboot.

    The reply is not trusted as proof either way: a subsystem that is going down
    usually drops it, so the library treats a silent device as "command sent"
    and only raises on socket/send failures.
    """

    entity_description: ButtonEntityDescription

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the restart button."""
        super().__init__(
            coordinator,
            ButtonEntityDescription(
                key="restart",
                translation_key="restart",
                name="Restart",
                device_class=ButtonDeviceClass.RESTART,
            ),
        )

    @override
    async def async_press(self) -> None:
        """Send Sys.Reboot to the EMS controller."""
        coordinator = self.coordinator
        try:
            wrote = await coordinator.async_write(
                "restart",
                lambda: coordinator.udp_client.reboot(
                    coordinator.device_ip,
                    target=REBOOT_TARGET,
                    port=coordinator.device_port,
                ),
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Restarting the device failed: {err.reason}"
            ) from err
        if wrote:
            # The user restarted because the unit may have been upgraded; this
            # is the follow-up step of the write. The next successful poll
            # re-asks the optional methods, then the entry reloads once so
            # entities the old firmware lacked appear.
            coordinator.async_note_restart()


class MarstekSyncTimeButton(MarstekEntity, ButtonEntity):
    """Write Home Assistant local time to the device clock with Time.Set.

    The manual counterpart to the opt-in automatic sync: it always writes,
    including an offset that looks like a time-zone difference, because the
    user asked for it explicitly.
    """

    entity_description: ButtonEntityDescription

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the clock sync button."""
        super().__init__(
            coordinator,
            ButtonEntityDescription(
                key="sync_time",
                translation_key="sync_time",
                icon="mdi:clock-check",
                entity_category=EntityCategory.CONFIG,
            ),
        )

    @override
    async def async_press(self) -> None:
        """Set the device clock to Home Assistant local time."""
        try:
            await self.coordinator.async_sync_device_time()
        except MarstekMethodNotSupported as err:
            raise HomeAssistantError(
                "This device firmware does not support setting the clock "
                "(Time.Set), so it cannot be synced from Home Assistant."
            ) from err
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Setting the device clock failed: {err.reason}"
            ) from err
        except (TimeoutError, OSError, MarstekTimeError) as err:
            raise HomeAssistantError(
                "The device did not answer the clock request."
            ) from err
