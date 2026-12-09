"""Persistent settings for the Marstek Telegram integration.

The token and the chat allow-list are global (one bot), while the alert
thresholds belong to one Marstek device. Everything lives in a single Store
file so the panel can read and write it through the websocket API without
touching config entries or reloading the integration.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError, write_utf8_file

from .const import (
    DEFAULT_REPEAT_MINUTES,
    DEFAULT_THRESHOLDS,
    MAX_PENDING_CHATS,
    MAX_REPEAT_MINUTES,
    MAX_SOC,
    MIN_SOC,
    PENDING_CHAT_TTL_DAYS,
    STORAGE_KEY,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)


class StoreWriteError(RuntimeError):
    """The staged settings did not reach the disk."""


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


def _first_seen(item: Any) -> float:
    """The first_seen timestamp of a raw pending-chat row, 0 when broken."""
    try:
        return float((item or {}).get("first_seen") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def prune_pending(pending: dict[str, Any]) -> bool:
    """Drop expired entries and enforce the cap, oldest first.

    Anyone who can message the bot can add pending chats, so the list must
    not grow without bound: entries older than the TTL are dropped and the
    cap evicts the oldest rows. Returns True when anything was removed.
    """
    cutoff = time.time() - PENDING_CHAT_TTL_DAYS * 86400
    changed = False
    for key, item in list(pending.items()):
        seen = _first_seen(item)
        if seen and seen < cutoff:
            del pending[key]
            changed = True
    overflow = len(pending) - MAX_PENDING_CHATS
    if overflow > 0:
        oldest = sorted(pending.items(), key=lambda kv: _first_seen(kv[1]))
        for key, _ in oldest[:overflow]:
            del pending[key]
        changed = True
    return changed


def parse_device_patch(
    current: DeviceSettings, patch: dict[str, Any]
) -> DeviceSettings:
    """Validate an alert-settings patch without touching the store.

    The websocket handler validates the whole submission before anything is
    persisted, so a bad row can never leave a token half-saved behind it.
    """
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

    return DeviceSettings(alerts_enabled, only_discharging, repeat, thresholds)


class SettingsStore:
    """Load, validate and persist the integration settings."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        # Only path/version metadata comes from the Store wrapper: every read
        # and write goes through this class so the on-disk behaviour is the
        # same in production and in the test harness.
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, private=True
        )
        self._data: dict[str, Any] = {"bot": {}, "devices": {}, "pending_chats": {}}
        self._loaded = False
        # Every write funnels through _commit under this lock: the panel save
        # and the poll loop's chat bookkeeping share one file.
        self._write_lock = asyncio.Lock()

    def _read_payload(self) -> dict[str, Any] | None:
        """The stored ``data`` payload; None when the file is not there yet."""
        with open(self._store.path, encoding="utf-8") as file:
            stored: dict[str, Any] = json.load(file)
        payload: dict[str, Any] | None = stored.get("data")
        return payload

    async def async_load(self) -> None:
        try:
            data = await self.hass.async_add_executor_job(self._read_payload)
        except FileNotFoundError:
            data = None
        except ValueError as err:
            # A corrupt file must not keep the integration from starting;
            # start empty like Store does after quarantining a bad file.
            _LOGGER.warning(
                "%s is corrupt, starting with empty settings: %s", STORAGE_KEY, err
            )
            data = None
        self._apply_payload(data)
        changed = self._bind_legacy_chats()
        # A pending list saved before the cap existed may be over budget.
        changed = prune_pending(self._data["pending_chats"]) or changed
        if changed:
            await self._commit(verify=False)
        self._loaded = True
        # Settings written before private writes existed may sit at 0644.
        await self.hass.async_add_executor_job(self._tighten_file_permissions)

    def _apply_payload(self, data: dict[str, Any] | None) -> None:
        """Replace in-memory state with a stored payload (or empty)."""
        if isinstance(data, dict):
            self._data = {
                "bot": data.get("bot") or {},
                "devices": data.get("devices") or {},
                "pending_chats": data.get("pending_chats") or {},
            }
        else:
            self._data = {"bot": {}, "devices": {}, "pending_chats": {}}

    def _tighten_file_permissions(self) -> None:
        """Force the settings file to owner-only if it exists."""
        with contextlib.suppress(OSError):
            os.chmod(self._store.path, 0o600)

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

    async def async_edit(
        self, stage: Callable[[], None], *, verify: bool = True
    ) -> None:
        """Stage an edit and commit it, serialized against other savers.

        Staging mutates the shared in-memory dict, so it happens under the
        same lock as the write: two overlapping admin saves would otherwise
        let a failed commit's rollback wipe the other's staged-but-not-yet-
        committed changes, and the survivor would write back stale values
        while reporting success.
        """
        async with self._write_lock:
            stage()
            await self._commit_locked(verify=verify)

    async def async_save(self) -> None:
        """Persist the whole settings file (background, best effort).

        The poll loop's chat bookkeeping goes through here: like Store, a
        failed flush is logged rather than raised, and memory keeps the
        staged state so the next commit retries the whole edit.
        """
        try:
            await self._commit(verify=False)
        except StoreWriteError as err:
            _LOGGER.error("%s", err)

    async def async_save_verified(self) -> None:
        """Persist and prove the bytes landed; raises on a failed flush."""
        await self._commit(verify=True)

    async def _commit(self, *, verify: bool) -> None:
        """Take the write lock and commit the current in-memory state."""
        async with self._write_lock:
            await self._commit_locked(verify=verify)

    async def _commit_locked(self, *, verify: bool) -> None:
        """Commit under a held write lock; see async_edit for the contract.

        The snapshot is the JSON round-trip of what went into the file — an
        independent copy that later tasks cannot mutate, and the exact shape
        the read-back compares against.

        ``Store.async_save`` is not used for writes: it logs write errors
        instead of raising them, so a caller could report success and
        reconfigure the bot while a failed flush left the old settings on
        disk for the next restart.
        """
        payload = {
            "version": self._store.version,
            "minor_version": self._store.minor_version,
            "key": self._store.key,
            "data": self._data,
        }
        text = json.dumps(payload, indent=2)
        snapshot: dict[str, Any] = json.loads(text)["data"]
        path = self._store.path

        def _write() -> dict[str, Any] | None:
            # Unlike Store, write_utf8_file does not create the parent
            # directory, and a brand-new environment may not have
            # .storage yet when the first save happens.
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # private=True skips HA's widening chmod; the explicit chmod
            # also pulls a file written at 0644 by an older version back
            # to owner-only on the first save. write_utf8_file stays
            # atomic (temp file + rename) without an fsync per commit,
            # which the poll loop's writes could not afford.
            write_utf8_file(path, text, private=True)
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
            if not verify:
                return None
            with open(path, encoding="utf-8") as file:
                stored: dict[str, Any] = json.load(file)
            return stored

        # The shield keeps this await cancellable, but the lock is only
        # released after the executor thread has actually finished its
        # write: releasing early would let the next writer interleave
        # with a thread that is still replacing the file.
        job = asyncio.ensure_future(self.hass.async_add_executor_job(_write))
        try:
            stored = await asyncio.shield(job)
        except asyncio.CancelledError:
            with contextlib.suppress(OSError, WriteError, ValueError):
                await job
            raise
        except (OSError, WriteError, ValueError) as err:
            if not verify:
                _LOGGER.error(
                    "%s: settings did not reach the disk (%s)", STORAGE_KEY, err
                )
                return
            # Roll memory back to what the disk holds while the lock is
            # still held: a failed save must never leave this process
            # ahead of the file, nor trample another task's edit. No file
            # rolls back to an empty store; an unreadable one keeps the
            # staged state in memory rather than risking a wipe.
            try:
                self._apply_payload(
                    await self.hass.async_add_executor_job(self._read_payload)
                )
            except FileNotFoundError:
                self._apply_payload(None)
            except (OSError, ValueError):
                _LOGGER.warning(
                    "%s: could not read back after a failed write; keeping "
                    "the staged settings in memory",
                    STORAGE_KEY,
                )
            raise StoreWriteError(
                f"{STORAGE_KEY}: settings did not reach the disk"
            ) from err
        if stored is not None and stored.get("data") != snapshot:
            raise StoreWriteError(f"{STORAGE_KEY}: staged settings are not on disk")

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

    # The stage_* helpers mutate the in-memory snapshot only; the websocket
    # handler stages a whole submission and commits with one async_save, so a
    # failed disk write cannot leave half of one request persisted.
    def stage_bot(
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

    async def async_set_bot(
        self,
        *,
        token: str | None = None,
        username: str | None = None,
        proxy: str | None = None,
    ) -> None:
        self.stage_bot(token=token, username=username, proxy=proxy)
        await self.async_save()

    def stage_chats(self, chats: tuple[Chat, ...]) -> None:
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

    async def async_set_chats(self, chats: tuple[Chat, ...]) -> None:
        self.stage_chats(chats)
        await self.async_save()

    def stage_device_chats(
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
        self.stage_chats(tuple(merged))

    async def async_set_device_chats(
        self, device_id: str, chats: tuple[Chat, ...]
    ) -> None:
        self.stage_device_chats(device_id, chats)
        await self.async_save()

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
        # The list is attacker-controlled: keep it bounded and fresh.
        prune_pending(pending)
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

    def stage_device(
        self, device_id: str, patch: dict[str, Any]
    ) -> DeviceSettings:
        settings = parse_device_patch(self.device(device_id), patch)
        self._data.setdefault("devices", {})[device_id] = {
            "alerts_enabled": settings.alerts_enabled,
            "only_discharging": settings.only_discharging,
            "repeat_minutes": settings.repeat_minutes,
            "thresholds": [
                {"value": item.value, "enabled": item.enabled}
                for item in settings.thresholds
            ],
        }
        return settings

    async def async_set_device(
        self, device_id: str, patch: dict[str, Any]
    ) -> DeviceSettings:
        self.stage_device(device_id, patch)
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
