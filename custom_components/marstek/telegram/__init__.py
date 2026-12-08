"""Telegram notifications: bot, low-battery alerts and the panel settings API.

This lives inside the Marstek integration on purpose. The alert engine needs the
same entities the integration already creates, the panel is served by it, and a
second config entry would only add a setup step without adding a capability.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

import probatio
from homeassistant.components import websocket_api
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.decorators import (
    async_response,
    websocket_command,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback

from ..const import DOMAIN
from .alerts import LowBatteryAlerts
from .bot import MarstekTelegramBot
from .client import TelegramApiError
from .const import DATA_RUNTIME
from .runtime import DeviceRuntime, async_entry_entities
from .settings import (
    Chat,
    SettingsError,
    SettingsStore,
    parse_chats,
    parse_proxy,
)

_LOGGER = logging.getLogger(__name__)


@dataclass
class TelegramRuntime:
    """Shared bot plus the per-entry alert engines."""

    hass: HomeAssistant
    store: SettingsStore
    bot: MarstekTelegramBot
    entries: dict[str, DeviceRuntime] = field(default_factory=dict)


async def async_setup_telegram(hass: HomeAssistant) -> TelegramRuntime:
    """Create the shared store, bot and websocket API once."""
    runtime: TelegramRuntime | None = hass.data.get(DATA_RUNTIME)
    if runtime is not None:
        return runtime

    store = SettingsStore(hass)
    await store.async_load()
    bot = MarstekTelegramBot(hass, store)
    runtime = TelegramRuntime(hass=hass, store=store, bot=bot)
    hass.data[DATA_RUNTIME] = runtime
    await bot.async_start()

    async def _stop(_: Event) -> None:
        await bot.async_stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)
    _async_register_ws(hass)
    return runtime


async def async_track_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Start watching one Marstek entry for low battery."""
    runtime = await async_setup_telegram(hass)
    if entry.entry_id in runtime.entries:
        return

    device_id, name, entities = async_entry_entities(hass, entry)
    if not device_id or not entities.get("battery_soc"):
        # The platforms may not have registered their entities yet on a cold
        # start; the entry reload then wires them up. Nothing to alert on.
        _LOGGER.debug("No battery_soc for entry %s; alerts stay idle", entry.entry_id)
        return

    alerts = LowBatteryAlerts(
        hass, device_id, entities, runtime.store, runtime.bot, name=name
    )
    await alerts.async_start()
    runtime.entries[entry.entry_id] = DeviceRuntime(
        entry_id=entry.entry_id,
        device_id=device_id,
        name=name,
        entities=entities,
        alerts=alerts,
    )
    await runtime.bot.async_start()


async def async_untrack_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Stop watching an entry and park the poller when the last one goes."""
    runtime: TelegramRuntime | None = hass.data.get(DATA_RUNTIME)
    if runtime is None:
        return
    item = runtime.entries.pop(entry.entry_id, None)
    if item is not None and item.alerts is not None:
        await item.alerts.async_stop()
    if not runtime.entries:
        await runtime.bot.async_stop()


# --- websocket API ---------------------------------------------------------


@callback
def _async_register_ws(hass: HomeAssistant) -> None:
    """Register the panel's settings API exactly once."""
    if hass.data.get(f"{DOMAIN}_telegram_ws"):
        return
    hass.data[f"{DOMAIN}_telegram_ws"] = True
    websocket_api.async_register_command(hass, _ws_settings_get)
    websocket_api.async_register_command(hass, _ws_settings_set)
    websocket_api.async_register_command(hass, _ws_test_message)


def _snapshot(hass: HomeAssistant, device_id: str | None) -> dict[str, Any]:
    runtime: TelegramRuntime = hass.data[DATA_RUNTIME]
    data = runtime.store.snapshot(device_id)
    data["bot"].update(runtime.bot.status())
    device = data.get("device")
    if device is not None:
        # Whether an alert engine is attached to this device right now: an entry
        # whose battery_soc entity was missing at setup stays untracked.
        device["tracked"] = any(
            item.device_id == device_id for item in runtime.entries.values()
        )
        # A saved level is not the same as a working alert: without a chat this
        # device can send to, the panel should not present it as configured.
        device["has_recipients"] = bool(runtime.bot.recipients_for(device_id))
    return data


def _require_admin(connection: ActiveConnection) -> bool:
    return connection.user is not None and connection.user.is_admin


@websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/telegram/get",
        probatio.Optional("device_id"): str,
    }
)
@async_response
async def _ws_settings_get(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return the bot status and one device's alert settings."""
    if DATA_RUNTIME not in hass.data:
        connection.send_error(msg["id"], "not_ready", "Telegram is not set up")
        return
    connection.send_result(msg["id"], _snapshot(hass, msg.get("device_id")))


@websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/telegram/set",
        probatio.Optional("device_id"): str,
        probatio.Optional("bot"): dict,
        probatio.Optional("alerts"): dict,
    }
)
@async_response
async def _ws_settings_set(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Persist the panel's edits and apply them without reloading entries."""
    if not _require_admin(connection):
        connection.send_error(msg["id"], "unauthorized", "Administrator required")
        return

    runtime: TelegramRuntime = hass.data[DATA_RUNTIME]
    store = runtime.store
    bot = runtime.bot
    device_id = msg.get("device_id")
    restart_bot = False

    try:
        bot_patch = msg.get("bot") or {}
        # A host behind a restrictive network can only reach the Bot API through
        # a proxy, so the token and the proxy are validated together.
        new_proxy = (
            parse_proxy(bot_patch.get("proxy")) if "proxy" in bot_patch else store.proxy
        )
        if "token" in bot_patch:
            token = str(bot_patch.get("token") or "").strip()
            if token != store.token:
                if token:
                    username = await bot.async_validate_token(token, new_proxy)
                    await store.async_set_bot(
                        token=token, username=username, proxy=new_proxy
                    )
                else:
                    await store.async_set_bot(token="", username="", proxy=new_proxy)
                restart_bot = True
        elif new_proxy != store.proxy:
            await store.async_set_bot(proxy=new_proxy)
            restart_bot = True

        if "chats" in bot_patch:
            # Chats are edited per device, so the same list is scoped: only the
            # rows sent here change, and everything bound to other devices is
            # left alone.
            if not device_id:
                raise SettingsError("missing_device", "device_id is required")
            incoming = parse_chats(bot_patch.get("chats") or [])
            known = {chat.id: chat.name for chat in store.chats}
            known.update({chat.id: chat.name for chat in store.pending_chats})
            chats = tuple(
                Chat(chat.id, chat.name or known.get(chat.id, "")) for chat in incoming
            )
            await store.async_set_device_chats(device_id, chats)

        if msg.get("alerts") is not None:
            if not device_id:
                raise SettingsError("missing_device", "device_id is required")
            settings = await store.async_set_device(device_id, msg["alerts"])
            for item in runtime.entries.values():
                if item.device_id == device_id and item.alerts is not None:
                    item.alerts.apply_settings()
            _LOGGER.debug("Alert settings updated for %s: %s", device_id, settings)
    except SettingsError as err:
        connection.send_error(msg["id"], err.code, str(err))
        return
    except TelegramApiError as err:
        connection.send_error(msg["id"], "telegram_error", err.description)
        return
    except asyncio.CancelledError:
        raise
    except Exception as err:
        _LOGGER.exception("Could not save Marstek Telegram settings")
        connection.send_error(msg["id"], "save_failed", str(err))
        return

    if restart_bot:
        await bot.async_reconfigure()
    connection.send_result(msg["id"], _snapshot(hass, device_id))


@websocket_command(
    {
        probatio.Required("type"): f"{DOMAIN}/telegram/test",
        probatio.Optional("device_id"): str,
    }
)
@async_response
async def _ws_test_message(
    hass: HomeAssistant,
    connection: ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Send a test message to the chats bound to one device."""
    if not _require_admin(connection):
        connection.send_error(msg["id"], "unauthorized", "Administrator required")
        return
    runtime: TelegramRuntime = hass.data[DATA_RUNTIME]
    connection.send_result(
        msg["id"],
        {"results": await runtime.bot.async_test_message(msg.get("device_id"))},
    )
