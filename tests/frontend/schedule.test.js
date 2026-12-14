import assert from "node:assert/strict";
import test from "node:test";

import {
  DAY_LABELS,
  DEFAULT_CHARGE_POWER_MAX,
  DEFAULT_DISCHARGE_POWER_MAX,
  firstProblem,
  rulesFromSlots,
  sameSchedule,
  slotsFromRules,
} from "../../custom_components/marstek/frontend/src/schedule.js";

const rule = (over = {}) => ({
  id: 1,
  time_num: 0,
  type: "charge",
  start: "00:00",
  end: "01:00",
  days: [1],
  power: 100,
  enabled: true,
  ...over,
});

const stripId = ({ id, ...rest }) => rest;

test("rulesFromSlots maps Monday-first bits to Sunday-first day indexes", () => {
  const rules = rulesFromSlots([
    {
      time_num: 0,
      start_time: "00:00",
      end_time: "01:00",
      week_set: 0b0000001,
      power: -1000,
      enable: 1,
    },
    {
      time_num: 1,
      start_time: "02:00",
      end_time: "03:00",
      week_set: 0b1000000,
      power: 500,
      enable: true,
    },
    {
      time_num: 2,
      start_time: "04:00",
      end_time: "05:00",
      week_set: 0b0000111,
      power: 0,
      enable: 0,
    },
  ]);

  assert.deepEqual(rules.map(stripId), [
    {
      time_num: 0,
      type: "charge",
      start: "00:00",
      end: "01:00",
      days: [1],
      power: 1000,
      enabled: true,
    },
    {
      time_num: 1,
      type: "discharge",
      start: "02:00",
      end: "03:00",
      days: [0],
      power: 500,
      enabled: true,
    },
    {
      time_num: 2,
      type: "discharge",
      start: "04:00",
      end: "05:00",
      days: [1, 2, 3],
      power: 0,
      enabled: false,
    },
  ]);
  assert.deepEqual(DAY_LABELS, ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]);
});

test("rulesFromSlots tolerates a missing slot list", () => {
  assert.deepEqual(rulesFromSlots(), []);
  assert.deepEqual(rulesFromSlots(null), []);
});

test("slotsFromRules writes the device shape, including signed power", () => {
  const slots = slotsFromRules([
    rule({ id: 1, type: "charge", days: [1, 3], power: 1200 }),
    rule({ id: 2, type: "discharge", days: [0, 6], power: 500, enabled: false, time_num: 4 }),
  ]);

  assert.deepEqual(slots, [
    {
      time_num: 0,
      start_time: "00:00",
      end_time: "01:00",
      week_set: (1 << 0) | (1 << 2),
      power: -1200,
      enable: true,
    },
    {
      time_num: 4,
      start_time: "00:00",
      end_time: "01:00",
      week_set: (1 << 6) | (1 << 5),
      power: 500,
      enable: false,
    },
  ]);
});

test("slotsFromRules keeps own slot numbers and hands out free ones", () => {
  const slots = slotsFromRules([
    rule({ id: 1, time_num: 9 }),
    rule({ id: 2, time_num: 2 }),
    rule({ id: 3, time_num: 2 }),
    rule({ id: 4, time_num: 10 }),
  ]);
  assert.deepEqual(
    slots.map((s) => s.time_num),
    [9, 2, 0, 1]
  );
});

test("a write/read round trip preserves the schedule", () => {
  const original = [
    rule({ id: 1, type: "charge", start: "00:00", end: "02:00", days: [1, 2], power: 800 }),
    rule({ id: 2, type: "discharge", start: "03:00", end: "04:00", days: [0, 6], power: 400 }),
  ];
  const back = rulesFromSlots(slotsFromRules(original)).map(stripId);

  assert.deepEqual(back[0], {
    time_num: 0,
    type: "charge",
    start: "00:00",
    end: "02:00",
    days: [1, 2],
    power: 800,
    enabled: true,
  });
  assert.deepEqual(back[1], {
    time_num: 1,
    type: "discharge",
    start: "03:00",
    end: "04:00",
    days: [6, 0],
    power: 400,
    enabled: true,
  });
});

test("firstProblem accepts a complete rule and reports each misuse", () => {
  assert.equal(firstProblem([rule()]), null);

  assert.match(firstProblem([rule({ days: [] })]), /at least one day/);
  assert.match(firstProblem([rule({ start: "24:00" })]), /24-hour/);
  assert.match(firstProblem([rule({ start: "9:00" })]), /24-hour/);
  assert.match(firstProblem([rule({ start: "12:60" })]), /24-hour/);
  assert.match(firstProblem([rule({ start: "02:00", end: "02:00" })]), /later than/);
  assert.match(firstProblem([rule({ power: 99 })]), /at least 100 W/);
});

test("firstProblem enforces the per-type power cap", () => {
  assert.equal(firstProblem([rule({ type: "charge", power: DEFAULT_CHARGE_POWER_MAX })]), null);
  assert.match(
    firstProblem([rule({ type: "charge", power: DEFAULT_CHARGE_POWER_MAX + 1 })]),
    /cannot exceed 2500 W/
  );
  assert.equal(
    firstProblem([rule({ type: "discharge", power: DEFAULT_DISCHARGE_POWER_MAX })]),
    null
  );
  assert.match(
    firstProblem([rule({ type: "discharge", power: DEFAULT_DISCHARGE_POWER_MAX + 1 })]),
    /cannot exceed 800 W/
  );
  assert.match(
    firstProblem([rule({ type: "charge", power: 1200 })], { chargeMax: 1000 }),
    /cannot exceed 1000 W/
  );
  // A zero/absent device setting falls back to the default rather than
  // rejecting every rule.
  assert.equal(firstProblem([rule({ power: 2500 })], { chargeMax: 0 }), null);
});

test("overlap only counts enabled rules on a shared day", () => {
  const a = rule({ id: 1, start: "00:00", end: "03:00" });
  const b = rule({ id: 2, start: "02:00", end: "04:00" });

  assert.match(firstProblem([a, b]), /overlaps/);
  assert.equal(firstProblem([a, { ...b, enabled: false }]), null);
  assert.equal(firstProblem([a, { ...b, days: [2] }]), null);
  // End == start is adjacent, not overlapping.
  assert.equal(
    firstProblem([
      rule({ id: 1, start: "00:00", end: "02:00" }),
      rule({ id: 2, start: "02:00", end: "03:00" }),
    ]),
    null
  );
});

test("firstProblem caps the table at the nine rows the app shows", () => {
  const nine = Array.from({ length: 9 }, (_, i) =>
    rule({
      id: i + 1,
      time_num: i,
      start: `${String(i).padStart(2, "0")}:00`,
      end: `${String(i).padStart(2, "0")}:30`,
    })
  );
  assert.equal(firstProblem(nine), null);

  const ten = Array.from({ length: 10 }, (_, i) =>
    rule({
      id: i + 1,
      time_num: i,
      start: `${String(i).padStart(2, "0")}:00`,
      end: `${String(i).padStart(2, "0")}:30`,
    })
  );
  assert.match(firstProblem(ten), /at most 9 rules/);
});

test("firstProblem needs at least one active rule", () => {
  assert.match(firstProblem([]), /at least one active rule/);
  assert.match(firstProblem([rule({ enabled: false })]), /at least one active rule/);
  assert.equal(firstProblem([rule({ enabled: false }), rule({ id: 2 })]), null);
});

test("sameSchedule ignores slot order, time_num and enable encoding", () => {
  const base = [
    {
      time_num: 0,
      start_time: "00:00",
      end_time: "01:00",
      week_set: 1,
      power: -1000,
      enable: 1,
    },
    {
      time_num: 1,
      start_time: "02:00",
      end_time: "03:00",
      week_set: 2,
      power: 500,
      enable: true,
    },
  ];

  assert.equal(
    sameSchedule(base, [
      { ...base[1], time_num: 7 },
      { ...base[0], time_num: 3 },
    ]),
    true
  );
  assert.equal(sameSchedule(base, [base[0]]), false);
  assert.equal(sameSchedule(base, [{ ...base[0], power: -900 }, base[1]]), false);
  assert.equal(sameSchedule([], []), true);
  assert.equal(
    sameSchedule([{ ...base[0], enable: undefined }], [{ ...base[0], enable: 1 }]),
    true
  );
  // Power is compared as whole watts.
  assert.equal(
    sameSchedule([{ ...base[0], power: -999.6 }], [{ ...base[0], power: -1000 }]),
    true
  );
});
