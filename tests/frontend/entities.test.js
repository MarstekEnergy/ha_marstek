import assert from "node:assert/strict";
import test from "node:test";

import {
  collectDevices,
  entityFor,
  keyForSlug,
  num,
  pvInputKey,
  unitOf,
  val,
} from "../../custom_components/marstek/frontend/src/entities.js";

const state = (entityId, value, attributes = {}) => ({
  entity_id: entityId,
  state: value,
  attributes,
});

test("keyForSlug resolves exact keys and device-prefixed slugs", () => {
  assert.equal(keyForSlug("battery_soc"), "battery_soc");
  assert.equal(keyForSlug("marstek_battery_soc"), "battery_soc");
  assert.equal(keyForSlug("phase_a_power"), "phase_a_power");
  assert.equal(keyForSlug("something_else"), null);
});

test("pvInputKey separates the four shared PV sensors", () => {
  assert.equal(pvInputKey("pv_input_1_power"), "pv1_power");
  assert.equal(pvInputKey("pv2_power"), "pv2_power");
  assert.equal(pvInputKey("solar_pv_input_3_power"), "pv3_power");
  assert.equal(pvInputKey("pv_total_power"), null);
  assert.equal(pvInputKey("pv_power"), null);
});

test("collectDevices falls back to state slugs without a registry", () => {
  const hass = {
    states: {
      "sensor.marstek_battery_soc": state("sensor.marstek_battery_soc", "55"),
      "number.marstek_max_charge_power": state("number.marstek_max_charge_power", "2500"),
      "sensor.unrelated": state("sensor.unrelated", "1"),
    },
  };

  const devices = collectDevices(hass);
  assert.equal(devices.length, 1);
  assert.ok(devices[0].states.battery_soc);
  assert.equal(devices[0].entityIds.max_charge_power, "number.marstek_max_charge_power");
  assert.equal(devices[0].states.unrelated, undefined);
});

test("collectDevices keeps sensors for display and controls for writes", () => {
  const hass = {
    entities: {
      "sensor.a": {
        entity_id: "sensor.a",
        platform: "marstek",
        device_id: "dev1",
        translation_key: "device_mode",
      },
      "select.a": {
        entity_id: "select.a",
        platform: "marstek",
        device_id: "dev1",
        translation_key: "device_mode",
      },
      "sensor.pv": {
        entity_id: "sensor.pv_input_2_power",
        platform: "marstek",
        device_id: "dev1",
        translation_key: "pv_power",
      },
    },
    states: {
      "sensor.a": state("sensor.a", "auto"),
      "select.a": state("select.a", "manual"),
      "sensor.pv_input_2_power": state("sensor.pv_input_2_power", "321"),
    },
    devices: { dev1: { name: "Venus E", model: "VenusE" } },
  };

  const [dev] = collectDevices(hass);
  assert.equal(dev.name, "Venus E");
  assert.equal(dev.states.device_mode.state, "auto");
  assert.equal(dev.entityIds.device_mode, "select.a");
  assert.equal(dev.states.pv2_power.state, "321");
});

test("collectDevices skips registry entries with no state", () => {
  const hass = {
    entities: {
      "sensor.gone": {
        entity_id: "sensor.gone",
        platform: "marstek",
        device_id: "dev1",
        translation_key: "battery_soc",
      },
    },
    states: {},
  };
  assert.deepEqual(collectDevices(hass), []);
});

test("num accepts finite states and rejects unknown/unavailable", () => {
  const d = {
    states: {
      battery_soc: state("sensor.soc", "55.5"),
      missing: state("sensor.x", "unknown"),
      unavailable: state("sensor.y", "unavailable"),
      text: state("sensor.z", "charging"),
    },
  };
  assert.equal(num(d, "battery_soc"), 55.5);
  assert.equal(num(d, "missing"), null);
  assert.equal(num(d, "unavailable"), null);
  assert.equal(num(d, "text"), null);
  assert.equal(num(d, "absent"), null);
});

test("val / entityFor / unitOf read the display side of a device", () => {
  const d = {
    states: { battery_soc: state("sensor.soc", "55") },
  };
  assert.equal(val(d, "battery_soc"), "55");
  assert.equal(val(d, "absent"), null);
  assert.equal(entityFor(d, "battery_soc"), "sensor.soc");
  assert.equal(entityFor(d, "absent"), "");
  assert.equal(unitOf("battery_soc"), "%");
  assert.equal(unitOf("absent"), "");
});
