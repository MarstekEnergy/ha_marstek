import assert from "node:assert/strict";
import test from "node:test";

import {
  batterySignedHistory,
  chargeDischargeForRange,
  computeRange,
  dailyChargeDischarge,
  fetchHistory,
  fetchHistoryStrict,
  fetchStateHistory,
  fetchStatistics,
  gridStep,
  holdResample,
  signedBattery,
  splitByStatus,
  stabilizeStatus,
} from "../../custom_components/marstek/frontend/src/data.js";

const MIN = 60 * 1000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;

const iso = (ms) => new Date(ms).toISOString();

/** Fake hass whose recorder calls are answered by `handler`. */
const fakeHass = (handler) => ({
  states: {},
  calls: [],
  async callWS(req) {
    this.calls.push(req);
    return handler(req);
  },
});

const midnightOf = (ms) => {
  const d = new Date(ms);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
};

/* --- windows -------------------------------------------------------------- */

test("computeRange: now is the rolling last hour", () => {
  const before = Date.now();
  const { start, end } = computeRange("now");
  assert.equal(end - start, HOUR);
  assert.ok(end >= before);
  assert.ok(Math.abs(end - Date.now()) < 1000);
});

test("computeRange: today starts at local midnight", () => {
  const { start, end } = computeRange("today");
  assert.equal(start, midnightOf(end));
  assert.ok(end >= start);
});

test("computeRange: month is the latest 30 local days, not the calendar month", () => {
  const { start, end } = computeRange("month");
  const d = new Date(end);
  const expected = new Date(d.getFullYear(), d.getMonth(), d.getDate() - 29).getTime();
  assert.equal(start, expected);
});

test("computeRange: unknown tabs fall back to 24 hours", () => {
  const { start, end } = computeRange("year");
  assert.equal(end - start, DAY);
});

test("computeRange: custom dates become local day bounds and clamp the future", () => {
  const past = computeRange("custom", {
    _customStart: "2024-03-01",
    _customEnd: "2024-03-05",
  });
  assert.equal(past.start, new Date(2024, 2, 1).getTime());
  assert.equal(past.end, new Date(2024, 2, 5, 23, 59, 59).getTime());

  const future = computeRange("custom", {
    _customStart: "2024-03-01",
    _customEnd: "2999-01-01",
  });
  assert.ok(future.end <= Date.now() + 1000);
});

test("computeRange: custom without dates covers the last 30 days", () => {
  const { start, end } = computeRange("custom");
  assert.ok(Math.abs(end - start - 30 * DAY) < 1000);
});

test("gridStep coarsens as the window grows", () => {
  assert.equal(gridStep(0, 3 * HOUR), MIN);
  assert.equal(gridStep(0, 3 * HOUR + 1), 5 * MIN);
  assert.equal(gridStep(0, 2 * DAY), 5 * MIN);
  assert.equal(gridStep(0, 2 * DAY + 1), 15 * MIN);
  assert.equal(gridStep(0, 7 * DAY), 15 * MIN);
  assert.equal(gridStep(0, 7 * DAY + 1), HOUR);
});

/* --- shaping -------------------------------------------------------------- */

test("holdResample carries the last reading across idle stretches", () => {
  assert.deepEqual(holdResample([{ t: 0, v: 10 }, { t: 300, v: 20 }], 0, 600, 100), [
    [0, 10],
    [100, 10],
    [200, 10],
    [300, 20],
    [400, 20],
    [500, 20],
    [600, 20],
  ]);
});

test("holdResample seeds from the last reading before the window", () => {
  assert.deepEqual(
    holdResample([{ t: -100, v: 5 }, { t: 150, v: 7 }], 0, 300, 100),
    [
      [0, 5],
      [100, 5],
      [150, 7],
      [200, 7],
      [300, 7],
    ]
  );
});

test("holdResample starts at the first reading when there is no seed", () => {
  assert.deepEqual(holdResample([[50, 3]], 0, 100, 50), [
    [50, 3],
    [100, 3],
  ]);
  assert.deepEqual(holdResample([], 0, 100, 50), []);
});

test("stabilizeStatus drops short flips and unavailable rows", () => {
  const points = [
    { t: 0, s: "charging" },
    { t: 10_000, s: "unavailable" },
    { t: 20_000, s: "selling" },
    { t: 40_000, s: "charging" },
    { t: 200_000, s: "selling" },
  ];
  assert.deepEqual(stabilizeStatus(points, 90_000), [
    { t: 0, s: "charging" },
    { t: 200_000, s: "selling" },
  ]);
});

test("stabilizeStatus keeps a transition that holds long enough", () => {
  const points = [
    { t: 0, s: "charging" },
    { t: 100_000, s: "selling" },
  ];
  assert.deepEqual(stabilizeStatus(points, 90_000), points);
});

test("stabilizeStatus returns the valid rows when there is no timeline", () => {
  assert.deepEqual(stabilizeStatus([], 90_000), []);
  assert.deepEqual(
    stabilizeStatus([{ t: 0, s: "unknown" }, { t: 1, s: "charging" }], 90_000),
    [{ t: 1, s: "charging" }]
  );
});

test("splitByStatus attributes each sample to the status in force", () => {
  const split = splitByStatus(
    [
      [0, 100],
      [60_000, 200],
      [120_000, 300],
    ],
    [
      { t: 0, s: "charging" },
      { t: 60_000, s: "selling" },
    ]
  );
  assert.deepEqual(split.charge, [
    [0, 100],
    [60_000, 0],
    [120_000, 0],
  ]);
  assert.deepEqual(split.discharge, [
    [0, 0],
    [60_000, -200],
    [120_000, -300],
  ]);
  assert.deepEqual(signedBattery(split.charge, split.discharge), [
    [0, 100],
    [60_000, -200],
    [120_000, -300],
  ]);
});

test("splitByStatus reports zero while idle", () => {
  const split = splitByStatus([[0, 100]], []);
  assert.deepEqual(split.charge, [[0, 0]]);
  assert.deepEqual(split.discharge, [[0, 0]]);
});

/* --- recorder parsing ----------------------------------------------------- */

test("fetchHistory parses tuples, object and compressed rows", async () => {
  const hass = fakeHass(() => ({
    "sensor.x": [
      { state: "1.5", last_updated: "2024-01-01T00:00:00.000Z" },
      ["2", "ignored", 1_704_067_200],
      { s: "3", lu: 1_704_067_260 },
      { state: "", last_updated: "2024-01-01T00:05:00.000Z" },
      { state: "unavailable", last_updated: "2024-01-01T00:06:00.000Z" },
    ],
  }));

  const points = await fetchHistory(hass, "sensor.x", 0, DAY);
  assert.deepEqual(points, [
    { t: Date.parse("2024-01-01T00:00:00.000Z"), v: 1.5 },
    { t: 1_704_067_200_000, v: 2 },
    { t: 1_704_067_260_000, v: 3 },
  ]);
  assert.equal(hass.calls[0].type, "history/history_during_period");
  assert.deepEqual(hass.calls[0].entity_ids, ["sensor.x"]);
  assert.equal(hass.calls[0].minimal_response, false);
});

test("fetchHistoryStrict tells a failed query apart from an empty day", async (t) => {
  t.mock.method(console, "error", () => {});

  const failing = {
    async callWS() {
      throw new Error("websocket closed");
    },
  };
  assert.equal(await fetchHistoryStrict(failing, "sensor.x", 0, DAY), null);
  assert.deepEqual(await fetchHistory(failing, "sensor.x", 0, DAY), []);

  const empty = fakeHass(() => ({}));
  assert.deepEqual(await fetchHistoryStrict(empty, "sensor.x", 0, DAY), []);
});

test("fetchStateHistory keeps enum states and rejects missing ones", async (t) => {
  const hass = fakeHass(() => ({
    "sensor.s": [
      { state: "charging", last_updated: "2024-01-01T00:00:00.000Z" },
      ["selling", "ignored", 1_704_067_200],
      { s: "idle", lu: 1_704_067_260 },
      { state: null, last_updated: "2024-01-01T00:05:00.000Z" },
    ],
  }));

  assert.deepEqual(await fetchStateHistory(hass, "sensor.s", 0, DAY), [
    { t: Date.parse("2024-01-01T00:00:00.000Z"), s: "charging" },
    { t: 1_704_067_200_000, s: "selling" },
    { t: 1_704_067_260_000, s: "idle" },
  ]);

  const failing = {
    async callWS() {
      throw new Error("boom");
    },
  };
  t.mock.method(console, "error", () => {});
  assert.deepEqual(await fetchStateHistory(failing, "sensor.s", 0, DAY), []);
});

test("fetchStatistics maps max/mean/state and defaults to mean", async (t) => {
  const hass = fakeHass(() => ({
    "sensor.e": [
      { start: 1000, end: 2000, mean: 5, min: 1, max: 9 },
      { start: 3000, state: 7 },
      { start: null, mean: 1 },
    ],
  }));

  const rows = await fetchStatistics(hass, "sensor.e", 0, DAY, "hour");
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[0], {
    start: 1000,
    end: 2000,
    mean: 5,
    min: 1,
    max: 9,
    state: undefined,
  });
  assert.deepEqual(rows[1], {
    start: 3000,
    end: 3000,
    mean: 7,
    min: undefined,
    max: undefined,
    state: 7,
  });
  assert.equal(hass.calls[0].period, "hour");
  assert.deepEqual(hass.calls[0].types, ["mean"]);

  t.mock.method(console, "error", () => {});
  const failing = {
    async callWS() {
      throw new Error("boom");
    },
  };
  assert.deepEqual(await fetchStatistics(failing, "sensor.e", 0, DAY, "hour"), []);
});

/* --- energy --------------------------------------------------------------- */

test("batterySignedHistory rejects a timeline that does not cover the window", async () => {
  const d = { entityIds: { bat_power: "sensor.bat" } };
  const covered = fakeHass(() => ({
    "sensor.bat": [
      ["100", "x", 0],
      ["-200", "x", 3600],
    ],
  }));
  assert.deepEqual(await batterySignedHistory(covered, d, 0, HOUR), [
    { t: 0, v: 100 },
    { t: HOUR, v: -200 },
  ]);

  // One row six hours into a day covers only a quarter of the window.
  const partial = fakeHass(() => ({ "sensor.bat": [["100", "x", 21_600]] }));
  assert.deepEqual(await batterySignedHistory(partial, d, 0, DAY), []);

  assert.deepEqual(await batterySignedHistory(fakeHass(() => ({})), { entityIds: {} }, 0, DAY), []);
});

test("chargeDischargeForRange uses the live day counters at local midnight", async () => {
  const start = midnightOf(Date.now());
  const hass = {
    states: {
      "sensor.charge": { state: "1.25" },
      "sensor.discharge": { state: "0.5" },
    },
    callWS() {
      throw new Error("counters should not need a recorder query");
    },
  };
  const d = {
    entityIds: {
      energy_day_charge: "sensor.charge",
      energy_day_discharge: "sensor.discharge",
    },
  };
  assert.deepEqual(await chargeDischargeForRange(hass, d, start, start + HOUR), {
    charge: 1.25,
    discharge: 0.5,
    incomplete: false,
  });
});

test("chargeDischargeForRange integrates signed bat_power when it covers the window", async () => {
  const d = { entityIds: { bat_power: "sensor.bat" } };
  const hass = fakeHass(() => ({
    "sensor.bat": [
      ["1000", "x", 0],
      ["-500", "x", 3600],
    ],
  }));
  assert.deepEqual(await chargeDischargeForRange(hass, d, 0, HOUR), {
    charge: 1000,
    discharge: 0,
    incomplete: false,
  });

  const negative = fakeHass(() => ({
    "sensor.bat": [
      ["-400", "x", 0],
      ["-600", "x", 1800],
    ],
  }));
  assert.deepEqual(await chargeDischargeForRange(negative, d, 0, 1800), {
    charge: 0,
    discharge: 200,
    incomplete: false,
  });
});

test("chargeDischargeForRange reports incomplete when no source covers the window", async () => {
  const start = 0;
  const end = 4 * DAY;
  const d = { entityIds: { bat_power: "sensor.bat" } };
  // Only the last day of a four-day window is numeric.
  const hass = fakeHass(() => ({
    "sensor.bat": [
      ["100", "x", 3 * 86_400],
      ["100", "x", 4 * 86_400],
    ],
  }));
  assert.deepEqual(await chargeDischargeForRange(hass, d, start, end), {
    charge: null,
    discharge: null,
    incomplete: true,
  });
});

test("chargeDischargeForRange splits battery_power by the status timeline", async () => {
  const d = {
    entityIds: { battery_power: "sensor.bp", battery_status: "sensor.bs" },
  };
  const hass = fakeHass((req) => {
    if (req.entity_ids[0] === "sensor.bp") {
      return {
        "sensor.bp": [
          { state: "1000", last_updated: iso(0) },
          { state: "1000", last_updated: iso(HOUR) },
        ],
      };
    }
    return { "sensor.bs": [{ state: "charging", last_updated: iso(0) }] };
  });

  assert.deepEqual(await chargeDischargeForRange(hass, d, 0, HOUR), {
    charge: 1000,
    discharge: 0,
    incomplete: false,
  });
});

test("dailyChargeDischarge reads each day's counter", async () => {
  const day0 = new Date(2024, 2, 1).getTime();
  const day1 = new Date(2024, 2, 2).getTime();
  const end = new Date(2024, 2, 2, 23, 59, 59).getTime();
  const hass = fakeHass((req) => {
    if (req.statistic_ids[0] === "sensor.charge") {
      return {
        "sensor.charge": [
          { start: day0, end: day1, max: 1200 },
          { start: day1, end, state: 800 },
        ],
      };
    }
    return {
      "sensor.discharge": [
        { start: day0, end: day1, state: 200 },
        { start: day1, end, max: 900 },
      ],
    };
  });
  const d = {
    entityIds: {
      energy_day_charge: "sensor.charge",
      energy_day_discharge: "sensor.discharge",
    },
  };

  const byDay = await dailyChargeDischarge(hass, d, day0, end);
  assert.deepEqual([...byDay.entries()], [
    [day0, { charge: 1200, discharge: 200 }],
    [day1, { charge: 800, discharge: 900 }],
  ]);
  assert.equal(hass.calls.length, 2);
  assert.equal(hass.calls[0].period, "day");
  assert.deepEqual(hass.calls[0].types, ["max", "state"]);
});

test("dailyChargeDischarge falls back to hourly signed statistics", async () => {
  const day0 = new Date(2024, 2, 1).getTime();
  const day1 = new Date(2024, 2, 2).getTime();
  const end = new Date(2024, 2, 2, 23, 59, 59).getTime();
  const h0 = new Date(2024, 2, 1, 10).getTime();
  const h1 = new Date(2024, 2, 2, 10).getTime();
  const hass = fakeHass((req) => ({
    "sensor.bat":
      req.period === "hour"
        ? [
            { start: h0, end: h0 + HOUR, mean: 1000 },
            { start: h1, end: h1 + HOUR, mean: -500 },
          ]
        : [],
  }));
  const d = { entityIds: { bat_power: "sensor.bat" } };

  const byDay = await dailyChargeDischarge(hass, d, day0, end);
  assert.deepEqual([...byDay.entries()], [
    [day0, { charge: 1000, discharge: 0 }],
    [day1, { charge: 0, discharge: 500 }],
  ]);
});
