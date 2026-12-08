/*
 * Panel constants: the entity vocabulary, the fixed option lists, the series
 * palette, and the inline stroke icons.
 *
 * IMPORTANT: entity_id slugs are derived from translation_key, not from
 * entity_description.key. For marstek these differ in several cases
 * (pv_power -> pv_total_power, a/b/c_power -> phase_a/b/c_power,
 * device_mode_select -> device_mode, wifi_rssi -> wifi_signal_strength), so
 * every lookup goes through translation_key. This table doubles as the slug
 * fallback when the frontend entity registry is unavailable.
 */

/** translation_key -> { label, unit }. */
export const FIELDS = {
  battery_soc: { label: "Battery SOC", unit: "%" },
  battery_power: { label: "Battery Power", unit: "W" },
  bat_power: { label: "Battery Power (signed)", unit: "W" },
  battery_status: { label: "Battery Status", unit: "" },
  battery_temperature: { label: "Temperature", unit: "°C" },
  battery_remaining_capacity: { label: "Remaining", unit: "Wh" },
  battery_rated_capacity: { label: "Rated Capacity", unit: "Wh" },
  device_mode: { label: "Operating Mode", unit: "" },
  ongrid_power: { label: "Grid Power", unit: "W" },
  offgrid_power: { label: "Off-grid Power", unit: "W" },
  pv_total_power: { label: "Solar Power", unit: "W" },
  pv1_power: { label: "PV1", unit: "W" },
  pv2_power: { label: "PV2", unit: "W" },
  pv3_power: { label: "PV3", unit: "W" },
  pv4_power: { label: "PV4", unit: "W" },
  total_power: { label: "CT Total", unit: "W" },
  phase_a_power: { label: "Phase A", unit: "W" },
  phase_b_power: { label: "Phase B", unit: "W" },
  phase_c_power: { label: "Phase C", unit: "W" },
  ble_state: { label: "Bluetooth", unit: "" },
  wifi_rssi: { label: "WiFi RSSI", unit: "dBm" },
  wifi_ssid: { label: "WiFi SSID", unit: "" },
  wifi_ip: { label: "WiFi IP", unit: "" },
  total_pv_energy: { label: "Solar Generation", unit: "Wh" },
  total_grid_output_energy: { label: "Grid Output", unit: "Wh" },
  total_grid_input_energy: { label: "Grid Input", unit: "Wh" },
  total_load_energy: { label: "Load Usage", unit: "Wh" },
  ct_input_energy: { label: "CT Input", unit: "Wh" },
  ct_output_energy: { label: "CT Output", unit: "Wh" },
  // Energy.GetData: the device's own charge / discharge counters. The day pair
  // is what the month view plots (a day's total is its counter at midnight),
  // so the panel only needs the labels and units here.
  energy_day_charge: { label: "Daily Charge", unit: "Wh" },
  energy_day_discharge: { label: "Daily Discharge", unit: "Wh" },
  energy_month_charge: { label: "Monthly Charge", unit: "Wh" },
  energy_month_discharge: { label: "Monthly Discharge", unit: "Wh" },
  energy_total_charge: { label: "Lifetime Charge", unit: "Wh" },
  energy_total_discharge: { label: "Lifetime Discharge", unit: "Wh" },
  charge_permission: { label: "Charge Permission", unit: "" },
  discharge_permission: { label: "Discharge Permission", unit: "" },
  connected: { label: "Connected", unit: "" },
  ct_state: { label: "CT", unit: "" },
  ems_error: { label: "EMS error", unit: "" },
  bms_error: { label: "BMS error", unit: "" },
  inv_error: { label: "Inverter error", unit: "" },
  mppt_error: { label: "MPPT error", unit: "" },
  // Sys.GetInfo firmware versions (diagnostic sensors).
  ems_version: { label: "Controller", unit: "" },
  bms_version: { label: "BMS", unit: "" },
  inverter_version: { label: "Inverter", unit: "" },
  boot_version: { label: "Bootloader", unit: "" },
  dod: { label: "Discharge Depth", unit: "%" },
  power_version: { label: "Maximum Discharge Power", unit: "W" },
  max_charge_power: { label: "Maximum Charge Power", unit: "W" },
  bluetooth_advertising: { label: "Bluetooth lock", unit: "" },
  led: { label: "Front-panel LED", unit: "" },
};

/** Domains that hold a writable entity for a translation_key. */
export const CONTROL_DOMAINS = ["select", "number", "switch", "button"];

/** Time windows offered by the chart toolbar. "year" is not offered: raw
 * history is purged after ~10 days, so a 12-month window could only ever show
 * a partial, misleading line. */
export const STAT_TABS = ["now", "today", "month"];

/** Modes the panel switches between (see SELECTABLE_MODE_OPTIONS in const.py).
 * The real option list is read from the entity at render time; this is only the
 * fallback before the first state arrives. */
export const MODE_OPTIONS = ["auto", "manual", "ups"];

/** Modes the select cannot write (ai / passive) still show up as a read-only
 * chip, so they must not be mistaken for an "UNKNOWN" state. */
export const KNOWN_MODES = ["auto", "ai", "manual", "passive", "ups"];

/** Series + state colours. The power chart draws charge green / discharge red
 * and SOC yellow; the month view reuses charge / discharge for its up and down
 * bars, and `solar` only appears on PV models. The trio below them is the
 * status palette used by pills, badges and the signal bars. */
export const PALETTE = {
  charge: "#35e15b",
  discharge: "#ff5050",
  // The month view's battery series are cyan, not the
  // green / red of the power chart (there green belongs to PV).
  batteryCharge: "#21c1d7",
  batteryDischarge: "#147481",
  solar: "#57c6d1",
  // rgba(59,127,242,1), kept as hex because areaGrad() parses hex.
  soc: "#3b7ff2",
  ok: "#35e15b",
  okInk: "#25a568",
  warn: "#ffb800",
  bad: "#ff5050",
  idle: "#d1d1d6",
  muted: "#92979e",
};

/* --- icons ---------------------------------------------------------------- */

// Inline stroke glyphs on a 24x24 grid, 1.7px stroke, currentColor. Shipping
// them as strings keeps the panel free of an icon font or a sprite request.
const svg = (body) =>
  `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ` +
  `stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;

export const ICON_INFO = svg(
  '<circle cx="12" cy="12" r="8.6"/><path d="M12 11.2v5.3"/><circle cx="12" cy="7.8" r="1.05" fill="currentColor" stroke="none"/>'
);

export const ICON_FIRMWARE = svg(
  '<rect x="7" y="7" width="10" height="10" rx="2.2"/><path d="M10 3.4v3.6M14 3.4v3.6M10 17v3.6M14 17v3.6M3.4 10H7M3.4 14H7M17 10h3.6M17 14h3.6"/>'
);

export const ICON_SETTINGS = svg(
  '<path d="M3.8 8h9.4"/><circle cx="16.4" cy="8" r="2.4"/><path d="M20.2 16h-9.4"/><circle cx="7.6" cy="16" r="2.4"/>'
);

export const ICON_POWER = svg('<path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><path d="M12 2.4v9.2"/>');

export const ICON_REFRESH = svg('<path d="M20 12a8 8 0 1 1-2.6-5.9"/><path d="M20.4 4.2v4.6H15.8"/>');

export const ICON_CHEVRON_DOWN = svg('<path d="M6 9.5l6 6 6-6"/>');

export const ICON_ARROW_LEFT = svg('<path d="M14.5 5.5L8 12l6.5 6.5"/>');

export const ICON_ARROW_RIGHT = svg('<path d="M9.5 5.5L16 12l-6.5 6.5"/>');

export const ICON_WIFI = svg(
  '<circle cx="12" cy="17.4" r="1.4" fill="currentColor" stroke="none"/>' +
    '<path d="M8.6 14.2a4.8 4.8 0 0 1 6.8 0"/>' +
    '<path d="M5.9 11.4a8.6 8.6 0 0 1 12.2 0"/>'
);

// Bluetooth rune (24x24 chip, 8x14 stroke vector):
// a vertical stem plus two crossing arms, slightly wider than the usual 1:2
// icon ratio so it fills the 24px circle like the other chips.
export const ICON_BLUETOOTH = svg('<path d="M5 6.3L19 17.7 12 23V1l7 5.3L5 17.7"/>');

export const ICON_CT = svg(
  '<circle cx="12" cy="12" r="8.4"/><path d="M12 12l3.6-3.2"/><circle cx="12" cy="12" r="1.1" fill="currentColor" stroke="none"/>'
);

/* Summary-tile glyphs: a 14px ring around a ~10px filled symbol. Only the
   symbol is listed here — tileIcon() in views.js draws the ring and the tinted
   disc. */

export const GLYPH_GRID =
  '<rect x="7" y="7" width="4.4" height="4.4" rx="1.1" fill="currentColor" stroke="none"/>' +
  '<rect x="12.6" y="7" width="4.4" height="4.4" rx="1.1" fill="currentColor" stroke="none"/>' +
  '<rect x="7" y="12.6" width="4.4" height="4.4" rx="1.1" fill="currentColor" stroke="none"/>' +
  '<rect x="12.6" y="12.6" width="4.4" height="4.4" rx="1.1" fill="currentColor" stroke="none"/>';

export const GLYPH_LOAD = '<path d="M13.4 7l-4.7 5.5h3l-.7 4.5 4.7-5.5h-3z" fill="currentColor" stroke="none"/>';

export const GLYPH_CT =
  '<text x="12" y="12.3" text-anchor="middle" dominant-baseline="central" ' +
  'font-size="6.6" font-weight="600" letter-spacing="0.1" fill="currentColor" stroke="none">CT</text>';

export const ICON_LOCK_OPEN = svg(
  '<rect x="4.6" y="10.6" width="14.8" height="9.6" rx="2.6"/><path d="M8.4 10.6V7.7a3.6 3.6 0 0 1 7.2 0"/>'
);

export const ICON_LOCK_CLOSED = svg(
  '<rect x="4.6" y="10.6" width="14.8" height="9.6" rx="2.6"/><path d="M8.4 10.6V7.4a3.6 3.6 0 0 1 7.2 0v3.2"/><path d="M12 14.4v2.4"/>'
);
