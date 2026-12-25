//
// tests/js/dashboard-battery-health.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Focused tests for the battery health dashboard widgets: per-inverter (serial) tiles, the
// degradation chart with and without a commissioning baseline, and the empty states.

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/dashboard-battery-health.js'), 'utf8');

function harness(views, { devices, visibleIds } = {}) {
  const elements = new Map();
  const configs = [];
  const paths = [];
  const state = { hidden: new Set() };
  const listeners = new Map();
  const theme = { label: '#111', grid: '#aaa', power: '#123', soc: '#456' };
  const hiddenFor = (id) => (visibleIds ? !visibleIds.includes(id) : state.hidden.has(id));
  // A minimal DOM node: textContent resets the children, container text is the concatenated child text.
  const fakeNode = () => ({
    children: null, own: '', title: '', className: '', hidden: true,
    setAttribute(k, v) { this[k] = v; },
    append(...nodes) { this.children = [...(this.children || []), ...nodes]; },
    replaceChildren(...nodes) { this.children = nodes; },
    get textContent() { return this.children ? this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join('') : this.own; },
    set textContent(value) { this.children = null; this.own = value; },
  });
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, fakeNode());
    return elements.get(id);
  };
  const document = {
    body: { dataset: { page: 'dashboard' } },
    documentElement: {},
    getElementById: element,
    createElement: fakeNode,
    querySelector: (selector) => {
      const id = /data-widget-id="([\w-]+)"/.exec(selector)[1];
      return { classList: { contains: () => hiddenFor(id) } };
    },
  };
  class FakeChart {
    constructor(_canvas, config) { configs.push(config); this.data = config.data; this.options = config.options; this.destroyed = false; this.updates = []; state.chart = this; }
    destroy() { this.destroyed = true; }
    resize() { }
    update(mode) { this.updates.push(mode); }
  }
  const list = devices || Object.keys(views).map((id) => ({ device_id: id, device_name: `Inv ${id}` }));
  const window = {
    addEventListener: (name, listener) => listeners.set(name, listener),
    RCTAdmin: {
      api: async (url) => {
        paths.push(url);
        if (url === 'energy/planning-devices') return list;
        const view = views[decodeURIComponent(/devices\/([^/]+)\//.exec(url)[1])];
        if (view instanceof Error) throw view;
        return view;
      },
      messageFrom: (error) => error.message,
    },
    RCTDashboardForecast: { chartLibrary: async () => FakeChart },
  };
  vm.runInNewContext(SOURCE, {
    document, window, AbortController, setInterval() { }, clearInterval() {}, encodeURIComponent, Date, Number, Math, Array, Object,
    getComputedStyle: () => ({
      getPropertyValue: (name) => ({
        '--bs-body-color': theme.label,
        '--rct-line': theme.grid, '--rct-plan-power': theme.power, '--rct-plan-soc': theme.soc
      })[name] || ''
    }),
  });
  const pump = async () => { for (let i = 0; i < 8; i++) await new Promise((resolve) => setImmediate(resolve)); };
  return { api: window.RCTDashboardBatteryHealth, element, configs, paths, state, pump, listeners, theme };
}

const point = (at, cycles, wh, percent) => ({
  measured_at: at, battery_cycles: cycles, current_usable_capacity_wh: wh, rated_usable_capacity_wh: 10368,
  remaining_capacity_percent: percent,
});

const VIEW_A = {
  inverter_serial: 'SN-A', battery_bms_sn: 'B1', battery_replaced: false,
  commissioning: { commissioned_at: '2021-05-01T00:00:00Z', source: 'logger_derived', determined_at: '2026-10-16T00:00:00Z' },
  baseline: {
    date: '2021-05-01T00:00:00Z', battery_cycles: 0, rated_usable_capacity_wh: 10368,
    current_usable_capacity_wh: 10368, remaining_capacity_percent: 100, source: 'logger_derived'
  },
  baseline_unavailable_reason: null,
  points: [point('2026-01-10T12:00:00Z', 100, 9000, 86.81), point('2026-10-16T12:00:00Z', 128, 8538.35, 82.35)],
};

test('tiles show the latest measurement per inverter and mark a derived commissioning date unverified', async () => {
  const h = harness({ a: VIEW_A });
  h.api.sync();
  await h.pump();
  assert.deepEqual(h.paths, ['energy/planning-devices', 'energy/devices/a/battery-calibration-history']);
  assert.match(h.element('battery-usable-kwh-value').textContent, /8[.,]54 kWh/);
  assert.match(h.element('battery-remaining-percent-value').textContent, /82[.,]4 %|82[.,]3 %/);
  assert.equal(h.element('battery-cycles-value').textContent, '128');
  assert.equal(h.element('battery-last-calibration-value').textContent, new Date('2026-10-16T12:00:00Z').toLocaleDateString());
  assert.equal(h.element('battery-commissioning-date-value').textContent, new Date('2021-05-01T00:00:00Z').toLocaleDateString());
  assert.equal(h.element('battery-commissioning-date-detail').textContent, 'derived, unverified');
  assert.equal(h.element('battery-usable-kwh-detail').textContent, 'SN-A');
});

test('the chart starts at the commissioning baseline and plots remaining percent over time', async () => {
  const h = harness({ a: VIEW_A });
  h.api.sync();
  await h.pump();
  const [config] = h.configs;
  const [series] = config.data.datasets;
  assert.equal(series.label, 'SN-A');
  assert.deepEqual(Array.from(series.data, (p) => [p.y, p.cycles]), [[100, 0], [86.81, 100], [82.35, 128]]);
  assert.equal(series.data[0].x, Date.parse('2021-05-01T00:00:00Z'));
  assert.equal(h.element('battery-degradation-state').textContent, '');
  const lines = config.options.plugins.tooltip.callbacks.label({ dataset: series, raw: series.data[2] });
  assert.deepEqual(Array.from(lines).slice(0, 2), ['SN-A', 'Cycles: 128']);
});

test('live theme change recolors an existing chart', async () => {
  const h = harness({ a: VIEW_A });
  await h.pump();
  h.theme.label = '#eee';
  h.theme.grid = '#333';
  h.theme.power = '#abc';
  h.listeners.get('rct-theme-change')();
  assert.equal(h.state.chart.options.plugins.legend.labels.color, '#eee');
  assert.equal(h.state.chart.options.scales.x.grid.color, '#333');
  assert.equal(h.state.chart.data.datasets[0].borderColor, '#abc');
  assert.deepEqual(h.state.chart.updates, ['none']);
});


test('all 32 inverter histories are included and one failed history remains an explicit unavailable row', async () => {
  const views = Object.fromEntries(Array.from({ length: 32 }, (_, index) => [`d${index}`, { ...VIEW_A, inverter_serial: `SN-${index}` }]));
  views.d4 = new Error('History unavailable');
  const h = harness(views);
  await h.pump();
  assert.equal(h.paths.filter((path) => path.includes('battery-calibration-history')).length, 32);
  assert.match(h.element('battery-usable-kwh-value').textContent, /Inv d31/);
  assert.match(h.element('battery-usable-kwh-value').textContent, /History unavailable/);
  assert.equal(h.configs[0].data.datasets.length, 31);
});

test('without a commissioning date the chart starts at the first measurement and says so', async () => {
  const view = { ...VIEW_A, commissioning: null, baseline: null, baseline_unavailable_reason: 'no_commissioning_date' };
  const h = harness({ a: view });
  h.api.sync();
  await h.pump();
  assert.equal(h.configs[0].data.datasets[0].data.length, 2);
  assert.match(h.element('battery-degradation-state').textContent, /no commissioning date/);
  assert.equal(h.element('battery-commissioning-date-value').textContent, 'Unknown');
});

// One tile row per inverter: [full-name tooltip, label, figure].
const rowsOf = (valueNode) => Array.from(valueNode.children, (row) => [row.title, row.children[0].textContent, row.children[2].textContent]);

test('each inverter is its own series, and its own tile row labelled with the display name', async () => {
  const other = { ...VIEW_A, inverter_serial: 'SN-B', points: [point('2026-10-01T12:00:00Z', 50, 9800, 94.52)] };
  const devices = [{ device_id: 'a', device_name: 'WR Haus' }, { device_id: 'b', device_name: 'b' }];
  const h = harness({ a: VIEW_A, b: other }, { devices });
  h.api.sync();
  await h.pump();
  assert.deepEqual(Array.from(h.configs[0].data.datasets, (d) => d.label), ['SN-A', 'SN-B']);
  // The display name is the short label (serial in the tooltip); without one the serial is the label.
  assert.deepEqual(rowsOf(h.element('battery-cycles-value')), [
    ['WR Haus (SN-A)', 'WR Haus:', '128'],
    ['SN-B', 'SN-B:', '50'],
  ]);
  assert.equal(h.element('battery-cycles-value').children.length, 2, 'never one joined line');
});

test('a single inverter and every empty state stay plain one-line text', async () => {
  const h = harness({ a: VIEW_A }, { devices: [{ device_id: 'a', device_name: 'WR Haus' }] });
  h.api.sync();
  await h.pump();
  assert.equal(h.element('battery-cycles-value').children, null);
  assert.equal(h.element('battery-cycles-value').textContent, '128');

  const two = harness({ a: { ...VIEW_A, points: [] }, b: { inverter_serial: null, points: [] } });
  two.api.sync();
  await two.pump();
  assert.deepEqual(rowsOf(two.element('battery-usable-kwh-value')).map((r) => r[2]), ['No data yet', 'Serial unknown']);
});

test('empty states: no inverter, unknown serial, and no recorded calibration', async () => {
  let h = harness({}, { devices: [] });
  h.api.sync();
  await h.pump();
  assert.equal(h.element('battery-usable-kwh-value').textContent, 'No data yet');
  assert.equal(h.element('battery-degradation-state').textContent, 'No inverter available');
  assert.equal(h.configs.length, 0);

  h = harness({ a: { inverter_serial: null, points: [], baseline: null, commissioning: null } });
  h.api.sync();
  await h.pump();
  assert.equal(h.element('battery-cycles-value').textContent, 'Serial unknown');
  assert.equal(h.element('battery-degradation-state').textContent, 'Inverter serial not known yet');

  h = harness({ a: { ...VIEW_A, points: [], baseline: null } });
  h.api.sync();
  await h.pump();
  assert.equal(h.element('battery-usable-kwh-value').textContent, 'No data yet');
  assert.equal(h.element('battery-degradation-state').textContent, 'No calibration recorded yet');
  assert.equal(h.configs.length, 0);
});

test('hidden widgets trigger no requests, and a tile-only dashboard draws no chart', async () => {
  let h = harness({ a: VIEW_A }, { visibleIds: [] });
  h.api.sync();
  await h.pump();
  assert.deepEqual(h.paths, []);

  h = harness({ a: VIEW_A }, { visibleIds: ['battery-cycles'] });
  h.api.sync();
  await h.pump();
  assert.equal(h.element('battery-cycles-value').textContent, '128');
  assert.equal(h.configs.length, 0); // only the tile is on the dashboard: no chart is drawn
});

// Battery Health hero: the latest recorded calibration point against the datasheet (100 %) capacity.
const healthOf = (h) => [h.element('battery-health-value').textContent, h.element('battery-health-detail').textContent];
const HEALTH_POINT = point('2026-10-16T12:00:00Z', 128, 9820, (9820 / 10368) * 100);

test('Battery Health shows the stored remaining percent with its kWh basis', async () => {
  const h = harness({ a: { ...VIEW_A, points: [HEALTH_POINT] } }, { visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  const [value, detail] = healthOf(h);
  assert.match(value, /^94[.,]7 %$/);
  assert.match(detail, /^9[.,]82 \/ 10[.,]37 kWh$/);
  // The display carries the stored percent; recomputing it from the Wh basis only checks consistency.
  assert.ok(Math.abs(HEALTH_POINT.remaining_capacity_percent - (9820 / 10368) * 100) < 1e-9);
  assert.equal(h.configs.length, 0, 'the hero alone draws no chart');
});

test('Battery Health keeps a measured value above 100 % instead of clamping it', async () => {
  const h = harness({ a: { ...VIEW_A, points: [point('2026-10-16T12:00:00Z', 3, 10492, 101.2)] } }, { visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  assert.match(healthOf(h)[0], /^101[.,]2 %$/);
});

test('Battery Health without a calibration point is n/a, never 100 %', async () => {
  for (const [source, detail] of [['verified', 'Awaiting battery calibration'], ['expert_override', 'Awaiting battery calibration'],
    [undefined, 'Awaiting battery calibration'], ['unavailable', 'Battery capacity unavailable']]) {
    const h = harness({ a: { ...VIEW_A, points: [], baseline: null } },
      { devices: [{ device_id: 'a', device_name: 'a', battery_capacity_source: source }], visibleIds: ['battery-health'] });
    h.api.sync();
    await h.pump();
    assert.deepEqual(healthOf(h), ['n/a', detail], String(source));
  }
  // A commissioning baseline is the 100 % reference of the chart, not a measurement for the hero.
  const h = harness({ a: { ...VIEW_A, points: [] } }, { visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  assert.doesNotMatch(healthOf(h).join(' '), /100/);
});

test('Battery Health lists each inverter on its own row without averaging', async () => {
  const other = { ...VIEW_A, inverter_serial: 'SN-B', points: [point('2026-10-01T12:00:00Z', 50, 8750, 91.2)] };
  const devices = [{ device_id: 'a', device_name: 'Steiner' }, { device_id: 'b', device_name: 'Garage' }];
  const h = harness({ a: { ...VIEW_A, points: [HEALTH_POINT] }, b: { ...other, points: [{ ...other.points[0], rated_usable_capacity_wh: 9600 }] } },
    { devices, visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  const rows = rowsOf(h.element('battery-health-value'));
  assert.equal(rows.length, 2);
  assert.deepEqual(rows.map((r) => r[1]), ['Steiner:', 'Garage:']);
  assert.match(rows[0][2], /^94[.,]7 %$/);
  assert.match(rows[1][2], /^91[.,]2 %$/);
  assert.match(rows[0][0], /^9[.,]82 \/ 10[.,]37 kWh$/);
  assert.match(rows[1][0], /^8[.,]75 \/ 9[.,]60 kWh$/);
});

test('Battery Health with an unknown serial or no inverter is an understandable n/a', async () => {
  let h = harness({ a: { inverter_serial: null, points: [], baseline: null, commissioning: null } }, { visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  assert.deepEqual(healthOf(h), ['n/a', 'Inverter serial not known yet']);
  h = harness({}, { devices: [], visibleIds: ['battery-health'] });
  h.api.sync();
  await h.pump();
  assert.deepEqual(healthOf(h), ['n/a', 'No inverter available']);
});

test('the Battery Health hero leaves the five tiles and the chart as they were', async () => {
  const h = harness({ a: VIEW_A });
  h.api.sync();
  await h.pump();
  assert.deepEqual(h.paths, ['energy/planning-devices', 'energy/devices/a/battery-calibration-history'], 'one shared load');
  assert.match(h.element('battery-usable-kwh-value').textContent, /8[.,]54 kWh/);
  assert.equal(h.element('battery-cycles-value').textContent, '128');
  assert.equal(h.configs.length, 1);
  assert.match(healthOf(h)[0], /^82[.,][34] %$/);
});
