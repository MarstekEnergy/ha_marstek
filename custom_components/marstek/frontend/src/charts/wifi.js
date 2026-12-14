/*
 * WiFi signal history: one smooth curve over three quality bands.
 *
 * The design is a 975x354 card whose plot is split into three
 * full-width zones — green from 0 to -50 dBm, amber from -50 to -70, red from
 * -70 to -100 — with a single line running across them. The line takes the
 * colour of the zone it is passing through, the way the battery chart splits
 * charge and discharge, so the curve itself reads as a signal-quality trace.
 *
 * The recorder writes a row only when RSSI changes, so raw points are resampled
 * onto a 5-minute grid with sample-and-hold; stretches before the first sample
 * stay empty instead of pretending the link was up.
 */
import { attachChart, hexToRgba, loadEcharts } from "./base.js";
import { fetchHistoryStrict, holdResample } from "../data.js";
import { EMPTY, esc, sigTier } from "../util.js";

const STEP_MS = 5 * 60 * 1000;
const DAY_MS = 24 * 3600 * 1000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** Monotonic render id; the newest call to renderWifiChart owns the element. */
let RENDER_SEQ = 0;

/** Zone edges in dBm, matching the three rectangles in the file. */
const STRONG = -50;
const MEDIUM = -70;

const BAND = {
  strong: "#35e15b",
  medium: "#ffb800",
  weak: "#ff5050",
};

/** Band wash: the file draws solid zones; a tint keeps the curve readable. */
const WASH = 0.2;

const hhmm = (ms) => {
  const d = new Date(ms);
  if (d.getMinutes() || d.getSeconds()) {
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }
  return `${String(d.getHours()).padStart(2, "0")}:00`;
};

/**
 * Placeholder with a manual retry link.
 *
 * The card is only repainted on a DOM rebuild (day switch, device switch,
 * page load), so whatever lands here sticks around. A transient recorder
 * miss must therefore be distinguishable from a genuinely empty day, and
 * both deserve an escape hatch that does not need a full page refresh.
 */
const retryPlaceholder = (el, text, onRetry) => {
  el.innerHTML =
    `<div class="mk-chart-ph">${esc(text)}<button type="button" class="mk-ph-retry">Retry</button></div>`;
  const btn = el.querySelector(".mk-ph-retry");
  if (btn) btn.addEventListener("click", onRetry);
};

/**
 * @param {object} opts
 * @param {HTMLElement} opts.el
 * @param {object} opts.hass
 * @param {string} opts.entityId  wifi_rssi (sensor.wifi_signal_strength)
 * @param {number} opts.startMs   local midnight of the displayed day
 */
export async function renderWifiChart({ el, hass, entityId, startMs }) {
  if (!el) return;

  let echarts;
  try {
    echarts = await loadEcharts();
  } catch {
    el.innerHTML = '<div class="mk-chart-ph">ECharts failed to load</div>';
    return;
  }

  if (!entityId) {
    el.innerHTML = '<div class="mk-chart-ph">WiFi signal entity is not available</div>';
    return;
  }

  // Fast pager clicks and retry taps interleave async renders: each call owns
  // its run through a token stamped on the element, so a slow older response
  // can never overwrite a newer day's chart or placeholder.
  const token = ++RENDER_SEQ;
  el.dataset.renderToken = String(token);
  const stale = () => !el.isConnected || el.dataset.renderToken !== String(token);

  // The axis always spans a full day (00:00 -> 24:00) like the file; data stops
  // at "now" so the future half of today stays empty instead of being invented.
  const dayEnd = startMs + DAY_MS;
  const dataEnd = Math.min(dayEnd, Date.now());

  const reload = () => renderWifiChart({ el, hass, entityId, startMs });

  let rows = await fetchHistoryStrict(hass, entityId, startMs, dataEnd);
  if (stale()) return;

  if (rows == null) {
    // The recorder query itself failed (websocket hiccup, HA busy). One silent
    // retry after a beat absorbs the transient case; a persistent failure gets
    // the retry button instead of masquerading as "no data for this day".
    await sleep(1500);
    if (stale()) return;
    rows = await fetchHistoryStrict(hass, entityId, startMs, dataEnd);
    if (stale()) return;
    if (rows == null) {
      retryPlaceholder(el, "Couldn't load signal history", reload);
      return;
    }
  }

  if (!rows.length) {
    retryPlaceholder(el, "No WiFi signal history for this day", reload);
    return;
  }

  const data = holdResample(rows, startMs, dataEnd, STEP_MS);

  attachChart(echarts, el).setOption({
    animationDuration: 420,
    animationEasing: "cubicOut",
    // No plot background: the card already sits on the panel surface, and a
    // second grey wash turns into a dark block in the dark theme. The three
    // quality zones below are the only background this chart needs.
    grid: { left: 40, right: 12, top: 26, bottom: 24 },
    tooltip: {
      trigger: "axis",
      confine: true,
      backgroundColor: "rgba(255,255,255,0.5)",
      borderWidth: 0,
      padding: 0,
      extraCssText: "border-radius:5px;backdrop-filter:blur(6px);",
      formatter: (params) => {
        const p = Array.isArray(params) ? params[0] : params;
        if (!p || !Array.isArray(p.value)) return "";
        const [t, v] = p.value;
        const c = sigTier(v).color;
        return (
          `<div style="padding:9px 10px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">` +
          `<div style="color:#777777;font-size:12px;line-height:14px">${esc(hhmm(t))}</div>` +
          `<div style="display:flex;align-items:center;gap:5px;margin-top:6px">` +
          `<span style="width:6px;height:6px;border-radius:50%;background:${c};display:inline-block"></span>` +
          `<span style="color:#3e3e3e;font-size:14px;line-height:17px">Signal Strength: ${
            v == null ? EMPTY : Math.round(v) + " dBm"
          }</span></div></div>`
        );
      },
      axisPointer: {
        type: "line",
        snap: false,
        lineStyle: { color: "#aeaeb2", width: 1 },
      },
    },
    xAxis: {
      type: "time",
      min: startMs,
      max: dayEnd,
      interval: 4 * 3600 * 1000,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        color: "#777777",
        fontSize: 10,
        // The right edge of the axis is the next midnight: label it 24:00.
        formatter: (v) => {
          const d = new Date(v);
          return d.getHours() === 0 && v > startMs ? "24:00" : hhmm(v);
        },
      },
      splitLine: { show: false },
    },
    yAxis: {
      type: "value",
      min: -100,
      max: 0,
      interval: 50,
      name: "dBm",
      nameGap: 10,
      nameTextStyle: { color: "#777777", fontSize: 10, align: "right" },
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { color: "#777777", fontSize: 10, letterSpacing: 0.5 },
      splitLine: { show: false },
    },
    // The curve inherits the colour of the zone it is in, so a dip into amber
    // or red is visible on the line itself and not only in the background.
    visualMap: {
      show: false,
      seriesIndex: 0,
      dimension: 1,
      pieces: [
        { lte: MEDIUM, color: BAND.weak },
        { gt: MEDIUM, lte: STRONG, color: BAND.medium },
        { gt: STRONG, color: BAND.strong },
      ],
    },
    series: [
      {
        name: "Signal",
        type: "line",
        smooth: 0.35,
        symbol: "none",
        clip: false,
        lineStyle: { width: 2.4, color: BAND.strong, cap: "round", join: "round" },
        areaStyle: { opacity: 0.12 },
        emphasis: { disabled: true },
        data,
        markArea: {
          silent: true,
          data: [
            [
              { yAxis: 0, itemStyle: { color: hexToRgba(BAND.strong, WASH) } },
              { yAxis: STRONG },
            ],
            [
              { yAxis: STRONG, itemStyle: { color: hexToRgba(BAND.medium, WASH) } },
              { yAxis: MEDIUM },
            ],
            [
              { yAxis: MEDIUM, itemStyle: { color: hexToRgba(BAND.weak, WASH) } },
              { yAxis: -100 },
            ],
          ],
        },
        // Hairlines on the two thresholds, so the zones read as measured
        // boundaries rather than decoration.
        markLine: {
          silent: true,
          symbol: "none",
          label: { show: false },
          lineStyle: { color: "rgba(62,62,62,0.18)", width: 1, type: [3, 3] },
          data: [{ yAxis: STRONG }, { yAxis: MEDIUM }],
        },
      },
    ],
  });
}
