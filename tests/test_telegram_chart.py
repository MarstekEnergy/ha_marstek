"""Tests for the Telegram chart: data shaping, drawing and the day entry point.

The chart is rendered server-side with Pillow, so these tests drive the real
drawing code against small synthetic series instead of mocking it: the paths
worth protecting are the recorder-row parsing, the fallbacks ``async_render_day``
takes when a device reports only one kind of data, and the image actually
landing on disk.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.marstek.telegram import chart

DAY = date(2020, 1, 2)
START = datetime.combine(DAY, dt_time.min, tzinfo=UTC)
END = START + timedelta(days=1)
START_MS = START.timestamp() * 1000
END_MS = END.timestamp() * 1000


def _rows(*points: tuple[float, float]) -> list[dict[str, float]]:
    """Recorder-shaped rows: value ``s`` at epoch seconds ``lu``."""
    return [{"lu": when, "s": value} for when, value in points]


def _status_rows(*points: tuple[float, str]) -> list[dict[str, object]]:
    return [{"lu": when, "s": value} for when, value in points]


@pytest.fixture
def utc_hass(hass: HomeAssistant) -> HomeAssistant:
    """Pin the config time zone so the day window matches the UTC test rows."""
    hass.config.time_zone = "UTC"
    return hass


# --- recorder row parsing --------------------------------------------------


def test_numeric_rows_sort_and_drop_unusable_entries() -> None:
    """Only finite rows with both a value and a timestamp survive, sorted."""
    rows = [
        {"s": "1.5", "lu": 10},
        {"s": "2.5", "lu": 5},
        {"s": None, "lu": 1},
        {"s": "1.0", "lu": None},
        {"s": "not a number", "lu": 2},
        {"s": "3.0", "lu": "nan"},
        SimpleNamespace(s="4.0", lu=3),
    ]

    assert chart._numeric_rows(rows) == [(5_000.0, 2.5), (10_000.0, 1.5)]
    assert chart._numeric_rows([]) == []


def test_state_rows_keep_the_state_strings_in_order() -> None:
    """Status rows need the string, not a number; bad stamps are dropped."""
    rows = [
        {"s": "charging", "lu": 2},
        {"s": "selling", "lu": 1},
        {"s": None, "lu": 3},
        {"s": "x", "lu": "bad"},
        SimpleNamespace(s="charging", lu=9),
    ]

    assert chart._state_rows(rows) == [
        (1_000.0, "selling"),
        (2_000.0, "charging"),
    ]


def test_statistics_points_read_the_mean_and_start() -> None:
    """Statistics rows carry ``mean``/``start`` instead of ``s``/``lu``."""
    rows = [
        {"mean": 1.0, "start": 10},
        {"mean": None, "start": 1},
        {"mean": 2.0, "start": None},
        {"mean": "x", "start": 3},
        {"mean": 2.0, "start": 5},
    ]

    assert chart._statistics_points(rows) == [(5_000.0, 2.0), (10_000.0, 1.0)]


def test_live_number_reads_only_available_numbers(hass: HomeAssistant) -> None:
    """The live fallback must not turn unknown/unavailable into 0."""
    assert chart._live_number(hass, None) is None

    hass.states.async_set("sensor.soc", "42.5")
    assert chart._live_number(hass, "sensor.soc") == 42.5

    hass.states.async_set("sensor.soc", "unavailable")
    assert chart._live_number(hass, "sensor.soc") is None

    hass.states.async_set("sensor.soc", "unknown")
    assert chart._live_number(hass, "sensor.soc") is None

    hass.states.async_set("sensor.soc", "lots")
    assert chart._live_number(hass, "sensor.soc") is None

    assert chart._live_number(hass, "sensor.missing") is None


def test_recorder_wrappers_forward_the_window(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The blocking wrappers are only adapters; the arguments matter."""
    history = MagicMock(return_value={"sensor.bat": []})
    statistics = MagicMock(return_value={"sensor.bat": [_rows((1, 2))[0]]})
    monkeypatch.setattr(
        "homeassistant.components.recorder.history.get_significant_states", history
    )
    monkeypatch.setattr(
        "homeassistant.components.recorder.statistics.statistics_during_period",
        statistics,
    )

    assert chart._fetch_raw(hass, ["sensor.bat"], START, END) == {"sensor.bat": []}
    assert history.call_args.args[1:4] == (START, END, ["sensor.bat"])

    rows = chart._fetch_statistics(hass, "sensor.bat", START, END)

    assert rows == [_rows((1, 2))[0]]
    assert statistics.call_args.args[1:4] == (START, END, {"sensor.bat"})
    assert statistics.call_args.args[4:] == ("5minute", None, {"mean"})


# --- shaping helpers -------------------------------------------------------


def test_status_at_looks_up_the_value_in_effect() -> None:
    """No reading before the first point, and none for an empty timeline."""
    status = [(1_000.0, "charging"), (5_000.0, "selling")]

    assert chart._status_at([], 2_000.0) is None
    assert chart._status_at(status, 500.0) is None
    assert chart._status_at(status, 1_500.0) == "charging"
    assert chart._status_at(status, 9_000.0) == "selling"


def test_grid_step_switches_at_three_hours() -> None:
    """Short windows get one-minute samples, longer ones five."""
    assert chart._grid_step(0, 3 * 3_600_000) == 60_000
    assert chart._grid_step(0, 3 * 3_600_000 + 1) == 5 * 60_000


def test_rgb_accepts_hash_and_bare_hex() -> None:
    assert chart._rgb("#AABBCC") == (170, 187, 204)
    assert chart._rgb("AABBCC") == (170, 187, 204)


def test_hold_resample_carries_forward_and_back() -> None:
    """A reading before the window seeds it; a grid point before the first
    reading inside the window is skipped rather than invented."""
    before = [(10_000.0, 3.0), (60_000.0, 7.0)]

    values = dict(chart.hold_resample(before, 50_000.0, 100_000.0, 10_000.0))

    assert values[50_000.0] == 3.0
    assert values[60_000.0] == 7.0
    assert values[100_000.0] == 7.0

    # Nothing at or before the window start: no value exists yet.
    assert chart.hold_resample([(60_000.0, 5.0)], 50_000.0, 70_000.0, 10_000.0) == [
        (60_000.0, 5.0),
        (70_000.0, 5.0),
    ]


def test_stabilize_status_drops_unknown_and_short_holds() -> None:
    """A flip shorter than the hold is noise; unknown states never land."""
    points = [
        (0.0, "unavailable"),
        (0.0, "charging"),
        (60_000.0, "selling"),
        (61_000.0, "charging"),
        (120_000.0, "selling"),
    ]

    stable = chart.stabilize_status(points, min_hold_ms=90_000)

    assert [value for _, value in stable] == ["charging", "selling"]
    assert chart.stabilize_status([(0.0, "charging")]) == [(0.0, "charging")]
    assert chart.stabilize_status([(0.0, "unknown")]) == []


def test_split_by_status_pins_the_other_side_to_zero() -> None:
    power = [(0.0, 100.0), (1_000.0, 200.0), (2_000.0, 300.0)]
    status = [(0.0, "charging"), (1_000.0, "selling")]

    charge, discharge = chart.split_by_status(power, status)

    assert charge == [(0.0, 100.0), (1_000.0, 0.0), (2_000.0, 0.0)]
    assert discharge == [(0.0, 0.0), (1_000.0, -200.0), (2_000.0, -300.0)]


def test_split_by_direction_needs_a_sign() -> None:
    """No direction reading yet means no invented half."""
    power = [(0.0, 100.0), (1_000.0, 200.0), (2_000.0, 300.0), (3_000.0, 400.0)]
    direction = [(0.0, 0.0), (1_000.0, -50.0), (2_000.0, 60.0)]

    charge, discharge = chart.split_by_direction(power, direction)

    assert charge == [(0.0, 0.0), (1_000.0, 200.0), (2_000.0, 0.0), (3_000.0, 0.0)]
    assert discharge == [
        (0.0, 0.0),
        (1_000.0, 0.0),
        (2_000.0, -300.0),
        (3_000.0, -400.0),
    ]


def test_integrate_wh_skips_empty_and_repeated_samples() -> None:
    assert chart.integrate_wh([]) == 0.0
    assert chart.integrate_wh([(0.0, 500.0)]) == 0.0
    # A repeated timestamp contributes nothing instead of a negative slice.
    assert chart.integrate_wh([(0.0, 0.0), (0.0, 500.0)]) == 0.0
    assert chart.integrate_wh([(0.0, 0.0), (3_600_000.0, 1000.0)]) == 500.0


# --- drawing ---------------------------------------------------------------


def _draw_surface() -> tuple[MagicMock, MagicMock]:
    """A real Pillow draw over a small canvas, plus the canvas."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (400, 200), (255, 255, 255, 255))
    return ImageDraw.Draw(image), image


def test_dashed_line_skips_zero_length_segments() -> None:
    """Two identical points must not divide by zero; a segment is drawn."""
    draw, _ = _draw_surface()

    chart._dashed_line(draw, [(0.0, 0.0), (0.0, 0.0)], (0, 0, 0, 255), 1)
    chart._dashed_line(draw, [(0.0, 0.0), (30.0, 0.0)], (0, 0, 0, 255), 1)


def test_area_fill_needs_at_least_two_points() -> None:
    _, image = _draw_surface()

    chart._area_fill(image, [(10.0, 10.0)], 100.0, (255, 0, 0), 40)
    chart._area_fill(image, [(0.0, 10.0), (100.0, 90.0)], 100.0, (255, 0, 0), 40)


def test_legend_and_readout_card_draw_on_a_canvas() -> None:
    draw, _ = _draw_surface()

    chart._draw_legend(draw, [("Charge", "#5AC8FA"), ("SOC", "#0A84FF")], 380, 20)
    chart._readout_card(
        draw,
        x=10.0,
        y=40.0,
        width=200.0,
        height=60.0,
        charge_kwh=1.5,
        discharge_kwh=2.25,
    )


def test_render_png_writes_an_image(tmp_path: Path) -> None:
    """The full drawing path writes a PNG, with and without extra series."""
    path = tmp_path / "chart.png"
    charge = [(START_MS, 0.0), (START_MS + 3_600_000, 800.0), (END_MS, 0.0)]
    discharge = [(START_MS, 0.0), (START_MS + 4_000_000, -600.0), (END_MS, 0.0)]
    soc = [(START_MS, 60.0), (START_MS + 7_200_000, 52.0), (END_MS, 50.0)]

    chart._render_png(
        day=DAY,
        start_ms=START_MS,
        end_ms=END_MS,
        charge=charge,
        discharge=discharge,
        soc=soc,
        charge_wh=1_500.0,
        discharge_wh=2_250.0,
        device_name="Venus E",
        path=path,
    )

    assert path.exists()
    assert path.read_bytes().startswith(b"\x89PNG")

    # A single point per series draws no line, area or SOC dash at all.
    sparse = tmp_path / "sparse.png"
    chart._render_png(
        day=DAY,
        start_ms=START_MS,
        end_ms=END_MS,
        charge=[(START_MS, 0.0)],
        discharge=[(START_MS, 0.0)],
        soc=[(START_MS, 50.0)],
        charge_wh=0.0,
        discharge_wh=0.0,
        device_name="",
        path=sparse,
    )

    assert sparse.exists()


def test_working_dir_is_under_the_config_dir(hass: HomeAssistant) -> None:
    assert chart._working_dir(hass) == Path(
        hass.config.path("marstek", "telegram_charts")
    )


def test_cleanup_keeps_the_newest_files_and_drops_expired_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chart directory is bounded by count and by age."""
    monkeypatch.setattr(chart, "CHART_MAX_FILES", 2)
    monkeypatch.setattr(chart, "CHART_RETENTION_DAYS", 1)
    names = ["old.png", "recent.png", "newest.png"]
    now = datetime.now(tz=UTC).timestamp()
    for index, name in enumerate(names):
        (tmp_path / name).write_bytes(b"x")
        stamp = now - (len(names) - index) * 10
        os.utime(tmp_path / name, (stamp, stamp))

    chart._cleanup(tmp_path)

    remaining = sorted(item.name for item in tmp_path.glob("*.png"))

    assert "newest.png" in remaining
    assert "recent.png" in remaining
    assert "old.png" not in remaining

    # Age alone is enough: a file past the retention goes even under the cap.
    monkeypatch.setattr(chart, "CHART_MAX_FILES", 10)
    aged = tmp_path / "aged.png"
    aged.write_bytes(b"x")
    os.utime(aged, (now - (3 * 86_400), now - (3 * 86_400)))

    chart._cleanup(tmp_path)

    assert not aged.exists()


def test_cleanup_ignores_an_unreadable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory that cannot be listed must not break the render."""
    monkeypatch.setattr(Path, "glob", MagicMock(side_effect=OSError("gone")))

    chart._cleanup(tmp_path)


# --- async_render_day ------------------------------------------------------


def _patch_raw(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, list[dict[str, object]]]
) -> None:
    monkeypatch.setattr(chart, "_fetch_raw", lambda *args, **kwargs: rows)


def _patch_statistics(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[str, list[dict[str, object]]],
) -> None:
    monkeypatch.setattr(
        chart,
        "_fetch_statistics",
        lambda hass, entity_id, start, end: rows.get(entity_id, []),
    )


async def test_render_day_uses_signed_power_and_soc(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bat_power carries its own direction, so no status is needed."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.bat": _rows(
                (START.timestamp(), 0.0),
                ((START + timedelta(hours=2)).timestamp(), 1_200.0),
                ((START + timedelta(hours=10)).timestamp(), -900.0),
                (END.timestamp(), 0.0),
            ),
            "sensor.soc": _rows(
                (START.timestamp(), 60.0),
                ((START + timedelta(hours=6)).timestamp(), 55.0),
                (END.timestamp(), 50.0),
            ),
        },
    )

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-1",
        {"bat_power": "sensor.bat", "battery_soc": "sensor.soc"},
        DAY,
        "Venus E",
    )

    assert result.day == DAY
    assert result.device_name == "Venus E"
    assert result.charge_wh > 0
    assert result.discharge_wh > 0
    assert (result.start_soc, result.end_soc) == (60.0, 50.0)
    assert result.path.exists()
    assert result.path.parent == chart._working_dir(utc_hass)


async def test_render_day_today_prefers_the_device_counters(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Today's card shows the unit's own day counters, not the integral."""
    today = dt_util.now(dt_util.UTC).date()
    start = datetime.combine(today, dt_time.min, tzinfo=UTC)
    _patch_raw(
        monkeypatch,
        {
            "sensor.bat": _rows(
                (start.timestamp(), 0.0),
                ((start + timedelta(hours=1)).timestamp(), 500.0),
            ),
        },
    )
    utc_hass.states.async_set("sensor.charge", "1.25")
    utc_hass.states.async_set("sensor.discharge", "0.75")

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-2",
        {
            "bat_power": "sensor.bat",
            "energy_day_charge": "sensor.charge",
            "energy_day_discharge": "sensor.discharge",
        },
        today,
    )

    assert result.charge_wh == 1.25
    assert result.discharge_wh == 0.75
    assert result.start_soc is None


async def test_render_day_splits_unsigned_power_by_status(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without bat_power the status timeline supplies the direction."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.power": _rows(
                (START.timestamp(), 400.0),
                ((START + timedelta(hours=6)).timestamp(), 700.0),
                ((END - timedelta(minutes=1)).timestamp(), 300.0),
            ),
            "sensor.status": _status_rows(
                (START.timestamp(), "charging"),
                ((START + timedelta(hours=4)).timestamp(), "selling"),
            ),
        },
    )

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-3",
        {"battery_power": "sensor.power", "battery_status": "sensor.status"},
        DAY,
    )

    assert result.charge_wh > 0
    assert result.discharge_wh > 0


async def test_render_day_splits_unsigned_power_by_ongrid_sign(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ongrid reading is the fallback when there is no status entity."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.power": _rows(
                (START.timestamp(), 400.0),
                ((START + timedelta(hours=6)).timestamp(), 700.0),
            ),
            "sensor.ongrid": _rows(
                (START.timestamp(), -10.0),
                ((START + timedelta(hours=4)).timestamp(), 20.0),
            ),
        },
    )

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-4",
        {"battery_power": "sensor.power", "ongrid_power": "sensor.ongrid"},
        DAY,
    )

    assert result.charge_wh > 0
    assert result.discharge_wh > 0


async def test_render_day_treats_unknown_direction_as_discharge(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No status and no direction: the unsigned reading is shown as discharge."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.power": _rows(
                (START.timestamp(), 400.0),
                ((START + timedelta(hours=2)).timestamp(), 600.0),
            ),
        },
    )

    result = await chart.async_render_day(
        utc_hass, "device-uuid-5", {"battery_power": "sensor.power"}, DAY
    )

    assert result.charge_wh == 0.0
    assert result.discharge_wh > 0


async def test_render_day_falls_back_to_statistics(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single signed row (old date, purged history) is replaced by statistics."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.bat": _rows((START.timestamp(), 100.0)),
            "sensor.soc": [],
        },
    )
    _patch_statistics(
        monkeypatch,
        {
            "sensor.bat": [
                {"start": (START + timedelta(hours=1)).timestamp(), "mean": 500.0},
                {"start": (START + timedelta(hours=2)).timestamp(), "mean": 300.0},
            ],
            "sensor.soc": [
                {"start": START.timestamp(), "mean": 44.0},
                {"start": (START + timedelta(hours=3)).timestamp(), "mean": 41.0},
            ],
        },
    )

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-6",
        {"bat_power": "sensor.bat", "battery_soc": "sensor.soc"},
        DAY,
    )

    assert result.charge_wh > 0
    assert result.start_soc == 44.0
    assert result.end_soc == 41.0


async def test_render_day_pins_the_live_soc_when_history_is_missing(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With power but no SOC history the current reading books both ends."""
    _patch_raw(
        monkeypatch,
        {
            "sensor.power": _rows(
                (START.timestamp(), 400.0),
                ((START + timedelta(hours=2)).timestamp(), 600.0),
            ),
        },
    )
    _patch_statistics(monkeypatch, {})
    utc_hass.states.async_set("sensor.soc", "47.5")

    result = await chart.async_render_day(
        utc_hass,
        "device-uuid-7",
        {"battery_power": "sensor.power", "battery_soc": "sensor.soc"},
        DAY,
    )

    assert result.start_soc == 47.5
    assert result.end_soc == 47.5


async def test_render_day_raises_when_the_day_has_no_data(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_raw(monkeypatch, {"sensor.bat": _rows((START.timestamp(), 100.0))})
    _patch_statistics(monkeypatch, {})

    with pytest.raises(ValueError, match="no data"):
        await chart.async_render_day(
            utc_hass, "device-uuid-8", {"bat_power": "sensor.bat"}, DAY
        )


async def test_render_day_survives_a_recorder_failure(
    utc_hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed history read falls through to statistics instead of raising."""

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("recorder down")

    monkeypatch.setattr(chart, "_fetch_raw", _boom)
    _patch_statistics(
        monkeypatch,
        {
            "sensor.bat": [
                {"start": START.timestamp(), "mean": 200.0},
                {"start": (START + timedelta(hours=1)).timestamp(), "mean": 400.0},
            ]
        },
    )

    result = await chart.async_render_day(
        utc_hass, "device-uuid-9", {"bat_power": "sensor.bat"}, DAY
    )

    assert result.charge_wh > 0
