/*
 * Shared helpers: asset URLs, value formatting, DOM/markup utilities and the
 * toast/confirm feedback used by every service call.
 *
 * Everything here is dependency-free (except the icon strings) so it can be
 * imported by views, charts and the element without cycles.
 */
import { ICON_BLUETOOTH, ICON_CT, ICON_WIFI } from "./config.js";

/* --- assets --------------------------------------------------------------- */

// Resolve against this module instead of hard-coding /marstek_static: src/util.js
// sits one level below frontend/, so BASE is the served directory.
const BASE = new URL("../", import.meta.url);

/** Resolve a path relative to frontend/ to an absolute URL. */
export const asset = (path) => new URL(path, BASE).href;

/* --- formatting ----------------------------------------------------------- */

export const EMPTY = "—";

export const isBlank = (v) => v === null || v === undefined || v === "unknown" || v === "unavailable";

/** "1.23 kWh" / "812 W" / "—". Wh values are folded into kWh. */
export function fmt(v, unit) {
  if (isBlank(v)) return EMPTY;
  const n = Number(v);
  if (!Number.isNaN(n) && unit === "Wh") return (n / 1000).toFixed(2) + " kWh";
  return String(v) + (unit ? " " + unit : "");
}

/** Split a value into { n, decimals, unit } so digits can tween while the unit
 * stays still. Returns null when there is nothing to show. */
export function numParts(v, unit) {
  if (isBlank(v)) return null;
  const n = Number(v);
  if (Number.isNaN(n)) return null;
  if (unit === "Wh") return { n: n / 1000, decimals: 2, unit: "kWh" };
  return { n, decimals: 0, unit: unit || "" };
}

/** YYYY-MM-DD in local time (Litepicker + <input type="date"> shape). */
export function fmtDate(ms) {
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** Wh -> "0.29" (kWh, two decimals) for the compact readouts. */
export const fmtKwh = (wh) => (wh == null ? EMPTY : (wh / 1000).toFixed(2));

/** Tooltip formatter shared by the power chart. */
export const fmtPower = (v, name) =>
  name === "SOC" ? (+v).toFixed(1) + " %" : Math.round(+v).toLocaleString() + " W";

/* --- markup / DOM --------------------------------------------------------- */

/** Escape a value for interpolation into an HTML template literal. */
export const esc = (s) => {
  if (s === null || s === undefined) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
};

/** Markup for a number that animateNum() can tween in place. */
export const numHtml = (p) =>
  p
    ? `<span class="mk-num" data-v="${p.n}" data-dec="${p.decimals}">${p.n.toFixed(p.decimals)}</span>` +
      (p.unit ? `<span class="mk-num"> ${p.unit}</span>` : "")
    : `<span class="mk-num" data-v="">—</span>`;

/**
 * Tween a number element from its previous value to the next one (ease-out).
 * The unit lives outside the span, so it never moves.
 */
export function animateNum(numEl, p) {
  if (!numEl) return;
  if (!p) {
    numEl.textContent = "—";
    numEl.dataset.v = "";
    return;
  }
  const decimals = p.decimals != null ? p.decimals : parseInt(numEl.dataset.dec || "0", 10);
  numEl.dataset.dec = String(decimals);
  const from = parseFloat(numEl.dataset.v);
  numEl.dataset.v = String(p.n);
  if (isFinite(from) && from === p.n) return;

  const start = isFinite(from) ? from : p.n;
  const dur = 450;
  const t0 = performance.now();
  const step = (now) => {
    const t = Math.min(1, (now - t0) / dur);
    const e = 1 - Math.pow(1 - t, 3);
    numEl.textContent = (start + (p.n - start) * e).toFixed(decimals);
    if (t < 1 && numEl.isConnected) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* --- wifi signal ---------------------------------------------------------- */

/**
 * WiFi RSSI -> quality tier. The two edges are the band boundaries of the
 * signal-history chart (-50 / -70 dBm), so the chip in the identity row and the
 * chart background always agree on what "strong" means.
 */
export function sigTier(rssi) {
  const n = Number(rssi);
  if (rssi === null || rssi === undefined || rssi === "" || !isFinite(n)) {
    return { key: "none", label: "No signal", color: "#92979e" };
  }
  if (n >= -50) return { key: "strong", label: "Strong", color: "#35e15b" };
  if (n >= -70) return { key: "medium", label: "Medium", color: "#ffb800" };
  return { key: "weak", label: "Weak", color: "#ff5050" };
}

/** Round signal chip for the identity row: colour by tier, dBm in the tooltip. */
export const wifiChip = (rssi) => {
  const s = sigTier(rssi);
  return `<span class="mk-chip-icon" data-live-sig title="WiFi ${esc(fmt(rssi, "dBm"))} · ${s.label}" style="color:${s.color}">${ICON_WIFI}</span>`;
};

/* --- bluetooth ------------------------------------------------------------ */

/* Link chips share one pair of colours so a green dot always means "linked". */
const CHIP_ON = "#35e15b";
const CHIP_OFF = "#92979e";

/**
 * BLE link state -> chip look. The sensor is an enum ("connect" /
 * "disconnect"), and anything else (missing entity, "unknown") reads as
 * disconnected rather than inventing a green chip.
 */
export function bleTier(bleState) {
  const on = bleState === "connect" || bleState === "on";
  return { key: on ? "on" : "off", label: on ? "Connected" : "Disconnected", color: on ? CHIP_ON : CHIP_OFF };
}

/** Bluetooth chip for the identity row, next to the WiFi one. */
export const bleChip = (bleState) => {
  const s = bleTier(bleState);
  return `<span class="mk-chip-icon" data-live-ble title="Bluetooth · ${s.label}" style="color:${s.color}">${ICON_BLUETOOTH}</span>`;
};

/* --- CT clamp ------------------------------------------------------------- */

/**
 * CT clamp state -> chip look. ``ct_state`` is a binary sensor ("on" / "off"),
 * so anything else (entity missing, "unknown" before the first EM.GetStatus)
 * reads as not connected rather than claiming the clamp is wired.
 */
export function ctTier(ctState) {
  const on = ctState === "on";
  return { on, label: on ? "CT · Connected" : "CT · Not connected", color: on ? CHIP_ON : CHIP_OFF };
}

/** CT chip for the identity row, between the WiFi and Bluetooth ones. */
export const ctChip = (ctState) => {
  const s = ctTier(ctState);
  return `<span class="mk-chip-icon" data-live-ct title="${esc(s.label)}" style="color:${s.color}">${ICON_CT}</span>`;
};

/* --- feedback ------------------------------------------------------------- */

const COLORS = { loading: "#92979e", success: "#25a568", error: "#d94f57", info: "#3e3e3e" };

const BOX =
  "position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);z-index:99999;" +
  "width:210px;min-height:170px;padding:26px 22px;background:#fff;" +
  "border:1px solid rgba(120,120,128,.2);border-radius:18px;box-shadow:0 12px 40px rgba(0,0,0,.18);" +
  "display:flex;flex-direction:column;align-items:center;justify-content:center;gap:16px;" +
  "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#3e3e3e;font-size:14px;text-align:center;";

/**
 * Show a toast. Loading toasts stay until resolved and add a backdrop; the
 * others dismiss themselves.
 */
export function toast(msg, type = "info") {
  const accent = COLORS[type] || COLORS.info;
  const box = document.createElement("div");
  box.style.cssText = BOX;

  const iconBox = document.createElement("div");
  iconBox.style.cssText = "display:flex;align-items:center;justify-content:center;width:40px;height:40px;";

  const txt = document.createElement("div");
  txt.textContent = msg;

  box.appendChild(iconBox);
  box.appendChild(txt);

  let overlay = null;
  if (type === "loading") {
    overlay = document.createElement("div");
    overlay.style.cssText = "position:fixed;inset:0;z-index:99998;background:rgba(0,0,0,.35);";
    document.body.appendChild(overlay);
    iconBox.innerHTML =
      `<span style="display:inline-block;width:34px;height:34px;border:3px solid #e8e8ea;` +
      `border-top-color:#21c1d7;border-radius:50%;animation:mkspin .7s linear infinite"></span>`;
    ensureSpinner();
  } else {
    iconBox.innerHTML = `<span style="font-size:34px;font-weight:700;line-height:1;color:${accent}">${
      type === "success" ? "✓" : type === "error" ? "✕" : "ℹ"
    }</span>`;
  }

  document.body.appendChild(box);
  const dismiss = () => {
    box.remove();
    if (overlay) overlay.remove();
  };
  if (type !== "loading") setTimeout(dismiss, type === "error" ? 3200 : 1800);

  return {
    resolve(t, m) {
      if (overlay) {
        overlay.remove();
        overlay = null;
      }
      const acc = t === "success" ? COLORS.success : COLORS.error;
      iconBox.innerHTML = `<span style="font-size:34px;font-weight:700;line-height:1;color:${acc}">${
        t === "success" ? "✓" : "✕"
      }</span>`;
      txt.textContent = m;
      setTimeout(dismiss, t === "error" ? 3200 : 1800);
    },
    dismiss,
  };
}

function ensureSpinner() {
  if (document.getElementById("mk-spin-keyframes")) return;
  const style = document.createElement("style");
  style.id = "mk-spin-keyframes";
  style.textContent = "@keyframes mkspin{to{transform:rotate(360deg)}}";
  document.head.appendChild(style);
}

/** Run a service call with loading -> success/error feedback. */
export async function runWithToast(label, fn) {
  const t = toast(label + "…", "loading");
  try {
    await fn();
    t.resolve("success", label + " done");
  } catch (e) {
    const msg = e && e.message ? e.message : String(e);
    t.resolve("error", label + " failed: " + msg);
  }
}
