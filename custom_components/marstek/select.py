"""Select platform for Marstek devices."""

from typing import override

from aiomarstek import (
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

# The power selects are a two-position choice: the documented 800 W baseline
# plus the model's highest tier. The tiers themselves come from the library's
# per-model power-version table (Venus A 1500, Venus D 2200, Venus E 2500).
POWER_BASELINE_W = 800


def _two_tier_options(device_type: str) -> list[str]:
    """Return the 800 W baseline and this model's highest power tier."""
    versions = power_versions_for(device_type)
    options = [str(POWER_BASELINE_W)]
    highest = str(max(versions))
    if highest not in options:
        options.append(highest)
    return options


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

    The control is a two-position choice: the documented 800 W baseline and the
    model's highest tier (1500 W for Venus A, 2200 W for Venus D, 2500 W for
    Venus E). Unknown models fall back to 800/2500 and let the device reject a
    figure it does not support. ``Sys.GetInfo`` reports the active version as a
    firmware code, which the client library maps to the watt figure for this
    entity.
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
        self._attr_options = _two_tier_options(coordinator.device_info.device_type)

    @property
    @override
    def current_option(self) -> str | None:
        """Return the version the device reports, or the one it just acknowledged."""
        data = self.coordinator.data
        version = None if data is None else data.power_version
        reported = None if version is None else str(version)
        # The acknowledged value leads before the option check: the reading can
        # be a figure the control does not offer (older firmware, or a model the
        # table omits), and the version just written must still show while that
        # reading is on its way.
        option = self.coordinator.display_value("power_version", reported)
        if option is None:
            return None
        option = str(option)
        # A version outside this model's documented set must read as unknown
        # rather than as an option the select cannot represent.
        if option not in self._attr_options:
            return None
        return option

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
    watt figure -- so the control mirrors the power-version choice: the 800 W
    baseline and the model's highest tier (1500 W for Venus A, 2200 W for Venus
    D, 2500 W for Venus E). A device cannot take a figure above its own rating
    and answers with status 426 instead of a ``set_result``, so the list never
    offers one. ``Sys.GetInfo`` reports the active cap as ``max_charge_power``,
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
        self._attr_options = _two_tier_options(coordinator.device_info.device_type)

    @property
    @override
    def current_option(self) -> str | None:
        """Return the cap the device reports, or the one it just acknowledged."""
        data = self.coordinator.data
        power = None if data is None else data.max_charge_power
        reported = None if power is None else str(power)
        # The acknowledged value leads before the option check: firmware stores
        # the cap verbatim, so the reading can sit between the two offered
        # figures (Venus A reports 900 W) and the cap just written must still
        # show while that reading is on its way.
        option = self.coordinator.display_value("max_charge_power", reported)
        if option is None:
            return None
        option = str(option)
        # A figure the control does not offer must read as unknown rather than
        # as an option the select cannot represent.
        if option not in self._attr_options:
            return None
        return option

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
