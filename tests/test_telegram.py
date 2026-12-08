"""Unit tests for the Marstek Telegram helpers that do not need a running HA."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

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
    hold_resample,
    integrate_wh,
    split_by_direction,
    split_by_signed,
    split_by_status,
    stabilize_status,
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


def test_hold_resample_carries_last_value() -> None:
    """A sparse series is held across the window instead of leaving gaps."""
    points = [(1000.0, 10.0), (4000.0, 20.0)]
    out = hold_resample(points, 0.0, 6000.0, 1000.0)
    assert out[0] == (1000.0, 10.0)
    assert (3000.0, 10.0) in out
    assert out[-1] == (6000.0, 20.0)


def test_stabilize_status_drops_short_flip() -> None:
    """A status that only holds for one poll does not split the chart."""
    points = [
        (0.0, "selling"),
        (10_000.0, "charging"),
        (20_000.0, "selling"),
        (200_000.0, "charging"),
    ]
    out = stabilize_status(points, min_hold_ms=90_000)
    assert [item[1] for item in out] == ["selling", "charging"]


def test_split_by_signed_keeps_the_battery_sign() -> None:
    """bat_power is already signed, so the halves are just its signs."""
    power = [(0.0, 500.0), (1000.0, 0.0), (2000.0, -300.0)]
    charge, discharge = split_by_signed(power)
    assert charge == [(0.0, 500.0), (1000.0, 0.0), (2000.0, 0.0)]
    assert discharge == [(0.0, 0.0), (1000.0, 0.0), (2000.0, -300.0)]


def test_split_by_status_puts_directions_on_opposite_sides() -> None:
    """Charge is positive, discharge negative, idle zero."""
    power = [(0.0, 100.0), (1000.0, 200.0), (2000.0, 300.0)]
    status = [(0.0, "charging"), (1500.0, "selling")]
    charge, discharge = split_by_status(power, status)
    assert charge == [(0.0, 100.0), (1000.0, 200.0), (2000.0, 0.0)]
    assert discharge == [(0.0, 0.0), (1000.0, 0.0), (2000.0, -300.0)]


def test_split_by_direction_uses_ongrid_sign() -> None:
    """ongrid_power is positive when exporting, so its sign maps to discharge."""
    power = [(0.0, 100.0), (1000.0, 200.0), (2000.0, 300.0)]
    direction = [(0.0, -50.0), (1500.0, 50.0)]
    charge, discharge = split_by_direction(power, direction)
    assert charge == [(0.0, 100.0), (1000.0, 200.0), (2000.0, 0.0)]
    assert discharge == [(0.0, 0.0), (1000.0, 0.0), (2000.0, -300.0)]


def test_integrate_wh() -> None:
    """One hour at 1000 W is 1 kWh."""
    assert integrate_wh([(0.0, 1000.0), (3_600_000.0, 1000.0)]) == pytest.approx(1000.0)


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
