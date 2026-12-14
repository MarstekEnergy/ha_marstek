/*
 * The main chart: charge / discharge (and solar on PV models) on a shared W
 * axis, with SOC on a right-hand % axis.
 *
 * Load and Grid are deliberately absent. The integration exposes no load
 * measurement, and the battery line is the signed bat_power reading itself
 * (positive = charging), so a Grid line would be an exact mirror of it. Older
 * libraries without bat_power fall back to the unsigned battery_power split
 * by the status timeline.
 *
 * Data shaping is unchanged from the previous panel — battery power is split by
 * the battery_status timeline, every series is resampled onto a grid so idle
 * stretches still hover, and the month view falls back to long-term statistics
 * because raw rows are purged after ~10 days.
 */
import {
  attachChart,
  areaGrad,
  axisTooltip,
  baseOpt,
  hexToRgba,
  insideZoom,
  line,
  loadEcharts,
  makeTooltip,
  shadowPointer,
  sliderZoom,
  tipConf,
} from "./base.js";
import { PALETTE } from "../config.js";
import { num } from "../entities.js";
import {
  batterySignedHistory,
  chargeDischargeForRange,
  dailyChargeDischarge,
  fetchHistory,
  fetchStateHistory,
  gridStep,
  holdResample,
  splitByStatus,
  stabilizeStatus,
} from "../data.js";
import { EMPTY, esc, fmtKwh, fmtPower } from "../util.js";

const placeholder = (el, msg) => {
  el.innerHTML = `<div class="mk-chart-ph">${esc(msg)}</div>`;
};

/** Pull numeric points for one translation_key inside the window. */
async function pull(hass, d, key, from, to) {
  const eid = d.entityIds[key];
  if (!eid) return [];
  const rows = await fetchHistory(hass, eid, from, to);
  return rows.map((p) => [p.t, p.v]);
}

/** Resample a series, falling back to the live reading when history is empty. */
function resampleOrLive(rows, d, key, from, to, stepMs) {
  if (rows.length) return holdResample(rows, from, to, stepMs);
  const live = num(d, key);
  return live == null ? [] : [[from, live], [to, live]];
}

/** Legend pills for the given series; clicking one toggles that ECharts series. */
function renderLegend(el, series, chart) {
  if (!el) return;
  el.innerHTML = series
    .map(
      (s) =>
        `<button class="mk-legend-item is-active" type="button" data-series="${esc(s.name)}" aria-pressed="true">` +
        `<i class="mk-dot" style="background:${s.color}"></i>${esc(s.name)}</button>`
    )
    .join("");

  el.onclick = (ev) => {
    const btn = ev.target.closest("[data-series]");
    if (!btn || !chart) return;
    const name = btn.dataset.series;
    const on = btn.getAttribute("aria-pressed") === "true";
    btn.setAttribute("aria-pressed", String(!on));
    btn.classList.toggle("is-active", !on);
    chart.dispatchAction({ type: on ? "legendUnSelect" : "legendSelect", name });
  };
}

/**
 * Write the readouts under the plot: the battery totals, one CT row with the
 * A/B/C phase powers and, on PV-capable models (Venus A/D), one row per PV
 * input. The lifetime input/output counters live on the CT tile further down
 * the page, so they are not repeated here.
 *
 * The phase and PV numbers are bound with data-live-ct-phase / data-live-pv so
 * the panel repaints them on each poll without re-rendering the chart.
 */
function renderOfftake(el, totals, d) {
  if (!el) return;
  const cell = (label, valueHtml) =>
    `<div><div class="mk-offtake-k">${label}</div>${valueHtml}</div>`;
  const kwh = (wh) =>
    `<div class="mk-offtake-v">${wh == null ? EMPTY : fmtKwh(wh)}<span>kWh</span></div>`;
  const liveW = (key, attr) => {
    const w = d ? num(d, key) : null;
    return (
      `<div class="mk-offtake-v"><b class="mk-offtake-num" ${attr}="${key}">` +
      `${w == null ? EMPTY : Math.round(w).toLocaleString()}</b><span>W</span></div>`
    );
  };
  const ctPhase = (key, label) => cell(label, liveW(key, "data-live-ct-phase"));

  // Only PV models create these entities, so the card appears wherever the
  // integration exposes the inputs and stays absent everywhere else.
  const pvKeys = ["pv1_power", "pv2_power", "pv3_power", "pv4_power"].filter(
    (key) => d && d.entityIds[key]
  );
  const pvBox = pvKeys.length
    ? `<div class="mk-offtake-box mk-offtake-box--pv">` +
      `<div class="mk-offtake-title">PV</div>` +
      `<div class="mk-offtake-grid mk-offtake-grid--4">` +
      pvKeys
        .map((key) => cell(`PV${key.slice(2, 3)}`, liveW(key, "data-live-pv")))
        .join("") +
      `</div></div>`
    : "";

  el.innerHTML =
    `<div class="mk-offtake-box">` +
    `<div class="mk-offtake-title">Battery</div>` +
    `<div class="mk-offtake-grid">` +
    `${cell("Discharge", kwh(totals && totals.discharge))}` +
    `${cell("Charge", kwh(totals && totals.charge))}` +
    `</div></div>` +
    `<div class="mk-offtake-box">` +
    `<div class="mk-offtake-title">CT</div>` +
    `<div class="mk-offtake-grid mk-offtake-grid--3">` +
    `${ctPhase("phase_a_power", "Phase A")}` +
    `${ctPhase("phase_b_power", "Phase B")}` +
    `${ctPhase("phase_c_power", "Phase C")}` +
    `</div></div>` +
    pvBox;
}

/**
 * Month view: one column per day, battery charge above zero and discharge
 * below it.
 *
 * The two halves share a category slot (`barGap: "-100%"`), so a day reads as a
 * single column around the axis rather than two bars side by side: charging is
 * energy going in, discharging is energy going out, and putting them on
 * opposite sides of 0 is the fastest way to see the balance of a day.
 *
 * Returns { charge, discharge } for the whole window (Wh), or null when there
 * is nothing to draw.
 */
async function renderMonth(echarts, el, hass, d, startMs, endMs, guard) {
  const byDay = await dailyChargeDischarge(hass, d, startMs, endMs);
  if (!byDay.size) {
    placeholder(el, "No battery history yet");
    return null;
  }
  if (typeof guard === "function" && guard()) return null;

  // One slot per calendar day from the window start, including days the device
  // reported nothing: a gap in the axis would silently close up and shift every
  // later label onto the wrong date.
  const keys = [];
  const cursor = new Date(startMs);
  cursor.setHours(0, 0, 0, 0);
  const last = new Date(endMs);
  last.setHours(0, 0, 0, 0);
  while (cursor.getTime() <= last.getTime()) {
    keys.push(cursor.getTime());
    cursor.setDate(cursor.getDate() + 1);
  }

  const kwh = (wh) => +(wh / 1000).toFixed(3);
  const dayOf = (t) => byDay.get(t) || { charge: 0, discharge: 0 };
  let charge = 0;
  let discharge = 0;
  for (const t of keys) {
    charge += dayOf(t).charge;
    discharge += dayOf(t).discharge;
  }

  // "2024 / 09 / 21" in the value, but a compact label on the axis: the day
  // number while the window stays inside one month, "M/D" once it crosses into
  // the next -- which a rolling 30-day window mostly does, and where bare day
  // numbers would wrap from 31 back to 01 as if the axis went backwards. Only
  // every other label is drawn, the way the design labels a 31-day row
  // (01, 03, 05 ...).
  const labels = keys.map((t) => {
    const dt = new Date(t);
    const p = (n) => String(n).padStart(2, "0");
    return `${dt.getFullYear()} / ${p(dt.getMonth() + 1)} / ${p(dt.getDate())}`;
  });
  const straddlesMonths =
    new Date(keys[0]).getMonth() !== new Date(keys[keys.length - 1]).getMonth();

  // A symmetric axis around 0 (the design's 20 / 0 / -20), so a day that
  // charges and discharges the same amount reads as two equal halves instead of
  // one reaching further only because the axis happened to start lower.
  const peak = keys.reduce(
    (m, t) => Math.max(m, dayOf(t).charge / 1000, dayOf(t).discharge / 1000),
    0
  );
  const span = Math.max(1, Math.ceil(peak * 1.15));

  const chart = attachChart(echarts, el);
  chart.setOption({
    animationDuration: 420,
    animationEasing: "cubicOut",
    grid: { left: 46, right: 18, top: 24, bottom: 28 },
    // The whole column highlights on hover, not a hairline: on a 31-bar axis a
    // vertical line falls between two days and gives no sense of which one is
    // being read (30px wide, #787880 at 12%).
    tooltip: tipConf(
      axisTooltip((v) => (v == null ? EMPTY : Math.abs(+v).toFixed(2) + " kWh")),
      shadowPointer
    ),
    // Hidden like every other chart's legend: the pills under the plot own the
    // look, this only carries the selection state they toggle.
    legend: { show: false, data: ["Battery Charge", "Battery Discharge"] },
    xAxis: {
      type: "category",
      data: labels,
      axisLine: { lineStyle: { color: "#e5e5ea" } },
      axisTick: { show: false },
      axisLabel: {
        color: "#8e8e93",
        fontSize: 11,
        interval: 1,
        formatter: (v) => {
          const [, month, day] = String(v).split(" / ");
          return straddlesMonths ? `${Number(month)}/${day}` : day;
        },
      },
    },
    yAxis: {
      type: "value",
      name: "kWh",
      nameGap: 8,
      min: -span,
      max: span,
      nameTextStyle: { color: "#92979e", fontSize: 10 },
      splitLine: { lineStyle: { color: "#f0f0f2" } },
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: "#8e8e93", fontSize: 11 },
    },
    series: [
      {
        name: "Battery Charge",
        type: "bar",
        barGap: "-100%",
        barMaxWidth: 16,
        itemStyle: { color: PALETTE.batteryCharge, borderRadius: [5, 5, 0, 0] },
        data: keys.map((t) => kwh(dayOf(t).charge)),
        // A slightly darker hairline than the grid at 0: the axis is the
        // boundary between the two directions, not just another gridline.
        markLine: {
          silent: true,
          symbol: "none",
          label: { show: false },
          lineStyle: { color: "rgba(62,62,62,0.18)", width: 1 },
          data: [{ yAxis: 0 }],
        },
        // Hovering lifts the bar itself, without dimming the other series: the
        // column highlight already says which day is being read.
        emphasis: { disabled: false, itemStyle: { color: PALETTE.batteryCharge } },
      },
      {
        name: "Battery Discharge",
        type: "bar",
        barMaxWidth: 16,
        itemStyle: { color: PALETTE.batteryDischarge, borderRadius: [0, 0, 5, 5] },
        // Drawn downward: the value is negated, so the axis reads the magnitude
        // of the day's discharge without a second scale.
        data: keys.map((t) => -kwh(dayOf(t).discharge)),
        emphasis: { disabled: false, itemStyle: { color: PALETTE.batteryDischarge } },
      },
    ],
  });
  return { charge, discharge, chart };
}

/**
 * Render the chart card.
 *
 * @param {object} opts
 * @param {HTMLElement} opts.el        chart container
 * @param {HTMLElement} opts.legendEl  legend pill host
 * @param {HTMLElement} opts.offtakeEl charge/discharge readout host
 * @param {object} opts.hass
 * @param {object} opts.d             device record
 * @param {number} opts.startMs
 * @param {number} opts.endMs
 * @param {string} opts.statTab       "now" | "today" | "month" | "custom"
 */
export async function renderPowerChart({ el, legendEl, offtakeEl, hass, d, startMs, endMs, statTab, guard }) {
  if (!el) return;
  const stale = () => typeof guard === "function" && guard();

  let echarts;
  try {
    echarts = await loadEcharts();
  } catch {
    placeholder(el, "ECharts failed to load");
    return;
  }
  if (stale()) return;

  if (statTab === "month") {
    const totals = await renderMonth(echarts, el, hass, d, startMs, endMs, guard);
    if (stale()) return;
    // The readout sums exactly what the bars plot, so the two cannot disagree:
    // charge and discharge are separate energies, not a combined throughput.
    renderOfftake(offtakeEl, totals, d);
    renderLegend(
      legendEl,
      totals
        ? [
            { name: "Battery Charge", color: PALETTE.batteryCharge },
            { name: "Battery Discharge", color: PALETTE.batteryDischarge },
          ]
        : [],
      totals && totals.chart
    );
    return;
  }

  const stepMs = gridStep(startMs, endMs);

  // Battery: prefer the signed bat_power history, which carries its own
  // direction and battery-side magnitude. When the window has no usable signed
  // history, split the unsigned battery_power by the status timeline instead.
  const signedPts = holdResample(
    await batterySignedHistory(hass, d, startMs, endMs),
    startMs,
    endMs,
    stepMs
  );
  let chargePts;
  let dischargePts;
  // Two points are the minimum for a series; with fewer the device has no
  // usable bat_power history, so fall back to the unsigned reading. The energy
  // helper uses the same threshold, which keeps the plot and the readout in
  // agreement.
  if (signedPts.length >= 2) {
    chargePts = signedPts.map((p) => [p[0], p[1] > 0 ? p[1] : 0]);
    dischargePts = signedPts.map((p) => [p[0], p[1] < 0 ? p[1] : 0]);
  } else {
    const batPts = holdResample(await pull(hass, d, "battery_power", startMs, endMs), startMs, endMs, stepMs);
    const statusRows = d.entityIds.battery_status
      ? await fetchStateHistory(hass, d.entityIds.battery_status, startMs, endMs)
      : [];
    const split = splitByStatus(batPts, stabilizeStatus(statusRows, 90 * 1000));
    chargePts = split.charge.map((p) => [p[0], p[1] > 0 ? p[1] : 0]);
    dischargePts = split.discharge.map((p) => [p[0], p[1] < 0 ? p[1] : 0]);
  }
  // Charging is drawn above zero in green, discharging below in red. The idle
  // half reads 0 rather than null: both lines must stay continuous, so they meet
  // on the axis instead of leaving a gap.

  // SOC: no grid points of its own, hold the recorder rows.
  let socPts = holdResample(await pull(hass, d, "battery_soc", startMs, endMs), startMs, endMs, stepMs);
  if (!socPts.length) {
    const live = num(d, "battery_soc");
    if (live != null) socPts = [[startMs, live], [endMs, live]];
  }

  // No "Load" series: the integration exposes no real load measurement.
  // total_power is the CT total and offgrid_power is the off-grid output, so
  // plotting either one as "load" would be wrong.
  //
  // No "Grid" series either: the battery line is the signed bat_power reading
  // (or, without signed history, its magnitude split by the status timeline),
  // so a Grid line would be an exact mirror of it. The signed boundary is still
  // visible via the 0 W hairline.
  const solar = d.entityIds.pv_total_power
    ? resampleOrLive(await pull(hass, d, "pv_total_power", startMs, endMs), d, "pv_total_power", startMs, endMs, stepMs)
    : [];

  const defs = [
    { name: "Charge", color: PALETTE.batteryCharge, data: chargePts, flip: false },
    { name: "Discharge", color: PALETTE.batteryDischarge, data: dischargePts, flip: false },
    ...(solar.length ? [{ name: "Solar", color: PALETTE.solar, data: solar, flip: false }] : []),
    { name: "SOC", color: PALETTE.soc, data: socPts, flip: true, axis: 1 },
  ].filter((s) => s.data.length);

  if (!defs.length) {
    placeholder(el, "No history for this window yet");
    renderOfftake(offtakeEl, null, d);
    if (legendEl) legendEl.innerHTML = "";
    return;
  }

  const hasSoc = socPts.length > 0;
  const socAxisIndex = 1;

  const series = defs.map((s) => {
    if (s.name === "SOC") {
      return Object.assign(
        line("SOC", s.data, s.color, hasSoc ? socAxisIndex : 0, true, true, true),
        {
          smooth: false,
          symbol: "circle",
          symbolSize: 0,
          showSymbol: false,
          clip: false,
          lineStyle: { width: 2, color: s.color, type: [7, 5], cap: "round", join: "round" },
          itemStyle: { color: s.color, borderColor: "#fff", borderWidth: 1 },
          areaStyle: { color: areaGrad(s.color, false, 0.1) },
        }
      );
    }
    const tail = s.data[s.data.length - 1];
    return Object.assign(line(s.name, s.data, s.color, 0, false, true), {
      smooth: false,
      lineStyle: {
        width: 2.4,
        color: s.color,
        cap: "round",
        join: "round",
        shadowColor: hexToRgba(s.color, 0.28),
        shadowBlur: 8,
        shadowOffsetY: 3,
      },
      areaStyle: {
        color: areaGrad(s.color, s.name === "Discharge", s.name === "Discharge" ? 0.16 : 0.12),
      },
      // One white-ringed dot on the newest reading: a terminus per line without
      // the noise of per-point symbols.
      markPoint: tail
        ? {
            symbol: "circle",
            symbolSize: 8,
            silent: true,
            itemStyle: { color: s.color, borderColor: "#fff", borderWidth: 2, shadowColor: hexToRgba(s.color, 0.45), shadowBlur: 6 },
            data: [{ coord: tail }],
          }
        : undefined,
      // A single hairline at 0 W marks the charge / discharge boundary.
      markLine:
        s.name === "Charge"
          ? {
              silent: true,
              symbol: "none",
              label: { show: false },
              lineStyle: { color: "rgba(62,62,62,0.16)", width: 1, type: [3, 3] },
              data: [{ yAxis: 0 }],
            }
          : undefined,
    });
  });

  const yAxis = [
    {
      type: "value",
      name: "W",
      nameGap: 8,
      nameTextStyle: { color: "#92979e", fontSize: 10 },
      splitLine: { lineStyle: { color: "#f0f0f2" } },
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: "#777777", fontSize: 10 },
    },
  ];
  if (hasSoc) {
    yAxis.push({
      type: "value",
      name: "%",
      min: 0,
      max: 100,
      nameGap: 8,
      nameTextStyle: { color: "#92979e", fontSize: 10 },
      splitLine: { show: false },
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: "#777777", fontSize: 10 },
    });
  }

  if (stale()) return;

  const chart = attachChart(echarts, el);
  chart.setOption(
    baseOpt(series, startMs, endMs, {
      tooltip: tipConf(makeTooltip(defs.map((s) => ({ name: s.name, color: s.color, data: s.data })), fmtPower)),
      grid: { left: 44, right: hasSoc ? 44 : 20, top: 24, bottom: 62 },
      dataZoom: [insideZoom(), sliderZoom()],
      yAxis,
      xAxis: {
        type: "time",
        min: startMs,
        max: endMs,
        axisLine: { lineStyle: { color: "#e5e5ea" } },
        axisTick: { show: false },
        axisLabel: {
          color: "#777777",
          fontSize: 10,
          hideOverlap: true,
          formatter: (v) =>
            new Date(v).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hour12: false }),
        },
      },
    })
  );

  renderLegend(legendEl, defs.map((s) => ({ name: s.name, color: s.color })), chart);

  // Charge / discharge energy for the same window, in the readout under the plot.
  const totals = await chargeDischargeForRange(hass, d, startMs, endMs).catch(() => null);
  renderOfftake(offtakeEl, totals && !totals.incomplete ? totals : null, d);
}
