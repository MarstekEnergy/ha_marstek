"""Probe and validate a device during config-entry setup.

The first exchange of every setup must report the device name plate; when the
cached address went silent because the device moved between Ethernet and Wi-Fi,
one broadcast relocates it before setup gives up. This module owns that
handshake and the identity checks that follow it, so the coordinator only
stores the returned name plate and arms the pollers.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from aiomarstek import SUPPORTED_DEVICE_TYPES, MarstekDeviceInfo
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import DOMAIN
from .helpers import async_get_device_info, describe_exchange_error
from .session import DeviceSession

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .connection_recovery import ConnectionRecovery

_LOGGER = logging.getLogger(__name__)


class DeviceBootstrap:
    """First contact with one device: probe, relocate, validate."""

    def __init__(
        self,
        session: DeviceSession,
        recovery: ConnectionRecovery,
        config_entry: ConfigEntry,
    ) -> None:
        """Bind the probe to the session and recovery of one entry."""
        self._session = session
        self._recovery = recovery
        self._config_entry = config_entry

    async def async_probe(self) -> MarstekDeviceInfo:
        """Return the device name plate, recovering a moved address once."""
        device_info: MarstekDeviceInfo | None = None
        try:
            device_info = await async_get_device_info(
                self._session.client,
                self._session.device_ip,
                port=self._session.device_port,
            )
        except (TimeoutError, OSError, TypeError) as err:
            setup_error: Exception = err
            # The entry may point at the address the device had before it
            # switched between Ethernet and Wi-Fi. Broadcast discovery finds
            # it by stable id, so setup can recover without the user editing
            # the address by hand.
            recovered = await self._recovery.async_rediscover_address()
            if recovered and recovered != self._session.device_ip:
                self._recovery.apply_discovered_address(recovered)
                try:
                    device_info = await async_get_device_info(
                        self._session.client,
                        self._session.device_ip,
                        port=self._session.device_port,
                    )
                except (TimeoutError, OSError, TypeError) as retry_err:
                    setup_error = retry_err
                else:
                    _LOGGER.warning(
                        "Device recovered at %s during setup", self._session.device_ip
                    )
            if device_info is None:
                reason = describe_exchange_error(setup_error)
                if isinstance(setup_error, TimeoutError):
                    reason = f"{reason} after 3 attempts"
                _LOGGER.warning(
                    "Device %s:%s did not answer during setup: %s (%s)",
                    self._session.device_ip,
                    self._session.device_port,
                    reason,
                    type(setup_error).__name__,
                )
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="device_connection_failed",
                    translation_placeholders={
                        "host": self._session.device_ip,
                        "port": str(self._session.device_port),
                        "reason": reason,
                    },
                ) from setup_error
        finally:
            # The first refresh follows setup immediately; without this it
            # would send its first request inside the quiet gap.
            self._session.note_exchange()

        self._validate_identity(device_info)
        return device_info

    def _validate_identity(self, device_info: MarstekDeviceInfo) -> None:
        """Reject a name plate that does not belong to this entry."""
        if not device_info.stable_id:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="missing_stable_id",
                translation_placeholders={"host": self._session.device_ip},
            )

        # Guard against an IP reassigned to a different Marstek device:
        # the entry was created for a specific stable id, so the device
        # answering now must still match it. A mismatch means this entry
        # would otherwise silently read and control another device.
        configured_unique_id = self._config_entry.unique_id
        if configured_unique_id and device_info.stable_id != configured_unique_id:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="device_identity_mismatch",
                translation_placeholders={
                    "host": self._session.device_ip,
                    "expected": configured_unique_id,
                    "actual": device_info.stable_id,
                },
            )

        if device_info.device_type not in SUPPORTED_DEVICE_TYPES:
            raise ConfigEntryError(
                translation_domain=DOMAIN,
                translation_key="unsupported_device",
                translation_placeholders={"device_type": device_info.device_type},
            )
