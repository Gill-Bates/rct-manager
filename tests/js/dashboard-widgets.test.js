//
// tests/js/dashboard-widgets.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Catalog guards for the dashboard widget registry. Run with Node's built-in runner:
// `node --test tests/js/*.test.js`. Layout behavior is exercised from the shipped dashboard.js source.

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const { registry } = require('../../app/admin/static/js/dashboard-widgets.js');
const DASHBOARD_SOURCE = fs.readFileSync(
  path.join(__dirname, '../../app/admin/static/js/dashboard.js'),
  'utf8',
);

// --- Fixtures -------------------------------------------------------------------------------------

// The former hand-written literal from dashboard.js (lines 21-31), inlined verbatim as the baseline.
const LITERAL_DEFAULT_LAYOUT = [
  { id: 'pv-power', x: 0, y: 0, w: 2, h: 2, visible: true, label: 'PV power' },
  { id: 'grid-power', x: 2, y: 0, w: 2, h: 2, visible: true, label: 'Grid power' },
  { id: 'house-power', x: 4, y: 0, w: 2, h: 2, visible: true, label: 'House consumption' },
  { id: 'battery-soc', x: 6, y: 0, w: 2, h: 2, visible: true, label: 'Battery level' },
  { id: 'tsdb-status', x: 8, y: 0, w: 2, h: 2, visible: true, label: 'TSDB export' },
  { id: 'metric-count', x: 10, y: 0, w: 2, h: 2, visible: true, label: 'Exposed metrics' },
  { id: 'devices', x: 0, y: 2, w: 12, h: 8, visible: true, label: 'Inverter overview' },
  { id: 'device-count', x: 0, y: 0, w: 2, h: 2, visible: false, label: 'Inverters' },
  { id: 'connected-count', x: 2, y: 0, w: 2, h: 2, visible: false, label: 'Connected' },
  { id: 'days-to-calibration', x: 4, y: 0, w: 2, h: 2, visible: false, label: 'Days to calibration' },
];

const EXPECTED_ID_ORDER = [
  'pv-power', 'grid-power', 'house-power', 'battery-soc', 'tsdb-status',
  'metric-count', 'devices', 'device-count', 'connected-count', 'days-to-calibration',
  'spot-price-current', 'spot-market-status', 'spot-price-curve',
  'solar-forecast-status', 'pv-forecast-curve', 'charging-schedule',
  'battery-usable-kwh', 'battery-remaining-percent', 'battery-cycles', 'battery-last-calibration',
  'battery-commissioning-date', 'battery-degradation', 'battery-health',
];

// --- Production layout helpers -------------------------------------------------------------------

function productionLayoutHelpers() {
  const start = DASHBOARD_SOURCE.indexOf('  const { registry } = window.RCTDashboardRegistry;');
  const end = DASHBOARD_SOURCE.indexOf('  // Two passes:', start);
  assert.ok(start >= 0 && end > start, 'dashboard layout helper block must remain discoverable');

  const source = `${DASHBOARD_SOURCE.slice(start, end)}
globalThis.__layoutHelpers = { DEFAULT_LAYOUT, defaultEntry, MAX_Y, mergeWithDefault, separateOverlaps };`;
  const context = { window: { RCTDashboardRegistry: { registry } } };
  vm.runInNewContext(source, context);
  return context.__layoutHelpers;
}

const { DEFAULT_LAYOUT, defaultEntry, MAX_Y, mergeWithDefault, separateOverlaps } = productionLayoutHelpers();
const plain = (value) => JSON.parse(JSON.stringify(value));

// --- Tests ----------------------------------------------------------------------------------------

test('production DEFAULT_LAYOUT deep-equals the former literal seven-key array', () => {
  assert.deepStrictEqual(plain(DEFAULT_LAYOUT.slice(0, 10)), LITERAL_DEFAULT_LAYOUT);
});

test('registry array order deep-equals today\'s DEFAULT_LAYOUT id order (ordering contract)', () => {
  assert.deepStrictEqual(registry.map((def) => def.id), EXPECTED_ID_ORDER);
});

test('registry ids set-equal widget_ids.json and are unique', () => {
  const jsonPath = path.join(__dirname, '..', '..', 'app', 'admin', 'widget_ids.json');
  const jsonIds = JSON.parse(fs.readFileSync(jsonPath, 'utf8'));
  const registryIds = registry.map((def) => def.id);

  assert.equal(registryIds.length, new Set(registryIds).size, 'registry ids must be unique');
  assert.equal(jsonIds.length, new Set(jsonIds).size, 'widget_ids.json ids must be unique');
  assert.deepStrictEqual(new Set(registryIds), new Set(jsonIds));
});

test('production merge preserves valid stored values and hides newly introduced widgets', () => {
  const stored = {
    version: 1,
    widgets: [
      { id: 'pv-power', x: 4, y: 0, w: 2, h: 2, visible: true },
      { id: 'devices', x: 0, y: 2, w: 12, h: 10, visible: true },
      { id: 'metric-count', x: 10, y: 0, w: 2, h: 2, visible: false },
    ],
  };

  const result = plain(mergeWithDefault(stored));
  assert.equal(result.find((entry) => entry.id === 'pv-power').x, 4);
  assert.equal(result.find((entry) => entry.id === 'devices').h, 10);
  assert.equal(result.find((entry) => entry.id === 'metric-count').visible, false);
  assert.ok(result.slice(10).every((entry) => entry.visible === false));
});

test('two overlapping widgets at the bottom edge resolve to the default layout, not an infinite loop', () => {
  // Regression (JS-03 / dashboard-layout P2): a saved layout with two visible, overlapping widgets
  // pinned at y = MAX_Y cannot be pushed further down. The resolver must report this as
  // unresolvable (no forward progress / past MAX_Y) and the merge must fall back to the known-good
  // default rather than spinning the while loop forever.
  const stored = {
    version: 1,
    widgets: [
      { id: 'pv-power', x: 0, y: MAX_Y, w: 2, h: 2, visible: true },
      { id: 'grid-power', x: 1, y: MAX_Y, w: 2, h: 2, visible: true }, // overlaps pv-power at the bottom edge
    ],
  };

  // separateOverlaps alone reports the unresolvable case as null (no infinite loop, forward progress enforced).
  const unresolvable = separateOverlaps([
    { id: 'a', x: 0, y: MAX_Y, w: 2, h: 2, visible: true },
    { id: 'b', x: 1, y: MAX_Y, w: 2, h: 2, visible: true },
  ]);
  assert.equal(unresolvable, null);

  // The merge terminates and yields the factory default (which has no overlaps at the bottom edge).
  const result = mergeWithDefault(stored);
  const expectedDefault = DEFAULT_LAYOUT.map(defaultEntry);
  assert.deepStrictEqual(plain(result), plain(expectedDefault));
  // No widget sits at or past the vertical bound in the fallback.
  assert.ok(result.every((entry) => entry.y + entry.h <= MAX_Y));
});

test('three bottom-edge widgets (y=999, h=1) resolve to the default layout without looping', () => {
  // Regression for the reviewer's exact repro: three visible 1x1 widgets at y = MAX_Y - 1 all fit
  // the per-widget bound (y + h = MAX_Y), but the second resolves to y = MAX_Y and the third can no
  // longer be pushed below it (nextY = MAX_Y + 1 > MAX_Y). The resolver must report this rather than
  // spinning, and the merge must fall back to the known-good default.
  const stored = {
    version: 1,
    widgets: [
      { id: 'pv-power', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
      { id: 'grid-power', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
      { id: 'house-power', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
    ],
  };

  const unresolvable = separateOverlaps([
    { id: 'a', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
    { id: 'b', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
    { id: 'c', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
  ]);
  assert.equal(unresolvable, null);

  const result = mergeWithDefault(stored);
  assert.deepStrictEqual(plain(result), plain(DEFAULT_LAYOUT.map(defaultEntry)));
  assert.ok(result.every((entry) => entry.y + entry.h <= MAX_Y));
});


test('moving the second bottom-edge widget must keep its whole height within the server bound', () => {
  assert.equal(separateOverlaps([
    { id: 'a', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
    { id: 'b', x: 0, y: MAX_Y - 1, w: 1, h: 1, visible: true },
  ]), null);
});

test('a single bottom-pinned widget that overflows the bound (y=MAX_Y, h=2) falls back to default', () => {
  // The y+h<=MAX_Y guard in mergeWithDefault: a lone, non-overlapping widget at the bound would
  // otherwise pass separateOverlaps unchanged and cross MAX_Y. It must be rejected as invalid and
  // replaced by its default entry.
  const stored = {
    version: 1,
    widgets: [{ id: 'pv-power', x: 0, y: MAX_Y, w: 2, h: 2, visible: true }],
  };

  const result = mergeWithDefault(stored);
  const pv = result.find((entry) => entry.id === 'pv-power');
  const pvDefault = DEFAULT_LAYOUT.find((def) => def.id === 'pv-power');
  assert.deepStrictEqual(plain(pv), plain(defaultEntry(pvDefault)));
  assert.ok(result.every((entry) => entry.y + entry.h <= MAX_Y));
});

test('battery widgets start directly below the inverter overview, not in a far-off row', () => {
  // With float:true nothing compacts upwards, so a default y far below the factory block leaves a
  // visible gap above an opt-in widget whenever the older opt-in widgets are hidden.
  const devices = DEFAULT_LAYOUT.find((entry) => entry.id === 'devices');
  const factoryBottom = devices.y + devices.h;
  const battery = DEFAULT_LAYOUT.filter((entry) => entry.id.startsWith('battery-') && entry.id !== 'battery-soc');
  assert.equal(battery.length, 7);
  for (const entry of battery) {
    // The chart sits a few rows lower so tiles that grow with content (one row per inverter) do not collide with it.
    const slack = entry.id === 'battery-degradation' ? 4 : 2;
    assert.ok(entry.y >= factoryBottom && entry.y <= factoryBottom + slack, `${entry.id} at y=${entry.y}`);
  }
});

test('the Add widget list keeps focus on the equivalent button after a rebuild', () => {
  const start = DASHBOARD_SOURCE.indexOf('  function renderAddWidgetList() {');
  const end = DASHBOARD_SOURCE.indexOf('  function resetLayout()', start);
  assert.ok(start >= 0 && end > start, 'renderAddWidgetList must remain discoverable');

  const makeEl = (tag) => ({
    tag, dataset: {}, children: [], attrs: {}, listeners: {}, className: '', textContent: '',
    setAttribute(k, v) { this.attrs[k] = v; },
    focus() { doc.activeElement = this; },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    contains(node) { return this.children.some((c) => c === node || c.contains?.(node)); },
    querySelector(selector) {
      const id = /data-widget-id="([\w-]+)"/.exec(selector)[1];
      const found = [];
      const walk = (n) => { if (n.tag === 'button' && n.dataset.widgetId === id) found.push(n); n.children?.forEach(walk); };
      walk(this);
      return found[0] || null;
    },
  });
  const list = makeEl('ul');
  const doc = { activeElement: { tag: 'body', dataset: {} }, createElement: makeEl };
  const states = new Map(registry.map((def) => [def.id, { visible: def.defaultVisible }]));
  const source = `${DASHBOARD_SOURCE.slice(DASHBOARD_SOURCE.indexOf('  const { registry } = window.RCTDashboardRegistry;'),
    DASHBOARD_SOURCE.indexOf('  const defaultEntry'))}
  const $ = () => list; const widgetState = states;
  function toggleWidgetVisibility(id, visible) { states.set(id, { visible }); renderAddWidgetList(); }
${DASHBOARD_SOURCE.slice(start, end)}
globalThis.__api = { renderAddWidgetList };`;
  const context = { window: { RCTDashboardRegistry: { registry } }, document: doc, list, states };
  context.globalThis = context;
  vm.runInNewContext(source, context);
  context.__api.renderAddWidgetList();

  const buttonFor = (id) => list.querySelector(`button[data-widget-id="${id}"]`);
  const before = buttonFor('battery-cycles');
  assert.equal(before.textContent, 'Add');
  // Focus on the button, click it: the list is rebuilt and the old button is gone.
  doc.activeElement = before;
  before.listeners.click();
  const after = buttonFor('battery-cycles');
  assert.notEqual(after, before);
  assert.equal(after.textContent, 'Remove');
  assert.equal(doc.activeElement, after, 'focus moves to the re-rendered button of the same widget');
});

// --- Auto-placement when adding a hidden widget --------------------------------------------------

// A faithful stand-in for the vendored GridStack 14.0.0 engine, limited to what
// toggleWidgetVisibility touches. autoPosition mirrors the engine's findEmptyPosition: scan cells
// row by row, left to right, and take the first where the w x h box hits no placed node (12 cols).
function fakeGrid() {
  const COLUMNS = 12;
  const nodes = new Map(); // el -> { x, y, w, h }
  const intercepts = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
  const firstFree = (w, h) => {
    for (let r = 0; ; r += 1) {
      const x = r % COLUMNS;
      const y = Math.floor(r / COLUMNS);
      if (x + w > COLUMNS) continue;
      const box = { x, y, w, h };
      if (![...nodes.values()].some((n) => intercepts(box, n))) return { x, y };
    }
  };
  return {
    nodes,
    batchUpdate() {},
    makeWidget(el, opts) {
      const pos = opts.autoPosition ? firstFree(opts.w, opts.h) : { x: opts.x, y: opts.y };
      const node = { x: pos.x, y: pos.y, w: opts.w, h: opts.h };
      el.gridstackNode = node;
      nodes.set(el, node);
      return el;
    },
    removeWidget(el) {
      nodes.delete(el);
      el.gridstackNode = null;
    },
    update() {},
  };
}

// Run the shipped toggleWidgetVisibility against the fake grid. `visibleIds` are the widgets already
// shown (and thus occupying cells) before the toggle; they are placed in the grid and marked as
// genuine positions, exactly as applyLayout would seed them from a saved layout.
function toggleHarness(visibleIds) {
  const start = DASHBOARD_SOURCE.indexOf('  function toggleWidgetVisibility(id, visible) {');
  const end = DASHBOARD_SOURCE.indexOf('  function renderAddWidgetList() {', start);
  assert.ok(start >= 0 && end > start, 'toggleWidgetVisibility must remain discoverable');

  const elements = new Map(registry.map((def) => [def.id, { dataset: { widgetId: def.id }, classList: { add() {}, remove() {} } }]));
  const grid = fakeGrid();
  const widgetState = new Map();
  const placedIds = new Set();
  const defFor = (id) => registry.find((def) => def.id === id);
  for (const def of registry) {
    const visible = visibleIds.includes(def.id);
    widgetState.set(def.id, { id: def.id, x: def.defaultX, y: def.defaultY, w: def.defaultSize.w, h: def.defaultSize.h, visible });
    if (visible) {
      placedIds.add(def.id);
      grid.makeWidget(elements.get(def.id), { x: def.defaultX, y: def.defaultY, w: def.defaultSize.w, h: def.defaultSize.h });
    }
  }

  const header = `
  const DEFAULT_LAYOUT = ${JSON.stringify([...widgetState.values()])};
  const grid = __grid, widgetState = __widgetState, placedIds = __placedIds;
  const widgetElement = (id) => __elements.get(id);
  const scheduleFit = () => {};
  const renderAddWidgetList = () => {};
`;
  const source = `${header}
${DASHBOARD_SOURCE.slice(start, end)}
globalThis.__toggle = toggleWidgetVisibility;`;
  const context = {
    window: {}, __grid: grid, __widgetState: widgetState, __placedIds: placedIds, __elements: elements,
  };
  context.globalThis = context;
  vm.runInNewContext(source, context);
  return { toggle: context.__toggle, grid, widgetState, placedIds, defFor };
}

// The six factory KPI tiles (y=0) plus the full-width inverter overview (y=2, h=8) occupy rows 0-9.
const FACTORY_VISIBLE = ['pv-power', 'grid-power', 'house-power', 'battery-soc', 'tsdb-status', 'metric-count', 'devices'];

test('adding a hidden w=6/h=4 widget lands in the first free area, not its registry defaultY', () => {
  // Requirements 1 and 2: battery-degradation ships defaultY:13, but with the factory block
  // occupying rows 0-9 the earliest free 6x4 cell is (0,10) - directly below the inverter overview.
  const h = toggleHarness(FACTORY_VISIBLE);
  assert.equal(h.defFor('battery-degradation').defaultY, 13, 'registry default is still the far-off row');

  h.toggle('battery-degradation', true);

  const node = [...h.grid.nodes.values()].find((n) => n.w === 6 && n.h === 4);
  assert.deepEqual({ x: node.x, y: node.y }, { x: 0, y: 10 }, 'placed in the first free 6x4 cell');
  assert.notEqual(node.y, 13, 'does not stay on the registry defaultY while rows above are free');
});

test('the auto-placed position is written back into widgetState so Done persists it', () => {
  // Requirement 5: after auto-placement the actually-chosen x/y must be the saved state, not the
  // stale factory placeholder (0,13).
  const h = toggleHarness(FACTORY_VISIBLE);
  h.toggle('battery-degradation', true);

  const state = h.widgetState.get('battery-degradation');
  assert.deepEqual({ x: state.x, y: state.y, visible: state.visible }, { x: 0, y: 10, visible: true });
});

test('remove then re-add of a placed widget reuses its position, no auto-placement', () => {
  // Requirement 4: a widget with a genuine user position keeps it across remove -> add; the
  // reused cell is NOT recomputed from the current free space.
  const h = toggleHarness([...FACTORY_VISIBLE, 'spot-price-curve']);
  // Give spot-price-curve a user position that is NOT where auto-placement would put it.
  h.widgetState.set('spot-price-curve', { id: 'spot-price-curve', x: 6, y: 20, w: 6, h: 4, visible: true });

  h.toggle('spot-price-curve', false);
  assert.equal(h.widgetState.get('spot-price-curve').visible, false);
  assert.ok(h.placedIds.has('spot-price-curve'), 'a removed widget keeps its genuine-position flag');

  h.toggle('spot-price-curve', true);
  const state = h.widgetState.get('spot-price-curve');
  assert.deepEqual({ x: state.x, y: state.y }, { x: 6, y: 20 }, 'saved user position is reused verbatim');
  const node = [...h.grid.nodes.values()].find((n) => n.w === 6 && n.h === 4 && n.y === 20);
  assert.ok(node, 'the widget is re-added at its saved cell');
});

test('a hidden placed widget retains its position through stored layout merge', () => {
  const stored = { version: 1, widgets: [{ id: 'spot-price-curve', x: 6, y: 20, w: 6, h: 4, visible: false, placed: true }] };
  const entry = mergeWithDefault(stored).find((widget) => widget.id === 'spot-price-curve');
  assert.equal(entry.placed, true);
  assert.deepEqual({ x: entry.x, y: entry.y }, { x: 6, y: 20 });
});

test('a second never-placed widget stacks below the first auto-placed one', () => {
  // The first free cell is recomputed after each add, so two opt-in charts do not collide.
  const h = toggleHarness(FACTORY_VISIBLE);
  h.toggle('battery-degradation', true); // -> (0,10)
  h.toggle('pv-forecast-curve', true);   // 6x4; (0,10) is now taken, next free 6-wide cell is (6,10)

  const first = h.widgetState.get('battery-degradation');
  const second = h.widgetState.get('pv-forecast-curve');
  assert.deepEqual({ x: first.x, y: first.y }, { x: 0, y: 10 });
  assert.deepEqual({ x: second.x, y: second.y }, { x: 6, y: 10 });
});

test('Battery Health is opt-in, can be added and removed, and keeps its place across a stored layout', () => {
  assert.equal(registry.find((entry) => entry.id === 'battery-health').defaultVisible, false);
  assert.equal(DEFAULT_LAYOUT.find((entry) => entry.id === 'battery-health').visible, false);
  const h = toggleHarness(FACTORY_VISIBLE);
  h.toggle('battery-health', true);
  const added = h.widgetState.get('battery-health');
  assert.equal(added.visible, true);
  assert.ok([...h.grid.nodes.values()].some((n) => n.x === added.x && n.y === added.y && n.w === 2 && n.h === 2));
  h.toggle('battery-health', false);
  assert.equal(h.widgetState.get('battery-health').visible, false);
  // What Done saves is what a reload restores.
  const stored = { version: 1, widgets: [{ ...added, visible: true, placed: true }] };
  const restored = mergeWithDefault(stored).find((entry) => entry.id === 'battery-health');
  assert.deepEqual({ x: restored.x, y: restored.y, visible: restored.visible }, { x: added.x, y: added.y, visible: true });
});
