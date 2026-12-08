"""Select platform for Marstek devices."""

from typing import override

from aiomarstek import (
    MAX_CHARGE_POWER_OPTIONS,
    MODE_MANUAL,
    MarstekModeConfig,
    MarstekSetError,
    power_versions_for,
)
from homeassistant.components.select import (
    SelectEntity,
    SelectEntityDescription,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SELECTABLE_MODE_OPTIONS
from .coordinator import MarstekConfigEntry, MarstekDataUpdateCoordinator
from .entity import MarstekEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MarstekConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Marstek select entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            MarstekModeSelect(coordinator),
            MarstekPowerVersionSelect(coordinator),
            MarstekMaxChargePowerSelect(coordinator),
        ]
    )


class MarstekSelect(MarstekEntity, SelectEntity):
    """Representation of a Marstek select entity."""

    entity_description: SelectEntityDescription


class MarstekModeSelect(MarstekSelect):
    """Device operating mode selector.

    Auto, Manual and UPS are selectable. UPS is a work mode of its own: the
    select writes it straight to the device instead of exposing a separate
    switch. AI and Passive are configured in the Marstek app; the device-mode
    sensor reports every mode.

    Selecting Manual sends the mode on its own: the device keeps whatever time
    slots it already holds, and the panel writes a new schedule through the
    ``set_manual_schedule`` service instead of re-sending one here.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the mode select entity."""
        super().__init__(
            coordinator,
            SelectEntityDescription(
                key="device_mode_select",
                translation_key="device_mode",
                name="Operating mode",
                options=list(SELECTABLE_MODE_OPTIONS),
            ),
        )
        # The config entry refreshes the coordinator before the platforms are
        # set up, and subscribing to it does not replay that result, so seed
        # the option from the data already in hand; otherwise the select shows
        # unknown until the next poll.
        self._sync_with_device()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Sync the select with the device's real mode after each poll."""
        self._sync_with_device()
        super()._handle_coordinator_update()

    def _sync_with_device(self) -> None:
        """Take the mode the device reports, or unknown if it has none."""
        data = self.coordinator.data
        mode = data.device_mode if data is not None else None
        # A mode the device acknowledged but has not reported back yet leads the
        # reading, so the select moves as soon as the command lands.
        self._attr_current_option = self.coordinator.display_value("device_mode", mode)

    async def _async_write_mode(self, mode: str) -> None:
        """Ask the device to switch to a mode.

        Manual is sent without a schedule: ES.SetMode takes the mode alone and
        leaves the device's own time slots untouched. Auto, UPS and the rest go
        through a full mode config; UPS carries ``ups_cfg`` with enable=1.
        """
        coordinator = self.coordinator
        if mode == MODE_MANUAL:
            await coordinator.udp_client.set_manual_mode(
                coordinator.device_ip,
                port=coordinator.device_port,
            )
            return
        await coordinator.udp_client.set_device_mode(
            coordinator.device_ip,
            MarstekModeConfig(mode=mode),
            port=coordinator.device_port,
        )

    @override
    async def async_select_option(self, option: str) -> None:
        """Set the operating mode on the device."""
        mode = option.lower()
        self._attr_current_option = option
        self.async_write_ha_state()
        coordinator = self.coordinator
        try:
            # ``expect`` keeps the option bounded: if the device acknowledges the
            # command and then keeps its old mode, the pending value expires and
            # the next poll shows what the device actually reports.
            await coordinator.async_write(
                "device_mode",
                lambda: self._async_write_mode(mode),
                expect=option,
            )
        except MarstekSetError as err:
            # The device rejected the command, so the optimistically shown
            # option is wrong: go back to what the device actually reports
            # (never to a cached "previous" value, which may be stale too).
            self._sync_with_device()
            self.async_write_ha_state()
            raise HomeAssistantError(
                f"Setting the operating mode failed: {err.reason}"
            ) from err
        except BaseException:
            # A cancelled write never reaches the device, so the mode it shows
            # is one the device did not adopt. Snap back to the reported mode
            # instead of leaving the unadopted option on screen until the next
            # poll -- and only for this entity: the write is not ours to undo.
            self._sync_with_device()
            self.async_write_ha_state()
            raise


class MarstekPowerVersionSelect(MarstekSelect):
    """Charge/discharge power version selector.

    The documented power versions differ per model (1200/1500 W for Venus A,
    2200 W for Venus D, 2500 W for Venus E), so the options are narrowed to
    this device's type; unknown models fall back to the full set and let the
    device reject a value it does not support. ``Sys.GetInfo`` reports the
    active version as a firmware code, which the client library maps to the
    watt figure for this entity.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the power version select entity."""
        super().__init__(
            coordinator,
            SelectEntityDescription(
                key="power_version",
                translation_key="power_version",
                name="Maximum Grid power",
                options=[],
            ),
        )
        self._attr_options = [
            str(v) for v in power_versions_for(coordinator.device_info.device_type)
        ]

    @property
    @override
    def current_option(self) -> str | None:
        """Return the version the device reports, or the one it just acknowledged."""
        data = self.coordinator.data
        version = None if data is None else data.power_version
        if version is None:
            return None
        option = str(version)
        # A version outside this model's documented set (older firmware, or a
        # model the table omits) must read as unknown rather than as an option
        # the select cannot represent.
        if option not in self._attr_options:
            return None
        return str(self.coordinator.display_value("power_version", option))

    @override
    async def async_select_option(self, option: str) -> None:
        """Set the power version on the device."""
        coordinator = self.coordinator
        try:
            await coordinator.async_write(
                "power_version",
                lambda: coordinator.udp_client.set_power_version(
                    coordinator.device_ip,
                    int(option),
                    port=coordinator.device_port,
                ),
                expect=option,
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Setting the power version failed: {err.reason}"
            ) from err


class MarstekMaxChargePowerSelect(MarstekSelect):
    """Maximum battery charge power selector.

    The local API defines no option set for ``Set.MaxChargePower`` -- only the
    watt figure -- so the control offers the two figures the Marstek app uses,
    800 W and 2500 W, for every model; a device that cannot take 2500 W rejects
    the write. ``Sys.GetInfo`` reports the active cap as ``max_charge_power``,
    so the control shows a reading rather than a remembered write; a cap
    outside the offered list (or one the firmware omits) reads as unknown.
    """

    def __init__(self, coordinator: MarstekDataUpdateCoordinator) -> None:
        """Initialize the maximum charge power select entity."""
        super().__init__(
            coordinator,
            SelectEntityDescription(
                key="max_charge_power",
                translation_key="max_charge_power",
                name="Maximum charge power",
                options=[],
            ),
        )
        self._attr_options = [str(v) for v in MAX_CHARGE_POWER_OPTIONS]

    @property
    @override
    def current_option(self) -> str | None:
        """Return the cap the device reports, or the one it just acknowledged."""
        data = self.coordinator.data
        power = None if data is None else data.max_charge_power
        if power is None:
            return None
        option = str(power)
        # A figure the control does not offer must read as unknown rather than
        # as an option the select cannot represent.
        if option not in self._attr_options:
            return None
        return str(self.coordinator.display_value("max_charge_power", option))

    @override
    async def async_select_option(self, option: str) -> None:
        """Set the maximum charge power on the device."""
        coordinator = self.coordinator
        try:
            await coordinator.async_write(
                "max_charge_power",
                lambda: coordinator.udp_client.set_max_charge_power(
                    coordinator.device_ip,
                    int(option),
                    port=coordinator.device_port,
                ),
                expect=option,
            )
        except MarstekSetError as err:
            raise HomeAssistantError(
                f"Setting the maximum charge power failed: {err.reason}"
            ) from err
