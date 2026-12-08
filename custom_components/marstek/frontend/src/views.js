/*
 * Markup builders for every region of the page. Each function is pure: it takes
 * a device record (plus a couple of options) and returns an HTML string, so the
 * element can rebuild any part of the layout without juggling DOM nodes.
 *
 * The page is a device sheet: a status bar, a 404px left column
 * (identity + configuration) and a 976px right column (chart, summary tiles,
 * fault list, signal history).
 *
 * Anything that changes with a poll is emitted as a data-live / data-live-entity
 * hook so the element can refresh it in place instead of re-rendering.
 */
import {
  GLYPH_CT,
  GLYPH_GRID,
  GLYPH_LOAD,
  ICON_ARROW_LEFT,
  ICON_ARROW_RIGHT,
  ICON_CHEVRON_DOWN,
  ICON_CT,
  ICON_FIRMWARE,
  ICON_INFO,
  ICON_LOCK_CLOSED,
  ICON_LOCK_OPEN,
  ICON_POWER,
  ICON_SETTINGS,
} from "./config.js";
import { EMPTY, bleChip, ctChip, esc, fmtDate, isBlank, wifiChip } from "./util.js";
import { num, val } from "./entities.js";
import { modeLabel } from "./modes.js";
import { notificationsSummary } from "./tg-sheets.js";

/* --- top bar -------------------------------------------------------------- */

const deviceImg = (img) =>
  img
    ? `<img class="mk-devsel-img" data-devimg src="${esc(img)}" alt="">`
    : `<span class="mk-devsel-emoji">🔋</span>`;

/**
 * Firmware suffix ("v1517") for a device record, or "" when it has none.
 *
 * The device name itself must stay version-free: Home Assistant derives the
 * entity_id of a new entity from it, so a version there ends up frozen into
 * entity_ids. The version is still part of what a user reads off the page, so
 * it is appended here, at the display layer only.
 */
export const versionText = (d) => {
  const fw = String((d && d.swVersion) || "").trim();
  return fw && fw !== "0" ? `v${fw}` : "";
};

/** Device name plus the firmware version, the way the device used to read. */
export const deviceLabel = (d) => {
  const name = String((d && d.name) || "");
  const fw = versionText(d);
  return fw ? `${name} ${fw}` : name;
};

/**
 * The hero title: name plus firmware, in the one style the device used to
 * read before the version moved out of the device name.
 *
 * The box is a fixed 404px column and trims with an ellipsis, so a long label
 * simply ends in "…" instead of wrapping or shrinking the type.
 */
const heroName = (d) =>
  `<div class="mk-hero-name" title="${esc(deviceLabel(d))}">${esc(deviceLabel(d))}</div>`;

/**
 * @param {object[]} devices  device records
 * @param {string} currentId  selected device id
 * @param {string} logoUrl
 * @param {(d: object) => string|null} imageOf  product image resolver
 */
export function renderTopbar(devices, currentId, logoUrl, imageOf) {
  const cur = devices.find((d) => d.deviceId === currentId) || devices[0];

  // Custom dropdown, not a native <select>: an <option> cannot hold markup, and
  // both the trigger and every row pair the product artwork with the name.
  let picker = "";
  if (cur) {
    const items = devices
      .map(
        (x) =>
          `<button type="button" class="mk-devsel-item${
            x.deviceId === cur.deviceId ? " active" : ""
          }" role="option" aria-selected="${x.deviceId === cur.deviceId}" ` +
          `data-devsel-item="${esc(x.deviceId)}">` +
          `${deviceImg(imageOf(x))}` +
          `<span class="mk-devsel-text">` +
          `<span class="mk-devsel-name">${esc(deviceLabel(x) || x.deviceId)}</span>` +
          (x.model ? `<span class="mk-devsel-model">${esc(x.model)}</span>` : "") +
          `</span></button>`
      )
      .join("");

    picker =
      `<div class="mk-devsel" data-devsel>` +
      `<button class="mk-devsel-btn" type="button" data-devsel-btn ` +
      `aria-haspopup="listbox" aria-expanded="false">` +
          `${deviceImg(imageOf(cur))}` +
          `<span class="mk-devsel-name">${esc(deviceLabel(cur))}</span>` +
      `<span class="mk-devsel-chev">${ICON_CHEVRON_DOWN}</span>` +
      `</button>` +
      `<div class="mk-devsel-menu" data-devsel-menu role="listbox" hidden>${items}</div>` +
      `</div>`;
  }

  return (
    `<header class="mk-topbar">` +
    `<img class="mk-logo" src="${esc(logoUrl)}" alt="Marstek">` +
    `<div class="mk-topbar-right">${picker}</div>` +
    `</header>`
  );
}

/* --- identity block ------------------------------------------------------- */

const socTier = (soc) => (soc === null ? "na" : soc < 20 ? "low" : soc < 50 ? "mid" : "ok");

/** Battery status -> pill label + modifier class. */
export function statusPill(d) {
  const s = String(val(d, "battery_status") || "").toLowerCase();
  if (s === "charging") return { text: "Charging", cls: "mk-pill--ok" };
  if (s === "selling") return { text: "Discharging", cls: "mk-pill--warn" };
  if (s === "idle") return { text: "Idle", cls: "mk-pill--idle" };
  return { text: s ? s.charAt(0).toUpperCase() + s.slice(1) : EMPTY, cls: "mk-pill--idle" };
}

/**
 * @param {object} d device record
 * @param {string|null} img product image URL
 */
export function renderHero(d, img) {
  const online = val(d, "connected") === "on";
  const soc = num(d, "battery_soc");
  const pct = soc === null ? 0 : Math.max(0, Math.min(100, soc));
  const status = statusPill(d);

  // No placeholder tile: unknown models simply render without artwork.
  const picture = img ? `<img class="mk-hero-img" data-devimg src="${esc(img)}" alt="${esc(d.name)}">` : "";

  return (
    `<div class="mk-device-card">` +
    `<div class="mk-status-row">` +
    `<div class="mk-status-left">` +
    `<span class="mk-pill ${online ? "mk-pill--ok" : "mk-pill--idle"}" data-live-pill="online">${
      online ? "Online" : "Offline"
    }</span>` +
    wifiChip(val(d, "wifi_rssi")) +
    ctChip(val(d, "ct_state")) +
    bleChip(val(d, "ble_state")) +
    `</div>` +
    `<span class="mk-pill ${status.cls}" data-live-pill="status">${esc(status.text)}</span>` +
    `</div>` +
    `<div class="mk-hero">${picture}` +
    heroName(d) +
    `</div>` +
    `<div class="mk-soc" data-tier="${socTier(soc)}" data-live-soc-bar>` +
    `<div class="mk-soc-track"><div class="mk-soc-fill" data-soc-fill style="width:${pct}%"></div></div>` +
    `<span class="mk-soc-val" data-live="soc">${soc === null ? EMPTY : Math.round(pct) + "%"}</span>` +
    `</div>` +
    `</div>`
  );
}

/* --- configuration sections ---------------------------------------------- */

/**
 * Value shown instead of a reading whose API method the firmware never
 * implements. The row is dimmed at the same time, so it reads as "this unit
 * has no such setting" rather than as a live number that is merely stale.
 */
export const NOT_SUPPORTED = "Not supported";

/**
 * A read-only row bound to an entity-backed value.
 *
 * `requires` names the local API method the value comes from; the element
 * swaps the dash for NOT_SUPPORTED on a firmware that does not implement it
 * (see supports()). It is a row attribute so one lookup refreshes every bound
 * value in place.
 */
const entityRow = (label, key, unit = "", requires = "") =>
  `<div class="mk-row"${requires ? ` data-live-requires="${esc(requires)}"` : ""}>` +
  `<span class="mk-row-k">${esc(label)}</span>` +
  `<span class="mk-row-v" data-live-entity="${esc(key)}" data-live-unit="${esc(unit)}">${EMPTY}</span></div>`;

/** A read-only row bound to a value the element computes (not an entity). */
const plainRow = (label, liveKey) =>
  `<div class="mk-row"><span class="mk-row-k">${esc(label)}</span>` +
  `<span class="mk-row-v" data-live="${esc(liveKey)}">${EMPTY}</span></div>`;

const sectionHead = (icon, title, aside = "") =>
  `<div class="mk-section-head">${icon}<span class="mk-section-title">${esc(title)}</span>` +
  (aside ? `<span class="mk-section-aside">${aside}</span>` : "") +
  `</div>`;

export function renderBasicSection(d) {
  const rows = [
    plainRow("Device Model", "model"),
    d.entityIds.wifi_ssid ? entityRow("WiFi Network", "wifi_ssid") : "",
    d.entityIds.wifi_ip ? entityRow("WiFi IP", "wifi_ip") : "",
    d.entityIds.ct_state ? entityRow("CT", "ct_state") : "",
    // Explicitly BLE: "Bluetooth: Disconnected" reads like the whole device is
    // offline, while this only reflects the app/Bluetooth link.
    d.entityIds.ble_state ? entityRow("Bluetooth (BLE)", "ble_state") : "",
  ].filter(Boolean);

  return `<section class="mk-section">${sectionHead(ICON_INFO, "Basic Information")}${rows.join("")}</section>`;
}

export function renderFirmwareSection(d) {
  // Sys.GetInfo reports one version per subsystem (ems_app_ver / bms_ver /
  // inv_ver / boot_ver), each exposed as a diagnostic sensor. Rows are emitted
  // only for the versions this unit actually publishes; a device that reports
  // none falls back to the single firmware string from the device registry.
  // Tolerate a missing device record: a stale panel.js that still calls this
  // without an argument must degrade to the fallback row, never take the whole
  // page down.
  const ids = (d && d.entityIds) || {};

  const rows = [
    ["Controller", "ems_version"],
    ["BMS", "bms_version"],
    ["Inverter", "inverter_version"],
    ["Bootloader", "boot_version"],
  ]
    .filter(([, key]) => ids[key])
    // Every version comes from Sys.GetInfo, so a firmware without that method
    // keeps the rows but explains them instead of showing four bare dashes.
    .map(([label, key]) => entityRow(label, key, "", "Sys.GetInfo"));

  if (!rows.length) rows.push(plainRow("Firmware", "firmware"));

  return `<section class="mk-section">${sectionHead(ICON_FIRMWARE, "Firmware Version")}${rows.join("")}</section>`;
}

/**
 * Whether the device implements a local API method.
 *
 * The connectivity sensor carries the commands the firmware answered with
 * "method not found". A device that never reported the list is treated as
 * supporting everything: silence is not evidence of an old firmware, and an
 * entity already registered by an older install must not lose its UI.
 */
export const supports = (d, method) => {
  const reported =
    (d.attrs && d.attrs.connected && d.attrs.connected.unsupported_methods) || [];
  return !Array.isArray(reported) || !reported.includes(method);
};

/**
 * One-line clock state for the Device Time row.
 *
 * The offset sensor is device time minus Home Assistant local time, so the
 * wording is from the device's point of view ("ahead" / "behind"). A device
 * that has not answered Time.Get yet shows "Not checked" rather than a zero
 * that would read as "in sync".
 */
export function clockLabel(d) {
  const off = num(d, "device_time_offset");
  if (off === null) return "Not checked";
  const abs = Math.abs(off);
  if (abs < 60) return "In sync";
  const mins = Math.round(abs / 60);
  const text = mins >= 60 ? `${Math.floor(mins / 60)}h ${mins % 60}m` : `${mins} min`;
  return off > 0 ? `${text} ahead` : `${text} behind`;
}

/**
 * @param {object} d device record
 * @param {object} opts
 * @param {boolean} opts.locked page-level edit guard
 * @param {object|null} opts.tg the Telegram settings snapshot, when loaded
 */
export function renderSettingsSection(d, { locked = false, tg = null } = {}) {
  const dis = locked ? " disabled" : "";

  // The polled value is rendered as text and the row stays read-only: Work Mode,
  // Depth of Discharge, Maximum Charge Power and Maximum Discharge Power only
  // open a sheet (the service call belongs to the sheet), so there is no
  // optimistic state to reconcile and nothing here can drift from what the
  // device reports.
  //
  // A firmware without Sys.GetInfo has nothing to report for the last three, so
  // those rows show NOT_SUPPORTED and are dimmed instead of offering a pick
  // whose readback the device cannot provide.
  const valueRow = (label, attr, text, { action = "", gated = false } = {}) =>
    `<div class="mk-row${gated ? " is-disabled" : ""}"${
      action && !gated ? ` data-${action} role="button" tabindex="0" aria-haspopup="dialog"` : ""
    }>` +
    `<span class="mk-row-k">${esc(label)}</span>` +
    `<span class="mk-row-v">` +
    `<span${gated || text === EMPTY ? ' class="mk-row-v--empty"' : ""} data-${attr}-val>${esc(text)}</span>` +
    (gated ? "" : `<span class="mk-row-chev" aria-hidden="true">${ICON_ARROW_RIGHT}</span>`) +
    `</span></div>`;

  const getInfo = supports(d, "Sys.GetInfo");

  const modeCur = String(val(d, "device_mode") || "");
  // Work Mode is an ES reading, not a Sys.GetInfo one, so it stays live on
  // every firmware. The row stays tappable on every firmware: the panel
  // answers a tap on a unit without Sys.GetInfo with a notice instead of a
  // sheet whose schedule and readback that firmware cannot provide (see
  // panel._wireSettings).
  const modeRow = valueRow("Work Mode", "mode", modeLabel(modeCur) || EMPTY, {
    action: d.entityIds.device_mode ? "mode-pick" : "",
  });

  // The DoD sheet edits the number entity, so the row is only interactive when
  // that control exists for the device.
  const dodReported = num(d, "dod");
  const dodRow = valueRow(
    "Depth of Discharge",
    "dod",
    !getInfo ? NOT_SUPPORTED : dodReported === null ? EMPTY : `${Math.round(dodReported)}%`,
    { action: d.entityIds.dod ? "dod-pick" : "", gated: !getInfo }
  );

  // Power version is a select entity: the sheet offers its option list, which
  // the integration narrows per model, so the row is interactive only when that
  // control exists.
  const pvCur = val(d, "power_version");
  const pvRow = valueRow(
    "Maximum Discharge Power",
    "pv",
    !getInfo ? NOT_SUPPORTED : isBlank(pvCur) ? EMPTY : `${pvCur} W`,
    { action: d.entityIds.power_version ? "pv-pick" : "", gated: !getInfo }
  );

  // Maximum charge power is the same kind of select, with the same per-model
  // list; it sits above the discharge figure, matching the Marstek app.
  const mcpCur = val(d, "max_charge_power");
  const mcpRow = valueRow(
    "Maximum Charge Power",
    "mcp",
    !getInfo ? NOT_SUPPORTED : isBlank(mcpCur) ? EMPTY : `${mcpCur} W`,
    { action: d.entityIds.max_charge_power ? "mcp-pick" : "", gated: !getInfo }
  );

  // Telegram keeps one entry in the list instead of its own card; the popup
  // behind it holds the bot, chat list and thresholds.
  const tgRow = valueRow("Notifications", "tg", notificationsSummary(tg), {
    action: "tg-open",
  });

  const toggleRow = (label, kind, on) =>
    `<div class="mk-row"><span class="mk-row-k">${esc(label)}</span>` +
    `<div class="mk-switch${on ? " on" : ""}" role="switch" aria-checked="${on}" tabindex="0" data-tog="${kind}" data-edit-ctrl></div></div>`;

  // UPS is one of the Work Mode select options, so there is no separate switch
  // row for it; the mode sheet lists it alongside Auto and Manual.
  const ledRow = d.entityIds.led ? toggleRow("Front-panel LED", "led", (d.states.led || {}).state === "on") : "";
  const bleRow = d.entityIds.bluetooth_advertising
    ? toggleRow("Bluetooth lock", "ble", (d.states.bluetooth_advertising || {}).state === "on")
    : "";
  const restartRow = d.entityIds.restart
    ? `<div class="mk-row mk-row--tall"><span class="mk-row-k">Device Restart</span>` +
      `<button class="mk-btn mk-btn--primary" data-restart data-edit-ctrl${dis}>${ICON_POWER}Restart</button></div>`
    : "";

  // The clock is one device-level row: tapping it opens the clock sheet, which
  // both picks when Home Assistant may correct the clock and offers the
  // immediate Sync. The value text reports the drift the offset sensor
  // measured. A firmware without Time.Get keeps the row but disables it, so
  // the absence is explained instead of the row silently disappearing.
  const clockText = clockLabel(d);
  const clockRow = !supports(d, "Time.Get")
    ? `<div class="mk-row is-disabled"><span class="mk-row-k">Device Time</span>` +
      `<span class="mk-row-v">` +
      `<span class="mk-row-v--empty">${NOT_SUPPORTED}</span>` +
      `</span></div>`
    : d.entityIds.sync_time
      ? `<div class="mk-row" data-clock-pick role="button" tabindex="0" aria-haspopup="dialog">` +
        `<span class="mk-row-k">Device Time</span>` +
        `<span class="mk-row-v">` +
        `<span${clockText === EMPTY ? ' class="mk-row-v--empty"' : ""} data-clock-val` +
        ` title="Device clock minus Home Assistant local time">${esc(clockText)}</span>` +
        `<span class="mk-row-chev" aria-hidden="true">${ICON_ARROW_RIGHT}</span>` +
        `</span></div>`
      : "";

  const lockBtn =
    `<button class="mk-lock-btn${locked ? " is-locked" : ""}" type="button" data-mode-edit ` +
    `title="${locked ? "Unlock editing" : "Lock editing"}" aria-pressed="${locked}">` +
    `${locked ? ICON_LOCK_CLOSED : ICON_LOCK_OPEN}</button>`;

  return (
    `<section class="mk-section" data-settings>` +
    sectionHead(ICON_SETTINGS, "Device Settings", lockBtn) +
    `<div class="mk-lock-note" data-lock-note${locked ? "" : " hidden"}>Editing is locked — tap the padlock to unlock this page.</div>` +
    modeRow +
    dodRow +
    mcpRow +
    pvRow +
    tgRow +
    clockRow +
    ledRow +
    bleRow +
    restartRow +
    `</section>`
  );
}

/* --- summary tiles -------------------------------------------------------- */

const tileRow = (label, { key, unit = "", live = "" }) =>
  `<div class="mk-tile-row"><span class="mk-tile-k">${esc(label)}</span>` +
  (key
    ? `<span class="mk-tile-v" data-live-entity="${esc(key)}" data-live-unit="${esc(unit)}">${EMPTY}</span>`
    : `<span class="mk-tile-v"${live ? ` data-live="${esc(live)}"` : ""}>${EMPTY}</span>`) +
  `</div>`;

const tile = (icon, title, rows) =>
  `<div class="mk-tile"><div class="mk-tile-head">${icon}<span class="mk-tile-title">${esc(title)}</span></div>` +
  rows.join("") +
  `</div>`;

/**
 * Tile-head badge: a 24px disc tinted with the row accent, a 14px ring and a filled
 * glyph inside it.
 */
const tileIcon = (glyph, accent) =>
  `<span class="mk-tile-ico mk-tile-ico--${accent}"><svg viewBox="0 0 24 24" aria-hidden="true">` +
  `<circle cx="12" cy="12" r="7" fill="none" stroke="currentColor" stroke-width="1.6"/>` +
  `${glyph}</svg></span>`;

export function renderSummary() {
  const grid = tile(tileIcon(GLYPH_GRID, "amber"), "Grid", [
    tileRow("Grid Input (Total)", { key: "total_grid_input_energy", unit: "Wh" }),
    tileRow("Grid Output (Total)", { key: "total_grid_output_energy", unit: "Wh" }),
  ]);

  const load = tile(tileIcon(GLYPH_LOAD, "red"), "Load", [
    tileRow("Off-grid Power", { key: "offgrid_power", unit: "W" }),
    tileRow("Load Energy (Total)", { key: "total_load_energy", unit: "Wh" }),
  ]);

  // The CT tile mirrors the readout under the chart: the two lifetime counters
  // from EM.GetStatus, shown in kWh. The instantaneous phase powers live in the
  // chart card above, so they do not need a slot here.
  const ct = tile(tileIcon(GLYPH_CT, "green"), "CT", [
    tileRow("CT Input (Total)", { key: "ct_input_energy", unit: "Wh" }),
    tileRow("CT Output (Total)", { key: "ct_output_energy", unit: "Wh" }),
  ]);

  return grid + load + ct;
}

/* --- fault list ----------------------------------------------------------- */

const usable = (v) => v != null && v !== "unknown" && v !== "unavailable";

const shortTime = (iso) => {
  if (!iso) return EMPTY;
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return EMPTY;
  return t.toLocaleString(undefined, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
};

/** Err.Get bitmasks are stored as decimal sensors; print them as 0x800. */
const hexCode = (value) => {
  const n = Number(value);
  return Number.isFinite(n) ? `0x${n.toString(16).toUpperCase()}` : EMPTY;
};

/**
 * Each tile reads the device's own Err.Get bitmask: 0 means the subsystem
 * raised nothing, any other value is a fault code. A subsystem whose entity is
 * missing (older firmware, or PV hardware this unit does not have) stays
 * "Unavailable" rather than pretending to be healthy.
 */
export function renderFaults(d) {
  if (!supports(d, "Err.Get")) {
    return (
      `<div class="mk-ph" style="justify-content:flex-start">` +
      `This firmware does not report fault codes (Err.Get).</div>`
    );
  }

  const hasPv = !!d.entityIds.pv_total_power;

  const tile = (name, key, always = false) => {
    if (!always && !d.entityIds[key]) return null;
    const st = d.states[key] || null;
    const raw = st ? st.state : null;
    const code = usable(raw) ? Number(raw) : NaN;
    const known = Number.isFinite(code);
    // The backend decodes the bitmask into readable faults (aiomarstek); the
    // card only shows the first couple so a busy code word cannot blow the
    // tile up. The full list stays on the entity's attributes.
    const flags = ((d.attrs && d.attrs[key]) || {}).flags || [];
    return { name, known, ok: known && code === 0, code: known ? code : null, st, flags };
  };

  const subs = [
    tile("EMS", "ems_error", true),
    tile("BMS", "bms_error", true),
    tile("INV", "inv_error", true),
    // Units without PV hardware (Venus E answers "Method not found" to
    // PV.GetStatus) publish no PV entities at all, so there is nothing to
    // report -- an "Unavailable" tile there just looks like a fault.
    hasPv ? tile("MPPT", "mppt_error") : null,
  ].filter(Boolean);

  const cards = subs
    .map((s) => {
      const badge = !s.known ? "Unavailable" : s.ok ? "Normal" : "Fault";
      const cls = !s.known ? "" : s.ok ? " is-ok" : " is-bad";
      const shown = s.flags.slice(0, 2);
      const extra = s.flags.length - shown.length;
      const flags =
        shown.map((f) => `<span class="mk-fault-flag" title="${esc(f)}">${esc(f)}</span>`).join("") +
        (extra > 0 ? `<span class="mk-fault-flag is-more">+${extra} more</span>` : "");
      return (
        `<div class="mk-fault-card${s.known && !s.ok ? " is-fault" : ""}">` +
        `<div class="mk-fault-head"><span class="mk-fault-name">${esc(s.name)}</span>` +
        `<span class="mk-fault-badge${cls}">${badge}</span></div>` +
        `<div class="mk-fault-k">Error Code</div>` +
        `<div class="mk-fault-row"><span class="mk-fault-v">${s.known ? hexCode(s.code) : EMPTY}</span>` +
        `<span class="mk-fault-time">${esc(shortTime(s.st ? s.st.last_updated : null))}</span></div>` +
        (flags ? `<div class="mk-fault-flags">${flags}</div>` : "") +
        `</div>`
      );
    })
    .join("");

  return `<div class="mk-fault-grid">${cards}</div>`;
}

/* --- signal history card -------------------------------------------------- */

export function renderWifiCard(dayMs) {
  return (
    `<section class="mk-card mk-pad" data-wifi-card>` +
    `<div class="mk-card-head">` +
    `<span class="mk-card-title">WiFi Signal History</span>` +
    `<div class="mk-pager" data-wifi-pager>` +
    `<button class="mk-pager-btn" type="button" data-wifi-prev aria-label="Previous day">${ICON_ARROW_LEFT}</button>` +
    `<span class="mk-pager-label" data-wifi-date-label role="button" tabindex="0">${esc(fmtDate(dayMs))}</span>` +
    `<button class="mk-pager-btn" type="button" data-wifi-next aria-label="Next day">${ICON_ARROW_RIGHT}</button>` +
    `</div></div>` +
    `<div class="mk-wifi-legend">` +
    `<span><i style="background:#35e15b"></i>Strong Signal</span>` +
    `<span><i style="background:#ffb800"></i>Medium Signal</span>` +
    `<span><i style="background:#ff5050"></i>Weak Signal</span>` +
    `</div>` +
    `<div class="mk-chart mk-chart--wifi" data-chart="wifi"></div>` +
    `</section>`
  );
}
