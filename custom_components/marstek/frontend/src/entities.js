/*
 * Device discovery and state access.
 *
 * Home Assistant hands the panel a `hass` object; this module folds it into one
 * record per Marstek device with two indexes:
 *   states     index key -> state object (sensors win, for display)
 *   entityIds  index key -> entity_id (controls win, for writes)
 * The key is the entity's translation_key, except for the four PV inputs: they
 * share "pv_power" and are keyed pv1_power…pv4_power from their entity_id (see
 * pvInputKey). Splitting states/entityIds matters because a translation_key can
 * exist in both a read-only sensor and a writable control (device_mode).
 */
import { FIELDS, CONTROL_DOMAINS } from "./config.js";
import { asset } from "./util.js";

/** Map an entity_id slug back onto a translation_key. */
export function keyForSlug(slug) {
  if (Object.prototype.hasOwnProperty.call(FIELDS, slug)) return slug;
  for (const key of Object.keys(FIELDS)) {
    if (slug.length > key.length + 1 && slug.endsWith("_" + key)) return key;
  }
  return null;
}

/**
 * Map a PV-input entity_id slug onto its own index key.
 *
 * The four PV input sensors all use translation_key "pv_power" and differ only
 * by translation_placeholders, so the registry key cannot tell them apart. Their
 * entity_ids still end in `pv_input_<n>_power` (from "PV input 1 power"), which
 * is unique; strip that down to `pv1_power` so each channel gets a slot.
 */
const PV_INPUT_SLUG = /(?:^|_)pv(?:[_\s]*input)?[_\s]*([1-4])[_\s]*power$/i;
export function pvInputKey(slug) {
  const m = PV_INPUT_SLUG.exec(slug);
  return m ? `pv${m[1]}_power` : null;
}

/** Group every marstek entity by device and index it by translation_key. */
export function collectDevices(hass) {
  let ents = Object.values(hass.entities || {}).filter((e) => e.platform === "marstek");
  if (!ents.length) {
    // Fallback when the frontend entity registry is unavailable: derive a
    // single device group from hass.states, matching by slug (≈ translation_key).
    ents = Object.keys(hass.states)
      .filter((eid) => {
        const slug = eid.split(".").pop();
        return keyForSlug(slug) || pvInputKey(slug);
      })
      .map((eid) => ({ entity_id: eid, platform: "marstek", device_id: "_fallback_" }));
  }

  const byDevice = new Map();
  for (const e of ents) {
    const did = e.device_id || "_nodevice_";
    if (!byDevice.has(did)) byDevice.set(did, { deviceId: did, entities: [] });
    byDevice.get(did).entities.push(e);
  }

  const devices = [];
  for (const [did, grp] of byDevice) {
    const dev = (hass.devices && hass.devices[did]) || {};
    const states = {};
    const entityIds = {};
    const attrs = {};
    for (const e of grp.entities) {
      const st = hass.states[e.entity_id];
      if (!st) continue;
      const slug = e.entity_id.split(".").pop();
      const domain = e.entity_id.split(".")[0];
      // The PV inputs share one translation_key, so they are indexed by their
      // own pv<n>_power key before the registry key is considered.
      const tk = pvInputKey(slug) || e.translation_key || keyForSlug(slug) || slug;
      if (CONTROL_DOMAINS.includes(domain) || !entityIds[tk]) entityIds[tk] = e.entity_id;
      if (domain === "sensor" || domain === "binary_sensor" || !states[tk]) {
        states[tk] = st;
        attrs[tk] = st.attributes || {};
      }
    }
    if (!Object.keys(states).length) continue;
    devices.push({
      deviceId: did,
      name: dev.name || "Marstek device",
      model: dev.model || "",
      swVersion: dev.sw_version || "",
      states,
      entityIds,
      attrs,
    });
  }
  return devices;
}

/** Raw state string for a translation_key, or null. */
export const val = (d, k) => (d.states[k] ? d.states[k].state : null);

/** Numeric state for a translation_key, or null when unusable. */
export const num = (d, k) => {
  const v = val(d, k);
  if (v === null || v === "unknown" || v === "unavailable") return null;
  const n = Number(v);
  return Number.isNaN(n) ? null : n;
};

/** Unit declared for a translation_key, used by the generic live bindings. */
export const unitOf = (k) => (FIELDS[k] ? FIELDS[k].unit : "");

/** Entity behind the value a row displays (sensors win, matching `states`). */
export const entityFor = (d, k) => (k && d.states[k] ? d.states[k].entity_id : "");

/**
 * Product image per device model. The device registry's model string is the
 * only reliable hint, and the three shipped PNGs cover the Venus family;
 * anything else falls back to the emoji tile rather than a broken image.
 */
export function deviceImage(d) {
  const model = String((d && d.model) || "").toLowerCase();
  const pick = (file) => asset("img/" + file);
  if (/(vnsa|venus a|venusa)/.test(model)) return pick("VenusAD.png");
  if (/(vnsd|venus d|venusd)/.test(model)) return pick("VenusAD.png");
  if (/(venusemini|venus e mini|venuse mini)/.test(model)) return pick("VenusEmini.png");
  if (/venus|vns/.test(model)) return pick("VenusCE.png");
  return null;
}
