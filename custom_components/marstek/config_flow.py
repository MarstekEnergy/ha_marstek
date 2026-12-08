"""Config flow for Marstek integration."""

from __future__ import annotations

import asyncio
import errno
import logging
from typing import override

import voluptuous as vol
from aiomarstek import (
    DEFAULT_UDP_PORT,
    SUPPORTED_DEVICE_TYPES,
    MarstekDeviceInfo,
    normalize_ip_address,
)
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_DEVICE, CONF_HOST, CONF_MAC, CONF_PORT
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
)

from .const import (
    CONF_BLE_MAC,
    CONF_DEVICE_TYPE,
    CONF_VERSION,
    CONF_WIFI_MAC,
    CONF_WIFI_NAME,
    DOMAIN,
)
from .coordinator import MARSTEK_UDP_CLIENT
from .helpers import async_create_udp_client, async_get_device_info

_LOGGER = logging.getLogger(__name__)

# Home Assistant renders config-flow errors from static translation keys, so a
# single "cannot connect" key cannot say whether the device stayed silent, the
# network request failed, or something else answered. Each failure mode gets
# its own key with an actionable hint; the exception itself is logged at
# warning level, where a user can actually see it.
ERROR_TIMEOUT = "timeout"
ERROR_NETWORK = "network_error"
ERROR_INVALID_RESPONSE = "invalid_response"
ERROR_PORT_IN_USE = "port_in_use"
ERROR_CANNOT_CONNECT = "cannot_connect"

# The local API documents 49152-65535 as the recommended custom port range;
# 30000 is the device default. The field is optional and defaults to 30000.
_MANUAL_PORT_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=1,
        max=65535,
        step=1,
        mode=NumberSelectorMode.BOX,
        unit_of_measurement="port",
    )
)


def _is_port_in_use(err: Exception) -> bool:
    """True when a socket bind failed because another process owns the port."""
    return isinstance(err, OSError) and err.errno == errno.EADDRINUSE


def _connection_error_key(err: Exception) -> str:
    """Return the config-flow error key that explains a probe failure."""
    if _is_port_in_use(err):
        return ERROR_PORT_IN_USE
    if isinstance(err, TimeoutError):
        return ERROR_TIMEOUT
    if isinstance(err, OSError):
        return ERROR_NETWORK
    if isinstance(err, TypeError):
        return ERROR_INVALID_RESPONSE
    return ERROR_CANNOT_CONNECT


def _manual_schema(user_input: dict[str, object] | None) -> vol.Schema:
    """Build the manual form, preserving input from a failed attempt.

    A failed submit used to render an empty form again, so the user could not
    see (or correct) the address that had just failed. The host and port are
    therefore passed back as schema defaults.
    """
    host = (
        normalize_ip_address(str(user_input.get(CONF_HOST, ""))) if user_input else ""
    )
    raw_port = user_input.get(CONF_PORT) if user_input else None
    port = (
        int(raw_port)
        if isinstance(raw_port, (int, float)) and 1 <= int(raw_port) <= 65535
        else DEFAULT_UDP_PORT
    )
    host_field = (
        vol.Required(CONF_HOST, default=host) if host else vol.Required(CONF_HOST)
    )
    return vol.Schema(
        {
            host_field: TextSelector(),
            vol.Optional(CONF_PORT, default=port): _MANUAL_PORT_SELECTOR,
        }
    )


class MarstekConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Marstek."""

    discovered_device_options: dict[str, MarstekDeviceInfo]

    def __init__(self) -> None:
        """Initialize the Marstek config flow."""
        self.discovery_task: asyncio.Task[None] | None = None
        self.discovered_devices: list[MarstekDeviceInfo] = []
        self.discovery_error: str | None = None

    @override
    async def async_step_user(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["discover", "manual"],
        )

    async def async_step_discover(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Handle broadcast device discovery."""
        if self.discovery_task is None:
            self.discovery_task = self.hass.async_create_task(self._async_discover())

        if self.discovery_task.done():
            task = self.discovery_task
            self.discovery_task = None
            try:
                task.result()
            except Exception:  # a flow must show an error, not crash
                _LOGGER.exception("Device discovery failed unexpectedly")
                self.discovery_error = "discovery_failed"
            return self.async_show_progress_done(next_step_id="discovery_done")

        return self.async_show_progress(
            step_id="discover",
            progress_action="discover",
            progress_task=self.discovery_task,
        )

    async def async_step_discovery_done(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Show the discovery results and handle device selection."""
        if user_input and CONF_DEVICE in user_input:
            return await self._async_step_discover_selected_device(user_input)

        # Submitting an empty form on an errored discovery result retries it.
        if user_input == {} and self.discovery_error is not None:
            self.discovery_task = None
            self.discovered_devices = []
            self.discovery_error = None
            return await self.async_step_discover()

        data_schema = (
            self._async_build_discovery_schema(self.discovered_devices)
            if self.discovered_devices
            else vol.Schema({})
        )
        errors = {"base": self.discovery_error} if self.discovery_error else {}

        return self.async_show_form(
            step_id="discovery_done",
            data_schema=data_schema,  # type: ignore[arg-type]
            errors=errors,
        )

    async def _async_step_discover_selected_device(
        self, user_input: dict[str, object]
    ) -> ConfigFlowResult:
        """Handle a selected discovered device."""
        errors: dict[str, str] = {}
        host = normalize_ip_address(
            self.discovered_device_options[str(user_input[CONF_DEVICE])].ip
        )
        # Discovery always uses the default port; a custom port is only
        # available through manual setup.
        port = DEFAULT_UDP_PORT

        try:
            device = await self._async_get_device_from_host(host, port)
        except (TimeoutError, OSError, TypeError) as err:
            errors["base"] = _connection_error_key(err)
            _LOGGER.warning(
                "Could not query the selected Marstek device at %s:%s: %s: %s",
                host,
                port,
                type(err).__name__,
                err,
                exc_info=True,
            )
        except Exception:  # report it, never crash the form
            errors["base"] = ERROR_CANNOT_CONNECT
            _LOGGER.exception(
                "Unexpected failure while querying the Marstek device at %s:%s",
                host,
                port,
            )
        else:
            return await self._async_create_entry_from_device(device, port)

        return self.async_show_form(
            step_id="discovery_done",
            data_schema=self._async_build_discovery_schema(self.discovered_devices),  # type: ignore[arg-type]
            errors=errors,
        )

    async def _async_discover(self) -> None:
        """Discover supported Marstek devices."""
        self.discovered_devices = []
        self.discovery_error = None
        _LOGGER.debug("Starting device discovery")
        udp_client = self.hass.data.get(MARSTEK_UDP_CLIENT)
        own_client = False
        if udp_client is None:
            try:
                udp_client = await async_create_udp_client(self.hass)
            except Exception as err:  # reported in the flow, never crash it
                _LOGGER.warning(
                    "Could not create the UDP client for discovery: %s: %s",
                    type(err).__name__,
                    err,
                    exc_info=True,
                )
                self.discovery_error = (
                    ERROR_PORT_IN_USE if _is_port_in_use(err) else "discovery_failed"
                )
                return
            own_client = True

        try:
            # Always re-broadcast: the client caches results (including an
            # empty list) for 30s, so a retry that hit the cache would not
            # actually search the network again.
            discovered_devices = await udp_client.discover_devices(use_cache=False)
        except Exception as err:  # reported in the flow, never crash it
            _LOGGER.warning(
                "Device discovery failed: %s: %s",
                type(err).__name__,
                err,
                exc_info=True,
            )
            self.discovery_error = (
                ERROR_PORT_IN_USE if _is_port_in_use(err) else "discovery_failed"
            )
            return
        finally:
            if own_client:
                await udp_client.async_cleanup()

        if not discovered_devices:
            self.discovery_error = "no_devices_found"
            return

        self.discovered_devices = [
            device
            for device in discovered_devices
            if device.device_type in SUPPORTED_DEVICE_TYPES
        ]
        if not self.discovered_devices:
            self.discovery_error = "unsupported_device"
            return

        _LOGGER.debug(
            "Discovered %d supported devices out of %d total",
            len(self.discovered_devices),
            len(discovered_devices),
        )

    def _async_build_discovery_schema(
        self, supported_devices: list[MarstekDeviceInfo]
    ) -> vol.Schema:
        """Build the discovery form schema from supported devices."""
        self.discovered_device_options = {}

        device_options: list[SelectOptionDict] = []
        for index, device in enumerate(supported_devices):
            device_ip = normalize_ip_address(device.ip) if device.ip else "Unknown IP"
            device_label = (
                f"{device.device_type} v{device.version} "
                f"({device.wifi_name or 'No WiFi'}) - {device_ip}"
            )
            if any(option["label"] == device_label for option in device_options):
                device_label = f"{device_label} #{index + 1}"

            device_key = str(index)
            self.discovered_device_options[device_key] = device
            device_options.append(
                SelectOptionDict(value=device_key, label=device_label)
            )

        return vol.Schema(
            {
                vol.Required(CONF_DEVICE): SelectSelector(
                    SelectSelectorConfig(options=device_options)
                )
            }
        )

    async def async_step_manual(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Handle manual device setup."""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = normalize_ip_address(str(user_input[CONF_HOST]))
            raw_port = user_input.get(CONF_PORT, DEFAULT_UDP_PORT)
            port = (
                int(raw_port)
                if isinstance(raw_port, (int, float))
                else DEFAULT_UDP_PORT
            )
            self._async_abort_entries_match({CONF_HOST: host})

            try:
                device = await self._async_get_device_from_host(host, port)
            except (TimeoutError, OSError, TypeError) as err:
                errors["base"] = _connection_error_key(err)
                _LOGGER.warning(
                    "Could not reach a Marstek device at %s:%s: %s: %s",
                    host,
                    port,
                    type(err).__name__,
                    err,
                    exc_info=True,
                )
            except Exception:  # report it, never crash the form
                errors["base"] = ERROR_CANNOT_CONNECT
                _LOGGER.exception(
                    "Unexpected failure while querying the Marstek device at %s:%s",
                    host,
                    port,
                )
            else:
                if device.device_type not in SUPPORTED_DEVICE_TYPES:
                    errors["base"] = "unsupported_device"
                else:
                    return await self._async_create_entry_from_device(device, port)

        return self.async_show_form(
            step_id="manual",
            data_schema=_manual_schema(user_input),  # type: ignore[arg-type]
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Point an existing entry at the device's current address.

        The entry stores the address the device reported when it was added.
        Switching between Ethernet and Wi-Fi changes the DHCP lease, and the
        old address then silently keeps timing out. This step probes the new
        address and updates the same entry, so entity ids and history survive.
        """
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = normalize_ip_address(str(user_input[CONF_HOST]))
            raw_port = user_input.get(
                CONF_PORT, entry.data.get(CONF_PORT, DEFAULT_UDP_PORT)
            )
            port = (
                int(raw_port)
                if isinstance(raw_port, (int, float))
                else DEFAULT_UDP_PORT
            )

            try:
                device = await self._async_get_device_from_host(host, port)
            except (TimeoutError, OSError, TypeError) as err:
                errors["base"] = _connection_error_key(err)
                _LOGGER.warning(
                    "Could not reach a Marstek device at %s:%s: %s: %s",
                    host,
                    port,
                    type(err).__name__,
                    err,
                    exc_info=True,
                )
            except Exception:  # report it, never crash the form
                errors["base"] = ERROR_CANNOT_CONNECT
                _LOGGER.exception(
                    "Unexpected failure while querying the Marstek device at %s:%s",
                    host,
                    port,
                )
            else:
                if entry.unique_id and device.stable_id != entry.unique_id:
                    errors["base"] = "device_mismatch"
                    _LOGGER.warning(
                        "Refusing to reconfigure %s: the device at %s:%s reports "
                        "%s instead of %s",
                        entry.title,
                        host,
                        port,
                        device.stable_id,
                        entry.unique_id,
                    )
                else:
                    device_ip = normalize_ip_address(device.ip)
                    return self.async_update_reload_and_abort(
                        entry,
                        data={
                            **entry.data,
                            CONF_HOST: device_ip,
                            CONF_PORT: port,
                            CONF_VERSION: device.version,
                        },
                        title=(
                            f"Marstek {device.device_type} v{device.version} "
                            f"({device_ip})"
                        ),
                        reason="reconfigure_successful",
                    )

        form_host = normalize_ip_address(
            str(user_input[CONF_HOST])
            if user_input is not None
            else str(entry.data.get(CONF_HOST, ""))
        )
        form_port = (
            user_input.get(CONF_PORT, entry.data.get(CONF_PORT, DEFAULT_UDP_PORT))
            if user_input is not None
            else entry.data.get(CONF_PORT, DEFAULT_UDP_PORT)
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_manual_schema(  # type: ignore[arg-type]
                {CONF_HOST: form_host, CONF_PORT: form_port}
            ),
            errors=errors,
        )

    async def _async_get_device_from_host(
        self, host: str, port: int = DEFAULT_UDP_PORT
    ) -> MarstekDeviceInfo:
        """Fetch device information from a specific host."""
        if (udp_client := self.hass.data.get(MARSTEK_UDP_CLIENT)) is not None:
            return await async_get_device_info(udp_client, host, port=port)
        udp_client = await async_create_udp_client(self.hass)
        try:
            return await async_get_device_info(udp_client, host, port=port)
        finally:
            await udp_client.async_cleanup()

    async def _async_create_entry_from_device(
        self, device: MarstekDeviceInfo, port: int = DEFAULT_UDP_PORT
    ) -> ConfigFlowResult:
        """Create a config entry from normalized Marstek device data."""
        if device.device_type not in SUPPORTED_DEVICE_TYPES:
            return self.async_abort(reason="unsupported_device")

        unique_id = device.stable_id
        if not unique_id:
            return self.async_abort(reason="missing_unique_id")

        # The device reports its own address and some firmware pads octets over
        # Ethernet; store and compare the canonical form only.
        device_ip = normalize_ip_address(device.ip)

        _LOGGER.debug(
            "Check device uniqueness: IP=%s, MAC=%s, unique_id=%s",
            device_ip,
            device.mac,
            unique_id,
        )
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: device_ip})

        return self.async_create_entry(
            title=f"Marstek {device.device_type} v{device.version} ({device_ip})",
            data={
                CONF_HOST: device_ip,
                CONF_MAC: device.mac,
                CONF_DEVICE_TYPE: device.device_type,
                CONF_VERSION: device.version,
                CONF_WIFI_NAME: device.wifi_name,
                CONF_WIFI_MAC: device.wifi_mac,
                CONF_BLE_MAC: device.ble_mac,
                CONF_PORT: port,
            },
        )
