"""Long-polling Telegram bot: commands, inline buttons and broadcasts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from .chart import async_render_day
from .client import TelegramApiError, TelegramClient
from .const import (
    DATA_RUNTIME,
    MAX_STRANGER_TASKS,
    MAX_UNAUTH_REPLIES_PER_MINUTE,
    MIN_SEND_INTERVAL,
    TRACKED_CHAT_LIMIT,
    TRACKED_CHAT_MAX_AGE,
    UNAUTH_REPLY_INTERVAL,
)
from .runtime import DeviceRuntime, async_entry_entities
from .settings import SettingsStore

_LOGGER = logging.getLogger(__name__)

HELP_TEXT = (
    "Marstek notifications\n\n"
    "/energy — today's power and SOC chart\n"
    "/energy 11-30 — a specific date (2025-11-30 works too)\n"
    "/id — show this chat's id\n"
    "/help — show this help"
)


def parse_day(args: list[str], today: date) -> date | None:
    """Parse ``/energy`` arguments into a calendar date, or None if invalid."""
    if not args or args[0].lower() in ("today", "今天"):
        return today
    raw = args[0].strip()
    parsed: date | None = None

    match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", raw)
    if match:
        try:
            parsed = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:
            return None

    if parsed is None:
        # Hyphens are read as month-day, the way the help text advertises
        # ``/energy 11-30``.
        match = re.fullmatch(r"(\d{1,2})-(\d{1,2})(?:-(\d{2,4}))?", raw)
        if match:
            month, day = int(match[1]), int(match[2])
            year = int(match[3]) if match[3] else today.year
            if year < 100:
                year += 2000
            try:
                parsed = date(year, month, day)
            except ValueError:
                return None

    if parsed is None:
        # Dots and slashes are day-first, matching the original bot's /stats
        # format (``30.11``).
        match = re.fullmatch(r"(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?", raw)
        if match:
            day, month = int(match[1]), int(match[2])
            year = int(match[3]) if match[3] else today.year
            if year < 100:
                year += 2000
            try:
                parsed = date(year, month, day)
            except ValueError:
                return None

    if parsed is None or parsed > today:
        return None
    return parsed


def parse_command(text: str) -> tuple[str, list[str]]:
    """Split a message into its command and arguments.

    In a group Telegram addresses commands as ``/energy@my_bot``; the mention
    has to come off before the command lookup, otherwise a chat that was added
    through a group could not talk to the bot at all.
    """
    parts = text.split()
    if not parts:
        return "", []
    return parts[0].lower().split("@", 1)[0], parts[1:]


class MarstekTelegramBot:
    """Own the bot token, the long-polling loop and the command handlers."""

    def __init__(self, hass: HomeAssistant, store: SettingsStore) -> None:
        self.hass = hass
        self.store = store
        self._client: TelegramClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._offset = 0
        self._connected = False
        self._error: str | None = None
        self._last_send: dict[int, float] = {}
        self._last_unauth: dict[int, float] = {}
        self._unauth_budget: list[float] = []
        self._stranger_tasks: dict[int, asyncio.Task[None]] = {}
        self._chart_tasks: dict[int, asyncio.Task[None]] = {}
        self._last_chart: dict[int, float] = {}

    # --- status ------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def error(self) -> str | None:
        return self._error

    def status(self) -> dict[str, Any]:
        return {
            "connected": self._connected,
            "error": self._error,
            "username": self.store.username,
            "proxy": self.store.proxy,
        }

    # --- lifecycle ---------------------------------------------------------

    async def async_start(self) -> None:
        """Start polling when a token is already stored."""
        if self.store.token and self._task is None:
            self._start_client()

    async def async_stop(self) -> None:
        """Stop the polling loop and cancel any chart jobs."""
        for task in list(self._stranger_tasks.values()):
            task.cancel()
        self._stranger_tasks.clear()
        for task in list(self._chart_tasks.values()):
            task.cancel()
        self._chart_tasks.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._client = None
        self._connected = False

    async def async_reconfigure(self) -> None:
        """Restart polling after the token changed."""
        await self.async_stop()
        self._offset = 0
        self._error = None
        if self.store.token:
            self._start_client()

    async def async_validate_token(self, token: str, proxy: str | None = None) -> str:
        """Check a token with getMe and return the bot username."""
        client = TelegramClient(
            self.hass, token, self.store.proxy if proxy is None else proxy
        )
        me = await client.async_get_me()
        username = str(me.get("username") or "")
        if not username:
            raise TelegramApiError("token did not return a bot account")
        return username

    def _start_client(self) -> None:
        self._client = TelegramClient(self.hass, self.store.token, self.store.proxy)
        self._task = self.hass.async_create_background_task(
            self._run(), "marstek_telegram_poll"
        )

    async def _run(self) -> None:
        client = self._client
        if client is None:
            return
        backoff = 5
        while True:
            try:
                if not self.store.username:
                    me = await client.async_get_me()
                    await self.store.async_set_bot(
                        username=str(me.get("username") or "")
                    )
                updates = await client.async_get_updates(self._offset)
                self._connected = True
                self._error = None
                backoff = 5
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        self._offset = max(self._offset, update_id + 1)
                    await self._handle_update(update)
            except asyncio.CancelledError:
                raise
            except TelegramApiError as err:
                self._connected = False
                self._error = err.description
                _LOGGER.warning("Telegram polling failed: %s", err.description)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
            except Exception as err:
                self._connected = False
                self._error = str(err)
                _LOGGER.exception("Unexpected Telegram polling error")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)

    # --- updates -----------------------------------------------------------

    async def _handle_update(self, update: dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
            return
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return
        text = str(message.get("text") or "").strip()
        name = self._chat_name(chat, message.get("from") or {})
        if not await self._authorised(chat_id, name):
            return
        await self._dispatch(chat_id, text, name)

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not isinstance(chat_id, int):
            return
        data = str(callback.get("data") or "")
        name = self._chat_name(chat, callback.get("from") or {})
        if not await self._authorised(chat_id, name):
            return
        # Answering the callback is network work too, so it waits for the
        # authorisation check and only runs for chats that may talk to us.
        client = self._client
        if client is not None:
            await client.async_answer_callback(str(callback.get("id") or ""))
        await self._dispatch(chat_id, data, name)

    async def _authorised(self, chat_id: int, name: str) -> bool:
        allowed = {chat.id for chat in self.store.chats}
        if chat_id in allowed:
            # Only touches the disk when the name actually changed, so the
            # poll loop never waits for a write on ordinary messages.
            await self.store.async_update_chat_name(chat_id, name)
            return True
        # Recording and replying to a stranger happens in its own task: the
        # polling loop must not wait for a store flush (slow disk) or a send
        # (20 s timeout) before it reads the next update. The per-chat and
        # global reply budgets bound how many of these tasks can be sending.
        self._queue_stranger(chat_id, name)
        return False

    def _queue_stranger(self, chat_id: int, name: str) -> None:
        """Queue stranger bookkeeping, merged per chat and capped in total.

        A flood must not pile up background tasks ahead of admin saves: one
        in-flight task per chat id is enough (repeats only re-check the
        budget), the map holds nothing but in-flight tasks, and past the
        cap new chats are shed — the pending list itself is capped anyway.
        """
        existing = self._stranger_tasks.get(chat_id)
        if existing is not None and not existing.done():
            return
        if len(self._stranger_tasks) >= MAX_STRANGER_TASKS:
            for key, task in list(self._stranger_tasks.items()):
                if task.done():
                    del self._stranger_tasks[key]
            if len(self._stranger_tasks) >= MAX_STRANGER_TASKS:
                return
        task = self.hass.async_create_task(self._handle_stranger(chat_id, name))
        self._stranger_tasks[chat_id] = task
        task.add_done_callback(lambda _: self._stranger_tasks.pop(chat_id, None))

    async def _handle_stranger(self, chat_id: int, name: str) -> None:
        changed = await self.store.async_note_chat(chat_id, name)
        if changed:
            _LOGGER.info(
                "New Telegram chat %s (%s) is waiting for approval", chat_id, name
            )
        if self._unauth_reply_due(chat_id):
            await self._send_unauth_notice(chat_id)

    async def _send_unauth_notice(self, chat_id: int) -> None:
        await self.async_send_text(
            chat_id,
            f"Not authorised: this chat's id is {chat_id}.\n"
            "Select the device in the Marstek panel, open Notifications → Chat IDs "
            "and add this id. The chat then only receives that device's alerts and charts.",
        )

    def _unauth_reply_due(self, chat_id: int) -> bool:
        """Rate-limit the "not authorised" reply, per chat and globally.

        Anyone on Telegram can message the bot, so a flood of stranger
        messages must not queue one awaited send (with its 20 s timeout)
        per message ahead of real commands. A chat gets at most one reply
        per interval, the whole bot at most a few per minute, and both
        in-memory trackers are capped so they cannot grow without bound.
        """
        now = time.monotonic()
        last = self._last_unauth.get(chat_id, 0.0)
        if now - last < UNAUTH_REPLY_INTERVAL:
            return False
        # Global sliding window: replies a stranger chat is "due" still wait
        # when the budget for this minute is spent.
        self._unauth_budget = [
            stamp for stamp in self._unauth_budget if now - stamp < 60
        ]
        if len(self._unauth_budget) >= MAX_UNAUTH_REPLIES_PER_MINUTE:
            return False
        self._last_unauth[chat_id] = now
        self._unauth_budget.append(now)
        if len(self._last_unauth) > TRACKED_CHAT_LIMIT:
            oldest = sorted(
                self._last_unauth, key=lambda key: self._last_unauth[key]
            )[: len(self._last_unauth) // 2]
            for key in oldest:
                del self._last_unauth[key]
        return True

    async def _dispatch(self, chat_id: int, text: str, name: str) -> None:
        command, args = parse_command(text)

        if command in ("/start", "/help", "start", "help"):
            await self.async_send_text(
                chat_id,
                HELP_TEXT,
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "📈 Today's energy", "callback_data": "/energy"}]
                    ]
                },
            )
            return
        if command in ("/id", "/chatid"):
            await self.async_send_text(chat_id, f"chat id: {chat_id}")
            return
        if command in ("/energy", "/chart", "/graph"):
            day = self._parse_day(args)
            if day is None:
                await self.async_send_text(
                    chat_id,
                    "Invalid date, or it is later than today. "
                    "Use /energy or /energy 11-30.",
                )
                return
            self._queue_chart(chat_id, day)
            return

        await self.async_send_text(chat_id, HELP_TEXT)

    @staticmethod
    def _chat_name(chat: dict[str, Any], user: dict[str, Any]) -> str:
        name = (
            chat.get("title")
            or " ".join(
                part for part in (user.get("first_name"), user.get("last_name")) if part
            )
            or user.get("username")
            or chat.get("username")
            or ""
        )
        return str(name)[:80]

    # --- dates -------------------------------------------------------------

    def _parse_day(self, args: list[str]) -> date | None:
        """Parse ``/energy`` arguments into a local calendar date."""
        return parse_day(args, dt_util.now().date())

    # --- chart -------------------------------------------------------------

    def _queue_chart(self, chat_id: int, day: date) -> None:
        existing = self._chart_tasks.get(chat_id)
        if existing is not None and not existing.done():
            return
        now = time.monotonic()
        if now - self._last_chart.get(chat_id, 0) < 5:
            return
        self._last_chart[chat_id] = now
        task = self.hass.async_create_task(self._render_and_send(chat_id, day))
        self._chart_tasks[chat_id] = task
        task.add_done_callback(lambda _: self._chart_tasks.pop(chat_id, None))

    async def _render_and_send(self, chat_id: int, day: date) -> None:
        client = self._client
        runtime = self._runtime_for_chat(chat_id)
        if client is None:
            return
        if runtime is None:
            await self.async_send_text(
                chat_id,
                "This chat is not bound to a Marstek device yet. Select the device "
                "in the Marstek panel, then open Notifications → Chat IDs and add "
                "this chat id.",
            )
            return

        await client.async_send_chat_action(chat_id, "upload_photo")
        try:
            result = await async_render_day(
                self.hass,
                runtime.device_id,
                runtime.entities,
                day,
                runtime.name,
            )
            image = await self.hass.async_add_executor_job(result.path.read_bytes)
            caption = self._caption(result)
            await self.async_send_photo(chat_id, image, caption)
        except Exception as err:
            _LOGGER.exception("Could not render the energy chart")
            await self.async_send_text(
                chat_id, f"Could not render the chart: {err.__class__.__name__}: {err}"
            )

    @staticmethod
    def _caption(result: Any) -> str:
        heading = ["Energy", result.day.isoformat()]
        if getattr(result, "device_name", ""):
            heading.append(result.device_name)
        lines = [
            " · ".join(heading),
            f"Charge {result.charge_wh / 1000:.2f} kWh · "
            f"Discharge {result.discharge_wh / 1000:.2f} kWh",
        ]
        if result.start_soc is not None and result.end_soc is not None:
            lines.append(f"SOC {result.start_soc:.0f}% → {result.end_soc:.0f}%")
        return "\n".join(lines)

    # --- sending -----------------------------------------------------------

    async def _wait_turn(self, chat_id: int) -> None:
        now = time.monotonic()
        last = self._last_send.get(chat_id, 0)
        delay = MIN_SEND_INTERVAL - (now - last)
        if delay > 0:
            await asyncio.sleep(delay)
        now = time.monotonic()
        self._last_send[chat_id] = now
        self._prune_send_times(now)

    def _prune_send_times(self, now: float) -> None:
        """Bound the per-chat send-time tracker.

        Every send records a timestamp per chat id, and stranger chats get
        replies too, so the dict has to be attacker-sized: stale entries go
        first, then the oldest half when it still overflows.
        """
        if len(self._last_send) <= TRACKED_CHAT_LIMIT:
            return
        stale = [
            key
            for key, stamp in self._last_send.items()
            if now - stamp > TRACKED_CHAT_MAX_AGE
        ]
        for key in stale:
            del self._last_send[key]
        if len(self._last_send) > TRACKED_CHAT_LIMIT:
            oldest = sorted(
                self._last_send, key=lambda key: self._last_send[key]
            )[: len(self._last_send) // 2]
            for key in oldest:
                del self._last_send[key]

    async def async_send_text(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        client = self._client
        if client is None:
            return
        await self._wait_turn(chat_id)
        try:
            await client.async_send_message(chat_id, text, reply_markup=reply_markup)
        except TelegramApiError as err:
            _LOGGER.warning("Could not send to chat %s: %s", chat_id, err.description)

    async def async_send_photo(self, chat_id: int, image: bytes, caption: str) -> None:
        client = self._client
        if client is None:
            return
        await self._wait_turn(chat_id)
        try:
            await client.async_send_photo(chat_id, image, caption)
        except TelegramApiError as err:
            _LOGGER.warning(
                "Could not send a photo to %s: %s", chat_id, err.description
            )
            raise

    def _runtimes(self) -> list[DeviceRuntime]:
        runtime: Any = self.hass.data.get(DATA_RUNTIME)
        if runtime is None:
            return []
        return [
            item for item in runtime.entries.values() if isinstance(item, DeviceRuntime)
        ]

    def _runtime_for_chat(self, chat_id: int) -> DeviceRuntime | None:
        """The device a chat is bound to, or the only device when unbound.

        Chats are bound in the panel (Notifications → Chat IDs), so with two
        units no chat ever charts or alerts for the wrong one. A chat that has
        no binding yet only resolves when the ambiguity does not exist.
        """
        chat = next((item for item in self.store.chats if item.id == chat_id), None)
        device_id = chat.device_id if chat else ""
        entries = self._runtimes()
        if device_id:
            found = next(
                (item for item in entries if item.device_id == device_id), None
            )
            # A unit whose entry is offline or still retrying has no alert
            # engine, but its recorder history is still chartable, so read the
            # entity ids from the registry instead of refusing the request.
            return found if found is not None else self._registry_runtime(device_id)
        return entries[0] if len(entries) == 1 else None

    def _registry_runtime(self, device_id: str) -> DeviceRuntime | None:
        """Build a read-only runtime for a device with no live entry."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            entry_device, name, entities = async_entry_entities(self.hass, entry)
            if entry_device == device_id:
                return DeviceRuntime(
                    entry_id=entry.entry_id,
                    device_id=device_id,
                    name=name,
                    entities=entities,
                )
        return None

    def _recipients(self, device_id: str | None) -> tuple[Any, ...]:
        chats = self.store.chats
        if device_id is None:
            return chats
        # An unbound chat only hears from a device when there is exactly one,
        # which keeps a single-unit install working without a binding.
        single = len(self._runtimes()) == 1
        return tuple(
            chat
            for chat in chats
            if chat.device_id == device_id or (not chat.device_id and single)
        )

    def recipients_for(self, device_id: str | None) -> tuple[Any, ...]:
        """Chats that would receive this device's alerts right now.

        The panel uses this to tell a configured device from one with nowhere
        to send: a saved level does not mean alerts work when every chat is
        bound to another unit.
        """
        return self._recipients(device_id)

    async def async_broadcast(self, text: str, *, device_id: str | None = None) -> None:
        """Send an alert to the chats bound to ``device_id``."""
        chats = self._recipients(device_id)
        if not chats:
            _LOGGER.debug(
                "No authorised Telegram chats for %s; alert dropped", device_id
            )
            return
        for chat in chats:
            await self.async_send_text(chat.id, text)

    async def async_test_message(
        self, device_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Send a test message to one device's chats and report delivery."""
        results: list[dict[str, Any]] = []
        client = self._client
        for chat in self._recipients(device_id):
            if client is None:
                results.append(
                    {"id": chat.id, "ok": False, "error": "bot not configured"}
                )
                continue
            await self._wait_turn(chat.id)
            try:
                await client.async_send_message(
                    chat.id,
                    "Marstek test message: getting this means the bot token and "
                    "this chat id both work.",
                )
                results.append({"id": chat.id, "ok": True})
            except TelegramApiError as err:
                results.append({"id": chat.id, "ok": False, "error": err.description})
        return results
