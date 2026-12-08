"""Tests for the Telegram Bot API client.

The client only adapts Home Assistant's shared aiohttp session, so these tests
replace the session with a fake that can answer, reject, time out or fail and
check what the rest of the integration sees.
"""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from homeassistant.core import HomeAssistant

from custom_components.marstek.telegram.client import (
    TelegramApiError,
    TelegramClient,
)
from custom_components.marstek.telegram.const import TELEGRAM_API

TOKEN = "123456:TEST"  # noqa: S105 - fake bot token


class _Response:
    """One fake Bot API response."""

    def __init__(
        self,
        status: int = 200,
        payload: Any = None,
        *,
        invalid_json: bool = False,
        text: str = "",
    ) -> None:
        self.status = status
        self._payload = payload
        self._invalid_json = invalid_json
        self._text = text

    async def json(self, content_type: str | None = None) -> Any:
        if self._invalid_json:
            raise ValueError("not json")
        return self._payload

    async def text(self) -> str:
        return self._text


class _Post:
    """The async context manager ``aiohttp.ClientSession.post`` returns."""

    def __init__(self, response: _Response, error: Exception | None) -> None:
        self._response = response
        self._error = error

    async def __aenter__(self) -> _Response:
        if self._error is not None:
            raise self._error
        return self._response

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _Session:
    """Records the request and answers with one prepared response."""

    def __init__(
        self, response: _Response | None, error: Exception | None = None
    ) -> None:
        self.response = response
        self.error = error
        self.url = ""
        self.kwargs: dict[str, Any] = {}

    def post(self, url: str, **kwargs: Any) -> _Post:
        self.url = url
        self.kwargs = kwargs
        return _Post(self.response or _Response(), self.error)


def _client(hass: HomeAssistant, proxy: str = "") -> TelegramClient:
    return TelegramClient(hass, TOKEN, proxy=proxy)


def _with_session(client: TelegramClient, session: _Session) -> TelegramClient:
    client._session = session
    return client


async def test_call_unwraps_the_result_and_targets_the_token(
    hass: HomeAssistant,
) -> None:
    """The URL carries the token and the result field is what callers get."""
    session = _Session(_Response(payload={"ok": True, "result": {"id": 42}}))
    client = _with_session(_client(hass), session)

    assert await client._call("getMe", timeout=15) == {"id": 42}
    assert session.url == f"{TELEGRAM_API}/bot{TOKEN}/getMe"
    assert session.kwargs["proxy"] is None
    assert session.kwargs["data"] is None


async def test_call_sends_the_proxy_when_configured(hass: HomeAssistant) -> None:
    session = _Session(_Response(payload={"ok": True, "result": []}))
    client = _with_session(_client(hass, proxy="http://10.0.0.2:3128"), session)

    await client._call("getUpdates", {"offset": 0})

    assert session.kwargs["proxy"] == "http://10.0.0.2:3128"


@pytest.mark.parametrize(
    ("payload", "description"),
    [
        ({"ok": False, "description": "chat not found"}, "chat not found"),
        ({"ok": False}, "unknown error"),
        ({"ok": False, "description": ""}, "unknown error"),
        ([], "unknown error"),
        (None, "unknown error"),
    ],
)
async def test_rejected_calls_raise_with_the_description(
    hass: HomeAssistant, payload: Any, description: str
) -> None:
    """A Bot API error keeps its status and never reads as success."""
    client = _with_session(_client(hass), _Session(_Response(400, payload)))

    with pytest.raises(TelegramApiError) as err:
        await client._call("sendMessage", {})

    assert err.value.description == description
    assert err.value.status == 400


async def test_non_json_reply_reports_the_body(hass: HomeAssistant) -> None:
    """An HTML error page is still a rejection, truncated for the log."""
    client = _with_session(
        _client(hass),
        _Session(_Response(502, invalid_json=True, text="<html>bad</html>")),
    )

    with pytest.raises(TelegramApiError) as err:
        await client.async_get_me()

    assert err.value.description == "<html>bad</html>"
    assert err.value.status == 502


async def test_non_json_reply_without_a_body(hass: HomeAssistant) -> None:
    client = _with_session(_client(hass), _Session(_Response(502, invalid_json=True)))

    with pytest.raises(TelegramApiError) as err:
        await client.async_get_me()

    assert err.value.description == "invalid response"


@pytest.mark.parametrize(
    ("proxy", "route"),
    [("", "directly"), ("http://10.0.0.2:3128", "via http://10.0.0.2:3128")],
)
async def test_a_timeout_names_the_route(
    hass: HomeAssistant, proxy: str, route: str
) -> None:
    """The message has to say whether the proxy or the direct route failed."""
    client = _with_session(
        _client(hass, proxy=proxy), _Session(None, error=TimeoutError("slow"))
    )

    with pytest.raises(TelegramApiError) as err:
        await client.async_get_updates(0)

    assert "timed out" in err.value.description
    assert route in err.value.description


async def test_connection_errors_are_wrapped(hass: HomeAssistant) -> None:
    client = _with_session(
        _client(hass), _Session(None, error=aiohttp.ClientError("no route"))
    )

    with pytest.raises(TelegramApiError, match="connection failed"):
        await client.async_get_me()


async def test_get_me_requires_a_dict_result(hass: HomeAssistant) -> None:
    """A missing result is returned as-is; a dict result passes through."""
    client = _with_session(_client(hass), _Session(_Response(payload={"ok": True})))
    assert await client.async_get_me() is None

    client = _with_session(
        _client(hass), _Session(_Response(payload={"ok": True, "result": {"id": 7}}))
    )
    assert await client.async_get_me() == {"id": 7}


async def test_updates_only_accept_a_list(hass: HomeAssistant) -> None:
    client = _with_session(
        _client(hass), _Session(_Response(payload={"ok": True, "result": {"x": 1}}))
    )
    assert await client.async_get_updates(5) == []

    client = _with_session(
        _client(hass),
        _Session(_Response(payload={"ok": True, "result": [{"update_id": 5}]})),
    )
    assert await client.async_get_updates(5) == [{"update_id": 5}]
    assert client._session.kwargs["data"] == {
        "offset": 5,
        "timeout": 25,
        "allowed_updates": '["message", "callback_query"]',
    }


async def test_send_message_serialises_the_keyboard(hass: HomeAssistant) -> None:
    """Inline keyboards travel as JSON, and a plain send omits the field."""
    session = _Session(_Response(payload={"ok": True, "result": {"message_id": 1}}))
    client = _with_session(_client(hass), session)
    markup = {"inline_keyboard": [[{"text": "Retry", "callback_data": "retry"}]]}

    assert await client.async_send_message(
        7, "hello", reply_markup=markup, disable_preview=False
    ) == {"message_id": 1}
    assert session.kwargs["data"] == {
        "chat_id": 7,
        "text": "hello",
        "disable_web_page_preview": False,
        "reply_markup": '{"inline_keyboard": [[{"text": "Retry", "callback_data": '
        '"retry"}]]}',
    }

    await client.async_send_message(7, "again")
    assert "reply_markup" not in session.kwargs["data"]


async def test_send_photo_uploads_a_form(hass: HomeAssistant) -> None:
    """The PNG goes as multipart, not as JSON."""
    session = _Session(_Response(payload={"ok": True, "result": {"message_id": 2}}))
    client = _with_session(_client(hass), session)

    assert await client.async_send_photo(9, b"\x89PNG", "caption") == {"message_id": 2}

    form = session.kwargs["data"]
    assert isinstance(form, aiohttp.FormData)
    fields = {field[0]["name"]: field[0] for field in form._fields}
    assert set(fields) == {"chat_id", "caption", "photo"}
    assert fields["photo"]["filename"] == "energy.png"


@pytest.mark.parametrize("method", ["async_send_chat_action", "async_answer_callback"])
async def test_chat_hints_never_fail_the_command(
    hass: HomeAssistant, method: str
) -> None:
    """A rejected hint is cosmetic; the caller must not see the error."""
    client = _with_session(
        _client(hass), _Session(_Response(400, {"ok": False, "description": "no"}))
    )

    if method == "async_send_chat_action":
        await client.async_send_chat_action(7, "typing")
    else:
        await client.async_answer_callback("cb-1")

    assert client._session.kwargs["data"]


async def test_client_uses_the_shared_home_assistant_session(
    hass: HomeAssistant,
) -> None:
    """The integration must not open its own aiohttp session."""
    client = _client(hass)
    assert isinstance(client._session, aiohttp.ClientSession)
    assert client._url("getMe") == f"{TELEGRAM_API}/bot{TOKEN}/getMe"
    assert client.token == TOKEN
    assert client.proxy == ""
