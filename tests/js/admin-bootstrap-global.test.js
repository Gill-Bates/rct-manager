//
// tests/js/admin-bootstrap-global.test.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin.js'), 'utf8');
const SETTINGS_SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin-settings.js'), 'utf8');
const CORE_SOURCE = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/admin-core.js'), 'utf8');
const LOCK_SOURCE = CORE_SOURCE.slice(CORE_SOURCE.indexOf('function lockFormControls('), CORE_SOURCE.indexOf('// Auto-dismiss delays:'));
const flush = () => new Promise((resolve) => setImmediate(resolve));

test('admin startup preserves the Bootstrap library global', async () => {
  const bootstrapLibrary = {
    Tab: { getOrCreateInstance: () => ({ show() {} }) },
    Modal: { getOrCreateInstance: () => ({ show() {}, hide() {} }) },
  };
  const toasts = [];
  let initEnergyCalls = 0;
  const context = {
    page: 'energy',
    bootstrap: bootstrapLibrary,
    document: { body: { dataset: {} }, addEventListener() {}, dispatchEvent() {} },
    CustomEvent: class {},
    api() {},
    pollDelay: (ms) => ms,
    element() {},
    confirmAction() {},
    initShell() {},
    messageFrom: (error) => error.message,
    toast: (message, kind) => toasts.push({ message, kind }),
    session: async () => ({}),
    initEnergy: () => {
      initEnergyCalls += 1;
      context.window.bootstrap.Tab.getOrCreateInstance({}).show();
    },
    ensureSession: async () => ({}),
    setAuthInitError() {},
    initAuthForm() {},
    submitLogin() {},
    submitPasswordChange() {},
    initDashboardPolling() {},
    initInvertersModalLazy() {},
    loadDashboard: async () => {},
    loadMetricCount: async () => {},
    initTokens() {},
    initSettings: async () => {},
    initParameters: async () => {},
    Promise,
    Object,
    Array,
    Error,
  };
  context.window = context;

  vm.runInNewContext(SOURCE, context);
  await flush();
  await flush();

  assert.equal(initEnergyCalls, 1);
  assert.equal(context.bootstrap, bootstrapLibrary);
  assert.deepEqual(toasts, []);
});

// Execute the shipped control and save pipeline without starting a Python gateway.
function sessionHarness(days, page = 'settings') {
  const nodes = new Map();
  const timers = new Map();
  const requests = [];
  const failures = [];
  let serverDays = days ?? 1;
  let timerID = 0;
  const element = (tag, className, text = '') => ({
    tagName: tag.toUpperCase(), className, textContent: text, children: [], attributes: {}, listeners: new Map(), style: {}, disabled: false,
    classList: { add() {} },
    append(...children) { for (const child of children) { child.parentElement = this; this.children.push(child); } },
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name] ?? null; },
    hasAttribute(name) { return Object.hasOwn(this.attributes, name); },
    removeAttribute(name) { delete this.attributes[name]; },
    setCustomValidity() {}, reportValidity() {},
    checkValidity() { return this.valid !== false; },
    addEventListener(type, callback) {
      const previous = this.listeners.get(type);
      this.listeners.set(type, previous ? async () => { await previous(); await callback(); } : callback);
    },
    querySelector(selector) {
      for (const child of this.children) {
        if (child.tagName.toLowerCase() === selector) return child;
        const found = child.querySelector(selector);
        if (found) return found;
      }
      return null;
    },
  });
  const context = {
    element, $: (id) => nodes.get(id), page, exportFields: [], structuredClone,
    document: { getElementById: (id) => nodes.get(id) },
    confirmAction: async () => true,
    toast() {}, messageFrom: (error) => error.message,
    setTimeout: (callback) => { timers.set(++timerID, callback); return timerID; },
    clearTimeout: (id) => timers.delete(id),
    api: (endpoint, options) => {
      assert.equal(endpoint, 'settings');
      if (!options) return Promise.resolve({ settings: { session_max_days: serverDays } });
      if (page === 'settings') assert.equal(nodes.get('setting-session_max_days').disabled, true, 'controls lock before the API is called');
      return new Promise((resolve, reject) => requests.push({ payload: JSON.parse(options.body), method: options.method, resolve, reject }));
    },
    failures,
  };
  vm.runInNewContext(`${LOCK_SOURCE}\n${SETTINGS_SOURCE}
    settingsDraft = ${JSON.stringify(days === undefined ? {} : { session_max_days: days })};
    settingsCommitted = { session_max_days: ${serverDays} };
    renderSaveState = () => refreshSettingsBar();
    reportSaveFailure = (section, message) => failures.push({ section, message });
    globalThis.__t = {
      build: () => settingControl(settingFields.find((field) => field.key === 'session_max_days')),
      sendSettings, flushSettings,
      draft: () => settingsDraft.session_max_days,
      state: () => saveSections.get('general')?.state,
      pending: () => [...pendingKeys],
       buildPort: () => { settingsDraft.bind_port = settingsCommitted.bind_port = 8000; return settingControl(settingFields.find(f => f.key === 'bind_port')); },
       buildHeader: () => { settingsDraft.forwarded_header = settingsCommitted.forwarded_header = 'X-Forwarded-For'; return settingControl(settingFields.find(f => f.key === 'forwarded_header')); },
      reconnecting: () => settingsReconnecting,
      reconnect: [],
    };`, context);
  context.followListenerChange = (saved) => context.__t.reconnect.push(saved);
  const wrap = context.__t.build();
  const register = (node) => { if (node.id) nodes.set(node.id, node); for (const child of node.children) register(child); };
  register(wrap);
  const apply = element('button');
  nodes.set('settings-apply', apply);
  nodes.set('settings-actions', { querySelectorAll: (selector) => selector === '[data-field]' ? [] : [apply] });
  nodes.set('settings-sections', { querySelectorAll: (selector) => selector === '[data-field]' ? [] : [...nodes.values()].filter(n => n.tagName === 'INPUT') });
  context.refreshSettingsBar();
  const control = nodes.get('setting-session_max_days');
  return {
    ...context.__t, wrap, nodes, control, timers, requests, failures, apply,
     buildPort: () => { const row = context.__t.buildPort(); register(row); return nodes.get('setting-bind_port'); },
     buildHeader: () => { const row = context.__t.buildHeader(); register(row); return nodes.get('setting-forwarded_header'); },
    output: nodes.get('setting-session_max_days-value'),
    // Direct events deliberately simulate programmatic changes, not user input on disabled controls.
    edit: async (position, event = 'change') => { control.value = String(position); await control.listeners.get(event)(); },
    accept: (request) => { serverDays = request.payload.session_max_days; request.resolve({ settings: { session_max_days: serverDays } }); },
    fresh: (value) => { serverDays = value; },
  };
}

for (const [days, position, text] of [[undefined, '1', '1 day'], [1, '1', '1 day'], [7, '7', '7 days'], [0, '8', 'Unlimited']]) {
  test(`session slider initializes ${days ?? 'default'} without saving and associates label, help and output`, async () => {
    const h = sessionHarness(days);
    assert.equal(h.control.type, 'range');
    assert.equal(h.control.min, '1');
    assert.equal(h.control.max, '8');
    assert.equal(h.control.step, '1');
    assert.equal(h.control.value, position);
    assert.equal(h.output.textContent, text);
    assert.equal(h.output.htmlFor, h.control.id);
    assert.equal(h.wrap.querySelector('label').htmlFor, h.control.id);
    assert.equal(h.control.attributes['aria-valuetext'], text);
    assert.equal(h.control.attributes['aria-describedby'], 'setting-session_max_days-help');
    assert.match(h.nodes.get('setting-session_max_days-help').textContent, /1 to 7 days.*Unlimited/);
    assert.equal(await h.flushSettings(), true);
    assert.equal(h.requests.length, 0);
    assert.equal(h.timers.size, 0);
  });
}

test('session slider previews on input and applies numeric day or Unlimited payloads only deliberately', async () => {
  const h = sessionHarness(7);
  await h.edit(1, 'input');
  assert.equal(h.output.textContent, '1 day');
  assert.equal(h.control.attributes['aria-valuetext'], '1 day');
  assert.equal(h.draft(), 7, 'preview does not change the draft');
  assert.equal(await h.flushSettings(), true);
  assert.equal(h.requests.length, 0, 'preview does not save');
  for (const [position, days, text] of [[1, 1, '1 day'], [7, 7, '7 days'], [8, 0, 'Unlimited']]) {
    await h.edit(position);
    assert.equal(h.output.textContent, text);
    assert.equal(h.control.attributes['aria-valuetext'], text);
    assert.equal(h.timers.size, 0, 'Settings edits never schedule autosave');
    assert.equal(h.requests.length, [1, 7, 8].indexOf(position), 'edits make no implicit request');
    assert.equal(h.apply.disabled, false);
    const saved = h.flushSettings();
    assert.equal(h.apply.disabled, true);
    assert.equal(h.apply.attributes['aria-busy'], 'true');
    assert.equal(h.control.disabled, true);
    const request = h.requests.at(-1);
    assert.equal(request.method, 'PUT');
    assert.deepEqual(request.payload, { session_max_days: days });
    h.accept(request);
    assert.equal(await saved, true);
    assert.equal(h.apply.disabled, true, 'success returns Apply to unchanged/disabled');
    assert.equal(h.apply.attributes['aria-busy'], 'false');
    assert.equal(h.control.disabled, false);
  }
});

for (const [days, failedPosition, freshDays, restoredPosition, text] of [[1, 8, 7, '7', '7 days'], [0, 7, 0, '8', 'Unlimited']]) {
  test(`failed session save restores server ${freshDays} with synchronized range, output and aria text`, async () => {
    const h = sessionHarness(days);
    await h.edit(failedPosition);
    const saved = h.flushSettings();
    h.fresh(freshDays);
    h.requests[0].reject(new Error('Rejected session change'));
    assert.equal(await saved, false);
    assert.equal(h.draft(), freshDays);
    assert.equal(h.control.value, restoredPosition);
    assert.equal(h.output.textContent, text);
    assert.equal(h.control.attributes['aria-valuetext'], text);
    assert.match(h.failures[0].message, /Rejected session change.*was restored/);
    assert.equal(h.failures[0].section, 'general');
    assert.equal(h.control.disabled, false, 'failure unlocks after rollback');
    assert.equal(h.timers.size, 0, 'rollback must not queue another save');
  });
}

test('failed in-flight session save preserves and subsequently saves a newer queued Unlimited choice', async () => {
  const h = sessionHarness(1);
  await h.edit(7);
  const first = h.sendSettings();
  await h.edit(8);
  h.requests[0].reject(new Error('Rejected earlier change'));
  assert.equal(await first, false);
  assert.equal(h.control.value, '8');
  assert.equal(h.output.textContent, 'Unlimited');
  assert.equal(h.control.attributes['aria-valuetext'], 'Unlimited');
  assert.equal(h.draft(), 0);
  assert.equal(h.requests.length, 1, 'failure must not apply the newer choice implicitly');
  assert.equal(h.timers.size, 0);
  assert.equal(h.apply.disabled, false);
  const newer = h.flushSettings();
  assert.deepEqual(h.requests[1].payload, { session_max_days: 0 });
  h.accept(h.requests[1]);
  assert.equal(await newer, true);
});

test('Settings revert disables Apply, while a revert during successful Apply remains queued for another click', async () => {
  const h = sessionHarness(1);
  assert.equal(h.apply.disabled, true);
  await h.edit(7);
  await h.edit(1);
  assert.equal(h.apply.disabled, true);
  assert.deepEqual([...h.pending()], []);
  assert.equal(h.state(), 'idle');
  await h.edit(7);
  const first = h.flushSettings();
  assert.equal(await h.flushSettings(), false, 'in-flight Apply cannot start a second request');
  await h.edit(1);
  h.accept(h.requests[0]);
  assert.equal(await first, false, 'the latest edit is not reported as saved');
  assert.equal(h.control.value, '1');
  assert.equal(h.state(), 'unsaved');
  assert.equal(h.apply.disabled, false);
  assert.equal(h.requests.length, 1);
  assert.equal(h.timers.size, 0);
  const second = h.flushSettings();
  assert.deepEqual(h.requests[1].payload, { session_max_days: 1 });
  h.accept(h.requests[1]);
  assert.equal(await second, true);
});

test('a revert during failed Apply preserves the committed choice without leaving a redundant pending key', async () => {
  const h = sessionHarness(1);
  await h.edit(7);
  const first = h.flushSettings();
  await h.edit(1);
  h.requests[0].reject(new Error('Rejected change'));
  assert.equal(await first, false);
  assert.equal(h.control.value, '1');
  assert.equal(h.output.textContent, '1 day');
  assert.deepEqual([...h.pending()], []);
  assert.equal(h.apply.disabled, true);
  assert.equal(h.requests.length, 1);
  assert.equal(h.timers.size, 0);
});

test('a newer choice equal to the successfully committed result needs no redundant Apply', async () => {
  const h = sessionHarness(1);
  await h.edit(7);
  const first = h.flushSettings();
  await h.edit(1);
  await h.edit(7);
  h.accept(h.requests[0]);
  assert.equal(await first, true);
  assert.equal(h.apply.disabled, true);
  assert.deepEqual([...h.pending()], []);
  assert.equal(h.requests.length, 1);
});

test('invalid number blocks all Settings Apply and clearing it refreshes the button without saving', async () => {
  const h = sessionHarness(1);
  await h.edit(7);
  const port = h.buildPort();
  port.value = '10'; port.valid = false;
  await port.listeners.get('input')();
  assert.equal(h.apply.disabled, true, 'native bounds already block Apply before change');
  await port.listeners.get('change')();
  assert.equal(port.getAttribute('aria-invalid'), 'true');
  assert.equal(await h.flushSettings(), false);
  assert.equal(h.requests.length, 0, 'another valid pending key must not be sent');
  port.value = '8000'; port.valid = true;
  await port.listeners.get('change')();
  assert.equal(port.getAttribute('aria-invalid'), null);
  assert.equal(h.apply.disabled, false);
  assert.equal(h.requests.length, 0);
  port.value = '';
  await port.listeners.get('input')();
  assert.equal(h.apply.disabled, true, 'an empty required number blocks Apply before blur');
  assert.equal(await h.flushSettings(), false);
  port.value = '8000';
  await port.listeners.get('change')();
  assert.equal(h.apply.disabled, false);
  const saved = h.flushSettings();
  assert.deepEqual(h.requests[0].payload, { session_max_days: 7 });
  h.accept(h.requests[0]);
  assert.equal(await saved, true);
});

test('general settings outside Settings retain the existing autosave debounce', async () => {
  const h = sessionHarness(1, 'inverters');
  await h.edit(7);
  assert.equal(h.timers.size, 1);
  assert.equal(h.requests.length, 0);
  assert.equal(h.control.disabled, false);
});

test('Apply unlocks only controls it locked, preserving pre-disabled inputs after success and failure', async () => {
  for (const failed of [false, true]) {
    const h = sessionHarness(1);
    const port = h.buildPort();
    port.disabled = true;
    await h.edit(7);
    const saved = h.flushSettings();
    assert.equal(h.control.disabled, true);
    if (failed) h.requests[0].reject(new Error('Rejected'));
    else h.accept(h.requests[0]);
    assert.equal(await saved, !failed);
    assert.equal(h.control.disabled, false);
    assert.equal(port.disabled, true, 'a pre-disabled control must not be unlocked');
  }
});

test('listener Apply retains locked controls and busy feedback until reconnect replaces the page', async () => {
  const h = sessionHarness(1);
  await h.edit(7);
  const saved = h.flushSettings();
  h.requests[0].resolve({ applying: true, settings: { session_max_days: 7 } });
  assert.equal(await saved, true);
  assert.equal(h.reconnecting(), true);
  assert.equal(h.control.disabled, true);
  assert.equal(h.apply.disabled, true);
  assert.equal(h.apply.attributes['aria-busy'], 'true');
  assert.equal(h.reconnect.length, 1);
  assert.equal(await h.flushSettings(), false, 'no second Apply while reconnecting');
  assert.equal(h.requests.length, 1);
});

test('first text input enables Apply and revert disables it without a blur or implicit save', async () => {
  const h = sessionHarness(1);
  const header = h.buildHeader();
  header.value = 'Forwarded';
  await header.listeners.get('input')();
  assert.equal(h.apply.disabled, false);
  assert.equal(h.requests.length, 0);
  assert.equal(h.timers.size, 0);
  header.value = 'X-Forwarded-For';
  await header.listeners.get('input')();
  assert.equal(h.apply.disabled, true);
  header.value = 'Forwarded';
  await header.listeners.get('input')();
  const saved = h.flushSettings();
  assert.deepEqual(h.requests[0].payload, { forwarded_header: 'Forwarded' });
  h.requests[0].resolve({ settings: { session_max_days: 1, forwarded_header: 'Forwarded' } });
  assert.equal(await saved, true);
});

test('old API and heartbeat responses cannot stop current listener Apply; target health alone completes it', async () => {
  const connection = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/connection.js'), 'utf8');
  const timers = new Map();
  const requests = [];
  const replaced = [];
  let timerID = 0;
  let now = 100_000;
  const context = {
    document: { body: { dataset: {}, classList: { add() {}, remove() {} } }, visibilityState: 'visible',
      getElementById: () => null, addEventListener() {}, removeEventListener() {}, querySelector: () => null },
    location: { pathname: '/ui/settings', origin: 'http://localhost', replace: (url) => replaced.push(url), reload() {} },
    navigator: { onLine: true }, performance: { now: () => now },
    Date: class extends Date { static now() { return now; } },
    setTimeout: (callback, delay) => { timers.set(++timerID, { callback, delay }); return timerID; },
    clearTimeout: (id) => timers.delete(id),
    addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, CustomEvent: class {},
    AbortController, DOMException, clearDashboardSnapshot() {},
    fetch: (url, options) => new Promise((resolve, reject) => requests.push({ url, options, resolve, reject })),
  };
  context.window = context;
  vm.runInNewContext(`${CORE_SOURCE}\n${connection}\nglobalThis.__api = api;`, context);
  const earlyAPI = context.__api('settings');
  [...timers.values()].find(t => t.delay === 15000).callback();
  context.RCTReconnect.applying('http://localhost:9001');
  assert.equal(requests[1].options.signal.aborted, true);
  assert.equal(requests[2].url, 'http://localhost:9001/health');
  requests[1].resolve({ ok: true });
  requests[0].resolve({ ok: true, json: async () => ({}) });
  await earlyAPI; await flush();
  context.RCTReconnect.stop();
  assert.equal(context.RCTReconnect.isActive(), true);
  assert.deepEqual(replaced, []);
  requests[2].resolve({ ok: true });
  await flush();
  assert.equal(context.RCTReconnect.isActive(), true, 'old listener within grace is not completion');
  now += 26000;
  assert.equal(requests.length, 3);
  const retry = [...timers.entries()].find(([, t]) => t.delay !== 10000 && t.delay !== 15000);
  timers.delete(retry[0]);
  retry[1].callback();
  assert.equal(requests.length, 4, JSON.stringify([...timers.values()].map(t => t.delay)));
  requests.at(-1).resolve({ ok: true });
  await flush();
  assert.deepEqual(replaced, ['http://localhost:9001/ui/settings']);
  context.RCTReconnect.stop();
  assert.equal(context.RCTReconnect.isActive(), false, 'completion resets the Apply guard');
  context.RCTReconnect.applying('http://localhost:9002');
  const obsolete = requests.at(-1);
  context.RCTReconnect.destroy();
  assert.equal(obsolete.options.signal.aborted, true);
  obsolete.resolve({ ok: true });
  await flush();
  assert.equal(replaced.length, 1, 'destroyed probes cannot navigate later');
});

test('About uses shared API and backend version flags with update priority and a safe release link', async () => {
  const source = fs.readFileSync(path.join(__dirname, '../../app/admin/static/js/about.js'), 'utf8');
  for (const [flags, expected] of [
    [{ current_is_newer: true }, /newer than the latest release/],
    [{ current_is_prerelease: true }, /using a pre-release/],
    [{ update_available: true, current_is_prerelease: true }, /Update available/],
    [{}, /latest version/],
  ]) {
    const nodes = new Map();
    const node = () => ({ children: [], attributes: {}, classList: { add() {}, remove() {}, toggle() {} },
      setAttribute(k, v) { this.attributes[k] = v; }, removeAttribute(k) { delete this.attributes[k]; },
      append(...children) { this.children.push(...children); }, replaceChildren(...children) { this.children = children; }, addEventListener() {} });
    const timers = new Set();
    let request;
    const context = {
      document: { getElementById: (id) => { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); },
        querySelectorAll: () => [], createElement: node, createTextNode: (text) => ({ textContent: text }) },
      RCTAdmin: { api: async (path, options) => { request = { path, options }; return { ...flags, current_version: '1.3.0rc1', latest_version: '1.3.0', release_url: 'javascript:alert(1)' }; } },
      AbortController, URL, setTimeout: (callback) => { timers.add(callback); return callback; }, clearTimeout: (id) => timers.delete(id),
    };
    context.window = context;
    vm.runInNewContext(source, context);
    await flush();
    assert.equal(request.path, 'check-updates');
    assert.ok(request.options.signal);
    const badge = nodes.get('update-status-badge').children[0];
    assert.match(badge.children[1].textContent, expected);
    assert.equal(badge.children[0].attributes['aria-hidden'], 'true');
    assert.equal(nodes.get('update-release-link').href, undefined);
    assert.equal(nodes.get('btn-check-updates').disabled, false);
    assert.equal(timers.size, 0);
  }
});
