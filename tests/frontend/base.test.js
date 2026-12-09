import assert from "node:assert/strict";
import test from "node:test";

import { installDom, settle } from "./helpers/dom.js";

const BASE_URL = new URL(
  "../../custom_components/marstek/frontend/src/charts/base.js",
  import.meta.url
);

let moduleSeq = 0;

/**
 * Load base.js as a fresh module instance.
 *
 * The loader caches its promise in module state, so each test needs its own
 * copy; the query string gives Node a distinct module without exposing a
 * test-only reset hook in production code.
 */
const freshBase = () => import(`${BASE_URL.href}?test=${++moduleSeq}`);

test("loadEcharts injects one script and caches a successful load", async () => {
  const dom = installDom();
  const { loadEcharts } = await freshBase();

  const first = loadEcharts();
  const second = loadEcharts();
  assert.equal(first, second);
  assert.equal(dom.scripts().length, 1);
  assert.match(dom.scripts()[0].src, /echarts\.min\.js$/);

  globalThis.window.echarts = { version: "test" };
  dom.scripts()[0].onload();

  assert.equal(await first, globalThis.window.echarts);
  assert.equal(await loadEcharts(), globalThis.window.echarts);
  assert.equal(dom.scripts().length, 1);
});

test("loadEcharts clears the cached rejection so the next call retries", async () => {
  const dom = installDom();
  const { loadEcharts } = await freshBase();

  const failed = loadEcharts();
  const deadScript = dom.scripts()[0];
  deadScript.onerror();
  await assert.rejects(failed, /echarts\.min\.js load failed/);
  assert.equal(deadScript.removed, true);
  assert.equal(dom.scripts().length, 0);

  const retry = loadEcharts();
  assert.notEqual(retry, failed);
  assert.equal(dom.scripts().length, 1);

  globalThis.window.echarts = { recovered: true };
  dom.scripts()[0].onload();
  assert.deepEqual(await retry, { recovered: true });
});

test("loadEcharts rejects when the bundle loads without its global", async () => {
  const dom = installDom();
  const { loadEcharts } = await freshBase();

  const attempt = loadEcharts();
  dom.scripts()[0].onload();
  await assert.rejects(attempt, /echarts global missing after load/);

  // A script that "loaded" but did not define the global must not poison the
  // cache either: the next render has to be able to inject a fresh bundle.
  const retry = loadEcharts();
  assert.equal(dom.scripts().length, 1);
  globalThis.window.echarts = { late: true };
  dom.scripts()[0].onload();
  assert.deepEqual(await retry, { late: true });
});

test("concurrent callers share one request and all see a failure", async () => {
  const dom = installDom();
  const { loadEcharts } = await freshBase();

  const a = loadEcharts();
  const b = loadEcharts();
  assert.equal(dom.scripts().filter((s) => !s.removed).length, 1);
  dom.scripts()[0].onerror();
  await assert.rejects(a);
  await assert.rejects(b);

  const retry = loadEcharts();
  assert.equal(dom.scripts().filter((s) => !s.removed).length, 1);
  globalThis.window.echarts = {};
  dom.scripts().find((s) => !s.removed).onload();
  await retry;
});

test("loadLitepicker injects CSS once and retries a failed script", async () => {
  const dom = installDom();
  const { loadLitepicker } = await freshBase();
  globalThis.fetch = async () => ({ ok: true, text: async () => ".mk-timelist{color:red}" });

  const failed = loadLitepicker(null);
  await settle();
  assert.equal(dom.styles().length, 1);

  dom.scripts()[0].onerror();
  await assert.rejects(failed, /litepicker\.js load failed/);
  await settle();

  const retry = loadLitepicker(null);
  assert.notEqual(retry, failed);
  assert.equal(dom.scripts().filter((s) => !s.removed).length, 1);

  globalThis.window.Litepicker = function Litepicker() {};
  dom.scripts().find((s) => !s.removed).onload();
  assert.equal(await retry, globalThis.window.Litepicker);
  assert.equal(dom.styles().length, 1);
});
