"""Power / SOC chart rendered to PNG for Telegram.

The panel draws the same data with ECharts in the browser. A Telegram command
has no browser, so the picture is rendered server-side with Pillow: the data
shaping is a port of the panel's helpers (sample-and-hold resampling, status
stabilisation, charge/discharge split) so both views read the same way.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.components.recorder.statistics import StatisticsRow
    from homeassistant.core import State

from .const import (
    CHART_MAX_FILES,
    CHART_RETENTION_DAYS,
    COLOR_AXIS,
    COLOR_CHARGE,
    COLOR_DISCHARGE,
    COLOR_FAINT,
    COLOR_GRID,
    COLOR_MUTED,
    COLOR_SOC,
    COLOR_TEXT,
)

_LOGGER = logging.getLogger(__name__)

# Logical canvas. Everything is drawn at 2x and downsampled so lines and text
# look close to the browser's retina rendering.
WIDTH = 1200
HEIGHT = 680
SCALE = 2

MAX_GAP_MS = 90 * 60 * 1000
STATUS_HOLD_MS = 90 * 1000


@dataclass
class ChartResult:
    """Rendered chart plus the numbers shown in the caption."""

    path: Path
    day: date
    charge_wh: float
    discharge_wh: float
    start_soc: float | None
    end_soc: float | None
    device_name: str = ""


# --- data access (executor) ------------------------------------------------


def _fetch_raw(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
) -> dict[str, list[State | dict[str, Any]]]:
    """Read raw state rows from the recorder (blocking, call in executor)."""
    from homeassistant.components.recorder.history import (
        get_significant_states,
    )

    return get_significant_states(
        hass,
        start,
        end,
        entity_ids,
        None,
        True,
        False,
        True,
        True,
        False,
    )


def _fetch_statistics(
    hass: HomeAssistant,
    entity_id: str,
    start: datetime,
    end: datetime,
) -> list[StatisticsRow]:
    """Five-minute long-term statistics for one entity (blocking)."""
    from homeassistant.components.recorder.statistics import (
        statistics_during_period,
    )

    result = statistics_during_period(
        hass, start, end, {entity_id}, "5minute", None, {"mean"}
    )
    return result.get(entity_id, [])


def _numeric_rows(
    rows: Iterable[State | Mapping[str, Any]],
) -> list[tuple[float, float]]:
    """Turn minimal recorder rows into (epoch ms, float) points."""
    points: list[tuple[float, float]] = []
    for row in rows:
        raw = row.get("s") if isinstance(row, dict) else None
        stamp = row.get("lu") if isinstance(row, dict) else None
        if raw is None or stamp is None:
            continue
        try:
            value = float(raw)
            when = float(stamp) * 1000
        except TypeError, ValueError:
            continue
        if math.isfinite(value) and math.isfinite(when):
            points.append((when, value))
    points.sort(key=lambda item: item[0])
    return points


def _state_rows(rows: Iterable[State | Mapping[str, Any]]) -> list[tuple[float, str]]:
    """Turn minimal recorder rows into (epoch ms, state) points."""
    points: list[tuple[float, str]] = []
    for row in rows:
        raw = row.get("s") if isinstance(row, dict) else None
        stamp = row.get("lu") if isinstance(row, dict) else None
        if raw is None or stamp is None:
            continue
        try:
            when = float(stamp) * 1000
        except TypeError, ValueError:
            continue
        points.append((when, str(raw)))
    points.sort(key=lambda item: item[0])
    return points


def _statistics_points(rows: Iterable[StatisticsRow]) -> list[tuple[float, float]]:
    """Turn statistics rows into (epoch ms, mean) points."""
    points: list[tuple[float, float]] = []
    for row in rows:
        mean = row.get("mean")
        start = row.get("start")
        if mean is None or start is None:
            continue
        try:
            points.append((float(start) * 1000, float(mean)))
        except TypeError, ValueError:
            continue
    points.sort(key=lambda item: item[0])
    return points


def _live_number(hass: HomeAssistant, entity_id: str | None) -> float | None:
    """Current numeric state of an entity, or None when it is not readable."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    try:
        return float(state.state)
    except TypeError, ValueError:
        return None


# --- shaping (pure, unit-testable) ----------------------------------------


def hold_resample(
    points: list[tuple[float, float]],
    start_ms: float,
    end_ms: float,
    step_ms: float,
) -> list[tuple[float, float]]:
    """Sample-and-hold a sparse series onto a fixed grid.

    The recorder only writes a row when the value changes, so an idle stretch
    has no rows at all. Every grid point carries the last known reading; real
    change timestamps are kept as well so short spikes stay at their true time.
    """
    if not points:
        return []

    seed: tuple[float, float] | None = None
    for point in points:
        if point[0] <= start_ms:
            seed = point
        else:
            break

    grid_start = max(points[0][0], start_ms)
    times: set[float] = set()
    cursor = grid_start
    while cursor < end_ms:
        times.add(cursor)
        cursor += step_ms
    times.add(end_ms)
    for point in points:
        if grid_start <= point[0] <= end_ms:
            times.add(point[0])

    out: list[tuple[float, float]] = []
    index = 0
    current = seed[1] if seed else None
    for when in sorted(times):
        while index < len(points) and points[index][0] <= when:
            current = points[index][1]
            index += 1
        if current is not None:
            out.append((when, current))
    return out


def stabilize_status(
    points: list[tuple[float, str]], min_hold_ms: float = STATUS_HOLD_MS
) -> list[tuple[float, str]]:
    """Drop status flips shorter than ``min_hold_ms``."""
    valid = [p for p in points if p[1] not in ("unavailable", "unknown")]
    if len(valid) < 2:
        return valid

    out: list[tuple[float, str]] = [valid[0]]
    index = 1
    while index < len(valid):
        if valid[index][1] == out[-1][1]:
            index += 1
            continue
        end = index + 1
        while end < len(valid) and valid[end][1] == valid[index][1]:
            end += 1
        hold = (valid[end][0] if end < len(valid) else math.inf) - valid[index][0]
        if hold >= min_hold_ms:
            out.append(valid[index])
        index = end
    return out


def _status_at(status: list[tuple[float, str]], when: float) -> str | None:
    """Status in effect at ``when``."""
    current: str | None = None
    for stamp, value in status:
        if stamp > when:
            break
        current = value
    return current


def split_by_signed(
    power: list[tuple[float, float]],
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Split a signed series into charge/discharge halves.

    ``bat_power`` is already signed as seen from the battery (positive =
    charging), the same convention the panel plots, so the two halves are just
    the positive and negative samples with the other side pinned to zero.
    """
    charge = [(when, value if value > 0 else 0.0) for when, value in power]
    discharge = [(when, value if value < 0 else 0.0) for when, value in power]
    return charge, discharge


def split_by_status(
    power: list[tuple[float, float]], status: list[tuple[float, str]]
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Split an unsigned power series into charge and discharge halves.

    The unsigned reading has no direction of its own, so the status timeline
    supplies it. Charging is positive and discharging negative, so the two sit
    on opposite sides of the 0 W line exactly like the signed series.
    """
    charge: list[tuple[float, float]] = []
    discharge: list[tuple[float, float]] = []
    for when, value in power:
        state = _status_at(status, when)
        if state == "charging":
            charge.append((when, value))
            discharge.append((when, 0.0))
        elif state == "selling":
            discharge.append((when, -value))
            charge.append((when, 0.0))
        else:
            charge.append((when, 0.0))
            discharge.append((when, 0.0))
    return charge, discharge


def split_by_direction(
    power: list[tuple[float, float]], direction: list[tuple[float, float]]
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Split by the sign of ongrid_power (negative = charging)."""
    charge: list[tuple[float, float]] = []
    discharge: list[tuple[float, float]] = []
    for when, value in power:
        sign = None
        for stamp, reading in direction:
            if stamp > when:
                break
            sign = reading
        if sign is None:
            charge.append((when, 0.0))
            discharge.append((when, 0.0))
        elif sign < 0:
            charge.append((when, value))
            discharge.append((when, 0.0))
        elif sign > 0:
            discharge.append((when, -value))
            charge.append((when, 0.0))
        else:
            charge.append((when, 0.0))
            discharge.append((when, 0.0))
    return charge, discharge


def integrate_wh(points: list[tuple[float, float]]) -> float:
    """Trapezoidal energy over a power series, in Wh."""
    total = 0.0
    for index in range(1, len(points)):
        prev_t, prev_v = points[index - 1]
        cur_t, cur_v = points[index]
        hours = (cur_t - prev_t) / 3_600_000
        if hours <= 0:
            continue
        total += abs(prev_v + cur_v) / 2 * hours
    return total


def _grid_step(start_ms: float, end_ms: float) -> float:
    span = end_ms - start_ms
    if span <= 3 * 3_600_000:
        return 60_000
    return 5 * 60_000


def _time_ticks(start_ms: float, end_ms: float) -> list[float]:
    """Whole-hour tick marks inside the window, in local time.

    Evenly dividing the span lands on times like 04:01, which reads like a
    measurement instead of an axis. Snapping to the clock keeps the labels
    round and the number of ticks sane for short and long windows.
    """
    span_min = max(1.0, (end_ms - start_ms) / 60_000)
    if span_min <= 120:
        step_min = 15
    elif span_min <= 360:
        step_min = 60
    elif span_min <= 1440:
        # A day window labels every two hours, the same density the panel's
        # ECharts axis settles on for a full day.
        step_min = 120
    else:
        step_min = 240

    tz = dt_util.get_default_time_zone()
    first = dt_util.utc_from_timestamp(start_ms / 1000).astimezone(tz)
    midnight = first.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = (first - midnight).total_seconds() / 60
    # Round up, so a window that starts exactly on a step boundary keeps that
    # tick: a full day then reads 00:00 instead of opening at 02:00.
    offset = math.ceil(elapsed / step_min) * step_min

    ticks: list[float] = []
    tick = midnight + timedelta(minutes=offset)
    while tick.timestamp() * 1000 < end_ms:
        ticks.append(tick.timestamp() * 1000)
        tick += timedelta(minutes=step_min)
    return ticks


# --- rendering helpers -----------------------------------------------------


def _rgb(value: str) -> tuple[int, int, int]:
    value = value.lstrip("#")
    return tuple(int(value[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _font(size: int, bold: bool = False) -> Any:
    """Load a sans font, falling back to Pillow's bundled default."""
    from PIL import ImageFont

    names = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"
        if bold
        else "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    )
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def _power_axis(low: float, high: float) -> tuple[float, float, float]:
    """Pick a padded power range and a tick step the way ECharts does.

    The panel lets ECharts scale the W axis to the data, so one big spike does
    not flatten the rest onto a fixed +/-100 W band. Mirror that: pad the
    observed range and round it out to a handful of readable ticks.
    """
    low = min(0.0, low)
    high = max(0.0, high)
    if low == 0.0 and high == 0.0:
        return -100.0, 100.0, 50.0
    span = max(1.0, high - low)
    low -= span * 0.08
    high += span * 0.08
    # Aim for ~6 grid lines: ECharts' default split count, which is what makes
    # the panel's axis read 800/600/400 instead of jumping in 500 W steps.
    raw = (high - low) / 6
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw) * magnitude
    return math.floor(low / step) * step, math.ceil(high / step) * step, step


def _dashed_line(
    draw: Any,
    points: list[tuple[float, float]],
    fill: tuple[int, int, int, int],
    width: int,
    dash: int = 10,
    gap: int = 8,
) -> None:
    """Draw a dashed polyline (Pillow has no dash style)."""
    for index in range(1, len(points)):
        x1, y1 = points[index - 1]
        x2, y2 = points[index]
        length = math.hypot(x2 - x1, y2 - y1)
        if length == 0:
            continue
        travelled = 0.0
        while travelled < length:
            segment = min(dash, length - travelled)
            start_ratio = travelled / length
            end_ratio = (travelled + segment) / length
            draw.line(
                [
                    (x1 + (x2 - x1) * start_ratio, y1 + (y2 - y1) * start_ratio),
                    (x1 + (x2 - x1) * end_ratio, y1 + (y2 - y1) * end_ratio),
                ],
                fill=fill,
                width=width,
            )
            travelled += dash + gap


def _area_fill(
    image: Any,
    points: list[tuple[float, float]],
    base_y: float,
    color: tuple[int, int, int],
    alpha: int,
) -> None:
    """Fill between a line and a baseline, fading away from the line.

    ``base_y`` is the zero axis for the power series and the plot floor for the
    SOC series; the gradient runs from the line back to that baseline, matching
    the panel's areaGrad().
    """
    from PIL import Image, ImageDraw

    if len(points) < 2:
        return
    polygon = [*points, (points[-1][0], base_y), (points[0][0], base_y)]
    mask = Image.new("L", image.size, 0)
    ImageDraw.Draw(mask).polygon(polygon, fill=255)

    width, height = image.size
    alpha_column = Image.new("L", (1, height), 0)
    limit = max(abs(y - base_y) for _, y in points) or 1
    for y in range(height):
        strength = max(0.0, 1 - abs(y - base_y) / limit)
        alpha_column.putpixel((0, y), int(alpha * strength))
    alpha_image = alpha_column.resize((width, height))

    fill = Image.new("RGBA", image.size, (*color, 255))
    fill.putalpha(alpha_image)
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    layer.paste(fill, (0, 0), mask)
    image.alpha_composite(layer)


def _draw_legend(draw: Any, items: list[tuple[str, str]], x_right: int, y: int) -> None:
    """Draw the panel's legend pills, right-aligned, from the given edge."""
    font = _font(12 * SCALE)
    pills = [
        (label, color, draw.textlength(label, font=font) + 34 * SCALE)
        for label, color in items
    ]
    total = sum(item[2] for item in pills) + 8 * SCALE * (len(pills) - 1)
    cursor = x_right - total
    for label, color, pill_width in pills:
        draw.rounded_rectangle(
            [cursor, y - 13 * SCALE, cursor + pill_width, y + 13 * SCALE],
            radius=8 * SCALE,
            fill=(244, 244, 246, 255),
        )
        draw.ellipse(
            [
                cursor + 11 * SCALE,
                y - 3.5 * SCALE,
                cursor + 18 * SCALE,
                y + 3.5 * SCALE,
            ],
            fill=color,
        )
        draw.text(
            (cursor + 23 * SCALE, y),
            label,
            font=font,
            fill=COLOR_TEXT,
            anchor="lm",
        )
        cursor += pill_width + 8 * SCALE


def _readout_card(
    draw: Any,
    *,
    x: float,
    y: float,
    width: float,
    height: float,
    charge_kwh: float,
    discharge_kwh: float,
) -> None:
    """The panel's grey Battery card, so the PNG carries the same readout."""
    draw.rounded_rectangle(
        [x, y, x + width, y + height],
        radius=12 * SCALE,
        fill=(247, 247, 249, 255),
        outline=(227, 227, 230, 255),
        width=SCALE,
    )
    title_font = _font(14 * SCALE, bold=True)
    label_font = _font(11 * SCALE)
    value_font = _font(20 * SCALE, bold=True)
    unit_font = _font(10 * SCALE)

    draw.text(
        (x + 16 * SCALE, y + 16 * SCALE),
        "Battery",
        font=title_font,
        fill=COLOR_TEXT,
        anchor="lm",
    )
    columns = (
        ("Discharge", discharge_kwh),
        ("Charge", charge_kwh),
    )
    for index, (label, value) in enumerate(columns):
        cx = x + (16 + index * 176) * SCALE
        draw.text(
            (cx, y + 38 * SCALE),
            label,
            font=label_font,
            fill=COLOR_MUTED,
            anchor="lm",
        )
        draw.text(
            (cx, y + 58 * SCALE),
            f"{value:.2f}",
            font=value_font,
            fill=COLOR_TEXT,
            anchor="lm",
        )
        draw.text(
            (cx + 52 * SCALE, y + 60 * SCALE),
            "kWh",
            font=unit_font,
            fill=COLOR_MUTED,
            anchor="lm",
        )


def _render_png(
    *,
    day: date,
    start_ms: float,
    end_ms: float,
    charge: list[tuple[float, float]],
    discharge: list[tuple[float, float]],
    soc: list[tuple[float, float]],
    charge_wh: float,
    discharge_wh: float,
    device_name: str,
    path: Path,
) -> None:
    """Draw the chart the panel would draw, and write it to ``path``.

    Same palette, axes, dashed SOC, soft area fill and Battery readout as the
    ECharts card; the only deliberate additions are the title/date header and
    the device name, which a standalone image needs to be readable in a chat.
    """
    from PIL import Image, ImageDraw

    width, height = WIDTH * SCALE, HEIGHT * SCALE
    image = Image.new("RGBA", (width, height), (255, 255, 255, 255))
    draw = ImageDraw.Draw(image)

    title_font = _font(19 * SCALE, bold=True)
    sub_font = _font(12 * SCALE)
    label_font = _font(10 * SCALE)

    left = 78 * SCALE
    right = 66 * SCALE
    top = 104 * SCALE
    bottom = 176 * SCALE
    plot_w = width - left - right
    plot_h = height - top - bottom
    x0, x1 = left, left + plot_w
    y0, y1 = top, top + plot_h

    peak_charge = max((value for _, value in charge), default=0.0)
    peak_discharge = min((value for _, value in discharge), default=0.0)
    low, high, step = _power_axis(peak_discharge, peak_charge)

    span = max(1.0, end_ms - start_ms)

    def px(when: float) -> float:
        return x0 + (when - start_ms) / span * plot_w

    def py_power(value: float) -> float:
        return y0 + (high - value) / (high - low) * plot_h

    def py_soc(value: float) -> float:
        return y0 + (100 - value) / 100 * plot_h

    zero_y = py_power(0)

    # Header: title, date/device, legend pills (the panel's card head).
    draw.text(
        (left, 38 * SCALE),
        "Battery power · SOC",
        font=title_font,
        fill=COLOR_TEXT,
        anchor="lm",
    )
    subtitle = day.strftime("%Y-%m-%d")
    if device_name:
        subtitle = f"{subtitle} · {device_name}"
    draw.text(
        (left, 66 * SCALE), subtitle, font=sub_font, fill=COLOR_FAINT, anchor="lm"
    )
    _draw_legend(
        draw,
        [("Charge", COLOR_CHARGE), ("Discharge", COLOR_DISCHARGE), ("SOC", COLOR_SOC)],
        width - right,
        44 * SCALE,
    )

    # Horizontal grid and power labels, scaled to the data.
    count = round((high - low) / step)
    for index in range(count + 1):
        value = high - index * step
        y = py_power(value)
        draw.line([(x0, y), (x1, y)], fill=COLOR_GRID, width=SCALE)
        draw.text(
            (x0 - 10 * SCALE, y),
            f"{value:,.0f}",
            font=label_font,
            fill=COLOR_MUTED,
            anchor="rm",
        )
    draw.text(
        (x0 - 10 * SCALE, y0 - 18 * SCALE),
        "W",
        font=label_font,
        fill=COLOR_FAINT,
        anchor="rm",
    )

    # Zero line, then the SOC axis (no split lines, like the panel).
    _dashed_line(
        draw,
        [(x0, zero_y), (x1, zero_y)],
        (62, 62, 62, 46),
        SCALE,
        dash=6 * SCALE,
        gap=5 * SCALE,
    )
    draw.text(
        (x1 + 12 * SCALE, y0 - 18 * SCALE),
        "%",
        font=label_font,
        fill=COLOR_FAINT,
        anchor="lm",
    )
    for value in range(0, 101, 20):
        y = py_soc(value)
        draw.line([(x1, y), (x1 + 6 * SCALE, y)], fill=COLOR_AXIS, width=SCALE)
        draw.text(
            (x1 + 12 * SCALE, y),
            f"{value}%",
            font=label_font,
            fill=COLOR_MUTED,
            anchor="lm",
        )

    # Time axis: clock-aligned ticks, so labels read 08:00 instead of 08:03.
    # The tick sitting on either edge is kept, with its label pushed inwards so
    # the window start reads as 00:00 instead of starting at 02:00.
    for when in _time_ticks(start_ms, end_ms):
        x = px(when)
        if x < x0 - 1 or x > x1 + 1:
            continue
        label = dt_util.as_local(dt_util.utc_from_timestamp(when / 1000)).strftime(
            "%H:%M"
        )
        if x - x0 < 16 * SCALE:
            anchor, text_x = "lm", x + 4 * SCALE
        elif x1 - x < 16 * SCALE:
            anchor, text_x = "rm", x - 4 * SCALE
        else:
            anchor, text_x = "mm", x
        draw.text(
            (text_x, y1 + 18 * SCALE),
            label,
            font=label_font,
            fill=COLOR_MUTED,
            anchor=anchor,
        )
        draw.line([(x, y1), (x, y1 + 5 * SCALE)], fill=COLOR_AXIS, width=SCALE)

    # Areas first, lines on top, exactly like the panel's series order.
    charge_px = [(px(t), py_power(value)) for t, value in charge]
    discharge_px = [(px(t), py_power(value)) for t, value in discharge]
    soc_px = [(px(t), py_soc(value)) for t, value in soc]

    if len(charge_px) >= 2:
        _area_fill(image, charge_px, zero_y, _rgb(COLOR_CHARGE), 30)
    if len(discharge_px) >= 2:
        _area_fill(image, discharge_px, zero_y, _rgb(COLOR_DISCHARGE), 40)
    if len(soc_px) >= 2:
        _area_fill(image, soc_px, y1, _rgb(COLOR_SOC), 26)

    def draw_series(points: list[tuple[float, float]], color: str) -> None:
        if len(points) < 2:
            return
        draw.line(points, fill=color, width=2 * SCALE, joint="curve")
        last_x, last_y = points[-1]
        radius = 4 * SCALE
        draw.ellipse(
            (last_x - radius, last_y - radius, last_x + radius, last_y + radius),
            fill=color,
            outline="#ffffff",
            width=2 * SCALE,
        )

    draw_series(charge_px, COLOR_CHARGE)
    draw_series(discharge_px, COLOR_DISCHARGE)
    if len(soc_px) >= 2:
        _dashed_line(
            draw,
            soc_px,
            (*_rgb(COLOR_SOC), 210),
            2 * SCALE,
            dash=7 * SCALE,
            gap=5 * SCALE,
        )

    # Battery readout card under the plot, mirroring the panel's offtake box.
    _readout_card(
        draw,
        x=left,
        y=y1 + 62 * SCALE,
        width=372 * SCALE,
        height=78 * SCALE,
        charge_kwh=charge_wh / 1000,
        discharge_kwh=discharge_wh / 1000,
    )

    image = image.convert("RGB").resize(
        (WIDTH, HEIGHT), getattr(Image, "Resampling", Image).LANCZOS
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="PNG", optimize=True)


# --- public entry point ----------------------------------------------------


def _working_dir(hass: HomeAssistant) -> Path:
    return Path(hass.config.path("marstek", "telegram_charts"))


def _cleanup(directory: Path) -> None:
    """Keep the chart directory bounded."""
    try:
        files = sorted(
            directory.glob("*.png"), key=lambda item: item.stat().st_mtime, reverse=True
        )
    except OSError:
        return
    cutoff = time.time() - CHART_RETENTION_DAYS * 86_400
    for index, file in enumerate(files):
        try:
            if index >= CHART_MAX_FILES or file.stat().st_mtime < cutoff:
                file.unlink(missing_ok=True)
        except OSError:
            continue


async def async_render_day(
    hass: HomeAssistant,
    device_id: str,
    entities: dict[str, str],
    day: date,
    device_name: str = "",
) -> ChartResult:
    """Render one day and return the image path plus caption numbers."""
    tz = dt_util.get_time_zone(hass.config.time_zone) or dt_util.UTC
    local_now = dt_util.now(tz)
    start = datetime.combine(day, dt_time.min, tzinfo=tz)
    end = start + timedelta(days=1)
    if day == local_now.date():
        end = min(end, local_now)

    start_ms = start.timestamp() * 1000
    end_ms = end.timestamp() * 1000
    if end_ms <= start_ms:
        raise ValueError("empty chart window")

    signed_id = entities.get("bat_power")
    unsigned_id = entities.get("battery_power")
    soc_id = entities.get("battery_soc")
    status_id = entities.get("battery_status")
    direction_id = entities.get("ongrid_power")
    ids = list(
        dict.fromkeys(
            item
            for item in (signed_id, unsigned_id, soc_id, status_id, direction_id)
            if item
        )
    )

    raw: dict[str, list[State | dict[str, Any]]] = {}
    if ids:
        try:
            raw = await hass.async_add_executor_job(_fetch_raw, hass, ids, start, end)
        except Exception:
            _LOGGER.exception("Could not read recorder history for the chart")

    def rows_of(entity_id: str | None) -> list[State | dict[str, Any]]:
        return raw.get(entity_id, []) if entity_id else []

    # Older dates fall outside the raw retention: fall back to long-term
    # statistics. The status enum has no statistics, so direction comes from
    # ongrid_power's mean (negative = charging), matching the panel.
    async def statistics_points(entity_id: str) -> list[tuple[float, float]]:
        rows = await hass.async_add_executor_job(
            _fetch_statistics, hass, entity_id, start, end
        )
        return _statistics_points(rows)

    signed_points = _numeric_rows(rows_of(signed_id))
    unsigned_points = _numeric_rows(rows_of(unsigned_id))
    soc_points = _numeric_rows(rows_of(soc_id))
    status_points = _state_rows(rows_of(status_id))
    direction_points = _numeric_rows(rows_of(direction_id))

    # Two points are the minimum for a series; anything less means this device
    # has no usable signed history, which is exactly when the panel falls back
    # to the unsigned reading.
    if len(signed_points) < 2 and signed_id:
        signed_points = await statistics_points(signed_id)
    if not unsigned_points and unsigned_id:
        unsigned_points = await statistics_points(unsigned_id)
    if not soc_points and soc_id:
        soc_points = await statistics_points(soc_id)
    if not direction_points and direction_id:
        direction_points = await statistics_points(direction_id)

    step = _grid_step(start_ms, end_ms)
    signed = hold_resample(signed_points, start_ms, end_ms, step)
    soc = hold_resample(soc_points, start_ms, end_ms, step)

    if len(signed) >= 2:
        # bat_power carries its own direction (positive = charging), so no
        # status timeline is needed and the two halves cannot disagree.
        charge, discharge = split_by_signed(signed)
        has_power = True
    else:
        power = hold_resample(unsigned_points, start_ms, end_ms, step)
        has_power = bool(power)
        if power and status_points:
            charge, discharge = split_by_status(power, stabilize_status(status_points))
        elif power and direction_points:
            charge, discharge = split_by_direction(
                power, hold_resample(direction_points, start_ms, end_ms, step)
            )
        elif power:
            # Last resort: treat every reading as discharge rather than
            # inventing a direction the device did not report.
            charge = [(when, 0.0) for when, _ in power]
            discharge = [(when, -value) for when, value in power]
        else:
            charge, discharge = [], []

    if not soc:
        value = _live_number(hass, soc_id)
        if value is not None:
            soc = [(start_ms, value), (end_ms, value)]

    if not has_power and not soc:
        raise ValueError("no data for this day")

    charge_wh = integrate_wh(charge)
    discharge_wh = integrate_wh(discharge)
    # For today the panel shows the device's own day counters instead of the
    # integral, and so does this card: the counters are the unit's accounting
    # and stay right even when the last power sample is hours old.
    if day == local_now.date():
        counter_charge = _live_number(hass, entities.get("energy_day_charge"))
        counter_discharge = _live_number(hass, entities.get("energy_day_discharge"))
        if counter_charge is not None and counter_discharge is not None:
            charge_wh = counter_charge
            discharge_wh = counter_discharge

    path = (
        _working_dir(hass)
        / f"{device_id[:12]}-{day.isoformat()}-{int(time.time())}.png"
    )
    await hass.async_add_executor_job(
        partial(
            _render_png,
            day=day,
            start_ms=start_ms,
            end_ms=end_ms,
            charge=charge,
            discharge=discharge,
            soc=soc,
            charge_wh=charge_wh,
            discharge_wh=discharge_wh,
            device_name=device_name,
            path=path,
        )
    )
    await hass.async_add_executor_job(_cleanup, path.parent)

    # The caption reports the window's own endpoints, so the arrow follows the
    # day: a draining battery reads 88% → 84%, not min → max, which pointed the
    # wrong way whenever the pack was only going down.
    return ChartResult(
        path=path,
        day=day,
        charge_wh=charge_wh,
        discharge_wh=discharge_wh,
        start_soc=soc[0][1] if soc else None,
        end_soc=soc[-1][1] if soc else None,
        device_name=device_name,
    )
