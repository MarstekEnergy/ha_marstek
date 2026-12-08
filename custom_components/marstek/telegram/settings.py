"""Persistent settings for the Marstek Telegram integration.

The token and the chat allow-list are global (one bot), while the alert
thresholds belong to one Marstek device. Everything lives in a single Store
file so the panel can read and write it through the websocket API without
touching config entries or reloading the integration.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_REPEAT_MINUTES,
    DEFAULT_THRESHOLDS,
    MAX_REPEAT_MINUTES,
    MAX_SOC,
    MIN_SOC,
    STORAGE_KEY,
    STORAGE_VERSION,
)


class SettingsError(ValueError):
    """Raised when submitted settings are invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Threshold:
    """One low-battery threshold; disabled rows keep their value."""

    value: int
    enabled: bool = True


@dataclass(frozen=True)
class DeviceSettings:
    """Alert settings for one Marstek device."""

    alerts_enabled: bool = True
    only_discharging: bool = True
    repeat_minutes: int = DEFAULT_REPEAT_MINUTES
    thresholds: tuple[Threshold, ...] = field(
        default_factory=lambda: tuple(Threshold(value) for value in DEFAULT_THRESHOLDS)
    )


@dataclass(frozen=True)
class Chat:
    """An authorised Telegram chat, bound to one Marstek device.

    A chat only receives the alerts of its device and ``/energy`` charts that
    device, so two units with different thresholds never mix their messages.
    """

    id: int
    name: str = ""
    device_id: str = ""


@dataclass(frozen=True)
class PendingChat:
    """A chat that talked to the bot but is not authorised yet."""

    id: int
    name: str = ""
    first_seen: float = 0.0


def _default_device() -> DeviceSettings:
    return DeviceSettings()


def parse_thresholds(raw: Any) -> tuple[Threshold, ...]:
    """Validate the threshold rows submitted by the panel.

    The slider writes exactly one enabled row, but a settings file written
    before it can still hold several; both are accepted so an existing install
    keeps alerting where it used to. Accepts either objects
    (``{"value": 75, "enabled": true}``) or plain integers, which are treated as
    enabled. Disabled rows keep their value so the panel can show what the user
    configured before switching a row off.
    """
    if not isinstance(raw, list) or not raw:
        raise SettingsError("invalid_thresholds", "thresholds must be a non-empty list")

    parsed: list[Threshold] = []
    for item in raw:
        if isinstance(item, dict):
            value = item.get("value")
            enabled = bool(item.get("enabled", True))
        else:
            value = item
            enabled = True
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError(
                "invalid_thresholds", "threshold values must be integers"
            )
        number = int(value)
        if number < MIN_SOC or number > MAX_SOC:
            raise SettingsError(
                "invalid_thresholds", f"threshold {number} is outside 1-100"
            )
        parsed.append(Threshold(number, enabled))

    if not any(item.enabled for item in parsed):
        raise SettingsError(
            "invalid_thresholds", "at least one threshold must be enabled"
        )

    enabled_values = [item.value for item in parsed if item.enabled]
    if len(set(enabled_values)) != len(enabled_values):
        raise SettingsError("invalid_thresholds", "enabled thresholds must be unique")
    if enabled_values != sorted(enabled_values, reverse=True):
        raise SettingsError(
            "invalid_thresholds", "enabled thresholds must be in descending order"
        )
    return tuple(parsed)


def parse_chats(raw: Any) -> tuple[Chat, ...]:
    """Validate a list of chat ids, keeping any names/devices already known."""
    if not isinstance(raw, list):
        raise SettingsError("invalid_chats", "chats must be a list")
    seen: set[int] = set()
    chats: list[Chat] = []
    for item in raw:
        if isinstance(item, dict):
            chat_id = item.get("id")
            name = str(item.get("name") or "")
            device_id = str(item.get("device_id") or "")
        else:
            chat_id = item
            name = ""
            device_id = ""
        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
            raise SettingsError("invalid_chats", "chat ids must be integers")
        if chat_id == 0 or chat_id in seen:
            continue
        seen.add(chat_id)
        chats.append(Chat(chat_id, name, device_id))
    return tuple(chats)


def parse_repeat(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise SettingsError("invalid_repeat", "repeat minutes must be an integer")
    if raw < 0 or raw > MAX_REPEAT_MINUTES:
        raise SettingsError(
            "invalid_repeat",
            f"repeat minutes must be between 0 and {MAX_REPEAT_MINUTES}",
        )
    return raw


def parse_proxy(raw: Any) -> str:
    """Validate the optional HTTP proxy used to reach the Bot API.

    Empty means "connect directly". A bare ``host:port`` is accepted because
    that is how Clash/V2Ray mixed ports are usually quoted; anything else has
    to be an explicit http(s) URL.
    """
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise SettingsError("invalid_proxy", "proxy must be a string")
    value = raw.strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"http://{value}"
    if not value.startswith(("http://", "https://")):
        raise SettingsError(
            "invalid_proxy", "proxy must be an http:// or https:// address"
        )
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError as err:
        raise SettingsError("invalid_proxy", "proxy address is malformed") from err
    if not parsed.hostname or port is None:
        raise SettingsError("invalid_proxy", "proxy needs a host and a port")
    return value


class SettingsStore:
    """Load, validate and persist the integration settings."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, Any] = {"bot": {}, "devices": {}, "pending_chats": {}}
        self._loaded = False

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if isinstance(data, dict):
            self._data = {
                "bot": data.get("bot") or {},
                "devices": data.get("devices") or {},
                "pending_chats": data.get("pending_chats") or {},
            }
        if self._bind_legacy_chats():
            await self.async_save()
        self._loaded = True

    def _bind_legacy_chats(self) -> bool:
        """Bind chats saved before per-device chats existed.

        Those rows had no device, so their alerts were broadcast for every
        unit. Binding them to the device that already has alert settings keeps
        the behaviour a single-device user had, without leaking a second
        device's alerts into the same chat.
        """
        raw = self._data["bot"].get("chats") or []
        devices = self._data.get("devices") or {}
        if not raw or not devices:
            return False
        default = next(iter(devices))
        changed = False
        for item in raw:
            if isinstance(item, dict) and not item.get("device_id"):
                item["device_id"] = default
                changed = True
        return changed

    async def async_save(self) -> None:
        await self._store.async_save(self._data)

    # --- bot ---------------------------------------------------------------

    @property
    def token(self) -> str:
        return str(self._data["bot"].get("token") or "")

    @property
    def username(self) -> str:
        return str(self._data["bot"].get("username") or "")

    @property
    def proxy(self) -> str:
        """Stored proxy URL, or "" when the Bot API is reachable directly."""
        try:
            return parse_proxy(self._data["bot"].get("proxy") or "")
        except SettingsError:
            return ""

    @property
    def chats(self) -> tuple[Chat, ...]:
        return parse_chats(self._data["bot"].get("chats") or [])

    @property
    def pending_chats(self) -> tuple[PendingChat, ...]:
        raw = self._data.get("pending_chats") or {}
        out: list[PendingChat] = []
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            chat_id = item.get("id", key)
            try:
                chat_id = int(chat_id)
            except TypeError, ValueError:
                continue
            out.append(
                PendingChat(
                    chat_id,
                    str(item.get("name") or ""),
                    float(item.get("first_seen") or 0.0),
                )
            )
        return tuple(sorted(out, key=lambda c: c.first_seen, reverse=True))

    async def async_set_bot(
        self,
        *,
        token: str | None = None,
        username: str | None = None,
        proxy: str | None = None,
    ) -> None:
        if token is not None:
            self._data["bot"]["token"] = token
        if username is not None:
            self._data["bot"]["username"] = username
        if proxy is not None:
            self._data["bot"]["proxy"] = proxy
        await self.async_save()

    async def async_set_chats(self, chats: tuple[Chat, ...]) -> None:
        self._data["bot"]["chats"] = [
            {"id": chat.id, "name": chat.name, "device_id": chat.device_id}
            for chat in chats
        ]
        # Drop pending entries that are now authorised.
        allowed = {chat.id for chat in chats}
        pending = self._data.get("pending_chats") or {}
        for chat_id in list(pending):
            if int(chat_id) in allowed:
                pending.pop(chat_id, None)
        await self.async_save()

    async def async_set_device_chats(
        self, device_id: str, chats: tuple[Chat, ...]
    ) -> None:
        """Replace the chats bound to one device, leaving other devices alone.

        A chat belongs to exactly one device: saving it here moves it off any
        other device, so an ``/energy`` or alert can never be ambiguous.
        """
        incoming = {chat.id: chat for chat in chats}
        others = [
            chat
            for chat in self.chats
            if chat.device_id != device_id and chat.id not in incoming
        ]
        merged = others + [
            Chat(chat.id, chat.name, device_id) for chat in incoming.values()
        ]
        await self.async_set_chats(tuple(merged))

    def chats_for(self, device_id: str) -> tuple[Chat, ...]:
        """Chats bound to one device."""
        return tuple(chat for chat in self.chats if chat.device_id == device_id)

    async def async_note_chat(self, chat_id: int, name: str) -> bool:
        """Record an unauthorised chat. Returns True when the store changed."""
        allowed = {chat.id for chat in self.chats}
        if chat_id in allowed:
            return False
        pending = self._data.setdefault("pending_chats", {})
        key = str(chat_id)
        existing = pending.get(key) or {}
        if existing and existing.get("name") == name:
            return False
        pending[key] = {
            "id": chat_id,
            "name": name,
            "first_seen": existing.get("first_seen") or time.time(),
        }
        await self.async_save()
        return True

    async def async_update_chat_name(self, chat_id: int, name: str) -> None:
        chats = list(self.chats)
        for index, chat in enumerate(chats):
            if chat.id == chat_id and name and chat.name != name:
                chats[index] = Chat(chat.id, name, chat.device_id)
                self._data["bot"]["chats"] = [
                    {"id": item.id, "name": item.name, "device_id": item.device_id}
                    for item in chats
                ]
                await self.async_save()
                return

    # --- device ------------------------------------------------------------

    def device(self, device_id: str) -> DeviceSettings:
        raw = (self._data.get("devices") or {}).get(device_id) or {}
        thresholds = raw.get("thresholds")
        try:
            parsed = (
                parse_thresholds(thresholds)
                if thresholds
                else _default_device().thresholds
            )
        except SettingsError:
            parsed = _default_device().thresholds
        try:
            repeat = parse_repeat(raw.get("repeat_minutes", DEFAULT_REPEAT_MINUTES))
        except SettingsError:
            repeat = DEFAULT_REPEAT_MINUTES
        return DeviceSettings(
            alerts_enabled=bool(raw.get("alerts_enabled", True)),
            only_discharging=bool(raw.get("only_discharging", True)),
            repeat_minutes=repeat,
            thresholds=parsed,
        )

    async def async_set_device(
        self, device_id: str, patch: dict[str, Any]
    ) -> DeviceSettings:
        current = self.device(device_id)
        alerts_enabled = current.alerts_enabled
        only_discharging = current.only_discharging
        repeat = current.repeat_minutes
        thresholds = current.thresholds

        if "alerts_enabled" in patch:
            alerts_enabled = bool(patch["alerts_enabled"])
        if "only_discharging" in patch:
            only_discharging = bool(patch["only_discharging"])
        if "repeat_minutes" in patch:
            repeat = parse_repeat(patch["repeat_minutes"])
        if "thresholds" in patch:
            thresholds = parse_thresholds(patch["thresholds"])

        self._data.setdefault("devices", {})[device_id] = {
            "alerts_enabled": alerts_enabled,
            "only_discharging": only_discharging,
            "repeat_minutes": repeat,
            "thresholds": [
                {"value": item.value, "enabled": item.enabled} for item in thresholds
            ],
        }
        await self.async_save()
        return self.device(device_id)

    # --- snapshot ----------------------------------------------------------

    def snapshot(self, device_id: str | None) -> dict[str, Any]:
        bot = {
            "has_token": bool(self.token),
            "username": self.username,
            "proxy": self.proxy,
            "chats": [
                {"id": chat.id, "name": chat.name, "device_id": chat.device_id}
                for chat in self.chats
            ],
            "pending_chats": [
                {
                    "id": chat.id,
                    "name": chat.name,
                    "first_seen": chat.first_seen,
                }
                for chat in self.pending_chats
            ],
        }
        device = None
        if device_id:
            settings = self.device(device_id)
            device = {
                "device_id": device_id,
                "alerts_enabled": settings.alerts_enabled,
                "only_discharging": settings.only_discharging,
                "repeat_minutes": settings.repeat_minutes,
                "thresholds": [
                    {"value": item.value, "enabled": item.enabled}
                    for item in settings.thresholds
                ],
            }
        return {"bot": bot, "device": device}
