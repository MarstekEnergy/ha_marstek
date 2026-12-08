"""Low-battery notifications driven by the local Marstek entities.

Nothing here guesses the grid state: the trigger is the device's own SOC and
``battery_status`` reading, both polled locally by the Marstek integration.
A threshold fires once on the way down and is re-armed once SOC has recovered
by a small margin, so no helper entities or automations are needed.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)

from .const import REARM_MARGIN
from .settings import DeviceSettings, SettingsStore

_LOGGER = logging.getLogger(__name__)

RECHECK_SECONDS = 30


class LowBatteryAlerts:
    """Watch one device's SOC and push threshold messages to the bot."""

    def __init__(
        self,
        hass: HomeAssistant,
        device_id: str,
        entities: dict[str, str],
        store: SettingsStore,
        bot: Any,
        *,
        name: str = "",
    ) -> None:
        self.hass = hass
        self.device_id = device_id
        self.entities = entities
        self.store = store
        self.bot = bot
        self.name = name
        self._unsub_state: Callable[[], None] | None = None
        self._unsub_timer: Callable[[], None] | None = None
        self._armed: dict[int, bool] = {}
        self._last_repeat: float | None = None

    # --- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Arm the thresholds from the current SOC and start listening."""
        self._arm_from_current()
        soc_id = self.entities.get("battery_soc")
        if soc_id:
            self._unsub_state = async_track_state_change_event(
                self.hass, [soc_id], self._handle_state
            )
        self._unsub_timer = async_track_time_interval(
            self.hass, self._tick, timedelta(seconds=RECHECK_SECONDS)
        )

    async def async_stop(self) -> None:
        """Remove listeners and timers."""
        if self._unsub_state is not None:
            self._unsub_state()
            self._unsub_state = None
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    def apply_settings(self) -> None:
        """Re-arm after the user edits the thresholds."""
        self._arm_from_current()

    # --- state -------------------------------------------------------------

    def _read_number(self, key: str) -> float | None:
        entity_id = self.entities.get(key)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            return float(state.state)
        except TypeError, ValueError:
            return None

    def _read_status(self) -> str | None:
        entity_id = self.entities.get("battery_status")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        return None if state is None else str(state.state)

    def _is_discharging(self) -> bool:
        status = self._read_status()
        if status is None:
            # The entity is optional; without it the SOC reading is all we have.
            return True
        return status == "selling"

    def _settings(self) -> DeviceSettings:
        return self.store.device(self.device_id)

    def _enabled_thresholds(self, settings: DeviceSettings) -> list[int]:
        return [item.value for item in settings.thresholds if item.enabled]

    def _arm_from_current(self) -> None:
        soc = self._read_number("battery_soc")
        self._armed = {}
        for value in self._enabled_thresholds(self._settings()):
            # Start disarmed when SOC is already below a threshold: a restart
            # must not replay an alert for a condition the user already saw.
            self._armed[value] = soc is None or soc > value

    # --- events ------------------------------------------------------------

    @callback
    def _handle_state(self, event: Event[EventStateChangedData]) -> None:
        old_state: Any = event.data.get("old_state")
        new_state: Any = event.data.get("new_state")
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            return
        try:
            new_value = float(new_state.state)
        except TypeError, ValueError:
            return
        old_value: float | None
        try:
            old_value = float(old_state.state) if old_state is not None else None
        except TypeError, ValueError:
            old_value = None

        settings = self._settings()
        enabled = self._enabled_thresholds(settings)
        crossed: list[int] = []
        for value in enabled:
            if new_value >= value + REARM_MARGIN:
                self._armed[value] = True
            elif (
                old_value is not None
                and old_value > value >= new_value
                and self._armed.get(value, False)
            ):
                self._armed[value] = False
                crossed.append(value)
        if crossed:
            # A big drop can cross several thresholds in one poll; one message
            # for the most severe one is more useful than three at once.
            self._maybe_send(settings, min(crossed), new_value, enabled)

    def _maybe_send(
        self,
        settings: DeviceSettings,
        threshold: int,
        soc: float,
        enabled: list[int],
    ) -> None:
        if not settings.alerts_enabled:
            return
        if settings.only_discharging and not self._is_discharging():
            return
        if threshold == min(enabled) and settings.repeat_minutes > 0:
            self._last_repeat = time.monotonic()
        self.hass.async_create_task(self._send(threshold, soc, repeat=False))

    @callback
    def _tick(self, now: Any) -> None:
        settings = self._settings()
        if not settings.alerts_enabled or settings.repeat_minutes <= 0:
            return
        enabled = self._enabled_thresholds(settings)
        if not enabled:
            return
        soc = self._read_number("battery_soc")
        if soc is None or soc > min(enabled):
            self._last_repeat = None
            return
        if settings.only_discharging and not self._is_discharging():
            return
        current = time.monotonic()
        if self._last_repeat is None:
            self._last_repeat = current
            return
        if current - self._last_repeat < settings.repeat_minutes * 60:
            return
        self._last_repeat = current
        self.hass.async_create_task(self._send(min(enabled), soc, repeat=True))

    # --- message -----------------------------------------------------------

    def _message(self, threshold: int, soc: float, *, repeat: bool) -> str:
        remaining = self._read_number("battery_remaining_capacity")
        power = self._read_number("offgrid_power")
        if power is None or power <= 0:
            power = self._read_number("battery_power")

        # One bot serves every device, so the message has to say which one.
        label = self.name or self.device_id[:8]
        lines = [
            f"{'Low battery (repeating)' if repeat else 'Low battery'} · "
            f"{label} · {threshold}%",
            f"SOC {soc:.0f}%",
        ]
        if remaining is not None:
            lines.append(f"Remaining {remaining / 1000:.2f} kWh")
        if power is not None and power > 0:
            lines.append(f"Discharging at {power:.0f} W")
            if remaining is not None:
                hours = remaining / power
                lines.append(f"About {hours:.1f} h of runtime left")
        if repeat:
            lines.append(
                f"Repeating every {self._settings().repeat_minutes} min until it "
                "recovers or starts charging"
            )
        return "\n".join(lines)

    async def _send(self, threshold: int, soc: float, *, repeat: bool) -> None:
        text = self._message(threshold, soc, repeat=repeat)
        _LOGGER.info(
            "Low battery alert for %s at %.0f%% (threshold %s, repeat=%s)",
            self.device_id,
            soc,
            threshold,
            repeat,
        )
        await self.bot.async_broadcast(text, device_id=self.device_id)
