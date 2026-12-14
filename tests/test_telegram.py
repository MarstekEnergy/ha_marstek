"""Unit tests for the Marstek Telegram helpers that do not need a running HA."""

from __future__ import annotations

import contextlib
import os
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import ClassVar

import pytest

from custom_components.marstek.telegram import alerts as alerts_mod
from custom_components.marstek.telegram.bot import (
    MarstekTelegramBot,
    parse_command,
    parse_day,
)
from custom_components.marstek.telegram.chart import (
    _power_axis,
    _time_ticks,
    split_by_signed,
)
from custom_components.marstek.telegram.settings import (
    DeviceSettings,
    SettingsError,
    Threshold,
    parse_chats,
    parse_proxy,
    parse_repeat,
    parse_thresholds,
)


@pytest.fixture(autouse=True)
def _fresh_telegram_storage(hass):
    """Drop the shared settings file: writes are real now, not in-memory."""
    path = hass.config.path(".storage", "marstek.telegram")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    yield
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def test_thresholds_defaults_and_disabled_rows() -> None:
    """Disabled rows keep their value and are ignored by the ordering check."""
    parsed = parse_thresholds(
        [
            {"value": 75, "enabled": True},
            {"value": 60, "enabled": False},
            {"value": 50, "enabled": True},
            {"value": 25, "enabled": True},
            {"value": 5, "enabled": True},
        ]
    )
    assert [item.value for item in parsed if item.enabled] == [75, 50, 25, 5]
    assert parsed[1].enabled is False


@pytest.mark.parametrize(
    "raw",
    [
        [50, 75, 25],  # not descending
        [50, 50, 25],  # duplicate
        [101, 50, 25],  # out of range
        [{"value": 50, "enabled": False}],  # nothing enabled
        [],
    ],
)
def test_thresholds_reject_invalid_rows(raw: list[object]) -> None:
    """Invalid submissions raise a SettingsError the websocket can report."""
    with pytest.raises(SettingsError):
        parse_thresholds(raw)


def test_chats_dedupe_and_skip_zero() -> None:
    """Chat ids are deduplicated; 0 is not a usable chat."""
    chats = parse_chats([1, 1, 0, {"id": -100, "name": "Group"}])
    assert [(chat.id, chat.name) for chat in chats] == [(1, ""), (-100, "Group")]


def test_chats_reject_non_integer() -> None:
    """A string chat id is rejected instead of being coerced silently."""
    with pytest.raises(SettingsError):
        parse_chats(["123"])


def test_repeat_bounds() -> None:
    """Repeat minutes accept 0 (off) and 1440, reject negatives."""
    assert parse_repeat(0) == 0
    assert parse_repeat(1440) == 1440
    with pytest.raises(SettingsError):
        parse_repeat(-1)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        (None, ""),
        ("   ", ""),
        ("127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http://192.168.1.5:7890", "http://192.168.1.5:7890"),
        ("https://proxy.lan:8443", "https://proxy.lan:8443"),
    ],
)
def test_proxy_accepts_http_addresses(raw, expected) -> None:
    """A bare host:port is filled in with http://, empty means direct."""
    assert parse_proxy(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["socks5://127.0.0.1:7890", "http://proxy.lan", "http://:7890", 42],
)
def test_proxy_rejects_invalid(raw) -> None:
    """aiohttp needs an http(s) URL with a host and a port."""
    with pytest.raises(SettingsError):
        parse_proxy(raw)


def test_caption_reads_soc_in_time_order() -> None:
    """The arrow follows the day: a draining pack reads high -> low."""
    result = SimpleNamespace(
        day=date(2026, 12, 2),
        device_name="Marstek VenusE 3.0 v1517",
        charge_wh=0.0,
        discharge_wh=330_000.0,
        start_soc=88.0,
        end_soc=84.0,
    )
    lines = MarstekTelegramBot._caption(result).splitlines()
    assert lines[0] == "Energy · 2026-12-02 · Marstek VenusE 3.0 v1517"
    assert lines[1] == "Charge 0.00 kWh · Discharge 330.00 kWh"
    assert lines[2] == "SOC 88% → 84%"


def test_split_by_signed_keeps_the_battery_sign() -> None:
    """bat_power is already signed, so the halves are just its signs."""
    power = [(0.0, 500.0), (1000.0, 0.0), (2000.0, -300.0)]
    charge, discharge = split_by_signed(power)
    assert charge == [(0.0, 500.0), (1000.0, 0.0), (2000.0, 0.0)]
    assert discharge == [(0.0, 0.0), (1000.0, 0.0), (2000.0, -300.0)]


def test_power_axis_follows_the_data() -> None:
    """The W axis scales to the readings instead of a fixed +/-100 band."""
    low, high, step = _power_axis(-340.0, 780.0)
    assert low < -340
    assert high > 780
    assert low % step == 0 and high % step == 0
    assert 3 <= round((high - low) / step) <= 8


def test_power_axis_handles_an_empty_day() -> None:
    """Nothing plotted still needs a sane axis."""
    assert _power_axis(0.0, 0.0) == (-100.0, 100.0, 50.0)


def test_time_ticks_snap_to_the_clock() -> None:
    """A 16 h window gets 2 h ticks on the clock, not at 00:04."""
    from homeassistant.util import dt as dt_util

    dt_util.set_default_time_zone(UTC)
    start = datetime(2026, 12, 1, 0, 0, 6, tzinfo=UTC)
    end = datetime(2026, 12, 1, 16, 6, tzinfo=UTC)
    ticks = _time_ticks(start.timestamp() * 1000, end.timestamp() * 1000)
    labels = [
        datetime.fromtimestamp(when / 1000, UTC).strftime("%H:%M") for when in ticks
    ]
    assert labels == [
        "02:00",
        "04:00",
        "06:00",
        "08:00",
        "10:00",
        "12:00",
        "14:00",
        "16:00",
    ]


def test_time_ticks_keep_midnight_for_a_whole_day() -> None:
    """A window that starts on the hour keeps that tick, so a day opens at 00:00."""
    from homeassistant.util import dt as dt_util

    dt_util.set_default_time_zone(UTC)
    start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    ticks = _time_ticks(start.timestamp() * 1000, end.timestamp() * 1000)
    labels = [
        datetime.fromtimestamp(when / 1000, UTC).strftime("%H:%M") for when in ticks
    ]
    assert labels[0] == "00:00"
    assert labels[-1] == "22:00"
    assert len(labels) == 12


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/energy", ("/energy", [])),
        ("/energy@haoyu97_bot", ("/energy", [])),
        ("/ENERGY@haoyu97_bot 11-30", ("/energy", ["11-30"])),
        ("/id@demo_bot", ("/id", [])),
        ("", ("", [])),
        ("   ", ("", [])),
    ],
)
def test_parse_command_strips_the_group_mention(text, expected) -> None:
    """Group commands arrive as /cmd@bot, so they must still be recognised."""
    assert parse_command(text) == expected


def test_time_ticks_use_quarters_for_short_windows() -> None:
    """An hour of data still gets several labels."""
    from homeassistant.util import dt as dt_util

    dt_util.set_default_time_zone(UTC)
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    end = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    ticks = _time_ticks(start.timestamp() * 1000, end.timestamp() * 1000)
    labels = [
        datetime.fromtimestamp(when / 1000, UTC).strftime("%H:%M") for when in ticks
    ]
    assert labels == ["09:00", "09:15", "09:30", "09:45"]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], date(2026, 12, 1)),
        (["today"], date(2026, 12, 1)),
        (["2026-11-30"], date(2026, 11, 30)),
        (["11-30"], date(2026, 11, 30)),
        (["30.11"], date(2026, 11, 30)),
        (["30.11.2025"], date(2025, 11, 30)),
    ],
)
def test_parse_day_accepts_documented_forms(args: list[str], expected: date) -> None:
    """The command accepts the formats advertised in the help text."""
    assert parse_day(args, date(2026, 12, 1)) == expected


@pytest.mark.parametrize("args", [["2026-12-02"], ["12-02"], ["nonsense"], ["32.11"]])
def test_parse_day_rejects_future_and_garbage(args: list[str]) -> None:
    """Future dates and malformed input are rejected."""
    assert parse_day(args, date(2026, 12, 1)) is None


async def test_settings_store_roundtrip(hass) -> None:
    """Settings survive a fresh Store load, and names are kept for chats."""
    from custom_components.marstek.telegram.settings import Chat, SettingsStore

    store = SettingsStore(hass)
    await store.async_load()
    await store.async_set_bot(token="123:abc", username="demo_bot")  # noqa: S106
    await store.async_set_chats((Chat(42, "Alice"),))
    await store.async_set_device(
        "device-1",
        {"thresholds": [75, 50, 25], "only_discharging": False, "repeat_minutes": 0},
    )

    again = SettingsStore(hass)
    await again.async_load()
    assert again.token == "123:abc"  # noqa: S105
    assert again.username == "demo_bot"
    assert [(chat.id, chat.name) for chat in again.chats] == [(42, "Alice")]
    settings = again.device("device-1")
    assert [item.value for item in settings.thresholds] == [75, 50, 25]
    assert settings.only_discharging is False
    assert settings.repeat_minutes == 0


async def test_websocket_settings_roundtrip(hass, hass_ws_client) -> None:
    """The panel API stores thresholds and returns them in the snapshot."""
    from custom_components.marstek.telegram import async_setup_telegram

    await async_setup_telegram(hass)
    client = await hass_ws_client(hass)

    await client.send_json({"id": 1, "type": "marstek/telegram/get"})
    message = await client.receive_json()
    assert message["success"] is True
    assert message["result"]["bot"]["has_token"] is False
    assert message["result"]["device"] is None

    await client.send_json(
        {
            "id": 2,
            "type": "marstek/telegram/set",
            "device_id": "dev-1",
            "alerts": {"thresholds": [50, 25, 10], "repeat_minutes": 10},
        }
    )
    message = await client.receive_json()
    assert message["success"] is True
    device = message["result"]["device"]
    assert [item["value"] for item in device["thresholds"]] == [50, 25, 10]
    assert device["repeat_minutes"] == 10

    await client.send_json(
        {"id": 3, "type": "marstek/telegram/get", "device_id": "dev-1"}
    )
    message = await client.receive_json()
    assert message["result"]["device"]["thresholds"][0]["value"] == 50
    # No config entry was set up here, so no alert engine is attached.
    assert message["result"]["device"]["tracked"] is False
    # A level is stored, but no chat is bound, so nothing could be delivered.
    assert message["result"]["device"]["has_recipients"] is False

    await client.send_json(
        {
            "id": 4,
            "type": "marstek/telegram/set",
            "bot": {"proxy": "10.0.0.9:7890"},
        }
    )
    message = await client.receive_json()
    assert message["success"] is True
    assert message["result"]["bot"]["proxy"] == "http://10.0.0.9:7890"

    await client.send_json(
        {
            "id": 5,
            "type": "marstek/telegram/set",
            "bot": {"proxy": "socks5://10.0.0.9:7890"},
        }
    )
    message = await client.receive_json()
    assert message["success"] is False
    assert message["error"]["code"] == "invalid_proxy"

    await client.send_json(
        {
            "id": 6,
            "type": "marstek/telegram/set",
            "device_id": "dev-1",
            "bot": {"chats": [42]},
        }
    )
    message = await client.receive_json()
    assert message["success"] is True
    # Binding a chat to the device is what makes the alert deliverable.
    assert message["result"]["device"]["has_recipients"] is True


async def test_websocket_get_requires_admin(hass, hass_ws_client) -> None:
    """A plain user may not read the bot settings or save anything."""
    from pytest_homeassistant_custom_component.common import MockUser

    from custom_components.marstek.telegram import async_setup_telegram

    await async_setup_telegram(hass)

    user = MockUser(id="plain-user", name="Plain").add_to_hass(hass)
    refresh = await hass.auth.async_create_refresh_token(
        user, client_id="http://localhost:8123"
    )
    plain = await hass_ws_client(
        hass, access_token=hass.auth.async_create_access_token(refresh)
    )

    # The snapshot carries the proxy URL, which may hold credentials, so the
    # read is admin-only exactly like the write.
    await plain.send_json({"id": 1, "type": "marstek/telegram/get"})
    message = await plain.receive_json()
    assert message["success"] is False
    assert message["error"]["code"] == "unauthorized"

    await plain.send_json(
        {
            "id": 2,
            "type": "marstek/telegram/set",
            "device_id": "dev-1",
            "alerts": {"alerts_enabled": True},
        }
    )
    message = await plain.receive_json()
    assert message["success"] is False
    assert message["error"]["code"] == "unauthorized"


async def test_websocket_set_validates_before_persisting(
    hass, hass_ws_client, monkeypatch
) -> None:
    """A rejected chats/thresholds row must not leave a token half-saved."""
    from custom_components.marstek.telegram import async_setup_telegram
    from custom_components.marstek.telegram.const import DATA_RUNTIME

    await async_setup_telegram(hass)
    runtime = hass.data[DATA_RUNTIME]

    async def fake_validate(token: str, proxy: str | None = None) -> str:
        return "demo_bot"

    monkeypatch.setattr(runtime.bot, "async_validate_token", fake_validate)
    client = await hass_ws_client(hass)

    # Token first, then an invalid threshold row: nothing may be persisted,
    # or the panel would show failure while the restart silently uses it.
    await client.send_json(
        {
            "id": 1,
            "type": "marstek/telegram/set",
            "device_id": "dev-1",
            "bot": {"token": "123456:new"},
            "alerts": {"thresholds": [75, 75]},
        }
    )
    message = await client.receive_json()
    assert message["success"] is False
    assert message["error"]["code"] == "invalid_thresholds"
    assert runtime.store.token == ""

    await client.send_json(
        {
            "id": 2,
            "type": "marstek/telegram/set",
            "device_id": "dev-1",
            "bot": {"token": "123456:new", "chats": ["42"]},
        }
    )
    message = await client.receive_json()
    assert message["success"] is False
    assert message["error"]["code"] == "invalid_chats"
    assert runtime.store.token == ""

    # The valid part alone goes through and is persisted.
    await client.send_json(
        {
            "id": 3,
            "type": "marstek/telegram/set",
            "bot": {"token": "123456:new"},
        }
    )
    message = await client.receive_json()
    assert message["success"] is True
    assert runtime.store.token == "123456:new"  # noqa: S105


def test_unauth_replies_are_bounded_per_chat_and_globally() -> None:
    """Stranger replies respect both the per-chat interval and a global budget."""
    from types import SimpleNamespace

    from custom_components.marstek.telegram.bot import MarstekTelegramBot
    from custom_components.marstek.telegram.const import (
        MAX_UNAUTH_REPLIES_PER_MINUTE,
    )

    bot = MarstekTelegramBot(SimpleNamespace(), SimpleNamespace())

    # One chat gets a single reply per interval (and consumes one budget slot).
    assert bot._unauth_reply_due(1) is True
    assert bot._unauth_reply_due(1) is False

    # Distinct chats pass the per-chat check but share a global budget.
    for chat_id in range(2, 1 + MAX_UNAUTH_REPLIES_PER_MINUTE):
        assert bot._unauth_reply_due(chat_id) is True
    assert bot._unauth_reply_due(999) is False

    # The budget is a sliding minute, so the clock frees it again.
    bot._unauth_budget = [stamp - 61 for stamp in bot._unauth_budget]
    assert bot._unauth_reply_due(999) is True


def test_send_time_tracker_is_capped() -> None:
    """The per-chat send timestamps cannot grow without bound."""
    from types import SimpleNamespace

    from custom_components.marstek.telegram.bot import MarstekTelegramBot
    from custom_components.marstek.telegram.const import (
        TRACKED_CHAT_LIMIT,
        TRACKED_CHAT_MAX_AGE,
    )

    bot = MarstekTelegramBot(SimpleNamespace(), SimpleNamespace())
    now = 10_000.0
    for chat_id in range(TRACKED_CHAT_LIMIT + 200):
        bot._last_send[chat_id] = now

    bot._prune_send_times(now)

    assert len(bot._last_send) <= TRACKED_CHAT_LIMIT
    # Recent entries survive; stale ones go first.
    assert TRACKED_CHAT_LIMIT + 199 in bot._last_send

    for chat_id in range(TRACKED_CHAT_LIMIT + 200):
        bot._last_send[chat_id] = now - TRACKED_CHAT_MAX_AGE - 1
    bot._prune_send_times(now)
    assert not bot._last_send


async def test_settings_file_is_private_and_tightened(hass) -> None:
    """The token file is written 0600 and an old 0644 file is pulled back."""
    import json as json_mod
    import os
    import stat

    from custom_components.marstek.telegram.settings import SettingsStore

    store = SettingsStore(hass)
    await store.async_load()

    # An older file at 0644 is tightened by the first commit.
    store.stage_bot(token="123:new", username="demo_bot")  # noqa: S106
    await store.async_save_verified()
    mode = stat.S_IMODE(os.stat(store._store.path).st_mode)
    assert mode == 0o600

    # On load, a file left at 0644 by an older version is tightened too.
    os.chmod(store._store.path, 0o644)
    again = SettingsStore(hass)
    await again.async_load()
    mode = stat.S_IMODE(os.stat(again._store.path).st_mode)
    assert mode == 0o600
    assert again.token == "123:new"  # noqa: S105

    # The on-disk payload stays in the shape the settings file advertises.
    with open(store._store.path, encoding="utf-8") as file:
        stored = json_mod.load(file)
    assert stored["data"]["bot"]["token"] == "123:new"  # noqa: S105


async def test_staged_edits_commit_once(hass, monkeypatch) -> None:
    """stage_* mutates memory only; one commit writes the whole edit."""
    import json as json_mod

    from custom_components.marstek.telegram import settings as settings_mod
    from custom_components.marstek.telegram.settings import Chat, SettingsStore

    store = SettingsStore(hass)
    await store.async_load()

    writes: list[tuple[str, str, bool]] = []
    real_write = settings_mod.write_utf8_file

    def fake_write(path: str, text: str, private: bool = False, mode: str = "w"):
        writes.append((path, text, private))
        real_write(path, text, private=private, mode=mode)

    monkeypatch.setattr(
        "custom_components.marstek.telegram.settings.write_utf8_file",
        fake_write,
    )

    store.stage_bot(
        token="123:new",  # noqa: S106
        username="demo_bot",
        proxy="http://10.0.0.9:7890",
    )
    store.stage_device_chats("dev-1", (Chat(42, "Alice"),))
    store.stage_device("dev-1", {"thresholds": [50]})
    assert not writes

    await store.async_save()
    assert len(writes) == 1
    _path, text, private = writes[0]
    assert private is True
    payload = json_mod.loads(text)
    assert payload["version"] == 1
    assert payload["data"]["bot"]["token"] == "123:new"  # noqa: S105
    assert payload["data"]["bot"]["proxy"] == "http://10.0.0.9:7890"
    assert payload["data"]["bot"]["chats"][0]["device_id"] == "dev-1"
    assert payload["data"]["devices"]["dev-1"]["thresholds"][0]["value"] == 50


async def test_async_save_verified_detects_a_failed_flush(hass, monkeypatch) -> None:
    """A write that never reaches the disk must not read as success."""
    from custom_components.marstek.telegram.settings import (
        SettingsStore,
        StoreWriteError,
    )

    store = SettingsStore(hass)
    await store.async_load()
    store.stage_bot(token="123:new", username="demo_bot")  # noqa: S106

    def failing_write(path: str, data: str, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        "custom_components.marstek.telegram.settings.write_utf8_file",
        failing_write,
    )
    with pytest.raises(StoreWriteError):
        await store.async_save_verified()
    monkeypatch.undo()
    # The failed commit rolled memory back to the on-disk state in its own
    # transaction, so the running process is not ahead of the file.
    assert store.token == ""

    # A real write passes the verification and lands as the Store-shaped
    # JSON on disk (the harness serves Store.async_load from memory, so the
    # proof here reads the file directly).
    again = SettingsStore(hass)
    await again.async_load()
    again.stage_bot(token="456:new", username="demo_bot")  # noqa: S106
    await again.async_save_verified()

    import json as json_mod

    with open(again._store.path, encoding="utf-8") as file:
        stored = json_mod.load(file)
    assert stored["version"] == 1
    assert stored["data"]["bot"]["token"] == "456:new"  # noqa: S105
    assert stored["data"]["bot"]["username"] == "demo_bot"


async def test_unauth_reply_runs_off_the_poll_loop(hass) -> None:
    """Stranger recording and replying happen off the polling loop."""
    import asyncio

    from custom_components.marstek.telegram.bot import MarstekTelegramBot

    class _Store:
        chats = ()
        noted: ClassVar[list[tuple[int, str]]] = []

        async def async_note_chat(self, chat_id: int, name: str) -> bool:
            self.noted.append((chat_id, name))
            return True

        async def async_update_chat_name(self, chat_id: int, name: str) -> None:
            return None

    store = _Store()
    bot = MarstekTelegramBot(hass, store)
    sent: list[int] = []
    release = asyncio.Event()

    async def fake_send(chat_id: int, text: str, **kwargs: object) -> None:
        sent.append(chat_id)
        await release.wait()

    bot.async_send_text = fake_send  # type: ignore[method-assign]

    # _authorised returns while the send is still parked on our event: an
    # awaited reply or registration write would hit the timeout instead.
    await asyncio.wait_for(bot._authorised(555, "Stranger"), 5)
    assert not release.is_set()
    release.set()
    await hass.async_block_till_done()
    assert store.noted == [(555, "Stranger")]
    assert sent == [555]


async def test_stranger_tasks_are_merged_and_capped(hass) -> None:
    """One in-flight task per chat; past the cap new chats are shed."""
    import asyncio

    from custom_components.marstek.telegram.bot import MarstekTelegramBot
    from custom_components.marstek.telegram.const import MAX_STRANGER_TASKS

    class _Store:
        chats = ()
        noted: ClassVar[list[tuple[int, str]]] = []
        gate: ClassVar[asyncio.Event]

        async def async_note_chat(self, chat_id: int, name: str) -> bool:
            # Park inside the task: only in-flight tasks sit in the map.
            await self.gate.wait()
            self.noted.append((chat_id, name))
            return True

        async def async_update_chat_name(self, chat_id: int, name: str) -> None:
            return None

    _Store.gate = asyncio.Event()
    store = _Store()
    bot = MarstekTelegramBot(hass, store)
    gate = _Store.gate

    # A second message from the same chat merges into the running task.
    bot._queue_stranger(1, "Stranger")
    first = bot._stranger_tasks[1]
    bot._queue_stranger(1, "Stranger")
    assert bot._stranger_tasks[1] is first

    # Distinct chats fill the cap; past it, new chats are shed entirely.
    for chat_id in range(2, MAX_STRANGER_TASKS + 2):
        bot._queue_stranger(chat_id, "Stranger")
    assert len(bot._stranger_tasks) <= MAX_STRANGER_TASKS
    bot._queue_stranger(999, "Stranger")
    assert 999 not in bot._stranger_tasks

    gate.set()
    await hass.async_block_till_done()
    assert len(store.noted) <= MAX_STRANGER_TASKS
    assert len(bot._stranger_tasks) == 0


async def test_callback_answers_only_after_authorisation(hass) -> None:
    """The callback is answered after the chat check, never before."""
    from custom_components.marstek.telegram.bot import MarstekTelegramBot

    class _Store:
        chats = ()

        async def async_note_chat(self, chat_id: int, name: str) -> bool:
            return True

        async def async_update_chat_name(self, chat_id: int, name: str) -> None:
            return None

    store = _Store()
    bot = MarstekTelegramBot(hass, store)
    order: list[str] = []

    class _Client:
        async def async_answer_callback(self, callback_id: str) -> None:
            order.append("answer")

    bot._client = _Client()  # type: ignore[assignment]

    async def fake_send(chat_id: int, text: str, **kwargs: object) -> None:
        order.append("notice")

    bot.async_send_text = fake_send  # type: ignore[method-assign]

    # A stranger gets the notice, but the callback is never confirmed.
    await bot._handle_callback({"id": "cb-1", "message": {"chat": {"id": 7}}})
    await hass.async_block_till_done()
    assert order == ["notice"]


async def test_unbound_chat_never_inherits_a_single_device(hass) -> None:
    """A chat must be approved under a device; one unit is not adopted implicitly."""
    from custom_components.marstek.telegram.bot import MarstekTelegramBot
    from custom_components.marstek.telegram.const import DATA_RUNTIME
    from custom_components.marstek.telegram.runtime import DeviceRuntime
    from custom_components.marstek.telegram.settings import Chat

    class _Store:
        chats = (Chat(1, "Unbound"), Chat(2, "Bound", "dev-1"))

    device = DeviceRuntime(entry_id="entry-1", device_id="dev-1", name="Venus")
    hass.data[DATA_RUNTIME] = SimpleNamespace(entries={"entry-1": device})
    bot = MarstekTelegramBot(hass, _Store())

    # The unbound chat is neither a recipient nor chartable, even when only
    # one device exists.
    assert [chat.id for chat in bot._recipients("dev-1")] == [2]
    assert bot._runtime_for_chat(1) is None
    assert bot._runtime_for_chat(2) is device


async def test_cancelled_save_still_reconfigures(hass, monkeypatch) -> None:
    """A request cancelled mid-write must not strand the new token."""
    import asyncio
    import contextlib
    import threading

    from custom_components.marstek.telegram import (
        _ws_settings_set,
        async_setup_telegram,
    )
    from custom_components.marstek.telegram import settings as settings_mod
    from custom_components.marstek.telegram.const import DATA_RUNTIME

    await async_setup_telegram(hass)
    runtime = hass.data[DATA_RUNTIME]
    store = runtime.store

    async def fake_validate(token: str, proxy: str | None = None) -> str:
        return "demo_bot"

    monkeypatch.setattr(runtime.bot, "async_validate_token", fake_validate)

    save_started = threading.Event()
    release = threading.Event()
    real_write = settings_mod.write_utf8_file

    def gated_write(path: str, text: str, private: bool = False, mode: str = "w"):
        # Park the executor write on our event: the handler can be cancelled
        # while the thread is mid-write.
        save_started.set()
        release.wait()
        real_write(path, text, private=private, mode=mode)

    monkeypatch.setattr(settings_mod, "write_utf8_file", gated_write)
    reconfigured: list[bool] = []

    async def fake_reconfigure() -> None:
        reconfigured.append(True)

    monkeypatch.setattr(runtime.bot, "async_reconfigure", fake_reconfigure)

    class _User:
        is_admin = True

    class _Connection:
        user = _User()

        def send_result(self, msg_id: int, result: object) -> None:
            pass

        def send_error(self, msg_id: int, code: str, message: str) -> None:
            pass

    msg = {"id": 1, "type": "marstek/telegram/set", "bot": {"token": "123456:new"}}
    # __wrapped__ skips @async_response's scheduling wrapper, which returns
    # None; the test drives the inner coroutine so it can cancel it.
    handler = hass.async_create_task(
        _ws_settings_set.__wrapped__(hass, _Connection(), msg)
    )
    await hass.async_add_executor_job(save_started.wait)
    # The client disappears while the write is parked on our event.
    handler.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await handler
    assert reconfigured == []

    release.set()
    await hass.async_block_till_done()
    # The detached task carried the commit through to the running bot.
    assert reconfigured == [True]
    assert store.token == "123456:new"  # noqa: S105


async def test_first_save_creates_storage_dir(hass) -> None:
    """A brand-new environment without .storage still saves successfully."""
    import os
    import shutil

    from custom_components.marstek.telegram.settings import SettingsStore

    shutil.rmtree(hass.config.path(".storage"), ignore_errors=True)
    store = SettingsStore(hass)
    await store.async_load()
    store.stage_bot(token="123:first", username="demo_bot")  # noqa: S106
    await store.async_save_verified()
    assert os.path.exists(store._store.path)
    assert store.token == "123:first"  # noqa: S105


async def test_overlapping_saves_second_survives_first_failure(
    hass, monkeypatch
) -> None:
    """A failed first save must not wipe a second save that waited on the lock."""
    import asyncio
    import json as json_mod
    import threading

    from custom_components.marstek.telegram import (
        _ws_settings_set,
        async_setup_telegram,
    )
    from custom_components.marstek.telegram import settings as settings_mod
    from custom_components.marstek.telegram.const import DATA_RUNTIME

    await async_setup_telegram(hass)
    runtime = hass.data[DATA_RUNTIME]
    store = runtime.store

    real_write = settings_mod.write_utf8_file
    calls: list[str] = []
    fail_gate = threading.Event()

    def flaky_write(path: str, text: str, private: bool = False, mode: str = "w"):
        calls.append(text)
        if len(calls) == 1:
            # The first save holds the write lock while its thread "hangs".
            fail_gate.wait(timeout=5)
            raise OSError("disk full")
        real_write(path, text, private=private, mode=mode)

    monkeypatch.setattr(
        "custom_components.marstek.telegram.settings.write_utf8_file",
        flaky_write,
    )

    class _User:
        is_admin = True

    class _Connection:
        def __init__(self) -> None:
            self.user = _User()
            self.error: str | None = None
            self.result: object | None = None

        def send_result(self, msg_id: int, result: object) -> None:
            self.result = result

        def send_error(self, msg_id: int, code: str, message: str) -> None:
            self.error = code

    conn_a = _Connection()
    conn_b = _Connection()
    msg_a = {
        "id": 1,
        "type": "marstek/telegram/set",
        "device_id": "dev-1",
        "alerts": {"thresholds": [60]},
    }
    msg_b = {
        "id": 2,
        "type": "marstek/telegram/set",
        "device_id": "dev-1",
        "alerts": {"thresholds": [40]},
    }

    handler_a = hass.async_create_task(
        _ws_settings_set.__wrapped__(hass, conn_a, msg_a)
    )
    # Wait until A holds the lock inside the hung write.
    for _ in range(200):
        if calls:
            break
        await asyncio.sleep(0.01)
    assert calls, "first save never reached the writer"
    handler_b = hass.async_create_task(
        _ws_settings_set.__wrapped__(hass, conn_b, msg_b)
    )
    await asyncio.sleep(0.05)
    fail_gate.set()

    await asyncio.wait_for(asyncio.gather(handler_a, handler_b), 10)

    # A failed and reported failure; B waited, staged on top of the rolled-
    # back state, and succeeded with its own value — not a stale one.
    assert conn_a.error == "save_failed"
    assert conn_b.result is not None and conn_b.error is None
    assert [item.value for item in store.device("dev-1").thresholds] == [40]
    with open(store._store.path, encoding="utf-8") as file:
        stored = json_mod.load(file)["data"]
    assert [item["value"] for item in stored["devices"]["dev-1"]["thresholds"]] == [40]


async def test_pending_chats_are_capped_and_expire(hass) -> None:
    """A flood of stranger chats is capped; stale rows are dropped."""
    import time as time_mod

    from custom_components.marstek.telegram.const import (
        MAX_PENDING_CHATS,
        PENDING_CHAT_TTL_DAYS,
    )
    from custom_components.marstek.telegram.settings import SettingsStore

    store = SettingsStore(hass)
    await store.async_load()
    for chat_id in range(1, MAX_PENDING_CHATS + 11):
        await store.async_note_chat(chat_id, "stranger")

    assert len(store.pending_chats) == MAX_PENDING_CHATS
    ids = {chat.id for chat in store.pending_chats}
    assert 1 not in ids
    assert MAX_PENDING_CHATS + 10 in ids

    # A row older than the TTL is purged by the next note, not resurrected.
    store._data["pending_chats"][str(MAX_PENDING_CHATS + 10)]["first_seen"] = (
        time_mod.time() - (PENDING_CHAT_TTL_DAYS + 1) * 86400
    )
    await store.async_note_chat(9999, "newcomer")

    ids = {chat.id for chat in store.pending_chats}
    assert MAX_PENDING_CHATS + 10 not in ids
    assert 9999 in ids
    assert len(store.pending_chats) <= MAX_PENDING_CHATS


# --- low battery alerts ---------------------------------------------------

SOC = "sensor.venus_battery_soc"
STATUS = "sensor.venus_battery_status"


class _Store:
    """Stand-in for SettingsStore: one device with swappable settings."""

    def __init__(self, settings: DeviceSettings) -> None:
        self.settings = settings

    def device(self, device_id: str) -> DeviceSettings:
        return self.settings


class _Bot:
    """Stand-in for the bot: records what would have been sent."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def async_broadcast(self, text: str, *, device_id: str | None = None) -> None:
        self.messages.append(text)


def _alerts(
    hass,
    settings: DeviceSettings,
    *,
    with_status: bool = True,
    extra: dict[str, str] | None = None,
):
    entities = {"battery_soc": SOC}
    if with_status:
        entities["battery_status"] = STATUS
    entities.update(extra or {})
    store = _Store(settings)
    bot = _Bot()
    alerts = alerts_mod.LowBatteryAlerts(
        hass, "dev-1", entities, store, bot, name="Venus E"
    )
    return alerts, store, bot


def _state(hass, soc: float | None = None, status: str | None = None) -> None:
    if soc is not None:
        hass.states.async_set(SOC, str(soc))
    if status is not None:
        hass.states.async_set(STATUS, status)


async def test_alert_fires_once_per_downward_crossing(hass) -> None:
    """A big drop produces one message for the lowest crossed threshold."""
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(
            only_discharging=False,
            thresholds=(Threshold(50), Threshold(25)),
        ),
    )
    _state(hass, 80, "selling")
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
        assert bot.messages[0].splitlines()[0] == "Low battery · Venus E · 50%"

        _state(hass, 48)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        _state(hass, 30)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        _state(hass, 24)
        await hass.async_block_till_done()
        assert len(bot.messages) == 2
        assert bot.messages[1].splitlines()[0] == "Low battery · Venus E · 25%"
    finally:
        await alerts.async_stop()


async def test_rearm_needs_the_margin(hass) -> None:
    """A small recovery does not re-arm; threshold + 2% does."""
    alerts, _, bot = _alerts(
        hass, DeviceSettings(only_discharging=False, thresholds=(Threshold(50),))
    )
    _state(hass, 60, "selling")
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        _state(hass, 51)
        await hass.async_block_till_done()
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        _state(hass, 52)
        await hass.async_block_till_done()
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 2
    finally:
        await alerts.async_stop()


async def test_only_discharging_requires_selling(hass) -> None:
    """With the switch on, a crossing only counts while the device sells."""
    alerts, _, bot = _alerts(
        hass, DeviceSettings(only_discharging=True, thresholds=(Threshold(50),))
    )
    _state(hass, 60, "charging")
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert bot.messages == []

        _state(hass, 52)
        await hass.async_block_till_done()
        _state(hass, None, "selling")
        await hass.async_block_till_done()
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
    finally:
        await alerts.async_stop()


async def test_missing_status_entity_is_treated_as_discharging(hass) -> None:
    """Without the optional status sensor the SOC reading is all we have."""
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(only_discharging=True, thresholds=(Threshold(50),)),
        with_status=False,
    )
    _state(hass, 60)
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
    finally:
        await alerts.async_stop()


async def test_disabled_alerts_stay_silent(hass) -> None:
    """The master switch suppresses the message but keeps the states."""
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(
            alerts_enabled=False,
            only_discharging=False,
            thresholds=(Threshold(50),),
        ),
    )
    _state(hass, 60, "selling")
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert bot.messages == []
    finally:
        await alerts.async_stop()


async def test_start_below_threshold_does_not_replay(hass) -> None:
    """A restart with a low battery must not repeat an old alert."""
    alerts, _, bot = _alerts(
        hass, DeviceSettings(only_discharging=False, thresholds=(Threshold(5),))
    )
    _state(hass, 3, "selling")
    await alerts.async_start()
    try:
        _state(hass, 2)
        await hass.async_block_till_done()
        assert bot.messages == []
    finally:
        await alerts.async_stop()


async def test_apply_settings_rearms_from_current_soc(hass) -> None:
    """Editing thresholds re-arms them, so the next crossing is reported."""
    alerts, store, bot = _alerts(
        hass, DeviceSettings(only_discharging=False, thresholds=(Threshold(50),))
    )
    _state(hass, 49, "selling")
    await alerts.async_start()
    try:
        _state(hass, 48)
        await hass.async_block_till_done()
        assert bot.messages == []

        _state(hass, 60)
        await hass.async_block_till_done()
        store.settings = DeviceSettings(
            only_discharging=False,
            thresholds=(Threshold(50), Threshold(25)),
        )
        alerts.apply_settings()

        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
        assert bot.messages[0].splitlines()[0] == "Low battery · Venus E · 50%"
    finally:
        await alerts.async_stop()


async def test_repeat_only_fires_below_lowest_threshold(hass, monkeypatch) -> None:
    """The repeat timer runs once the lowest threshold is reached."""
    clock = [1000.0]
    monkeypatch.setattr(alerts_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(
            only_discharging=False,
            repeat_minutes=5,
            thresholds=(Threshold(10), Threshold(5)),
        ),
    )
    _state(hass, 10, "selling")
    await alerts.async_start()
    try:
        _state(hass, 4)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        clock[0] += 299
        alerts._tick(None)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1

        clock[0] += 1
        alerts._tick(None)
        await hass.async_block_till_done()
        assert len(bot.messages) == 2
        assert "Low battery (repeating)" in bot.messages[1]

        clock[0] += 3600
        _state(hass, 30)
        await hass.async_block_till_done()
        alerts._tick(None)
        await hass.async_block_till_done()
        assert len(bot.messages) == 2
    finally:
        await alerts.async_stop()


async def test_zero_repeat_minutes_disables_repeats(hass, monkeypatch) -> None:
    """repeat_minutes = 0 means one message per crossing, nothing more."""
    clock = [500.0]
    monkeypatch.setattr(alerts_mod, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(
            only_discharging=False,
            repeat_minutes=0,
            thresholds=(Threshold(10), Threshold(5)),
        ),
    )
    _state(hass, 10, "selling")
    await alerts.async_start()
    try:
        _state(hass, 4)
        await hass.async_block_till_done()
        clock[0] += 3600
        alerts._tick(None)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
    finally:
        await alerts.async_stop()


async def test_message_includes_runtime_estimate(hass) -> None:
    """Remaining capacity and discharge power become an hour estimate."""
    alerts, _, bot = _alerts(
        hass,
        DeviceSettings(only_discharging=False, thresholds=(Threshold(50),)),
        extra={
            "battery_remaining_capacity": "sensor.venus_remaining",
            "offgrid_power": "sensor.venus_offgrid_power",
        },
    )
    _state(hass, 60, "selling")
    hass.states.async_set("sensor.venus_remaining", "1500")
    hass.states.async_set("sensor.venus_offgrid_power", "300")
    await alerts.async_start()
    try:
        _state(hass, 49)
        await hass.async_block_till_done()
        assert len(bot.messages) == 1
        message = bot.messages[0]
        assert "SOC 49%" in message
        assert "Remaining 1.50 kWh" in message
        assert "Discharging at 300 W" in message
        assert "About 5.0 h of runtime left" in message
    finally:
        await alerts.async_stop()
