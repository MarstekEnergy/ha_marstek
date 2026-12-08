"""Re-confirm the firmware when a capability disappears mid-flight.

The client records a "method not found" verdict per command and stops asking
that method, so a firmware that *gained* something is only noticed after the
user presses Restart, which clears the verdicts. The opposite direction needs
no button: a command that answered on the last poll and is refused on a later
one is visible on every poll, and that is exactly what a firmware installed or
rolled back from the Marstek app looks like (the unit reboots on its own, so
Home Assistant never sees a restart).

This module owns that comparison and its follow-up: re-read Marstek.GetDevice,
write the version into the device registry and let the coordinator reload the
entry once so the entity set matches the firmware that is actually running. It
only observes; the poll loop hands it the verdicts the last request produced.

A user restart clears the client's verdicts before the next poll. The baseline
here deliberately survives that: the methods the restart re-learns are the ones
the device already refused, so they must not look like a new change.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiomarstek import MarstekDeviceInfo
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .session import DeviceSession

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class CapabilityWatch:
    """Watch the poll's verdicts for a firmware that changed behind us."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: DeviceSession,
        config_entry: ConfigEntry,
        *,
        get_verdicts: Callable[[], frozenset[str]],
        get_device_info: Callable[[], MarstekDeviceInfo],
        on_firmware_change: Callable[[MarstekDeviceInfo], None],
    ) -> None:
        self._hass = hass
        self._session = session
        self._config_entry = config_entry
        # The coordinator owns the verdicts and the name plate; this object
        # only compares and reports, so it takes the same callbacks the other
        # collaborators do instead of reaching back into the coordinator.
        self._get_verdicts = get_verdicts
        self._get_device_info = get_device_info
        self._on_firmware_change = on_firmware_change
        # The verdicts the previous successful poll left in the client; None
        # until the first poll records the baseline, so setup never looks like
        # a change.
        self._verdicts: frozenset[str] | None = None
        self._recheck_running = False

    @property
    def device_ip(self) -> str:
        """Return the address the session currently polls."""
        return self._session.device_ip

    @callback
    def note_poll(self) -> None:
        """Re-confirm the firmware when a method stops answering.

        The client only ever adds verdicts, so the set growing means a command
        that worked is gone. The first poll only records the baseline: setup
        already read the name plate, so a verdict that was there from the start
        says nothing about a change. A poll without a new verdict costs nothing
        but a set difference and asks the device nothing extra.
        """
        verdicts = self._get_verdicts()
        previous = self._verdicts
        self._verdicts = verdicts
        if previous is None:
            return
        lost = verdicts - previous
        if not lost:
            return
        _LOGGER.info(
            "Device %s stopped answering %s; re-reading its firmware version",
            self.device_ip,
            ", ".join(sorted(lost)),
        )
        self._schedule_recheck()

    @callback
    def _schedule_recheck(self) -> None:
        """Read the name plate again, once at a time."""
        if self._recheck_running:
            return
        self._recheck_running = True
        self._hass.async_create_background_task(
            self._async_recheck_firmware(),
            f"Marstek firmware recheck {self.device_ip}",
        )

    async def _async_recheck_firmware(self) -> None:
        """Re-read Marstek.GetDevice and hand a changed version to the owner.

        Verdicts are left in place: they are the truth about this firmware, and
        clearing them would let the next poll re-learn them and look like
        another change.
        """
        device_ip = self.device_ip
        try:
            async with self._session.locked():
                info = await self._session.request(
                    self._session.client.get_device_info,
                    device_ip,
                    port=self._session.device_port,
                )
        except (TimeoutError, OSError, TypeError) as err:
            _LOGGER.warning(
                "Could not re-read the firmware version of %s after it stopped "
                "answering a capability (%s); press Restart once the device is "
                "back to rebuild the entity set",
                device_ip,
                type(err).__name__,
            )
            return
        finally:
            self._recheck_running = False

        previous_version = self._get_device_info().version
        if info.version == previous_version:
            _LOGGER.debug(
                "Device %s still reports firmware %s; the lost capability is "
                "not a firmware change",
                device_ip,
                info.version,
            )
            return

        _LOGGER.warning(
            "Device %s firmware changed from %s to %s without a restart; "
            "reloading the entry to match the new capabilities",
            device_ip,
            previous_version,
            info.version,
        )
        self._update_registry_version(info)
        self._on_firmware_change(info)

    @callback
    def _update_registry_version(self, info: MarstekDeviceInfo) -> None:
        """Write the re-read firmware into the device registry.

        Entities carry sw_version in their device info, so the reload fixes
        this too; doing it here also covers the window before the reload runs
        and an entry whose platforms create no entity at all.
        """
        registry = dr.async_get(self._hass)
        device = registry.async_get_device_by_identifier(
            (DOMAIN, info.stable_id), self._config_entry.entry_id
        )
        if device is None:
            return
        registry.async_update_device(device.id, sw_version=str(info.version))
