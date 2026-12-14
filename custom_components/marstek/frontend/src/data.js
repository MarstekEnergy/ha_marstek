/*
 * Recorder access and time-series shaping.
 *
 * Everything charted on this page comes from the recorder over the websocket
 * API: raw history for the short windows (raw rows are purged after ~10 days)
 * and long-term statistics for the month view, where the hourly aggregates are
 * the only data that survives.
 *
 * The shaping helpers below are pure transformations over those rows; the chart
 * modules only turn their output into ECharts options.
 */

/* --- recorder ------------------------------------------------------------- */

/**
 * Core recorder query for numeric history, as [{t, v}] sorted by time.
 *
 * Returns `null` when the websocket call itself failed — distinguishable from
 * an empty-but-valid day, which callers see as `[]`. history_during_period
 * returns full State objects unless minimal_response is set, in which case
 * each entry is a [state, last_changed, last_updated] tuple with unix-second
 * timestamps. Both shapes (plus a compressed {s, lu} form) are parsed here so
 * the chart code only ever sees {t, v}.
 */
async function queryHistory(hass, entityId, startMs, endMs) {
  try {
    const res = await hass.callWS({
      type: "history/history_during_period",
      start_time: new Date(startMs).toISOString(),
      end_time: new Date(endMs || Date.now()).toISOString(),
      entity_ids: [entityId],
      significant_changes_only: false,
      minimal_response: false,
      no_attributes: true,
    });
    return (res && res[entityId]) || [];
  } catch (err) {
    console.error("[marstek-panel] history fetch failed for", entityId, err);
    return null;
  }
}

/**
 * Numeric history, or [] when the recorder query failed: callers that only
 * want "draw it or say there is nothing" keep the old forgiving contract.
 */
export async function fetchHistory(hass, entityId, startMs, endMs) {
  const list = (await queryHistory(hass, entityId, startMs, endMs)) || [];
  return list
    .map(parseHistoryPoint)
    .filter((p) => Number.isFinite(p.t) && !Number.isNaN(p.v));
}

/**
 * Numeric history, or `null` when the recorder query failed. Charts use this
 * to tell "the day has no data" apart from "the ask went wrong" — the first
 * is a fact, the second deserves a retry.
 */
export async function fetchHistoryStrict(hass, entityId, startMs, endMs) {
  const list = await queryHistory(hass, entityId, startMs, endMs);
  if (list == null) return null;
  return list
    .map(parseHistoryPoint)
    .filter((p) => Number.isFinite(p.t) && !Number.isNaN(p.v));
}

function parseHistoryPoint(p) {
  if (Array.isArray(p)) {
    return { t: p[2] * 1000, v: p[0] == null || p[0] === "" ? Number.NaN : Number(p[0]) };
  }
  const raw = p.state != null ? p.state : p.s;
  const lu = p.last_updated != null ? p.last_updated : p.lu;
  const t = typeof lu === "number" ? lu * 1000 : new Date(lu).getTime();
  // A null / empty state (unknown, unavailable, or a compressed row that
  // repeats the previous state) must not become Number(null) === 0: that
  // invents a real 0 W sample and makes the chart prefer the signed
  // series over the battery_power fallback.
  const v = raw == null || raw === "" ? Number.NaN : Number(raw);
  return { t, v };
}

/**
 * Raw string-state history for one entity, as [{t, s}] sorted by time.
 * fetchHistory would drop enum sensors like battery_status because
 * Number("charging") is NaN.
 */
export async function fetchStateHistory(hass, entityId, startMs, endMs) {
  try {
    const res = await hass.callWS({
      type: "history/history_during_period",
      start_time: new Date(startMs).toISOString(),
      end_time: new Date(endMs || Date.now()).toISOString(),
      entity_ids: [entityId],
      significant_changes_only: false,
      minimal_response: false,
      no_attributes: true,
    });
    const list = (res && res[entityId]) || [];
    return list
      .map((p) => {
        if (Array.isArray(p)) return { t: p[2] * 1000, s: p[0] };
        const raw = p.state != null ? p.state : p.s;
        const lu = p.last_updated != null ? p.last_updated : p.lu;
        const t = typeof lu === "number" ? lu * 1000 : new Date(lu).getTime();
        return { t, s: raw };
      })
      .filter((p) => Number.isFinite(p.t) && p.s != null);
  } catch (err) {
    console.error("[marstek-panel] state history fetch failed for", entityId, err);
    return [];
  }
}

/**
 * Long-term statistics, as [{start, end, mean, min, max}] with epoch-ms
 * start/end. `period` is "hour" | "day" | "month".
 */
export async function fetchStatistics(hass, entityId, startMs, endMs, period, types) {
  try {
    const res = await hass.callWS({
      type: "recorder/statistics_during_period",
      start_time: new Date(startMs).toISOString(),
      end_time: new Date(endMs || Date.now()).toISOString(),
      statistic_ids: [entityId],
      period,
      types: types && types.length ? types : ["mean"],
    });
    const list = (res && res[entityId]) || [];
    return list
      .map((r) => ({
        start: r.start,
        end: r.end != null ? r.end : r.start,
        mean: r.mean != null ? r.mean : r.state,
        min: r.min,
        max: r.max,
        // A TOTAL_INCREASING counter (the device's day energies) gets no
        // `max`/`mean` from the recorder, only the state at the period end.
        state: r.state,
      }))
      .filter((r) => Number.isFinite(r.start));
  } catch (err) {
    console.error("[marstek-panel] statistics fetch failed for", entityId, err);
    return [];
  }
}

/* --- windows -------------------------------------------------------------- */

/** Map a stat tab to a {start, end} window (ms). Presets always end "now". */
export function computeRange(tab, self) {
  const now = Date.now();
  const today = new Date();
  if (tab === "now") return { start: now - 3600 * 1000, end: now };
  if (tab === "today") {
    return { start: new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime(), end: now };
  }
  if (tab === "month") {
    // The latest month of data rather than the calendar one: a rolling 30-day
    // window ending today. The calendar month would be a single bar on the 1st
    // and a half-empty axis mid-month, and the numbers users compare are the
    // last 30 days anyway.
    const start = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 29);
    return { start: start.getTime(), end: now };
  }
  if (tab === "custom") {
    const s = self && self._customStart ? new Date(self._customStart + "T00:00:00") : new Date(now - 30 * 24 * 3600 * 1000);
    const e = self && self._customEnd ? new Date(self._customEnd + "T23:59:59") : new Date();
    return { start: s.getTime(), end: Math.min(e.getTime(), now) };
  }
  return { start: now - 24 * 3600 * 1000, end: now };
}

/** Grid step for a window: fine when zoomed in, coarse over days. */
export function gridStep(startMs, endMs) {
  const span = endMs - startMs;
  if (span <= 3 * 3600 * 1000) return 60 * 1000;
  if (span <= 2 * 24 * 3600 * 1000) return 5 * 60 * 1000;
  if (span <= 7 * 24 * 3600 * 1000) return 15 * 60 * 1000;
  return 60 * 60 * 1000;
}

/**
 * Resample a recorder series onto a fixed time grid with sample-and-hold.
 *
 * The recorder only writes a row when the state *changes*, so a flat stretch
 * (a full battery overnight, an idle inverter) yields zero rows and the chart
 * has nothing to hover there. A state holds its value until the next change, so
 * every grid point has a known value: carry the last reading forward. Grid
 * points and real change timestamps are merged, so nothing is invented and a
 * short spike between two grid points is still drawn at its true time.
 */
export const holdResample = (pts, startMs, endMs, stepMs) => {
  if (!pts.length) return [];
  const timeOf = (p) => (Array.isArray(p) ? p[0] : p.t);
  const valOf = (p) => (Array.isArray(p) ? p[1] : p.v);

  // Seed with the newest reading at/before the window start. include_start_time_state
  // makes that the first row, so the flat stretch before the first in-window
  // change is real.
  let seed = null;
  const gridStart = timeOf(pts[0]) > startMs ? timeOf(pts[0]) : startMs;
  for (const p of pts) {
    if (timeOf(p) <= startMs) seed = p;
    else break;
  }

  const times = new Set();
  for (let t = gridStart; t < endMs; t += stepMs) times.add(t);
  times.add(endMs);
  for (const p of pts) {
    const t = timeOf(p);
    if (t >= gridStart && t <= endMs) times.add(t);
  }

  const out = [];
  let i = 0;
  let cur = seed ? valOf(seed) : null;
  for (const t of [...times].sort((a, b) => a - b)) {
    while (i < pts.length && timeOf(pts[i]) <= t) cur = valOf(pts[i++]);
    if (cur != null) out.push([t, cur]);
  }
  return out;
};

/**
 * Stabilize a battery_status timeline against recovery glitches.
 *
 * The integration derives charging/selling from the sign of bat_power (or
 * ongrid_power on older devices), so a reconnect (or a firmware hiccup) can
 * flip the status for one or two polls and split one power reading into twin
 * charge/discharge spikes. Transitions that
 * hold for less than minHoldMs are dropped so the previous status carries over;
 * unavailable/unknown states are removed first so a drop-out is not read as an
 * idle flip.
 */
export function stabilizeStatus(statusPts, minHoldMs) {
  const valid = statusPts.filter((p) => p.s !== "unavailable" && p.s !== "unknown");
  if (valid.length < 2) return valid;
  const out = [valid[0]];
  let i = 1;
  while (i < valid.length) {
    if (valid[i].s === out[out.length - 1].s) {
      i++;
      continue;
    }
    let j = i + 1;
    while (j < valid.length && valid[j].s === valid[i].s) j++;
    const hold = (j < valid.length ? valid[j].t : Infinity) - valid[i].t;
    if (hold >= minHoldMs) out.push(valid[i]);
    i = j;
  }
  return out;
}

/**
 * Split a battery power history into charge/discharge halves using the
 * battery_status timeline. "charging" is plotted positive, "selling" negative,
 * so the two directions sit on opposite sides of the 0 line; every sample is
 * present in both series (0 while idle) so the lines never break.
 */
export function splitByStatus(powerPts, statusPts) {
  const charge = [];
  const discharge = [];
  const timeOf = (p) => (Array.isArray(p) ? p[0] : p.t);
  const valOf = (p) => (Array.isArray(p) ? p[1] : p.v);
  let i = 0; // statusPts pointer; both arrays are time-ascending
  for (const p of powerPts) {
    const t = timeOf(p);
    const v = valOf(p);
    while (i < statusPts.length && statusPts[i].t <= t) i++;
    const st = i > 0 ? statusPts[i - 1].s : null;
    if (st === "charging") {
      charge.push([t, v]);
      discharge.push([t, 0]);
    } else if (st === "selling") {
      discharge.push([t, -v]);
      charge.push([t, 0]);
    } else {
      charge.push([t, 0]);
      discharge.push([t, 0]);
    }
  }
  return { charge, discharge };
}

/** True when a recorder state string holds a numeric reading. */
const isNumericState = (s) => s != null && s !== "" && Number.isFinite(Number(s));

/**
 * Share of a window in which the state timeline was numeric.
 *
 * The recorder only writes a row on a change, so each state holds until the
 * next one; a plain row count says nothing about how much of the window an
 * entity actually reported in. This walks the timeline and sums the stretches
 * that carry a number, so a sensor that was unavailable for part of the window
 * (or added halfway through it) is recognised as incomplete instead of being
 * read as "0 W for the rest".
 */
function numericCoverage(rows, startMs, endMs) {
  const span = endMs - startMs;
  if (span <= 0) return 0;
  let covered = 0;
  let cursor = startMs;
  let live = false;
  for (const row of rows) {
    const t = Math.min(Math.max(row.t, startMs), endMs);
    if (t > cursor && live) covered += t - cursor;
    if (t >= cursor) {
      cursor = t;
      live = isNumericState(row.s);
    }
  }
  if (live) covered += endMs - cursor;
  return covered / span;
}

/**
 * Signed battery power history from bat_power, or [] when the signed reading
 * cannot be trusted for the window.
 *
 * bat_power is the only reading that carries the battery-side direction
 * (positive = charging); battery_power is an unsigned magnitude and needs the
 * battery_status timeline to be split. Older libraries do not expose bat_power,
 * so every caller keeps that pair as its fallback.
 *
 * Some firmware publishes bat_power only intermittently, and a sensor that was
 * added or came back mid-window holds no rows for the energy before that.
 * Integrating such a fragment gives a plausible-looking but far too small
 * total (a real ~0.7 kWh discharge reading 0.03 kWh), so the series is only
 * used when it covers the window. The caller's battery_power + status
 * fallback has the full history in that case.
 */
export async function batterySignedHistory(hass, d, startMs, endMs) {
  const eid = d.entityIds.bat_power;
  if (!eid) return [];
  const rows = await fetchStateHistory(hass, eid, startMs, endMs);
  if (numericCoverage(rows, startMs, endMs) < 0.9) return [];
  return rows
    .map((p) => ({ t: p.t, v: Number(p.s) }))
    .filter((p) => Number.isFinite(p.v));
}

/**
 * Fold the split halves into one signed series (charge > 0, discharge < 0) for
 * the single "Battery" line in the design, while keeping the two halves
 * available for the per-direction energy totals.
 */
export function signedBattery(charge, discharge) {
  return charge.map((pt, i) => [pt[0], pt[1] + (discharge[i] ? discharge[i][1] : 0)]);
}

/**
 * Battery charge / discharge energy (Wh) over a window.
 *
 * The signed bat_power history is integrated directly when it covers the
 * window; devices/libraries without it (or with a timeline that was only
 * partly available) fall back to the battery_power magnitude split by the
 * battery_status timeline.
 *
 * `incomplete` is true when the recorder's raw history does not cover the
 * window start (e.g. month view with the default 10-day purge); the caller
 * should then show "—" rather than an under-count.
 */
export async function chargeDischargeForRange(hass, d, startMs, endMs) {
  // A window that begins at local midnight is exactly what the device's day
  // counters accumulate, so read those instead of integrating our own samples:
  // the device's accounting is the same number the month view plots, and an
  // integral over a day with flapping `unavailable` states splits the energy
  // between charge and discharge in the wrong proportions.
  const midnight = new Date(startMs);
  midnight.setHours(0, 0, 0, 0);
  const chargeEid = d.entityIds.energy_day_charge;
  const dischargeEid = d.entityIds.energy_day_discharge;
  if (midnight.getTime() === startMs && chargeEid && dischargeEid) {
    const charge = liveNumber(hass, chargeEid);
    const discharge = liveNumber(hass, dischargeEid);
    if (charge != null && discharge != null) {
      return { charge, discharge, incomplete: false };
    }
  }

  // bat_power already carries the direction, so its history can be integrated
  // directly: positive intervals are charge, negative ones discharge.
  const signedPts = await batterySignedHistory(hass, d, startMs, endMs);
  if (signedPts.length >= 2) {
    const incomplete = signedPts[0].t - startMs > 2 * 24 * 3600 * 1000;
    const pts = holdTail(signedPts, endMs);
    let charge = 0;
    let discharge = 0;
    for (let j = 1; j < pts.length; j++) {
      const wh = pts[j - 1].v * ((pts[j].t - pts[j - 1].t) / 3600000);
      if (wh > 0) charge += wh;
      else if (wh < 0) discharge -= wh;
    }
    return { charge, discharge, incomplete };
  }

  const bpEid = d.entityIds.battery_power;
  const bsEid = d.entityIds.battery_status;
  if (!bpEid || !bsEid) return { charge: null, discharge: null, incomplete: true };

  let batPts = await fetchHistory(hass, bpEid, startMs, endMs);
  // Filter the dropouts before they can own an interval: an `unavailable` row
  // at the end of a bucket would otherwise swallow that bucket's energy, and
  // the state that follows would be credited with the previous one's power.
  const statusPts = stabilizeStatus(
    await fetchStateHistory(hass, bsEid, startMs, endMs),
    90 * 1000
  );
  if (batPts.length < 2) return { charge: null, discharge: null, incomplete: true };

  const incomplete = batPts[0].t - startMs > 2 * 24 * 3600 * 1000;
  batPts = holdTail(batPts, endMs);

  let charge = 0;
  let discharge = 0;
  let i = 0;
  for (let j = 1; j < batPts.length; j++) {
    const dt = (batPts[j].t - batPts[j - 1].t) / 1000 / 3600; // hours
    const wh = batPts[j - 1].v * dt;
    if (wh <= 0) continue;
    // Midpoint, not the interval end: a status flip lands on the same timestamp
    // as a power row, and asking at the end hands the whole interval to the
    // status that only just started.
    const mid = (batPts[j - 1].t + batPts[j].t) / 2;
    while (i < statusPts.length && statusPts[i].t <= mid) i++;
    const st = i > 0 ? statusPts[i - 1].s : null;
    if (st === "charging") charge += wh;
    else if (st === "selling") discharge += wh;
  }
  return { charge, discharge, incomplete };
}

/**
 * Extend a power series to the window end when its last row is fresh.
 *
 * The recorder writes no row while a value is steady, so the tail reading
 * otherwise loses the last interval. A gap longer than the poll cadence means
 * the device dropped off, and faking that much energy would over-count.
 */
function holdTail(points, endMs) {
  const tail = points[points.length - 1];
  if (!tail) return points;
  if (endMs > tail.t && endMs - tail.t <= 30 * 60 * 1000) {
    return points.concat([{ t: endMs, v: tail.v }]);
  }
  return points;
}

/** Reading of a numeric entity, or null when it is missing / not a number. */
function liveNumber(hass, entityId) {
  const st = hass.states && hass.states[entityId];
  const v = st ? Number(st.state) : NaN;
  return Number.isFinite(v) ? v : null;
}

/** Local calendar days a window spans, inclusive (differenced days, rounded). */
function dayCount(fromMs, toMs) {
  const a = new Date(fromMs);
  a.setHours(0, 0, 0, 0);
  const b = new Date(toMs);
  b.setHours(0, 0, 0, 0);
  return Math.round((b - a) / 86400000) + 1;
}

/**
 * Charge / discharge energy per local day, integrated from power samples.
 *
 * The fallback for when the device's day counters have no statistics for a
 * day (an entity added mid-month): hourly statistics of bat_power's signed
 * mean are integrated per hour, since its sign already says which side the
 * energy belongs to. Older libraries that do not expose bat_power fall back
 * to battery_power's mean magnitude split by the sign of ongrid_power. Raw
 * rows serve windows that still fit inside the recorder's ~10-day purge.
 *
 * Each source only fills the days the earlier ones left empty: a sensor added
 * mid-window covers a handful of days, and returning those alone would hide
 * the rest of the month.
 */
async function integratedDaily(hass, d, startMs, endMs) {
  const expected = dayCount(startMs, endMs);
  const merged = new Map();

  /** A per-source accumulator, so partial coverage can be merged in. */
  const collector = () => {
    const local = new Map();
    const add = (t, charge, discharge) => {
      const key = new Date(t).setHours(0, 0, 0, 0);
      const cur = local.get(key) || { charge: 0, discharge: 0 };
      cur.charge += charge;
      cur.discharge += discharge;
      local.set(key, cur);
    };
    return { local, add };
  };
  /** @returns {boolean} true once every day in the window has a value. */
  const merge = (local) => {
    for (const [key, value] of local) if (!merged.has(key)) merged.set(key, value);
    return merged.size >= expected;
  };

  // Prefer the signed reading: its mean already carries the direction.
  const signedEid = d.entityIds.bat_power;
  if (signedEid) {
    const { local, add } = collector();
    const rows = await fetchStatistics(hass, signedEid, startMs, endMs, "hour", ["mean"]);
    for (const r of rows) {
      if (r.mean == null) continue;
      // Hours, defaulting to the hour period itself when the row omits `end`.
      const hours = r.end > r.start ? (r.end - r.start) / 3600000 : 1;
      const wh = Math.abs(r.mean) * hours;
      if (!wh) continue;
      if (r.mean > 0) add(r.start, wh, 0);
      else if (r.mean < 0) add(r.start, 0, wh);
    }
    if (merge(local)) return merged;
  }

  const bpEid = d.entityIds.battery_power;
  if (bpEid) {
    const { local, add } = collector();
    const rows = await fetchStatistics(hass, bpEid, startMs, endMs, "hour", ["mean"]);
    // ongrid_power has the opposite sign convention to bat_power
    // (positive = exporting), so its direction is negated here.
    const dirRows = d.entityIds.ongrid_power
      ? await fetchStatistics(hass, d.entityIds.ongrid_power, startMs, endMs, "hour", ["mean"])
      : [];
    const dirByStart = new Map(dirRows.map((r) => [r.start, r.mean]));
    for (const r of rows) {
      if (r.mean == null) continue;
      const hours = r.end > r.start ? (r.end - r.start) / 3600000 : 1;
      const wh = Math.abs(r.mean) * hours;
      const dir = dirByStart.get(r.start);
      if (!wh || dir == null || !Number.isFinite(dir)) continue;
      if (dir < 0) add(r.start, wh, 0);
      else if (dir > 0) add(r.start, 0, wh);
    }
    if (merge(local)) return merged;
  }

  const bsEid = d.entityIds.battery_status;
  const batPts = bpEid ? await fetchHistory(hass, bpEid, startMs, endMs) : [];
  if (batPts.length < 2 || !bsEid) return merged;
  const { local, add } = collector();
  const statusPts = stabilizeStatus(await fetchStateHistory(hass, bsEid, startMs, endMs), 90 * 1000);
  let i = 0;
  for (let j = 1; j < batPts.length; j++) {
    const wh = batPts[j - 1].v * ((batPts[j].t - batPts[j - 1].t) / 3600000);
    if (wh <= 0) continue;
    // The interval is attributed to the status at its midpoint. Recorder rows
    // for a power reading and a status flip land on the same timestamp, so
    // asking at the interval end would hand the whole interval to the status
    // that only started there.
    const mid = (batPts[j - 1].t + batPts[j].t) / 2;
    while (i < statusPts.length && statusPts[i].t <= mid) i++;
    const st = i > 0 ? statusPts[i - 1].s : null;
    if (st === "charging") add(batPts[j - 1].t, wh, 0);
    else if (st === "selling") add(batPts[j - 1].t, 0, wh);
  }
  merge(local);
  return merged;
}

/**
 * Daily charge / discharge energy (Wh) over a window, as
 * Map<dayStartMs, {charge, discharge}>.
 *
 * This is what the month view plots: one pair of bars per day rather than a
 * single throughput total, because charge and discharge are two different
 * quantities that a summed magnitude hides.
 *
 * The device counts these itself: Energy.GetData returns day_charge /
 * day_discharge (0.01 kWh steps, normalized to Wh by the library) as a counter
 * that resets at midnight. A day's total is therefore its own day statistics
 * maximum -- the reading at the end of that day -- instead of an integral over
 * power samples. Today's counter is still running, so its value comes from the
 * live state; days the counters do not cover fall back to integration.
 */
export async function dailyChargeDischarge(hass, d, startMs, endMs) {
  const byDay = new Map();
  const keyOf = (t) => new Date(t).setHours(0, 0, 0, 0);
  const put = (t, patch) => {
    const key = keyOf(t);
    const cur = byDay.get(key) || { charge: 0, discharge: 0 };
    byDay.set(key, { ...cur, ...patch });
  };

  const chargeEid = d.entityIds.energy_day_charge;
  const dischargeEid = d.entityIds.energy_day_discharge;
  if (chargeEid && dischargeEid) {
    const [chargeRows, dischargeRows] = await Promise.all([
      fetchStatistics(hass, chargeEid, startMs, endMs, "day", ["max", "state"]),
      fetchStatistics(hass, dischargeEid, startMs, endMs, "day", ["max", "state"]),
    ]);
    // The counters reset at midnight, so a day's own total is its last reading
    // that day. The recorder reports that for TOTAL_INCREASING sensors as the
    // period's `state` (it only computes `max` for measurement-style ones), so
    // reading `max` alone would find nothing on such a device.
    const dayTotal = (r) => (r.max != null ? r.max : r.state != null ? r.state : null);
    for (const r of chargeRows) {
      const total = dayTotal(r);
      if (total != null) put(r.start, { charge: total });
    }
    for (const r of dischargeRows) {
      const total = dayTotal(r);
      if (total != null) put(r.start, { discharge: total });
    }

    // Today: the counter is live and its day statistics row either does not
    // exist yet or lags behind the current reading.
    const today = Date.now();
    if (keyOf(today) >= keyOf(startMs) && keyOf(today) <= keyOf(endMs)) {
      const liveCharge = liveNumber(hass, chargeEid);
      if (liveCharge != null) put(today, { charge: liveCharge });
      const liveDischarge = liveNumber(hass, dischargeEid);
      if (liveDischarge != null) put(today, { discharge: liveDischarge });
    }
  }

  // Integration only fills the gaps: the counters are authoritative for the
  // days they cover, and mixing the two for the same day would double count.
  const expected = dayCount(startMs, endMs);
  const covered = [...byDay.values()].filter((v) => v.charge || v.discharge).length;
  if (covered < expected) {
    const integrated = await integratedDaily(hass, d, startMs, endMs);
    for (const [key, v] of integrated) {
      const cur = byDay.get(key);
      if (cur && (cur.charge || cur.discharge)) continue;
      byDay.set(key, v);
    }
  }
  return byDay;
}
