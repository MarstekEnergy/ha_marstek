"""Minimal Telegram Bot API client.

Only the calls this integration needs are implemented, on top of Home
Assistant's shared aiohttp session. Long polling is used because a Home
Assistant instance usually has no public HTTPS endpoint for a webhook.
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import TELEGRAM_API

_PROXY_USERINFO_RE = re.compile(r"(https?://)[^@/\s]+@")


def redact_proxy(text: str) -> str:
    """Reduce proxy URLs in error text to scheme://host:port.

    A proxy configured as ``http://user:secret@host:port`` must not leak the
    credentials through timeout or connection error strings, which end up in
    the HA log and in the bot status the panel displays. The user name goes
    too: only where the proxy lives is interesting in a log.
    """
    return _PROXY_USERINFO_RE.sub(r"\1", text)


class TelegramApiError(Exception):
    """A Bot API call was rejected or could not be completed."""

    def __init__(self, description: str, status: int | None = None) -> None:
        super().__init__(description)
        self.description = description
        self.status = status


class TelegramClient:
    """Thin wrapper around the Bot API methods used by the integration."""

    def __init__(self, hass: HomeAssistant, token: str, proxy: str = "") -> None:
        self.hass = hass
        self.token = token
        self.proxy = proxy
        self._session = async_get_clientsession(hass)

    def _url(self, method: str) -> str:
        return f"{TELEGRAM_API}/bot{self.token}/{method}"

    def _redact(self, text: str) -> str:
        """Strip every secret from an error string before it is raised.

        Every exit of ``_call`` routes through here. The token is replaced
        wherever it appears, with or without the ``bot`` URL prefix, so a
        token echoed by an aiohttp error or by the API never survives into
        the log; proxy credentials go the same way.
        """
        if self.token:
            text = text.replace(self.token, "***")
        return redact_proxy(text)

    async def _call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 20,
        form: aiohttp.FormData | None = None,
    ) -> Any:
        """POST to one Bot API method and unwrap the ``result`` field."""
        try:
            async with self._session.post(
                self._url(method),
                data=form if form is not None else payload,
                proxy=self.proxy or None,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                status = response.status
                try:
                    data = await response.json(content_type=None)
                except ValueError:
                    text = await response.text()
                    # Redact the whole body first: truncating before masking
                    # could cut a token or proxy userinfo in half and leave
                    # the fragment in the log.
                    raise TelegramApiError(
                        self._redact(text)[:200] or "invalid response", status
                    ) from None
        except TimeoutError:
            route = self._redact(f"via {self.proxy}") if self.proxy else "directly"
            # from None: the aiohttp cause may carry the request URL, and a
            # traceback log of the chain would leak the bot token with it.
            raise TelegramApiError(
                f"request timed out ({route}): cannot reach api.telegram.org"
            ) from None
        except aiohttp.ClientError as err:
            raise TelegramApiError(self._redact(f"connection failed: {err}")) from None

        if not isinstance(data, dict) or not data.get("ok"):
            description = "unknown error"
            if isinstance(data, dict):
                description = self._redact(str(data.get("description") or description))
            raise TelegramApiError(description, status)
        return data.get("result")

    async def async_get_me(self) -> dict[str, Any]:
        """Return the bot account behind the token."""
        result: dict[str, Any] = await self._call("getMe", timeout=15)
        return result

    async def async_get_updates(self, offset: int) -> list[dict[str, Any]]:
        """Long-poll for updates (server holds the request up to 25 s)."""
        result = await self._call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            },
            timeout=35,
        )
        return result if isinstance(result, list) else []

    async def async_send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        disable_preview: bool = True,
    ) -> dict[str, Any]:
        """Send a plain-text message."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": disable_preview,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        result = await self._call("sendMessage", payload)
        return result if isinstance(result, dict) else {}

    async def async_send_photo(
        self, chat_id: int, image: bytes, caption: str
    ) -> dict[str, Any]:
        """Upload a PNG with a caption."""
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("caption", caption)
        form.add_field("photo", image, filename="energy.png", content_type="image/png")
        result = await self._call("sendPhoto", form=form, timeout=60)
        return result if isinstance(result, dict) else {}

    async def async_send_chat_action(self, chat_id: int, action: str) -> None:
        """Show "typing"/"uploading photo" while the chart is prepared."""
        # Cosmetic only; never fail a command because the hint was rejected.
        with contextlib.suppress(TelegramApiError):
            await self._call(
                "sendChatAction",
                {"chat_id": chat_id, "action": action},
                timeout=10,
            )

    async def async_answer_callback(self, callback_id: str) -> None:
        """Stop the spinner on an inline keyboard button."""
        with contextlib.suppress(TelegramApiError):
            await self._call(
                "answerCallbackQuery", {"callback_query_id": callback_id}, timeout=10
            )
