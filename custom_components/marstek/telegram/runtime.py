"""Per-entry integration between the Marstek entities and the Telegram bot."""

from __future__ import annotations

from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .alerts import LowBatteryAlerts
from .const import ENTITY_KEYS


@dataclass
class DeviceRuntime:
    """The Marstek data a Telegram runtime needs for one config entry."""

    entry_id: str
    device_id: str
    name: str = ""
    entities: dict[str, str] = field(default_factory=dict)
    alerts: LowBatteryAlerts | None = None


def async_entry_entities(
    hass: HomeAssistant, entry: ConfigEntry
) -> tuple[str | None, str, dict[str, str]]:
    """Return (device_id, device name, translation key -> entity id).

    The registry is the only place that maps the integration's stable keys onto
    whatever entity ids the entities ended up with; the device id comes from the
    same rows, so a renamed device does not break the alert engine.
    """
    registry = er.async_get(hass)
    rows = er.async_entries_for_config_entry(registry, entry.entry_id)

    device_id: str | None = None
    for row in rows:
        if row.device_id:
            device_id = row.device_id
            break

    found: dict[str, str] = {}
    for row in rows:
        if row.translation_key not in ENTITY_KEYS:
            continue
        # Sensors carry the readings; a control with the same key would be the
        # wrong source for a chart or an alert.
        if not row.entity_id.startswith("sensor."):
            continue
        found.setdefault(row.translation_key, row.entity_id)

    name = ""
    if device_id is not None:
        device = dr.async_get(hass).async_get(device_id)
        if device is not None:
            name = device.name_by_user or device.name or ""

    return device_id, name, found
