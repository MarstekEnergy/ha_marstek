/*
 * Shared ECharts plumbing: lazy loading of the two vendored bundles, colour
 * maths, the tooltip card, axis/zoom defaults and the series factories both
 * charts compose from.
 *
 * Keeping them in one module is what makes the power chart and the signal
 * history chart look like they came from the same product: identical type ramp
 * (#777777 labels, #3e3e3e values), identical hairlines, identical zoom.
 */
import { asset, esc } from "../util.js";

/* --- bundle loading ------------------------------------------------------- */

/**
 * Inject a classic `<script>` and resolve with the element once it has run.
 *
 * A script that errored will never fire `load`, so its node is removed before
 * rejecting; callers that find the expected global missing remove the node too.
 */
function loadScript(src) {
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = src;
    s.onload = () => resolve(s);
    s.onerror = () => {
      s.remove();
      reject(new Error(`${src.split("/").pop()} load failed`));
    };
    document.head.appendChild(s);
  });
}

let echartsPromise = null;

/** Resolve window.echarts, injecting the bundle on first use. */
export function loadEcharts() {
  if (window.echarts) return Promise.resolve(window.echarts);
  if (!echartsPromise) {
    echartsPromise = loadScript(asset("echarts.min.js"))
      .then((script) => {
        if (window.echarts) return window.echarts;
        script.remove();
        throw new Error("echarts global missing after load");
      })
      .catch((err) => {
        // A rejected promise must not stay cached: a transient 404 or a
        // dropped connection would otherwise make every later chart render
        // replay the same rejection, with no way to retry short of a reload.
        echartsPromise = null;
        throw err;
      });
  }
  return echartsPromise;
}

let litepickerPromise = null;

/**
 * Resolve window.Litepicker (dual-month range picker), injecting JS + CSS.
 *
 * @param {Node} [node] a node inside the tree that will host the picker. The
 * stylesheet is linked into that node's root: HA mounts panels inside a shadow
 * root, where a document-level stylesheet would leave the calendar unstyled.
 */
export function loadLitepicker(node) {
  if (window.Litepicker) return Promise.resolve(window.Litepicker);
  if (!litepickerPromise) {
    // The calendar is inserted next to the panel, i.e. inside HA's shadow
    // tree, so its stylesheet is inlined there rather than linked: a <link>
    // inside a shadow root is not reliably applied and would leave the picker
    // unstyled.
    const root = node && node.getRootNode ? node.getRootNode() : document;
    const target = root.head || root;
    fetch(asset("litepicker.css"), { cache: "reload" })
      .then((r) => (r.ok ? r.text() : ""))
      .catch(() => "")
      .then((css) => {
        if (!css.trim()) return;
        if (target.querySelector && target.querySelector("[data-mk-litepicker-css]")) return;
        const style = document.createElement("style");
        style.setAttribute("data-mk-litepicker-css", "");
        style.textContent = css;
        target.appendChild(style);
      });

    litepickerPromise = loadScript(asset("litepicker.js"))
      .then((script) => {
        if (window.Litepicker) return window.Litepicker;
        script.remove();
        throw new Error("litepicker global missing after load");
      })
      .catch((err) => {
        // Same as loadEcharts: a failed injection must be retryable, otherwise
        // the date picker stays broken for the lifetime of the panel.
        litepickerPromise = null;
        throw err;
      });
  }
  return litepickerPromise;
}

/* --- colour --------------------------------------------------------------- */

/** #rrggbb -> rgba(r,g,b,a). */
export const hexToRgba = (hex, a) => {
  const h = String(hex || "").replace("#", "");
  const full = h.length === 3 ? h.split("").map((c) => c + c).join("") : h;
  const n = parseInt(full, 16);
  if (Number.isNaN(n)) return `rgba(0,0,0,${a})`;
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
};

/**
 * Vertical fade from a series colour into the 0 line (flipped for the negative
 * half so the tint pools below the axis). The alpha is a parameter because
 * overlapping series need a weaker film than two non-overlapping halves.
 */
export const areaGrad = (color, flip, alpha = 0.3) => ({
  type: "linear",
  x: 0,
  y: 0,
  x2: 0,
  y2: 1,
  colorStops: flip
    ? [
        { offset: 0, color: hexToRgba(color, 0) },
        { offset: 1, color: hexToRgba(color, alpha) },
      ]
    : [
        { offset: 0, color: hexToRgba(color, alpha) },
        { offset: 1, color: hexToRgba(color, 0) },
      ],
});

/* --- tooltip -------------------------------------------------------------- */

// Tooltip chrome is drawn by these formatters, so ECharts' own box is made
// transparent and borderless in tipConf(). The card itself is 50% white glass,
// 5px radius, 10px padding, no shadow.
const TIP_SHELL =
  "background:rgba(255,255,255,.5);border-radius:5px;padding:10px;" +
  "backdrop-filter:blur(20px) saturate(1.6);-webkit-backdrop-filter:blur(20px) saturate(1.6);" +
  'font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",sans-serif;';

/** 6px dot, the size the design uses in front of each row's label. */
export const tipDot = (color) =>
  `<span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:${color};` +
  `margin-right:6px;flex:none"></span>`;

// Row geometry from the same node: 17px tall, 14/17 type, both sides #3e3e3e.
export const tipRow = (marker, name, value) =>
  `<div style="display:flex;align-items:center;justify-content:space-between;gap:16px;height:17px">` +
  `<span style="display:flex;align-items:center;color:#3e3e3e;font-size:14px;line-height:17px;white-space:nowrap">${marker}${esc(name)}</span>` +
  `<span style="color:#3e3e3e;font-size:14px;line-height:17px;font-variant-numeric:tabular-nums;white-space:nowrap">${value}</span></div>`;

export const tipHead = (when) =>
  `<div style="color:#777777;font-size:12px;line-height:14px;margin-bottom:5px">${esc(when)}</div>`;

/** Body block: rows stack with a 10px gap, 220px wide like the design card. */
const tipBody = (rows) =>
  `<div style="display:flex;flex-direction:column;gap:10px;min-width:220px">${rows}</div>`;

/** Axis tooltip that renders every series in `params` explicitly. */
export const axisTooltip = (fmt) => (params) => {
  const arr = Array.isArray(params) ? params : [params];
  if (!arr.length) return "";
  const first = arr[0];
  const xv = Array.isArray(first.value) ? first.value[0] : first.axisValue;
  const when =
    first.axisValueLabel != null
      ? first.axisValueLabel
      : typeof xv === "number" && xv > 1e12
        ? new Date(xv).toLocaleString()
        : String(xv ?? "");
  const rows = arr.map((p) => {
    const v = Array.isArray(p.value) ? p.value[1] : p.value;
    const shown = v == null || v === "" ? "—" : fmt ? fmt(v, p.seriesName) : +(+v).toFixed(2);
    return tipRow(tipDot(p.color), p.seriesName + ":", shown);
  });
  return `<div style="${TIP_SHELL}">${tipHead(when)}${tipBody(rows.join(""))}</div>`;
};

/** Largest sample with t <= x (data sorted ascending), or null. */
export const nearestLE = (data, x) => {
  if (!data.length) return null;
  let lo = 0;
  let hi = data.length - 1;
  let res = null;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (data[mid][0] <= x) {
      res = mid;
      lo = mid + 1;
    } else hi = mid - 1;
  }
  return res == null ? data[0] : data[res];
};

/**
 * Manual axis tooltip: ignores ECharts' single-series params and looks up every
 * series' value at the pointer x, so a hovered timestamp always reports all
 * visible lines (ECharts collapses to one when the pointer snaps to a point).
 */
export const makeTooltip = (seriesData, fmt) => (params) => {
  const p = Array.isArray(params) ? params[0] : params;
  let x = p && p.axisValue;
  if (x == null && p && Array.isArray(p.value)) x = p.value[0];
  if (x == null) return "";
  const when = typeof x === "number" ? new Date(x).toLocaleString() : String(x);
  const rows = [];
  for (const s of seriesData) {
    if (!s.data.length) continue;
    const pt = nearestLE(s.data, x);
    // Sparse series only sample while active; a sample more than one poll
    // interval (60s) behind the cursor reads as 0 rather than a stale value.
    const v = pt == null ? null : x - pt[0] > 60000 ? 0 : pt[1];
    // A null sample means the series has no value at this instant, so its row is
    // left out entirely rather than reported as an empty placeholder.
    if (v == null) continue;
    rows.push(tipRow(tipDot(s.color), s.name + ":", fmt ? fmt(v, s.name) : v));
  }
  if (!rows.length) return "";
  return `<div style="${TIP_SHELL}">${tipHead(when)}${tipBody(rows.join(""))}</div>`;
};

/** Dashed hairline cursor for the time-axis line charts. */
export const linePointer = {
  type: "line",
  snap: false,
  lineStyle: { color: "#c7c7cc", width: 1, type: "dashed" },
};

/** Whole-column highlight for the month bars. */
export const shadowPointer = {
  type: "shadow",
  shadowStyle: { color: "rgba(120,120,128,0.12)" },
};

/** ECharts tooltip config wrapping one of the formatters above. */
export const tipConf = (formatter, axisPointer = linePointer) => ({
  trigger: "axis",
  confine: true,
  backgroundColor: "transparent",
  borderWidth: 0,
  padding: 0,
  extraCssText: "box-shadow:none;border:none;",
  axisPointer,
  formatter,
});

/* --- zoom ---------------------------------------------------------------- */

/**
 * Wheel / drag zoom inside the plot. filterMode:none keeps every point in the
 * series (only the window changes), so lines keep their shape at any zoom.
 * Double-click resets it (see attachChart).
 */
export const insideZoom = () => ({
  type: "inside",
  xAxisIndex: 0,
  filterMode: "none",
  start: 0,
  end: 100,
  zoomOnMouseWheel: true,
  moveOnMouseMove: true,
  moveOnMouseWheel: false,
});

/** Visible slider under the time axis, styled to the panel's muted palette. */
export const sliderZoom = () => ({
  type: "slider",
  xAxisIndex: 0,
  filterMode: "none",
  start: 0,
  end: 100,
  height: 20,
  bottom: 8,
  borderColor: "transparent",
  backgroundColor: "rgba(0,0,0,0.03)",
  fillerColor: "rgba(33,193,215,0.10)",
  dataBackground: {
    lineStyle: { color: "rgba(62,62,62,0.22)", width: 1 },
    areaStyle: { color: "rgba(62,62,62,0.05)" },
  },
  selectedDataBackground: {
    lineStyle: { color: "rgba(33,193,215,0.6)", width: 1 },
    areaStyle: { color: "rgba(33,193,215,0.10)" },
  },
  handleSize: "110%",
  handleStyle: { color: "#ffffff", borderColor: "rgba(0,0,0,0.18)", borderWidth: 1, shadowBlur: 4, shadowColor: "rgba(0,0,0,0.16)" },
  moveHandleSize: 3,
  moveHandleStyle: { color: "rgba(0,0,0,0.14)" },
  brushSelect: false,
  textStyle: { color: "#92979e", fontSize: 10 },
  labelFormatter: (v) => new Date(v).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }),
});

/* --- option / series factories ------------------------------------------ */

/** Base option for a time-axis chart pinned to [startMs, endMs]. */
export const baseOpt = (series, startMs, endMs, extra = {}) => ({
  animationDuration: 420,
  animationEasing: "cubicOut",
  grid: { left: 48, right: 52, top: 24, bottom: 34 },
  tooltip: tipConf(axisTooltip()),
  dataZoom: [insideZoom()],
  // The legend is rendered as HTML pills by the view, so ECharts' own legend
  // stays hidden but still owns the series-selection state the pills drive.
  legend: { show: false, data: series.map((x) => x.name) },
  xAxis: {
    type: "time",
    min: startMs,
    max: endMs,
    axisLine: { lineStyle: { color: "#e5e5ea" } },
    axisTick: { show: false },
    axisLabel: { color: "#777777", fontSize: 10, hideOverlap: true },
    splitLine: { show: false },
  },
  ...extra,
  series,
});

/** A line with an optional soft fade under it. */
export const line = (name, data, color, yidx = 0, dashed = false, area = false, areaFlip = false) => ({
  name,
  type: "line",
  smooth: true,
  symbol: "none",
  yAxisIndex: yidx,
  lineStyle: { width: 2, color, type: dashed ? "dashed" : "solid", cap: "round", join: "round" },
  itemStyle: { color },
  emphasis: { focus: "series", lineStyle: { width: 3 } },
  areaStyle: area ? { color: areaGrad(color, areaFlip) } : undefined,
  data,
});

/** Dispose any instance mounted on `el`, clear it and create a fresh one. */
export function attachChart(echarts, el) {
  if (!el) return null;
  const old = echarts.getInstanceByDom(el);
  if (old) old.dispose();
  el.innerHTML = "";
  const chart = echarts.init(el);
  // Inside zoom has no handle to drag back, so a double-click restores the
  // full preset window on any chart that added the dataZoom component.
  chart.on("dblclick", () => chart.dispatchAction({ type: "dataZoom", start: 0, end: 100 }));
  return chart;
}
