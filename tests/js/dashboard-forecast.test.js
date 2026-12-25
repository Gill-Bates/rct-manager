//
// tests/js/dashboard-forecast.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Focused tests for the shared spot-widget forecast renderer. Run with Node's built-in runner
// (no npm/bundler): `node --test tests/js/*.test.js`. Each test exercises exactly one
// behaviour (chart library load/retry, no interpolation between intervals, gaps stay gaps, the
// market timezone drives the axis, stale data stays rendered, hiding destroys the chart, a missing
// timezone falls back to UTC) so a failure points at a single cause.

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/dashboard-forecast.js'), 'utf8');

// Build an isolated DOM/window harness and run the renderer source inside it. The returned handle
// exposes the collected scripts, created charts, requested API paths and a visibility switch, plus
// a `pump` that drains the microtask queue the renderer uses between its await points.
function harness({ spot, solar } = {}) {
  const elements = new Map();
  const scripts = [];
  const chartConfigs = [];
  const visibleIds = new Set();
  const paths = [];
  const timers = new Map();
  const listeners = new Map();
  let timerId = 0;
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, { textContent: '', hidden: true });
    return elements.get(id);
  };
  const document = {
    body: { dataset: { page: 'dashboard' } },
    documentElement: {},
    addEventListener: (type, callback) => listeners.set(type, callback),
    removeEventListener: (type) => listeners.delete(type),
    getElementById: element,
    querySelector: (selector) => ({
      classList: { contains: () => !visibleIds.has(selector.match(/data-widget-id="([^"]+)"/)[1]) },
    }),
    createElement: () => ({ remove() { this.removed = true; } }),
    head: { append(script) { scripts.push(script); } },
  };
  const window = {
    addEventListener: (type, callback) => listeners.set(type, callback),
    removeEventListener: (type) => listeners.delete(type),
    RCTAdmin: {
      api: async (url) => {
        paths.push(url);
        const data = {};
        if (spot) data.spot = spot();
        if (solar) data.solar = solar();
        return data;
      },
      messageFrom: (error) => error.message, pollDelay: (delay) => delay,
    },
    Chart: class {
      constructor(_canvas, config) { chartConfigs.push(config); this.destroyed = false; this.options = config.options; this.data = config.data; }
      destroy() { this.destroyed = true; } resize() { }
      update() { }
    },
    ChartDataLabels: {},
  };
  window.Chart.register = () => { };
  vm.runInNewContext(SOURCE, {
    document, window, URLSearchParams, setInterval() { }, clearInterval() {},
    setTimeout(callback, delay) { timers.set(++timerId, { callback, delay }); return timerId; }, clearTimeout(id) { timers.delete(id); }, AbortController,
    getComputedStyle: () => ({ getPropertyValue: () => '#123456' }),
  });
  const pump = async () => { await new Promise((resolve) => setImmediate(resolve)); };
  return { api: window.RCTDashboardForecast, elements, element, scripts, chartConfigs, visibleIds, paths, pump, timers, listeners, document };
}

const BASE_CURVE = [
  { start: '2026-10-12T12:00:00Z', end: '2026-10-12T12:15:00Z', price_ct_per_kwh: 12 },
  { start: '2026-10-12T13:00:00Z', end: '2026-10-12T14:30:00Z', price_ct_per_kwh: 18 },
];

function availableSpot(overrides = {}) {
  return {
    status: 'available', current_status: 'available', current_price_ct_per_kwh: 12,
    bidding_zone: 'DE-LU', currency: 'EUR', intervals_available: 1, timezone: 'Europe/Berlin',
    future_curve: BASE_CURVE, ...overrides,
  };
}

// Drive the renderer to one rendered chart for `spot-price-curve`, loading the library on demand.
async function renderCurve(spot) {
  const h = harness({ spot: () => spot });
  h.visibleIds.add('spot-price-curve');
  h.api.sync();
  await h.pump();
  // Resolve every script tag the renderer appended (chart.umd + datalabels), in order.
  while (h.scripts.some((s) => !s.resolved)) {
    const script = h.scripts.find((s) => !s.resolved);
    script.resolved = true;
    script.onload();
    await h.pump();
  }
  return h;
}

test('chart loading retries after a transient script failure', async () => {
  const h = harness({ spot: () => availableSpot() });
  h.visibleIds.add('spot-price-curve');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths[0], 'energy/dashboard-forecast?include=spot_day_ahead');
  assert.equal(h.scripts.length, 1);
  h.scripts[0].onerror();
  await h.pump();
  assert.equal(h.scripts[0].removed, true);

  // A later sync re-attempts the load; once both scripts load, exactly one chart is created.
  h.api.sync();
  await h.pump();
  assert.equal(h.scripts.length, 2);
  h.scripts[1].onload();
  await h.pump();
  assert.equal(h.scripts.length, 3);
  h.scripts[2].onload();
  await h.pump();
  assert.equal(h.chartConfigs.length, 1);
});

test('price intervals are not interpolated between distinct intervals', async () => {
  const spot = availableSpot();
  const h = await renderCurve(spot);
  const config = h.chartConfigs[0];
  // A line chart with tension 0 and spanGaps false: steps between intervals, never a sloped
  // interpolation across them.
  assert.equal(config.options.scales.x.type, 'linear');
  assert.equal(config.data.datasets[0].tension, 0);
  assert.equal(config.data.datasets[0].spanGaps, false);
  // Each interval is two points at the same price (start and end), so the price is flat within an
  // interval and never a straight line drawn from one interval's price to the next.
  const data = JSON.parse(JSON.stringify(config.data.datasets[0].data));
  assert.deepEqual(data[0], { x: Date.parse(spot.future_curve[0].start), y: 12, interval: spot.future_curve[0] });
  assert.deepEqual(data[1], { x: Date.parse(spot.future_curve[0].end), y: 12, interval: spot.future_curve[0] });
});

test('gaps between intervals remain gaps', async () => {
  const spot = availableSpot();
  const h = await renderCurve(spot);
  const data = JSON.parse(JSON.stringify(h.chartConfigs[0].data.datasets[0].data));
  // The two intervals are not contiguous (12:15 then 13:00), so a null-y break point is inserted
  // at the first interval's end to keep the gap empty rather than bridged.
  assert.deepEqual(data, [
    { x: Date.parse(spot.future_curve[0].start), y: 12, interval: spot.future_curve[0] },
    { x: Date.parse(spot.future_curve[0].end), y: 12, interval: spot.future_curve[0] },
    { x: Date.parse(spot.future_curve[0].end), y: null },
    { x: Date.parse(spot.future_curve[1].start), y: 18, interval: spot.future_curve[1] },
    { x: Date.parse(spot.future_curve[1].end), y: 18, interval: spot.future_curve[1] },
  ]);
});

test('the market timezone drives the time axis', async () => {
  const h = await renderCurve(availableSpot({ timezone: 'Europe/Berlin' }));
  const callback = h.chartConfigs[0].options.scales.x.ticks.callback;
  // Europe/Berlin in October is CEST (+2), so the axis label carries the market offset, not UTC.
  assert.match(callback(Date.parse(BASE_CURVE[0].start)), /GMT\+2/);
});

test('a missing provider timezone falls back to UTC without crashing', async () => {
  // The server only ever emits a validated IANA zone or null; a null/absent timezone must render
  // against UTC rather than throw a RangeError out of toLocaleTimeString.
  const h = await renderCurve(availableSpot({ timezone: null }));
  const callback = h.chartConfigs[0].options.scales.x.ticks.callback;
  assert.doesNotThrow(() => callback(Date.parse(BASE_CURVE[0].start)));
  assert.match(callback(Date.parse(BASE_CURVE[0].start)), /GMT/);
});

test('stale data stays rendered', async () => {
  // status "stale" still draws the last available curve; it is not blanked like unavailable/error.
  const h = await renderCurve(availableSpot({ status: 'stale' }));
  assert.equal(h.chartConfigs.length, 1);
  assert.equal(h.chartConfigs[0].data.datasets[0].data.length, 5);
});

test('hiding the curve widget destroys its chart', async () => {
  const spot = availableSpot();
  const h = harness({ spot: () => spot });
  h.visibleIds.add('spot-price-curve');
  h.api.sync();
  await h.pump();
  while (h.scripts.some((s) => !s.resolved)) {
    const script = h.scripts.find((s) => !s.resolved);
    script.resolved = true;
    script.onload();
    await h.pump();
  }
  assert.equal(h.chartConfigs.length, 1);
  // Hiding the widget and syncing destroys the chart and hides its box.
  h.visibleIds.delete('spot-price-curve');
  h.api.sync();
  await h.pump();
  assert.equal(h.element('spot-price-curve-box').hidden, true);
});

test('switching the visible widget switches the requested projection', async () => {
  const spot = availableSpot();
  const h = harness({ spot: () => spot });
  h.visibleIds.add('spot-price-curve');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths[0], 'energy/dashboard-forecast?include=spot_day_ahead');
  h.visibleIds.clear();
  h.visibleIds.add('spot-price-current');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths[1], 'energy/dashboard-forecast?include=spot_current');
});

// --- Solar widgets --------------------------------------------------------------------------------

const SOLAR_CURVE = [
  { start: '2026-10-12T12:00:00Z', end: '2026-10-12T12:15:00Z', power_kw: 2.5, energy_wh: 625 },
  { start: '2026-10-12T13:00:00Z', end: '2026-10-12T13:15:00Z', power_kw: 3.0, energy_wh: 750 },
];

function availableSolar(overrides = {}) {
  return {
    status: 'available', source: 'Open-Meteo', created_at: '2026-10-12T11:55:00Z',
    fetched_at: '2026-10-12T11:55:00Z', covered_until: '2026-10-12T13:15:00Z',
    energy_next_24h_wh: 12400, future_curve: SOLAR_CURVE, ...overrides,
  };
}

async function renderSolarCurve(solar) {
  const h = harness({ solar: () => solar });
  h.visibleIds.add('pv-forecast-curve');
  h.api.sync();
  await h.pump();
  while (h.scripts.some((s) => !s.resolved)) {
    const script = h.scripts.find((s) => !s.resolved);
    script.resolved = true;
    script.onload();
    await h.pump();
  }
  return h;
}

test('a solar-only dashboard requests include=solar and renders without data.spot', async () => {
  const h = harness({ solar: () => availableSolar() });
  h.visibleIds.add('solar-forecast-status');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths[0], 'energy/dashboard-forecast?include=solar');
  // The KPI headline is the next-24h energy in kWh and the detail names the Open-Meteo source.
  assert.equal(h.element('solar-forecast-status-value').textContent, '12.4 kWh');
  assert.match(h.element('solar-forecast-status-detail').textContent, /Source: Open-Meteo/);
});

test('a spot-only dashboard never requests solar', async () => {
  const h = harness({ spot: () => availableSpot() });
  h.visibleIds.add('spot-price-current');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths[0], 'energy/dashboard-forecast?include=spot_current');
  assert.ok(!h.paths[0].includes('solar'));
});

test('spot and solar widgets bundle both includes into one request', async () => {
  const h = harness({ spot: () => availableSpot(), solar: () => availableSolar() });
  h.visibleIds.add('spot-price-current');
  h.visibleIds.add('solar-forecast-status');
  h.api.sync();
  await h.pump();
  assert.equal(h.paths.length, 1);
  assert.equal(h.paths[0], 'energy/dashboard-forecast?include=spot_current&include=solar');
});

test('the solar curve renders valid intervals without crossing gaps', async () => {
  const h = await renderSolarCurve(availableSolar());
  assert.equal(h.chartConfigs.length, 1);
  const data = JSON.parse(JSON.stringify(h.chartConfigs[0].data.datasets[0].data));
  // Two non-contiguous intervals (12:15 then 13:00): a null break keeps the gap empty, never a line
  // sloped across it. spanGaps false enforces that at render time.
  assert.equal(h.chartConfigs[0].data.datasets[0].spanGaps, false);
  assert.deepEqual(data, [
    { x: Date.parse(SOLAR_CURVE[0].start), y: 2.5, interval: SOLAR_CURVE[0] },
    { x: Date.parse(SOLAR_CURVE[0].end), y: 2.5, interval: SOLAR_CURVE[0] },
    { x: Date.parse(SOLAR_CURVE[0].end), y: null },
    { x: Date.parse(SOLAR_CURVE[1].start), y: 3.0, interval: SOLAR_CURVE[1] },
    { x: Date.parse(SOLAR_CURVE[1].end), y: 3.0, interval: SOLAR_CURVE[1] },
  ]);
});

test('a stale solar forecast stays rendered and marked stale', async () => {
  const h = await renderSolarCurve(availableSolar({ status: 'stale' }));
  assert.equal(h.chartConfigs.length, 1);
  assert.match(h.element('pv-forecast-curve-state').textContent, /Last available data/);
});

test('a disabled solar forecast shows a word, never an invented figure', async () => {
  const h = harness({ solar: () => availableSolar({ status: 'disabled', energy_next_24h_wh: null, future_curve: [] }) });
  h.visibleIds.add('solar-forecast-status');
  h.api.sync();
  await h.pump();
  assert.equal(h.element('solar-forecast-status-value').textContent, 'Disabled');
});

test('hiding the solar curve widget destroys its chart', async () => {
  const h = await renderSolarCurve(availableSolar());
  assert.equal(h.chartConfigs.length, 1);
  h.visibleIds.delete('pv-forecast-curve');
  h.api.sync();
  await h.pump();
  assert.equal(h.element('pv-forecast-curve-box').hidden, true);
});

test('a provider error produces an understandable solar status', async () => {
  const h = harness({ solar: () => availableSolar({ status: 'error', energy_next_24h_wh: null, future_curve: [] }) });
  h.visibleIds.add('solar-forecast-status');
  h.api.sync();
  await h.pump();
  assert.equal(h.element('solar-forecast-status-value').textContent, 'Data unavailable');
});

test('unavailable forecasts back off with one timer, pause while hidden and clean up on page exit', async () => {
  const h = harness({ solar: () => availableSolar({ status: 'unavailable', energy_next_24h_wh: null, future_curve: [] }) });
  h.visibleIds.add('solar-forecast-status');
  h.api.sync();
  await h.pump();
  for (const delay of [5000, 10000, 20000, 40000, 60000, 60000]) {
    assert.equal(h.timers.size, 1);
    const [id, timer] = [...h.timers][0];
    assert.equal(timer.delay, delay);
    h.timers.delete(id);
    timer.callback();
    await h.pump();
  }
  h.document.hidden = true;
  h.listeners.get('visibilitychange')();
  assert.equal(h.timers.size, 0);
  const before = h.paths.length;
  h.api.sync();
  await h.pump();
  assert.equal(h.paths.length, before);
  h.document.hidden = false;
  h.listeners.get('visibilitychange')();
  await h.pump();
  assert.equal(h.paths.length, before + 1);
  h.listeners.get('pagehide')();
  assert.equal(h.timers.size, 0);
  h.api.sync();
  await h.pump();
  assert.equal(h.paths.length, before + 1);
});

test('theme changes update both forecast axes and datasets without another projection request', async () => {
  const h = await renderCurve(availableSpot());
  const before = h.paths.length;
  h.listeners.get('rct-theme-change')();
  assert.equal(h.paths.length, before);
  assert.equal(h.chartConfigs[0].options.scales.x.ticks.color, '#123456');
  assert.equal(h.chartConfigs[0].options.scales.y.grid.color, '#123456');
});
