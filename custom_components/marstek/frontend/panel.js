/*
 * Marstek sidebar panel — entry module.
 *
 * This file owns state and event wiring only. Everything else lives in src/:
 *
 *   src/config.js           entity vocabulary, option lists, palette
 *   src/entities.js         hass -> one record per device
 *   src/data/               recorder access + time-series shaping
 *   src/charts/             ECharts: shared base, power chart, signal chart
 *   src/views/              pure markup builders, one per page region
 *   src/util/               formatting, DOM helpers, toasts
 *   styles/                 design tokens, layout, components, chart chrome
 *
 * The page is a single merged view (device identity + configuration on the
 * left, charts and diagnostics on the right). Charts
 * are only re-rendered on demand — a `hass` update refreshes bound text in place
 * so ECharts instances are never destroyed mid-fetch.
 */
import { ICON_LOCK_CLOSED, ICON_LOCK_OPEN, STAT_TABS } from "./src/config.js";
import { collectDevices, deviceImage, num, val } from "./src/entities.js";
import { computeRange } from "./src/data.js";
import {
  NOT_SUPPORTED,
  clockLabel,
  renderBasicSection,
  renderFaults,
  renderFirmwareSection,
  renderHero,
  renderSettingsSection,
  renderSummary,
  renderTopbar,
  renderWifiCard,
  statusPill,
  supports,
} from "./src/views.js";
import { renderPowerChart } from "./src/charts/power.js";
import { renderWifiChart } from "./src/charts/wifi.js";
import { loadLitepicker } from "./src/charts/base.js";
import { openDodSheet } from "./src/dod-sheet.js";
import { openClockSheet } from "./src/clock-sheet.js";
import { modeLabel } from "./src/modes.js";
import { openModeSheet } from "./src/mode-sheet.js";
import {
  openMeterNotice,
  openRestartNotice,
  openUnsupportedNotice,
} from "./src/notice.js";
import { openPowerSheet } from "./src/power-sheet.js";
import {
  notificationsSummary,
  openNotificationsSheet,
} from "./src/tg-sheets.js";
import {
  DEFAULT_CHARGE_POWER_MAX,
  DEFAULT_DISCHARGE_POWER_MAX,
  rulesFromSlots,
  sameSchedule,
  slotsFromRules,
} from "./src/schedule.js";
import {
  EMPTY,
  animateNum,
  asset,
  bleTier,
  ctTier,
  esc,
  fmt,
  fmtDate,
  isBlank,
  runWithToast,
  sigTier,
  toast,
} from "./src/util.js";

/* --- stylesheets ---------------------------------------------------------- */

const CSS_FILES = ["styles/tokens.css", "styles/layout.css", "styles/components.css", "styles/charts.css"];

// The panel element is rebuilt every time the sidebar page is opened, so the
// header's device choice has to outlive the instance; otherwise every visit
// falls back to the first device in the registry.
const DEVICE_KEY = "marstek-panel.device";

/** Short labels for the coordinator's outage layer, shown in the online pill. */
const OFFLINE_LABELS = {
  device_offline: "Offline",
  ha_network: "No UDP",
  device_silent: "UDP silent",
  protocol: "Protocol",
  unknown: "Unknown",
};

const offlineLabel = (layer) => OFFLINE_LABELS[layer] || "Offline";

/**
 * Stable signature of the device list, used to detect adds and removals.
 *
 * The name and the firmware version are part of it because the header labels
 * are static markup built from them: without it a firmware upgrade leaving the
 * page open would keep showing the old version until a reload.
 */
export const deviceSignature = (devices) =>
  devices
    .map((d) => [d.deviceId, d.name, d.swVersion].join("~"))
    .sort()
    .join("|");

let cssPromise = null;

/**
 * Fetch the four stylesheets once and concatenate them.
 *
 * They are inlined into a <style> element inside the panel instead of being
 * linked: panel_custom mounts the element inside ha-panel-custom's shadow tree,
 * and a <link rel="stylesheet"> appended there is not reliably applied (a
 * document-level link cannot cross the shadow boundary at all).
 *
 * ``cache: "reload"`` skips the HTTP cache, so an edit is picked up even when
 * the panel is loaded from an unversioned URL. Four small files per page load
 * is a fine trade.
 */
function loadCss(version) {
  if (cssPromise) return cssPromise;
  cssPromise = Promise.all(
    CSS_FILES.map((file) =>
      fetch(asset(file) + version, { cache: "reload" })
        .then((r) => (r.ok ? r.text() : ""))
        .catch(() => "")
    )
  ).then((parts) => parts.join("\n"));
  return cssPromise;
}

/** The root the fallback <link> tags go into: <head> or the shadow root. */
function styleRoot(node) {
  const root = node && node.getRootNode ? node.getRootNode() : document;
  return root.head || root;
}

/**
 * Fallback used only when fetching the CSS text fails (blocked fetch, offline
 * cache miss): link the files into whichever root the panel lives in.
 */
function linkStyles(version, node) {
  const target = styleRoot(node);
  CSS_FILES.forEach((file) => {
    const id = "mk-css-" + file.replace(/[^a-z0-9]+/gi, "-");
    if (target.querySelector && target.querySelector("#" + id)) return;
    const link = document.createElement("link");
    link.id = id;
    link.rel = "stylesheet";
    link.href = asset(file) + version;
    target.appendChild(link);
  });
}

const DAY_MS = 24 * 3600 * 1000;

const startOfToday = () => {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  return d.getTime();
};

const firmwareText = (d) => {
  const fw = String(d.swVersion ?? "").trim();
  return fw && fw !== "0" ? fw : "—";
};

class MarstekPanel extends HTMLElement {
  constructor() {
    super();
    this._hass = null;
    this._devices = [];
    this._deviceId = this._loadDeviceId();
    this._statTab = "today";
    // Per device, not per panel: locking one unit must not lock another, and a
    // just-clicked switch on one unit must not hold the switches of the next.
    this._lockedDevices = new Set();
    this._togglePending = new Map(); // deviceId -> performance.now() deadline
    this._chartToken = 0; // guards against stale async chart renders
    this._wifiDay = startOfToday();
    this._fp = null; // Litepicker instance for the signal day pager
    this._devselDocClick = null; // outside-click closer for the device dropdown
    // Telegram settings come from the integration's own websocket API; the
    // payload is cached per device so a hass poll does not re-run the call.
    this._tg = null;
    this._tgDeviceId = null;
    this._tgFetchedAt = 0;
    this._tgPending = null; // in-flight marstek/telegram/get promise
    // The bundle is served under a content-hashed path, so this is normally
    // empty; it still carries a query if the panel is loaded by an older URL.
    this._version = new URL(import.meta.url).search;
    this._ready = false; // first paint waits for the stylesheets
    this._host = null; // element the markup is rendered into
  }

  /* --- Home Assistant plumbing ------------------------------------------ */

  set hass(hass) {
    this._hass = hass;
    const prevId = this._deviceId;
    const prevSignature = deviceSignature(this._devices);
    this._devices = collectDevices(hass);
    // A unit added or removed while the page is open changes the header
    // dropdown, which is static markup: the page has to be rebuilt for it to
    // list the new device. A poll with the same units keeps the charts alive.
    const devicesChanged = deviceSignature(this._devices) !== prevSignature;
    // Resolve the selection only once a list exists: an integration reload can
    // report no entities for a beat, and clearing the id then would bounce the
    // page back to the first device. A stored choice wins over the default, so
    // a re-created panel reopens on the unit that was selected last.
    if (this._devices.length) {
      const has = (id) => !!id && this._devices.some((d) => d.deviceId === id);
      if (!has(this._deviceId)) {
        const stored = this._loadDeviceId();
        this._deviceId = has(stored) ? stored : this._devices[0].deviceId;
        this._saveDeviceId(this._deviceId);
      }
    }

    // Styling is resolved by connectedCallback; rendering before the sheets are
    // in place would paint one unstyled frame.
    if (!this.isConnected || !this._ready) return;

    // The selected device disappeared (removed, or replaced on reload): drop the
    // charts before rebuilding, since the old instances belong to another unit.
    if (prevId && prevId !== this._deviceId) {
      this._disposeCharts();
      this._tg = null;
      this._tgDeviceId = null;
      this._tgFetchedAt = 0;
      this._tgPending = null;
      this._render();
      return;
    }

    if (devicesChanged) {
      this._disposeCharts();
      this._render();
      return;
    }

    const d = this._currentDevice();
    // Charts hold expensive ECharts instances and async recorder reads; a poll
    // only refreshes the bound text so those instances survive.
    if (this.querySelector("[data-chart]")) {
      if (d) this._refreshLive(d);
      this._maybeLoadTg();
      return;
    }
    this._render();
  }

  set panel(p) {
    this._panel = p;
  }

  connectedCallback() {
    // Build the style + host scaffolding first: the panel must never paint
    // before its CSS is in the tree.
    this._ready = false;
    this._mount().then(() => {
      this._ready = true;
      if (this._hass && this.isConnected) this._render();
    });
  }

  /**
   * Create the persistent shell: a <style> with the whole style layer, then the
   * host element the views render into. Both survive every re-render, which is
   * why the markup is written to `_host` instead of `this.innerHTML`.
   */
  async _mount() {
    if (this._host && this._host.isConnected) return;

    const css = await loadCss(this._version);
    // A custom element is inline by default; inside HA's flex layout that makes
    // the whole page collapse into an inline box.
    this.style.display = "block";
    this.innerHTML = "";

    if (css.trim()) {
      const style = document.createElement("style");
      style.setAttribute("data-mk-style", "");
      style.textContent = css;
      this.appendChild(style);
    } else {
      // fetch was blocked: fall back to <link> tags in the panel's own root.
      linkStyles(this._version, this);
    }

    const host = document.createElement("div");
    host.className = "mk-host";
    this.appendChild(host);
    this._host = host;
  }

  disconnectedCallback() {
    this._ready = false;
    this._disposeCharts();
    if (this._devselDocClick) {
      document.removeEventListener("click", this._devselDocClick);
      this._devselDocClick = null;
    }
    if (this._fp) {
      this._fp.destroy();
      this._fp = null;
    }
  }

  /** Device id kept from the previous visit, or null. */
  _loadDeviceId() {
    try {
      return localStorage.getItem(DEVICE_KEY);
    } catch {
      // Storage can be disabled (private mode); the panel still works, it just
      // does not remember the choice.
      return null;
    }
  }

  _saveDeviceId(id) {
    try {
      if (id) localStorage.setItem(DEVICE_KEY, id);
      else localStorage.removeItem(DEVICE_KEY);
    } catch {
      // Ignore: persistence is a convenience, not a requirement.
    }
  }

  _currentDevice() {
    return this._devices.find((d) => d.deviceId === this._deviceId) || this._devices[0] || null;
  }

  /** The padlock belongs to one device, like the settings it guards. */
  _isLocked() {
    return this._lockedDevices.has(this._deviceId);
  }

  /* --- render ------------------------------------------------------------ */

  _render() {
    // A rebuild detaches the pager's anchor element, so the picker goes with it.
    if (this._fp) {
      this._fp.destroy();
      this._fp = null;
    }

    const host = this._host;
    if (!host) return;

    if (!this._hass) {
      host.innerHTML = `<div class="mk-app"><div class="mk-ph">Loading…</div></div>`;
      return;
    }

    if (!this._devices.length) {
      host.innerHTML =
        `<div class="mk-app"><main class="mk-grid" style="grid-template-columns:minmax(0,1fr)">` +
        `<section class="mk-card mk-pad"><div class="mk-card-title">Marstek</div>` +
        `<div class="mk-ph" style="justify-content:flex-start">No Marstek devices configured. Add the integration first.</div>` +
        `</section></main></div>`;
      return;
    }

    const d = this._currentDevice();
    const img = deviceImage(d);
    const tabs = STAT_TABS.map(
      (t) =>
        `<button type="button" class="${t === this._statTab ? "active" : ""}" data-stattab="${t}">${
          t.charAt(0).toUpperCase() + t.slice(1)
        }</button>`
    ).join("");

    // Build the whole page into a string first: a view that throws midway must
    // not leave the host half-populated (and the panel blank).
    let markup;
    try {
      markup =
        `<div class="mk-app">` +
        renderTopbar(this._devices, this._deviceId, asset("../brand/logo@2x.png"), deviceImage) +
        `<main class="mk-grid">` +
        `<aside class="mk-col-left">` +
        renderHero(d, img) +
        renderBasicSection(d) +
        renderFirmwareSection(d) +
        renderSettingsSection(d, { locked: this._isLocked(), tg: this._tg }) +
        `</aside>` +
        `<div class="mk-col-right">` +
        `<div class="mk-toolbar">` +
        `<div class="mk-seg" data-stattabs>${tabs}</div>` +
        `</div>` +
        `<section class="mk-chart-card">` +
        `<div class="mk-card-head"><span></span><div class="mk-legend" data-legend></div></div>` +
        `<div class="mk-chart" data-chart="power"></div>` +
        `<div class="mk-offtake" data-offtake></div>` +
        `</section>` +
        `<div class="mk-cards-3 mk-section-gap">${renderSummary()}</div>` +
        `<section class="mk-card mk-pad mk-section-gap">` +
        `<div class="mk-card-head"><span class="mk-card-title" title="Per-subsystem bitmask from the device's Err.Get. 0x0 means no flag raised.">Realtime Fault List</span></div>` +
        `<div style="margin-top:16px" data-faults>${renderFaults(d)}</div>` +
        `</section>` +
        renderWifiCard(this._wifiDay) +
        `</div></main></div>`;
    } catch (err) {
      console.error("Marstek panel: render failed", err);
      host.innerHTML =
        `<div class="mk-app"><main class="mk-grid" style="grid-template-columns:minmax(0,1fr)">` +
        `<section class="mk-card mk-pad"><div class="mk-card-title">Marstek</div>` +
        `<div class="mk-ph" style="justify-content:flex-start">Panel failed to render: ${esc(
          String((err && err.message) || err)
        )}</div>` +
        `</section></main></div>`;
      return;
    }

    host.innerHTML = markup;

    this._wire();
    // The padlock and the controls it guards are per device, so paint the
    // selected unit's state on the fresh DOM (a device switch renders anew).
    this._applyLock();
    this._refreshLive(d);
    this._maybeLoadTg();
    this._renderCharts();
  }

  /* --- charts ------------------------------------------------------------ */

  _disposeCharts() {
    if (!window.echarts) return;
    this.querySelectorAll("[data-chart]").forEach((el) => {
      const inst = window.echarts.getInstanceByDom(el);
      if (inst) inst.dispose();
    });
  }

  async _renderCharts() {
    const d = this._currentDevice();
    if (!d) return;

    const token = ++this._chartToken;
    const { start, end } = computeRange(this._statTab, this);

    await renderPowerChart({
      el: this.querySelector('[data-chart="power"]'),
      legendEl: this.querySelector("[data-legend]"),
      offtakeEl: this.querySelector("[data-offtake]"),
      hass: this._hass,
      d,
      startMs: start,
      endMs: end,
      statTab: this._statTab,
      guard: () => token !== this._chartToken,
    });

    this._renderWifi();
  }

  _renderWifi() {
    const d = this._currentDevice();
    if (!d) return;
    const label = this.querySelector("[data-wifi-date-label]");
    if (label) label.textContent = fmtDate(this._wifiDay);
    renderWifiChart({
      el: this.querySelector('[data-chart="wifi"]'),
      hass: this._hass,
      entityId: d.entityIds.wifi_rssi,
      startMs: this._wifiDay,
    });
  }

  /* --- live values ------------------------------------------------------- */

  /**
   * Repaint every bound value without touching the DOM structure, so charts,
   * focus and dropdown state all survive a state update.
   */
  _refreshLive(d) {
    const soc = num(d, "battery_soc");
    const pct = soc === null ? 0 : Math.max(0, Math.min(100, soc));
    const tier = soc === null ? "na" : soc < 20 ? "low" : soc < 50 ? "mid" : "ok";

    const socBar = this.querySelector("[data-live-soc-bar]");
    if (socBar) {
      socBar.dataset.tier = tier;
      const fill = socBar.querySelector("[data-soc-fill]");
      if (fill) fill.style.width = pct + "%";
    }
    const socVal = this.querySelector('[data-live="soc"]');
    if (socVal) {
      const target = soc === null ? null : { n: soc, decimals: 0, unit: "%" };
      const inner = socVal.querySelector(".mk-num");
      if (inner) animateNum(inner, target);
      else socVal.textContent = soc === null ? "—" : Math.round(pct) + "%";
    }

    // Connection + battery status pills. When the coordinator has attributed
    // the outage to a layer, word the pill by that layer instead of printing
    // "Offline" for a device that answers ping or for dropped replies.
    const connectedState = d.states.connected;
    const online = connectedState ? connectedState.state === "on" : false;
    const connectionLayer =
      connectedState && connectedState.attributes
        ? connectedState.attributes.connection_layer
        : null;
    const onPill = this.querySelector('[data-live-pill="online"]');
    if (onPill) {
      onPill.textContent = online ? "Online" : offlineLabel(connectionLayer);
      onPill.className = "mk-pill " + (online ? "mk-pill--ok" : "mk-pill--idle");
      const summary =
        connectedState && connectedState.attributes
          ? connectedState.attributes.connection_summary
          : null;
      onPill.title = online ? "" : summary || "";
    }
    const st = statusPill(d);
    const stPill = this.querySelector('[data-live-pill="status"]');
    if (stPill) {
      stPill.textContent = st.text;
      stPill.className = "mk-pill " + st.cls;
    }

    const chip = this.querySelector("[data-live-sig]");
    if (chip) {
      const s = sigTier(val(d, "wifi_rssi"));
      chip.style.color = s.color;
      chip.title = "WiFi " + fmt(val(d, "wifi_rssi"), "dBm") + " · " + s.label;
    }

    const ctChipEl = this.querySelector("[data-live-ct]");
    if (ctChipEl) {
      const c = ctTier(val(d, "ct_state"));
      ctChipEl.style.color = c.color;
      ctChipEl.title = c.label;
    }

    const bleChipEl = this.querySelector("[data-live-ble]");
    if (bleChipEl) {
      const b = bleTier(val(d, "ble_state"));
      bleChipEl.style.color = b.color;
      bleChipEl.title = "Bluetooth · " + b.label;
    }

    // CT phase powers in the readout under the chart: repainted here so the
    // numbers follow the poll without re-rendering the chart. The lifetime
    // counters are tile rows and go through data-live-entity instead.
    this.querySelectorAll("[data-live-ct-phase]").forEach((el) => {
      const w = num(d, el.dataset.liveCtPhase);
      const txt = w == null ? "—" : Math.round(w).toLocaleString();
      if (el.textContent !== txt) el.textContent = txt;
    });

    // PV input powers in the same readout. The selector is empty on models
    // without DC PV inputs, so nothing is repainted there.
    this.querySelectorAll("[data-live-pv]").forEach((el) => {
      const w = num(d, el.dataset.livePv);
      const txt = w == null ? "—" : Math.round(w).toLocaleString();
      if (el.textContent !== txt) el.textContent = txt;
    });

    const model = this.querySelector('[data-live="model"]');
    if (model) model.textContent = d.model || "—";
    const fw = this.querySelector('[data-live="firmware"]');
    if (fw) fw.textContent = firmwareText(d);

    // Entity-backed rows (values only; labels never change).
    this.querySelectorAll("[data-live-entity]").forEach((el) => {
      const key = el.dataset.liveEntity;
      // The row may name the API method the reading comes from: a firmware
      // that never implements it gets "Not supported" and a dimmed row, not a
      // bare dash that looks like a missing poll.
      const requires = el.closest("[data-live-requires]")?.dataset.liveRequires || "";
      const gated = !!requires && !supports(d, requires);
      let v = val(d, key);
      if (key === "ble_state") {
        v = v === "connect" ? "Connected" : v === "disconnect" ? "Disconnected" : v;
      }
      if (key === "ct_state") {
        v = v === "on" ? "Connected" : v === "off" ? "Not connected" : v;
      }
      const txt = gated ? NOT_SUPPORTED : fmt(v, el.dataset.liveUnit || "");
      if (el.textContent !== txt) el.textContent = txt;
      el.classList.toggle("mk-row-v--empty", gated || isBlank(v));
      el.closest(".mk-row")?.classList.toggle("is-disabled", gated);
    });

    // Work Mode / Depth of Discharge / Maximum Charge Power / Maximum Grid
    // Power are display-only: rewrite the value text in place instead of
    // driving an input control. `gated` marks a value this firmware cannot
    // report, which dims the row and drops the chevron.
    const setValue = (sel, text, gated = false) => {
      const el = this.querySelector(sel);
      if (!el) return;
      if (el.textContent !== text) el.textContent = text;
      el.classList.toggle("mk-row-v--empty", gated || text === EMPTY);
      el.closest(".mk-row")?.classList.toggle("is-disabled", gated);
    };
    const getInfo = supports(d, "Sys.GetInfo");
    // Same label as the sheet: "auto" is Self-Consumption in the Marstek app,
    // never the capitalised protocol value.
    const mode = String(val(d, "device_mode") || "");
    setValue("[data-mode-val]", modeLabel(mode) || EMPTY);
    // The three below are Sys.GetInfo readings, so a firmware without that
    // method has no value to show -- "unknown W" would read as a broken poll.
    const dod = num(d, "dod");
    setValue(
      "[data-dod-val]",
      !getInfo ? NOT_SUPPORTED : dod === null ? EMPTY : `${Math.round(dod)}%`,
      !getInfo
    );
    const pv = val(d, "power_version");
    setValue("[data-pv-val]", !getInfo ? NOT_SUPPORTED : fmt(pv, "W"), !getInfo);
    const mcp = val(d, "max_charge_power");
    setValue("[data-mcp-val]", !getInfo ? NOT_SUPPORTED : fmt(mcp, "W"), !getInfo);

    // Device Time: the drift wording follows the offset sensor, which is read
    // on setup, hourly and after a manual sync.
    const clockEl = this.querySelector("[data-clock-val]");
    if (clockEl) {
      const clockText = clockLabel(d);
      if (clockEl.textContent !== clockText) clockEl.textContent = clockText;
      clockEl.classList.toggle("mk-row-v--empty", clockText === EMPTY);
    }

    // Switches mirror their entities; skip while a just-clicked write is still
    // in the debounce window so they do not flash back to the old value.
    const toggleHold = this._togglePending.get(d.deviceId) || 0;
    if (!(toggleHold && performance.now() < toggleHold)) {
      this.querySelectorAll("[data-tog]").forEach((t) => {
        const kind = t.dataset.tog;
        const on =
          (d.states[kind === "led" ? "led" : "bluetooth_advertising"] || {}).state === "on";
        t.classList.toggle("on", on);
        t.setAttribute("aria-checked", String(on));
      });
    }

    // Fault tiles hold no interactive controls, so they are rebuilt outright.
    const faults = this.querySelector("[data-faults]");
    if (faults) faults.innerHTML = renderFaults(d);
  }

  /* --- wiring ------------------------------------------------------------ */

  _wire() {
    // A product image that fails to load is hidden rather than left broken.
    this.querySelectorAll("[data-devimg]").forEach((img) =>
      img.addEventListener("error", () => {
        img.style.display = "none";
      })
    );

    this._wireDevicePicker();
    this._wireSettings();
    this._wireNotifications();
    this._wireWifiPager();

    this.querySelectorAll("[data-stattab]").forEach((b) =>
      b.addEventListener("click", () => {
        const tab = b.dataset.stattab;
        if (tab === this._statTab) return;
        this._statTab = tab;
        this.querySelectorAll("[data-stattab]").forEach((x) => x.classList.toggle("active", x === b));
        this._renderCharts();
      })
    );
  }

  _wireDevicePicker() {
    const devsel = this.querySelector("[data-devsel]");
    if (!devsel) return;
    const btn = devsel.querySelector("[data-devsel-btn]");
    const menu = devsel.querySelector("[data-devsel-menu]");
    if (!btn || !menu) return;

    const setOpen = (open) => {
      menu.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
      if (open) menu.querySelector(".mk-devsel-item.active")?.focus();
    };

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      setOpen(menu.hidden);
    });

    menu.querySelectorAll("[data-devsel-item]").forEach((item) =>
      item.addEventListener("click", () => {
        setOpen(false);
        const id = item.dataset.devselItem;
        if (!id || id === this._deviceId) return;
        this._deviceId = id;
        this._saveDeviceId(id);
        // Charts and notification settings belong to the previous unit: drop
        // both, otherwise the card would show the other device's thresholds
        // until the fetch for this one lands.
        this._disposeCharts();
        this._tg = null;
        this._tgDeviceId = null;
        this._tgFetchedAt = 0;
        this._tgPending = null;
        this._render();
      })
    );

    devsel.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !menu.hidden) {
        e.stopPropagation();
        setOpen(false);
        btn.focus();
      }
    });

    // Clicking anywhere else closes the menu; the listener lives on document
    // because the panel's own root can be a shadow tree.
    const onDocClick = (e) => {
      if (!menu.hidden && !devsel.contains(e.target)) setOpen(false);
    };
    document.addEventListener("click", onDocClick);
    this._devselDocClick = onDocClick;
  }

  /* --- Telegram notifications ------------------------------------------- */

  /**
   * Fetch the settings for the selected device, at most once a minute unless
   * `force` is set. Returns the snapshot (or the last one, when the request
   * fails) so the caller can open the popup once the data is there.
   */
  _maybeLoadTg(force = false) {
    if (!this._deviceId || !this._hass) return Promise.resolve(this._tg);
    if (
      !force &&
      this._tgDeviceId === this._deviceId &&
      Date.now() - this._tgFetchedAt < 60000
    ) {
      return Promise.resolve(this._tg);
    }
    if (this._tgPending) return this._tgPending;

    const deviceId = this._deviceId;
    const request = this._hass
      .callWS({ type: "marstek/telegram/get", device_id: deviceId })
      .then((snapshot) => {
        // The user can switch devices while the call is in flight; the answer
        // for the previous unit must not land on the new one.
        if (this._deviceId !== deviceId) return this._tg;
        this._tg = snapshot;
        this._tgDeviceId = deviceId;
        this._tgFetchedAt = Date.now();
        this._patchTg();
        return snapshot;
      })
      .catch((err) => {
        // Back off for a minute as well, so a failing backend is not polled on
        // every hass update. The row keeps the state it had.
        this._tgFetchedAt = Date.now();
        console.warn("Marstek panel: Telegram settings unavailable", err);
        return this._tg;
      })
      .finally(() => {
        if (this._tgPending === request) this._tgPending = null;
      });
    this._tgPending = request;
    return request;
  }

  /** Rewrite the Notifications row's value text; the row itself never moves. */
  _patchTg() {
    const value = this.querySelector("[data-tg-val]");
    if (!value) return;
    value.textContent = notificationsSummary(this._tg);
    value.classList.toggle("mk-row-v--empty", !this._tg);
  }

  /** Persist a settings patch and repaint the row with the server's answer. */
  async _saveTg(patch) {
    try {
      const snapshot = await this._hass.callWS({
        type: "marstek/telegram/set",
        device_id: this._deviceId,
        ...patch,
      });
      this._tg = snapshot;
      this._tgDeviceId = this._deviceId;
      this._tgFetchedAt = Date.now();
      this._patchTg();
      toast("Saved", "success");
      return { ok: true, snapshot };
    } catch (err) {
      return { ok: false, error: String((err && err.message) || err) };
    }
  }

  async _testTg() {
    try {
      const result = await this._hass.callWS({
        type: "marstek/telegram/test",
        device_id: this._deviceId,
      });
      const ok = (result.results || []).filter((item) => item.ok).length;
      if (ok) toast(`Test sent to ${ok} chat${ok === 1 ? "" : "s"}`, "success");
      else toast("No chat accepted the test message", "error");
    } catch (err) {
      toast(String((err && err.message) || err), "error");
    }
  }

  /** Open the notification popup, loading the settings first if needed. */
  async _openNotifications() {
    if (this._isLocked()) return;
    // A cached snapshot only belongs to the device it was fetched for.
    let snapshot = this._tgDeviceId === this._deviceId ? this._tg : null;
    if (!snapshot) snapshot = await this._maybeLoadTg(true);
    if (!snapshot) {
      toast("Notification settings unavailable", "error");
      return;
    }
    const device = this._currentDevice();
    openNotificationsSheet({
      root: this.querySelector(".mk-app") || this,
      snapshot,
      deviceName: (device && device.name) || "",
      // The chat sheet names the unit a chat is about to be moved off, so the
      // confirmation reads "already bound to Marstek VenusE 3.0" instead of an
      // opaque registry id.
      deviceNameOf: (id) => {
        const found = this._devices.find((item) => item.deviceId === id);
        return (found && found.name) || String(id).slice(0, 8);
      },
      onSave: (patch) => this._saveTg(patch),
      onTest: () => this._testTg(),
    });
  }

  _wireNotifications() {
    const row = this.querySelector("[data-tg-open]");
    if (!row) return;
    const open = () => {
      if (this._isLocked()) return;
      void this._openNotifications();
    };
    row.addEventListener("click", open);
    row.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      open();
    });
  }

  _wireSettings() {
    // Work Mode, Depth of Discharge, Maximum Charge Power and Maximum Grid
    // Power open a sheet; the rows themselves stay read-only, so the service
    // call is the sheet's, not the row's.
    const modeRow = this.querySelector("[data-mode-pick]");
    if (modeRow) {
      const openSheet = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        // The sheet edits the Manual schedule, which Sys.GetInfo reports, so a
        // firmware without that method gets a notice instead of an empty table.
        if (d && !supports(d, "Sys.GetInfo")) {
          openUnsupportedNotice({ root: this.querySelector(".mk-app") || this });
          return;
        }
        const eid = d && d.entityIds.device_mode;
        if (!eid) return;
        const current = String(val(d, "device_mode") || "").toLowerCase();
        // Prefill the table from the mode sensor's manual_slots attribute: the
        // device's own readback while it runs Manual, the persisted copy
        // otherwise. Without one the table starts empty.
        const modeAttrs = (d.attrs && d.attrs.device_mode) || {};
        // A Manual row's power cap is the matching device setting: charging
        // follows Maximum Charge Power (top option 2500 W), discharging
        // follows Maximum Grid Power (baseline 800 W). Unknown states keep
        // those defaults rather than disabling the table.
        const powerCap = (key, fallback) => {
          const watts = num(d, key);
          return watts !== null && watts > 0 ? watts : fallback;
        };
        openModeSheet({
          root: this.querySelector(".mk-app") || this,
          current,
          rules: rulesFromSlots(modeAttrs.manual_slots),
          limits: {
            chargeMax: powerCap("max_charge_power", DEFAULT_CHARGE_POWER_MAX),
            dischargeMax: powerCap("power_version", DEFAULT_DISCHARGE_POWER_MAX),
          },
          onConfirm: ({ mode, rules }) => {
            // The table doubles as the schedule editor, so one confirm can mean
            // a new mode, a new schedule, or both. The two are separate
            // services: set_manual_schedule takes the slot list (and also
            // selects Manual), select_option only flips the mode. The service
            // writes the rows the device does not already hold and turns a
            // removed row into a disabled slot, so the list below stays the
            // whole table -- the diff is not this file's job.
            const stored = Array.isArray(modeAttrs.manual_slots)
              ? modeAttrs.manual_slots
              : [];
            const slots = slotsFromRules(rules);
            // The service rejects an empty list because a Manual unit always
            // runs some schedule, so deleting every row cannot be written.
            if (mode === "manual" && slots.length === 0 && stored.length > 0) {
              toast("A Manual schedule needs at least one rule.", "error");
              return;
            }
            const scheduleChanged =
              mode === "manual" && slots.length > 0 && !sameSchedule(slots, stored);
            const modeChanged = mode !== current;
            if (!scheduleChanged && !modeChanged) return;

            const apply = async () => {
              // Schedule first: writing the slots is what makes the unit run
              // them, so it has to land before the mode switch settles.
              if (scheduleChanged) {
                await this._hass.callService("marstek", "set_manual_schedule", {
                  entity_id: eid,
                  slots,
                });
              }
              if (modeChanged) {
                await this._hass.callService("select", "select_option", {
                  entity_id: eid,
                  option: mode,
                });
              }
            };
            const label = scheduleChanged ? "Save Manual schedule" : "Set mode";
            // Self-Consumption is only as good as the meter it reads: warn
            // before switching a unit whose CT is silent, instead of letting
            // the mode look broken afterwards.
            if (modeChanged && mode === "auto" && val(d, "ct_state") !== "on") {
              openMeterNotice({
                root: this.querySelector(".mk-app") || this,
                onConfirm: () => runWithToast(label, apply),
              });
              return;
            }
            runWithToast(label, apply);
          },
        });
      };
      modeRow.addEventListener("click", openSheet);
      modeRow.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openSheet();
      });
    }

    // The DoD sheet edits the number entity, so its range comes from that
    // entity's attributes rather than from constants in the panel: the
    // integration already pins them to the library's DOD bounds.
    const dodRow = this.querySelector("[data-dod-pick]");
    if (dodRow) {
      const openDod = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        // The depth is a Sys.GetInfo reading; without it the sheet has no
        // value to start from, so a write here would be blind.
        if (d && !supports(d, "Sys.GetInfo")) {
          openUnsupportedNotice({ root: this.querySelector(".mk-app") || this });
          return;
        }
        const eid = d && d.entityIds.dod;
        if (!eid) return;
        const reported = num(d, "dod");
        const state = this._hass.states[eid] || {};
        const attrs = state.attributes || {};
        const min = Number.isFinite(attrs.min) ? attrs.min : 0;
        const max = Number.isFinite(attrs.max) ? attrs.max : 100;
        openDodSheet({
          root: this.querySelector(".mk-app") || this,
          value: reported === null ? min : reported,
          min,
          max,
          onConfirm: (value) => {
            if (reported !== null && Math.round(reported) === value) return;
            runWithToast("Set discharge depth", () =>
              this._hass.callService("number", "set_value", { entity_id: eid, value })
            );
          },
        });
      };
      dodRow.addEventListener("click", openDod);
      dodRow.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openDod();
      });
    }

    // Power version is a select entity: the sheet offers exactly the options
    // that entity advertises, which the integration already narrowed per model.
    const pvRow = this.querySelector("[data-pv-pick]");
    if (pvRow) {
      const openPower = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        // The option list comes from the entity, but the current value is a
        // Sys.GetInfo reading; without it the sheet would offer a blind pick.
        if (d && !supports(d, "Sys.GetInfo")) {
          openUnsupportedNotice({ root: this.querySelector(".mk-app") || this });
          return;
        }
        const eid = d && d.entityIds.power_version;
        if (!eid) return;
        const state = this._hass.states[eid] || {};
        const options = Array.isArray(state.attributes?.options) ? state.attributes.options : [];
        if (!options.length) {
          toast("This device does not offer power versions", "error");
          return;
        }
        const current = String(val(d, "power_version") || "");
        openPowerSheet({
          root: this.querySelector(".mk-app") || this,
          options: options.map(String),
          current,
          onConfirm: (option) => {
            runWithToast("Set maximum grid power", () =>
              this._hass.callService("select", "select_option", { entity_id: eid, option })
            );
          },
        });
      };
      pvRow.addEventListener("click", openPower);
      pvRow.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openPower();
      });
    }

    // Maximum charge power is the same select with the same per-model list.
    // Its sheet skips the grid-tied disclaimer: the cap is a battery setting,
    // not a grid-connection power limit.
    const mcpRow = this.querySelector("[data-mcp-pick]");
    if (mcpRow) {
      const openCharge = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        // The cap is read through Sys.GetInfo too; no readback, no sheet.
        if (d && !supports(d, "Sys.GetInfo")) {
          openUnsupportedNotice({ root: this.querySelector(".mk-app") || this });
          return;
        }
        const eid = d && d.entityIds.max_charge_power;
        if (!eid) return;
        const state = this._hass.states[eid] || {};
        const options = Array.isArray(state.attributes?.options) ? state.attributes.options : [];
        if (!options.length) {
          toast("This device does not offer charge power options", "error");
          return;
        }
        const current = String(val(d, "max_charge_power") || "");
        openPowerSheet({
          root: this.querySelector(".mk-app") || this,
          options: options.map(String),
          current,
          title: "Maximum Charge Power",
          disclaimer: false,
          onConfirm: (option) => {
            runWithToast("Set maximum charge power", () =>
              this._hass.callService("select", "select_option", { entity_id: eid, option })
            );
          },
        });
      };
      mcpRow.addEventListener("click", openCharge);
      mcpRow.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openCharge();
      });
    }

    this.querySelectorAll("[data-tog]").forEach((t) => {
      const fire = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        if (!d) return;
        const kind = t.dataset.tog;
        const on = !t.classList.contains("on");
        const eid = kind === "led" ? d.entityIds.led : d.entityIds.bluetooth_advertising;
        if (!eid) return;

        t.classList.toggle("on", on);
        t.setAttribute("aria-checked", String(on));
        this._togglePending.set(d.deviceId, performance.now() + 6000);

        const label = kind === "led" ? "Toggle LED" : "Toggle Bluetooth";
        const call = this._hass.callService("switch", on ? "turn_on" : "turn_off", {
          entity_id: eid,
        });

        runWithToast(label, () =>
          call.catch((e) => {
            t.classList.toggle("on", !on); // roll back the optimistic toggle
            t.setAttribute("aria-checked", String(!on));
            throw e;
          })
        );
      };
      t.addEventListener("click", fire);
      t.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " " || e.key === "Spacebar") {
          e.preventDefault();
          fire();
        }
      });
    });

    const restartBtn = this.querySelector("[data-restart]");
    if (restartBtn) {
      restartBtn.addEventListener("click", async () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        const eid = d && d.entityIds.restart;
        if (!eid) {
          toast("Restart is not available for this device", "error");
          return;
        }
        openRestartNotice({
          root: this.querySelector(".mk-app") || this,
          onConfirm: () =>
            runWithToast("Restart device", () =>
              this._hass.callService("button", "press", { entity_id: eid })
            ),
        });
      });
    }

    // Device Time is one row: tapping it opens the clock sheet, which owns both
    // the sync-mode choice and the immediate Sync action. The sheet opens with
    // the stored mode selected, so the row itself only reports the drift.
    const clockRow = this.querySelector("[data-clock-pick]");
    if (clockRow) {
      const openClock = () => {
        if (this._isLocked()) return;
        const d = this._currentDevice();
        const eid = d && d.entityIds.sync_time;
        if (!eid) {
          toast("Clock sync is not available for this device", "error");
          return;
        }
        const attrs = (d.attrs && d.attrs.device_time_offset) || {};
        const current = String(attrs.time_sync_mode || "off");
        openClockSheet({
          root: this.querySelector(".mk-app") || this,
          current,
          onConfirm: (mode) => {
            if (mode === current) return;
            runWithToast("Set clock sync", () =>
              this._hass.callService("marstek", "set_time_sync_mode", {
                entity_id: eid,
                mode,
              })
            );
          },
          // Time.Set is instant and harmless, so unlike a restart it needs no
          // confirmation card; a firmware without the command answers with an
          // error that the toast shows.
          onSync: () => {
            runWithToast("Sync device time", () =>
              this._hass.callService("button", "press", { entity_id: eid })
            );
          },
        });
      };
      clockRow.addEventListener("click", openClock);
      clockRow.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        event.preventDefault();
        openClock();
      });
    }

    const lockBtn = this.querySelector("[data-mode-edit]");
    if (lockBtn) {
      lockBtn.addEventListener("click", () => {
        const id = this._deviceId;
        if (this._lockedDevices.has(id)) this._lockedDevices.delete(id);
        else this._lockedDevices.add(id);
        this._applyLock();
      });
    }
  }

  /** Paint this device's edit guard onto the existing DOM (no re-render). */
  _applyLock() {
    const locked = this._isLocked();
    this.querySelectorAll("[data-edit-ctrl]").forEach((el) => {
      if ("disabled" in el) el.disabled = locked;
    });
    // Entries that only open a popup (Notifications, Device Time) are dimmed.
    this.querySelectorAll("[data-tg-open], [data-clock-pick]").forEach((el) =>
      el.classList.toggle("is-disabled", locked)
    );

    const btn = this.querySelector("[data-mode-edit]");
    if (btn) {
      btn.classList.toggle("is-locked", locked);
      btn.innerHTML = locked ? ICON_LOCK_CLOSED : ICON_LOCK_OPEN;
      const label = locked ? "Unlock editing" : "Lock editing";
      btn.title = label;
      btn.setAttribute("aria-label", label);
      btn.setAttribute("aria-pressed", String(locked));
    }

    const note = this.querySelector("[data-lock-note]");
    if (note) note.hidden = !locked;
  }

  _wireWifiPager() {
    const prev = this.querySelector("[data-wifi-prev]");
    const next = this.querySelector("[data-wifi-next]");
    const label = this.querySelector("[data-wifi-date-label]");
    if (!prev || !next || !label) return;

    const today = startOfToday();
    const shift = (delta) => {
      const nextDay = Math.min(today, this._wifiDay + delta * DAY_MS);
      this._wifiDay = nextDay;
      this._renderWifi();
      next.disabled = this._wifiDay >= today;
    };

    prev.addEventListener("click", () => shift(-1));
    next.addEventListener("click", () => shift(1));
    next.disabled = this._wifiDay >= today;

    // The date label opens the bundled dual-month picker in single mode.
    const open = async () => {
      try {
        const Litepicker = await loadLitepicker(this);
        if (!this._fp) {
          const anchor = document.createElement("input");
          anchor.type = "text";
          anchor.style.cssText = "position:absolute;width:1px;height:1px;opacity:0;pointer-events:none";
          this.querySelector("[data-wifi-pager]").appendChild(anchor);
          this._fp = new Litepicker({
            element: anchor,
            parentEl: this.querySelector("[data-wifi-pager]"),
            singleMode: true,
            format: "YYYY-MM-DD",
            maxDate: new Date(),
            startDate: new Date(this._wifiDay),
            autoApply: true,
            showTooltip: false,
            dropdowns: { years: true, months: true },
            setup: (picker) => {
              picker.on("selected", (date) => {
                const picked = new Date(date.format("YYYY-MM-DD") + "T00:00:00").getTime();
                this._wifiDay = Math.min(startOfToday(), picked);
                this._renderWifi();
                next.disabled = this._wifiDay >= today;
              });
            },
          });
        }
        this._fp.setDate(new Date(this._wifiDay));
        this._fp.show();
      } catch (err) {
        console.error("[marstek-panel] litepicker load failed", err);
      }
    };

    label.addEventListener("click", open);
    label.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    });
  }
}

customElements.define("marstek-panel", MarstekPanel);
