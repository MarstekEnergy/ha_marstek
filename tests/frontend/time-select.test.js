import assert from "node:assert/strict";
import test from "node:test";

import {
  nextSlot,
  slotsAfter,
} from "../../custom_components/marstek/frontend/src/time-select.js";

test("slotsAfter covers the full day in 15 minute steps", () => {
  const slots = slotsAfter();
  assert.equal(slots.length, 96);
  assert.equal(slots[0], "00:00");
  assert.equal(slots.at(-1), "23:45");
});

test("slotsAfter drops the start slot and everything before it", () => {
  assert.equal(slotsAfter("00:00")[0], "00:15");
  assert.equal(slotsAfter("12:30")[0], "12:45");
  assert.deepEqual(slotsAfter("23:30"), ["23:45"]);
  assert.deepEqual(slotsAfter("23:45"), []);
});

test("nextSlot advances one step and clamps at the last slot", () => {
  assert.equal(nextSlot("00:00"), "00:15");
  assert.equal(nextSlot("12:30"), "12:45");
  assert.equal(nextSlot("23:30"), "23:45");
  assert.equal(nextSlot("23:45"), "23:45");
});
