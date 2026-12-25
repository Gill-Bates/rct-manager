//
// tests/js/admin-settings-export.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Visibility, dirty detection and payload of the TSDB export group must share one rule. Run with
// `node --test tests/js/*.test.js`; admin-settings-export.js is executed in a VM context with the
// few settings globals it reads stubbed.

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin-settings-export.js'), 'utf8');

function harness(draft, committed) {
  const context = {
    settingsDraft: { ...draft },
    settingsCommitted: { ...committed },
    isSecretKey: (key) => /token|password/.test(key),
    page: 'tsdb',
    JSON, Object, Boolean, String, Array, Number, Date,
    fullTimestamp: (date) => `${date.toISOString().slice(0, 19)}Z`,
  };
  vm.runInNewContext(`${SOURCE}\nglobalThis.__t = { exportPayloadKeys, exportChangedKeys, exportDirty, tsdbCacheView };`, context);
  return { ...context.__t, draft: context.settingsDraft };
}

const BASE = {
  db_type: 'questdb', metrics_export_enabled: true, metrics_export_interval_seconds: 10,
  questdb_hostname: 'h', questdb_port: null, questdb_downsampling: 'off',
  questdb_raw_retention_days: null, questdb_retention_days: 30,
};

test('retention fields follow the downsampling mode in payload and dirty detection', () => {
  const h = harness(BASE, BASE);
  assert.ok(h.exportPayloadKeys('questdb').includes('questdb_retention_days'));
  assert.ok(!h.exportPayloadKeys('questdb').includes('questdb_raw_retention_days'));
  // A hidden raw-retention draft neither marks the group dirty nor is sent.
  h.draft.questdb_raw_retention_days = 7;
  assert.equal(h.exportDirty(), false);
  h.draft.questdb_downsampling = 'manual';
  assert.ok(h.exportPayloadKeys('questdb').includes('questdb_raw_retention_days'));
  assert.ok(!h.exportPayloadKeys('questdb').includes('questdb_retention_days'));
  assert.deepEqual([...h.exportChangedKeys()].sort(), ['questdb_downsampling', 'questdb_raw_retention_days']);
  // Switching back hides it again; the draft value survives but cannot block Apply.
  h.draft.questdb_downsampling = 'off';
  assert.equal(h.exportDirty(), false);
  assert.equal(h.draft.questdb_raw_retention_days, 7);
});

test('a disabled export is dirty only through its switch, never through hidden field edits', () => {
  const h = harness({ ...BASE, metrics_export_enabled: false, questdb_hostname: 'edited' }, { ...BASE, metrics_export_enabled: false });
  assert.equal(h.exportDirty(), false, 'edits of hidden fields cannot leave an unresolvable Apply state');
  assert.deepEqual([...h.exportPayloadKeys('questdb')], ['metrics_export_enabled']);
  h.draft.metrics_export_enabled = true;
  assert.ok(h.exportChangedKeys().includes('metrics_export_enabled'));
  assert.ok(h.exportChangedKeys().includes('questdb_hostname'));
});

const OBSERVED = {
  configured: true, export_enabled: true, healthy: false, last_success_at: '2026-12-25T12:00:00+00:00',
  buffer: { available: true, records: 3, bytes: 4096, rejected_records: 1, rejected_bytes: 128, oldest_at: '2026-12-25T11:00:00+00:00' },
};

test('cache projection reports batch payloads and enqueue time independently of external health', () => {
  const h = harness({ ...BASE, metrics_export_enabled: false }, BASE);
  const view = h.tsdbCacheView(OBSERVED);
  assert.match(view.state, /^Available/);
  assert.deepEqual(Object.fromEntries(view.rows), {
    'Pending batch records': '3', 'Pending payload bytes': '4096', 'Oldest queued (UTC)': '2026-12-25T11:00:00Z',
    'Quarantined batch records': '1', 'Quarantined payload bytes': '128',
    'Last confirmed export (UTC)': '2026-12-25T12:00:00Z', 'External database health': 'Unhealthy',
  });
  const zero = h.tsdbCacheView({ ...OBSERVED, buffer: { available: true, records: 0, bytes: 0, rejected_records: 0, rejected_bytes: 0, oldest_at: null } });
  assert.deepEqual(Array.from(zero.rows.slice(0, 5), (row) => row[1]), ['0', '0', 'None', '0', '0']);
});

test('Internal fields and status represent local history without external connection requirements', () => {
  const base = { db_type: 'internal', metrics_export_enabled: true, metrics_export_interval_seconds: 30, internal_retention_days: 7 };
  const h = harness(base, base);
  assert.deepEqual([...h.exportPayloadKeys('internal')].sort(), ['db_type', 'internal_retention_days', 'metrics_export_enabled', 'metrics_export_interval_seconds']);
  h.draft.internal_retention_days = 14;
  assert.deepEqual([...h.exportChangedKeys()], ['internal_retention_days']);
  const status = { db_type: 'internal', export_enabled: true, healthy: true,
    last_success_at: '2026-12-25T12:00:00Z', internal: { available: true, series: 3, buffer_points: 2, chunks: 7, retention_days: 14, raw_floor_us: 0 } };
  const view = h.tsdbCacheView(status);
  assert.match(view.state, /^Available/);
  assert.deepEqual(Array.from(view.rows.slice(0, 4), (row) => row[1]), ['3', '2', '7', '14']);
  assert.equal(view.rows.at(-1)[1], 'Healthy');
  const paused = h.tsdbCacheView({ ...status, export_enabled: false });
  assert.match(paused.state, /^Paused/);
  assert.equal(paused.rows[0][1], 'Unknown');
  assert.equal(paused.rows.at(-1)[1], 'Unknown');
});

test('unobserved, unavailable, unconfigured, paused and failed cache states never fabricate zero or fresh counts', () => {
  const h = harness(BASE, BASE);
  for (const [status, failed, state] of [
    [null, false, /^Unknown/],
    [{ ...OBSERVED, buffer: { ...OBSERVED.buffer, available: null } }, false, /^Unknown/],
    [{ ...OBSERVED, buffer: { ...OBSERVED.buffer, available: false } }, false, /^Unavailable/],
    [{ ...OBSERVED, configured: false }, false, /^Not configured/],
    [{ ...OBSERVED, export_enabled: false }, false, /^Paused/],
    [OBSERVED, true, /^Unknown: status request failed/],
  ]) {
    const view = h.tsdbCacheView(status, failed);
    assert.match(view.state, state);
    assert.ok(view.rows.slice(0, 5).every((row) => row[1] === 'Unknown'));
  }
  const malformed = h.tsdbCacheView({ ...OBSERVED, buffer: { available: true, records: null, bytes: -1, rejected_records: '0', rejected_bytes: Infinity, oldest_at: 'bad' } });
  assert.ok(malformed.rows.slice(0, 5).every((row) => row[1] === 'Unknown'));
});

function runtimeHarness() {
  const nodes = new Map();
  const target = (active = false) => ({
    listeners: new Map(), children: [], dataset: {}, textContent: '',
    classList: { contains: () => active },
    addEventListener(type, callback) { this.listeners.set(type, callback); },
    removeEventListener(type, callback) { if (this.listeners.get(type) === callback) this.listeners.delete(type); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    attributes: {},
    setAttribute(name, value) { this.attributes[name] = value; },
  });
  for (const id of ['tsdb-pane-log', 'tsdb-pane-caching', 'tsdb-tabs', 'tsdb-cache-state', 'tsdb-cache-stats', 'export-actions']) nodes.set(id, target());
  const document = { ...target(), hidden: false };
  const window = target();
  const timers = new Map();
  const requests = [];
  let timerID = 0;
  let subscribers = 0;
  const context = {
    settingsDraft: {}, settingsCommitted: {}, tsdbRuntimeStatus: null, exportEnabledSaving: false, settingsSending: false,
    page: 'tsdb', isSecretKey: () => false, document, window,
    $: (id) => nodes.get(id), element: (tag, className = '', value) => { const node = target(); node.tagName = tag; node.className = className; node.textContent = value === undefined ? '' : String(value); return node; },
    buildApplyBar: () => target(), preserveFocus: (render) => render(),
    events: { on: () => { subscribers += 1; return () => { subscribers -= 1; }; } },
    fullTimestamp: (date) => `${date.toISOString().slice(0, 19)}Z`, pollDelay: (delay) => delay,
    setTimeout: (callback) => { timers.set(++timerID, callback); return timerID; }, clearTimeout: (id) => timers.delete(id),
    AbortController, Number, Date,
    api: (_path, options) => new Promise((resolve, reject) => requests.push({ resolve, reject, options })),
  };
  vm.runInNewContext(`${SOURCE}\nglobalThis.__t = { refreshTsdbRuntimeStatus, renderTsdbCache, renderExportSettings, cleanup: () => tsdbViewCleanup() };`, context);
  return { ...context.__t, nodes, target, context, requests, timers, subscribers: () => subscribers };
}

test('cache rendering and status refresh preserve unavailable values and ignore obsolete responses', async () => {
  const h = runtimeHarness();
  const first = h.refreshTsdbRuntimeStatus();
  await h.refreshTsdbRuntimeStatus({ automatic: true });
  assert.equal(h.requests.length, 1, 'automatic refresh cannot overlap');
  const newer = h.refreshTsdbRuntimeStatus();
  assert.equal(h.requests[0].options.signal.aborted, true);
  h.requests[1].resolve({ tsdb: OBSERVED });
  await newer;
  h.requests[0].resolve({ tsdb: { ...OBSERVED, configured: false } });
  await first;
  h.renderTsdbCache();
  assert.match(h.nodes.get('tsdb-cache-state').textContent, /^Available/);
  assert.equal(h.nodes.get('tsdb-cache-stats').children[0].children[1].children[0].children[1].textContent, '3');
  assert.equal(h.context.tsdbRuntimeStatus.buffer.records, 3);
  const failure = h.refreshTsdbRuntimeStatus();
  h.requests[2].reject(new Error('request failed'));
  await assert.rejects(failure, /request failed/);
  h.renderTsdbCache();
  assert.match(h.nodes.get('tsdb-cache-state').textContent, /^Unknown: status request failed/);
  assert.ok(h.nodes.get('tsdb-cache-stats').children.every((group) => group.children[1].children.every((row) => row.children[1].textContent === 'Unknown')));
  assert.equal(h.timers.size, 0);
});

test('cache groups keep valid definition pairs and distinguish zero from muted unknown values', () => {
  const h = runtimeHarness();
  h.context.tsdbRuntimeStatus = OBSERVED;
  h.renderTsdbCache();
  const groups = h.nodes.get('tsdb-cache-stats').children;
  assert.deepEqual(groups.map((group) => group.children[0].textContent), ['Outgoing buffer', 'Quarantine', 'External target']);
  assert.deepEqual(groups.map((group) => group.children[1].children.length), [3, 2, 2]);
  for (const group of groups) {
    assert.equal(group.tagName, 'section');
    assert.equal(group.children[0].tagName, 'h3');
    assert.equal(group.attributes['aria-labelledby'], group.children[0].id);
    assert.equal(group.children[1].tagName, 'dl');
    assert.equal(group.children[1].className, 'metric-list');
    for (const row of group.children[1].children) {
      assert.equal(row.tagName, 'div');
      assert.equal(row.className, 'metric-pair');
      assert.deepEqual(row.children.map((node) => node.tagName), ['dt', 'dd']);
    }
  }
  h.context.tsdbRuntimeStatus = { ...OBSERVED, buffer: { available: true, records: 0, bytes: 0, rejected_records: 0, rejected_bytes: 0 } };
  h.renderTsdbCache();
  const zero = h.nodes.get('tsdb-cache-stats').children[0].children[1].children[0].children[1];
  assert.equal(zero.textContent, '0');
  assert.equal(zero.className, '');
  h.context.tsdbRuntimeStatus = { ...OBSERVED, buffer: { available: true, records: null, bytes: -1, rejected_records: '0', rejected_bytes: Infinity, oldest_at: 'bad' } };
  h.renderTsdbCache();
  const unknown = h.nodes.get('tsdb-cache-stats').children.slice(0, 2).flatMap((group) => group.children[1].children.map((row) => row.children[1]));
  assert.ok(unknown.every((node) => node.textContent === 'Unknown' && node.className === 'text-secondary fw-normal'));
});

test('tab runtime keeps only visible log subscribed and cleans polls and handlers on replacement or page exit', async () => {
  const h = runtimeHarness();
  const host = h.target();
  h.renderExportSettings(host);
  assert.equal(h.subscribers(), 0, 'Settings does not subscribe to hidden Log');
  const log = h.nodes.get('tsdb-pane-log');
  log.classList.contains = () => true;
  h.nodes.get('tsdb-tabs').listeners.get('shown.bs.tab')();
  assert.equal(h.subscribers(), 1);
  h.renderExportSettings(host);
  assert.equal(h.subscribers(), 1, 'replacement tears down old subscription before opening one');
  log.classList.contains = () => false;
  const cache = h.nodes.get('tsdb-pane-caching');
  cache.classList.contains = () => true;
  h.nodes.get('tsdb-tabs').listeners.get('shown.bs.tab')();
  assert.equal(h.subscribers(), 0);
  assert.equal(h.requests.length, 1);
  h.requests[0].resolve({ tsdb: OBSERVED });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(h.timers.size, 1, 'visible Caching schedules one subsequent poll');
  h.context.window.listeners.get('pagehide')();
  h.cleanup();
  assert.equal(h.timers.size, 0);
  assert.equal(h.context.document.listeners.size, 0);
  assert.equal(h.context.window.listeners.size, 0);
  assert.equal(h.nodes.get('tsdb-tabs').listeners.size, 0);
});

test('an initial devices failure does not block Settings or fabricate a cache observation', async () => {
  const viewSource = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin-settings-view.js'), 'utf8');
  let rendered = 0;
  const context = {
    page: 'tsdb', settingsCommitted: {}, settingsDraft: {}, tsdbRuntimeStatus: null, runningInContainer: false,
    structuredClone,
    api: async (path) => {
      if (path === 'devices') throw new Error('status unavailable');
      return { settings: BASE };
    },
    renderPrometheusSummary: () => {},
  };
  const runtime = vm.createContext({ ...context, recordRender: () => { rendered += 1; } });
  vm.runInContext(`${SOURCE}\n${viewSource}\nrenderSettings = () => { globalThis.recordRender(); }; globalThis.__t = { initSettings, tsdbCacheView };`, runtime);
  await runtime.__t.initSettings();
  assert.equal(rendered, 1);
  assert.equal(runtime.settingsDraft.db_type, BASE.db_type);
  assert.equal(runtime.tsdbRuntimeStatus, null);
  assert.match(runtime.__t.tsdbCacheView(runtime.tsdbRuntimeStatus).state, /^Unknown/);
});

test('Clear credentials sends deliberate null, preserves unrelated secrets, and restores the pair on failure', async () => {
  const settingsSource = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin-settings.js'), 'utf8');
  for (const fail of [false, true]) {
    const h = runtimeHarness();
    const stored = { ...BASE, questdb_username: 'metrics', questdb_password_configured: true, influxdb_token_configured: true };
    const requests = [];
    const host = h.target();
    const context = { ...h.context };
    context.structuredClone = structuredClone;
    context.messageFrom = (error) => error.message;
    context.toast = () => {};
    context.document.getElementById = (id) => h.nodes.get(id);
    context.api = async (_path, options) => {
      if (!options) return { settings: stored };
      const payload = JSON.parse(options.body);
      requests.push(payload);
      if (fail) throw new Error('Clear rejected');
      return { settings: { ...stored, questdb_username: '', questdb_password_configured: false } };
    };
    const makeNode = context.element;
    context.element = (...args) => {
      const node = makeNode(...args);
      node.classList.toggle = () => {};
      node.removeAttribute = (name) => { delete node.attributes[name]; };
      Object.defineProperty(node, 'id', { set(id) { this._id = id; h.nodes.set(id, this); }, get() { return this._id; } });
      return node;
    };
    context.buildFieldControl = (field) => {
      const wrap = context.element('div');
      const control = context.element('input');
      control.id = `setting-${field.key}`;
      wrap.append(control);
      return { wrap, control };
    };
    context.restoreControl = (control, value) => { control.value = value; };
    vm.runInNewContext(`${settingsSource}\n${SOURCE}
      settingsCommitted = ${JSON.stringify(stored)};
      settingsDraft = { ...settingsCommitted, influxdb_token: 'unrelated-draft' };
      renderSaveState = () => {};
      reportSaveFailure = () => {};
      refreshTsdbRuntimeStatus = async () => {};
      globalThis.__auth = { renderExportSettings, applyExport, exportReady, keysFor,
        draft: () => settingsDraft, queue: () => { pendingExportGroup = true; } };
    `, context);
    context.__auth.renderExportSettings(host);
    const clear = h.nodes.get('questdb-clear-credentials');
    assert.equal(clear.disabled, false);
    clear.listeners.get('click')();
    assert.equal(context.__auth.draft().questdb_username, '');
    assert.equal(context.__auth.draft().questdb_password, null);
    assert.equal(context.__auth.draft().questdb_password_configured, false);
    assert.equal(context.__auth.exportReady('questdb'), true);
    context.__auth.queue();
    assert.ok([...context.__auth.keysFor(['export'])].includes('questdb_password'));
    await context.__auth.applyExport();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].questdb_password, null);
    assert.equal(requests[0].questdb_username, '');
    assert.equal(Object.hasOwn(requests[0], 'influxdb_token'), false);
    assert.equal(context.__auth.draft().influxdb_token, 'unrelated-draft');
    assert.equal(context.__auth.draft().questdb_password, '');
    assert.equal(context.__auth.draft().questdb_username, fail ? 'metrics' : '');
    assert.equal(context.__auth.draft().questdb_password_configured, fail);
  }
});
