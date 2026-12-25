//
// app/admin/static/js/dashboard.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// GridStack-based layout layer for the overview page: position, size and visibility of the
// existing KPI/TSDB/inverter widgets. It owns none of the dashboard *data* — loadDashboard(),
// showHeroMetrics(), renderTsdbTile() and renderDashboard() in admin.js keep doing that unchanged.
(function () {
  'use strict';

  if (document.body.dataset.page !== 'dashboard') return;

  const { api, toast, messageFrom } = window.RCTAdmin;
  const $ = (id) => document.getElementById(id);

  // Factory default: six KPI tiles in one row, the inverter overview directly below. Mirrors
  // app/admin/api.py's _DASHBOARD_WIDGETS allowlist and the template's gs-* attributes; array order
  // is the "Add widget" list order. A widget with visible:false is off by default but stays
  // available through "Add widget" (it is also what an upgrade adds for a widget missing from a saved layout).
  // Derived from the widget registry (dashboard-widgets.js, loaded before this script and exposed as
  // window.RCTDashboardRegistry — the single source of truth over the three former hand-synced sites).
  // The projection reproduces today's seven-key {id,x,y,w,h,visible,label} entries exactly, so the
  // derived array deep-equals the former literal and the layout migration is a no-op by construction.
  const { registry } = window.RCTDashboardRegistry;
  const DEFAULT_LAYOUT = registry.map((def) => ({
    id: def.id, x: def.defaultX, y: def.defaultY,
    w: def.defaultSize.w, h: def.defaultSize.h,
    visible: def.defaultVisible, label: def.label,
  }));
  const defaultEntry = (def) => ({ id: def.id, x: def.x, y: def.y, w: def.w, h: def.h, visible: def.visible });
  const REVEAL_TIMEOUT_MS = 2500; // below the CSS failsafe (4s) so a slow load still reveals via JS

  let grid = null;
  const widgetState = new Map(); // id -> { id, x, y, w, h, visible, placed? }
  // ids whose x/y is a genuine position, including hidden widgets previously placed by the user.
  // Re-adding a placed widget
  // reuses its position; a never-placed widget is auto-positioned into the first free cell instead.
  const placedIds = new Set();
  let savedLayout = null;
  let savedToastShownThisSession = false;
  const AUTO_HEIGHT_ID = 'devices'; // height follows content, is never a user layout value
  const CELL_HEIGHT = 72;
  const GRID_MARGIN = 10;
  // The server's upper bound for a widget's y (see the dashboard-layout validation in
  // app/admin/api.py); the stored-layout check and separateOverlaps() both clamp to it.
  const MAX_Y = 1000;
  const MOBILE_QUERY = '(max-width: 767.98px)'; // keep in sync with the stacked block in dashboard.css
  let fitFrame = 0;
  const fitRows = new Map(); // id -> rows the last fit set; such a height is content-driven, not stored
  let fitting = false; // true while fit-driven updates run: they are not user layout changes
  let applyingLayout = false;

  function widgetElement(id) {
    return document.querySelector(`.grid-stack-item[data-widget-id="${id}"]`);
  }

  // A broken/foreign/future-version stored layout must never make the dashboard unusable; any
  // problem here falls back to the known-good default instead of raising.
  function mergeWithDefault(stored) {
    const byId = new Map();
    if (stored && stored.version === 1 && Array.isArray(stored.widgets)) {
      for (const widget of stored.widgets) {
        if (!widget || typeof widget.id !== 'string') continue;
        byId.set(widget.id, widget); // unknown ids are dropped below: only DEFAULT_LAYOUT ids are read
      }
    }
    const merged = DEFAULT_LAYOUT.map((def) => {
      const saved = byId.get(def.id);
      if (!saved) return defaultEntry(def);
      const inRange = (value, max) => Number.isInteger(value) && value >= 0 && value <= max;
      // A widget must fit fully within the vertical bound (y + h <= MAX_Y), matching the server's
      // dashboard-layout check in app/admin/api.py; otherwise a single bottom-pinned tile would pass
      // the resolver unchanged and still cross MAX_Y.
      const valid = inRange(saved.x, 11) && inRange(saved.y, MAX_Y) &&
        Number.isInteger(saved.w) && saved.w >= 1 && saved.w <= 12 &&
        Number.isInteger(saved.h) && saved.h >= 1 && saved.h <= 100 &&
        saved.x + saved.w <= 12 && saved.y + saved.h <= MAX_Y;
      if (!valid) return defaultEntry(def);
      return { id: def.id, x: saved.x, y: saved.y, w: saved.w, h: saved.h,
        visible: saved.visible !== false, placed: saved.placed === true || (saved.placed === undefined && saved.visible !== false) };
    });
    // separateOverlaps returns null when the overlaps cannot be resolved within the vertical bound.
    // A broken saved layout must never leave the dashboard unusable, so fall back to the known-good
    // default, which has no overlaps and therefore always separates.
    const resolved = separateOverlaps(merged);
    return resolved || separateOverlaps(DEFAULT_LAYOUT.map(defaultEntry)) || DEFAULT_LAYOUT.map(defaultEntry);
  }

  // A stored layout can hold overlapping boxes (e.g. a stale push). Applying it widget by widget
  // would let the last one shove the earlier ones below it, so the upper/left box keeps its place
  // and the later one moves down instead. Returns the resolved layout, or null when an overlap
  // cannot be pushed down without crossing MAX_Y: an unresolvable layout is reported, never looped.
  function separateOverlaps(layout) {
    const placed = [];
    const overlaps = (a, b) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
    const byPosition = layout.filter((entry) => entry.visible).sort((a, b) => a.y - b.y || a.x - b.x);
    for (const entry of byPosition) {
      let blocker;
      while ((blocker = placed.find((other) => overlaps(entry, other)))) {
        // Each shuffle must move the box strictly down and stay within the server's y bound. If the
        // next position makes no forward progress or would cross MAX_Y, the layout is unresolvable:
        // bail out so the caller can discard it, instead of spinning the while loop forever (JS-03).
        const nextY = blocker.y + blocker.h;
        if (nextY <= entry.y || nextY + entry.h > MAX_Y) return null;
        entry.y = nextY;
      }
      placed.push(entry);
    }
    return layout;
  }

  // Two passes: every widget first goes to its final cell shifted far down, then up to its row. A
  // widget moved straight into place would otherwise collide with neighbours still at the template
  // position and shove them (and the final layout) around.
  const PARK_ROWS = 10000;

  function applyLayout(layout) {
    applyingLayout = true;
    grid.batchUpdate();
    try {
      const shown = [];
      for (const entry of layout) {
        widgetState.set(entry.id, { ...entry });
        // Hidden widgets may also retain a position from an earlier placement.
        if (entry.placed === true || (entry.placed === undefined && entry.visible)) placedIds.add(entry.id);
        else placedIds.delete(entry.id);
        const el = widgetElement(entry.id);
        if (!el) continue;
        if (entry.visible) {
          el.classList.remove('d-none');
          if (!el.gridstackNode) grid.makeWidget(el);
          grid.update(el, { x: entry.x, y: entry.y + PARK_ROWS, w: entry.w, h: entry.h });
          shown.push([el, entry]);
        } else {
          if (el.gridstackNode) grid.removeWidget(el, false);
          el.classList.add('d-none');
        }
      }
      for (const [el, entry] of shown) grid.update(el, { y: entry.y });
    } finally {
      grid.batchUpdate(false); // commits the batch (GridStack has no separate commit() call)
      applyingLayout = false;
    }
    window.RCTDashboardForecast?.sync();
  }

  // Content height without the tile's stretch (cards use h-100), so the measure can shrink again.
  function naturalHeight(inner) {
    const { height, alignSelf } = inner.style;
    inner.style.setProperty('height', 'auto', 'important'); // Bootstrap's h-100 is !important
    inner.style.alignSelf = 'flex-start';
    // offsetHeight, not getBoundingClientRect: the overview uses CSS zoom, which scales rects but not rows.
    const natural = inner.offsetHeight + 1; // +1 covers the rounding of offsetHeight
    inner.style.height = height;
    inner.style.alignSelf = alignSelf;
    return natural;
  }

  // Rows so the content fits without a scrollbar: the stored height is the minimum, the content
  // only ever grows a tile. The item is rows * cell tall; the content box is smaller by the frame.
  function fitWidget(el) {
    const node = el.gridstackNode;
    const content = el.querySelector('.grid-stack-item-content');
    const inner = content?.firstElementChild;
    if (!node || !inner || el.classList.contains('d-none')) return;
    const id = el.dataset.widgetId;
    const frame = el.offsetHeight - content.offsetHeight; // GridStack's margin/inset around the content box
    const needed = Math.ceil((naturalHeight(inner) + frame) / CELL_HEIGHT);
    const minimum = id === AUTO_HEIGHT_ID ? 1 : (widgetState.get(id)?.h ?? 1);
    const rows = Math.max(minimum, needed);
    fitRows.set(id, rows);
    if (node.h !== rows) grid.update(el, { h: rows });
  }

  function fitLayout() {
    fitFrame = 0;
    // Below the breakpoint the tiles are stacked with natural height; rows are irrelevant there.
    if (!grid || window.matchMedia(MOBILE_QUERY).matches) return;
    // A fit batch during a drag or resize would swallow the user's own change event.
    if (document.querySelector('.ui-draggable-dragging, .ui-resizable-resizing')) return;
    fitting = true;
    try {
      grid.batchUpdate();
      document.querySelectorAll('.grid-stack-item[data-widget-id]').forEach(fitWidget);
    } finally {
      grid.batchUpdate(false);
      fitting = false;
    }
  }

  function scheduleFit() {
    if (!fitFrame) fitFrame = requestAnimationFrame(fitLayout);
  }

  // Anything that changes a tile's content size re-runs the fit: window and sidebar width (grid
  // observer), text and card collapse (mutations), and the icon font arriving late.
  function observeContent() {
    const root = $('dashboard-grid');
    window.addEventListener('resize', scheduleFit);
    document.fonts?.ready.then(scheduleFit);
    new MutationObserver(scheduleFit).observe(root, {
      subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['class', 'hidden'],
    });
    if (!('ResizeObserver' in window)) return;
    const observer = new ResizeObserver(scheduleFit);
    observer.observe(root);
    root.querySelectorAll('.grid-stack-item-content > *').forEach((inner) => observer.observe(inner));
  }

  // Change events can report a position before GridStack's final compaction or miss pushed
  // neighbours, so the saved layout is read from the settled grid, not from the event deltas.
  function syncStateFromGrid() {
    for (const def of DEFAULT_LAYOUT) {
      const node = widgetElement(def.id)?.gridstackNode;
      const prev = widgetState.get(def.id);
      if (!node || !prev || prev.visible === false) continue;
      const h = fitRows.get(def.id) === node.h ? prev.h : node.h;
      widgetState.set(def.id, { id: def.id, x: node.x, y: node.y, w: node.w, h, visible: true, placed: true });
    }
  }

  // Only the known structured props travel to the server; nothing from the DOM/HTML is ever sent.
  async function saveLayout() {
    syncStateFromGrid();
    const widgets = DEFAULT_LAYOUT.map((def) => {
      const state = widgetState.get(def.id);
      return { id: def.id, x: state.x, y: state.y, w: state.w, h: state.h,
        visible: state.visible, placed: placedIds.has(def.id) };
    });
    try {
      await api('dashboard-layout', { method: 'PUT', body: JSON.stringify({ version: 1, widgets }) });
      savedLayout = widgets.map((widget) => ({ ...widget }));
      if (!savedToastShownThisSession) {
        savedToastShownThisSession = true;
        toast('Dashboard layout saved.');
      }
    } catch (error) {
      toast(messageFrom(error), 'danger');
    }
  }

  function onGridChange(_event, items) {
    if (fitting || applyingLayout || !editingNow) return;
    for (const item of items || []) {
      const id = item.el?.dataset?.widgetId;
      if (!id) continue;
      const prev = widgetState.get(id);
      const h = prev && fitRows.get(id) === item.h ? prev.h : item.h;
      widgetState.set(id, { id, x: item.x, y: item.y, w: item.w, h, visible: true, placed: true });
      placedIds.add(id); // a user drag/resize is a genuine position
    }
  }

  let editingNow = false;

  function setEditing(editing) {
    editingNow = editing;
    document.getElementById('dashboard-grid').classList.toggle('dashboard-editing', editing);
    document.querySelectorAll('.dashboard-widget-header').forEach((header) => header.classList.toggle('d-none', !editing));
    $('dashboard-edit-toggle').classList.toggle('d-none', editing);
    $('dashboard-add-widget').classList.toggle('d-none', !editing);
    $('dashboard-reset-layout').classList.toggle('d-none', !editing);
    $('dashboard-edit-done').classList.toggle('d-none', !editing);
    // No aria-pressed: the visible button pair (Edit dashboard / Done) carries the edit state;
    // the toggle is hidden exactly when it would be "pressed" (A11Y-06).
    grid.enableMove(editing);
    grid.enableResize(editing);
    if (editing) savedToastShownThisSession = false; // one save-toast per editing session (req. 15)
    // The button that held focus is hidden now; hand focus to its counterpart (not when a viewport change hid both).
    const next = $(editing ? 'dashboard-edit-done' : 'dashboard-edit-toggle');
    if (next.offsetParent) next.focus();
  }

  function toggleWidgetVisibility(id, visible) {
    const state = widgetState.get(id) || DEFAULT_LAYOUT.find((def) => def.id === id);
    const el = widgetElement(id);
    if (!el) return;
    let placed = { x: state.x, y: state.y };
    grid.batchUpdate();
    try {
      if (visible) {
        el.classList.remove('d-none');
        if (placedIds.has(id)) {
          // Re-adding a widget the user already placed: reuse its saved position verbatim.
          grid.makeWidget(el, { x: state.x, y: state.y, w: state.w, h: state.h });
        } else {
          // First time shown: let GridStack pick the earliest free cell (float:true never
          // compacts, so a fixed factory y would leave the gap above it unused). Only size travels.
          grid.makeWidget(el, { autoPosition: true, w: state.w, h: state.h });
          const node = el.gridstackNode;
          if (node) placed = { x: node.x, y: node.y };
          placedIds.add(id); // the chosen cell is now this widget's position
        }
      } else if (el.gridstackNode) {
        grid.removeWidget(el, false);
        el.classList.add('d-none');
        // Keep placedIds membership: a later re-add reuses the position removed here.
      }
    } finally {
      grid.batchUpdate(false);
    }
    // Persist the actually-used position so "Done" saves exactly what the grid shows.
    widgetState.set(id, { ...state, x: placed.x, y: placed.y, visible });
    window.RCTDashboardForecast?.sync();
    scheduleFit();
    renderAddWidgetList();
  }

  function renderAddWidgetList() {
    const list = $('add-widget-list');
    // The rebuild destroys the clicked button; without a refocus focus falls to <body> and the
    // modal's Escape handler (bound to the modal element) no longer fires.
    const focusedId = list.contains(document.activeElement) ? document.activeElement.dataset.widgetId : null;
    list.replaceChildren(
      ...DEFAULT_LAYOUT.map((def) => {
        const visible = widgetState.get(def.id)?.visible !== false;
        const item = document.createElement('li');
        item.className = 'list-group-item d-flex align-items-center justify-content-between gap-2';
        const label = document.createElement('span');
        label.textContent = def.label;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = visible ? 'btn btn-sm btn-outline-secondary' : 'btn btn-sm btn-primary';
        button.textContent = visible ? 'Remove' : 'Add';
        button.setAttribute('aria-label', `${visible ? 'Remove' : 'Add'} widget: ${def.label}`);
        button.dataset.widgetId = def.id;
        button.addEventListener('click', () => toggleWidgetVisibility(def.id, !visible));
        item.append(label, button);
        return item;
      })
    );
    if (focusedId) list.querySelector(`button[data-widget-id="${focusedId}"]`)?.focus();
  }

  function resetLayout() {
    applyLayout(DEFAULT_LAYOUT.map(defaultEntry));
    scheduleFit();
    renderAddWidgetList();
    toast('Dashboard layout restored.');
  }

  function cancelEditing() {
    setEditing(false);
    applyLayout(savedLayout.map((entry) => ({ ...entry })));
    renderAddWidgetList();
    scheduleFit();
  }

  // The grid starts hidden (template class) so tiles never visibly travel from their template
  // positions to the stored layout; it is revealed in one step once positions and heights are final.
  async function revealGrid() {
    try {
      // Icon-font metrics and the first live data change tile heights, so wait for both (bounded).
      const dataReady = document.body.dataset.dashboardData === 'ready'
        ? Promise.resolve()
        : new Promise((resolve) => document.addEventListener('rct:dashboard-data-ready', resolve, { once: true }));
      await Promise.race([Promise.all([document.fonts?.ready, dataReady]), new Promise((resolve) => setTimeout(resolve, REVEAL_TIMEOUT_MS))]);
      if (fitFrame) { cancelAnimationFrame(fitFrame); fitFrame = 0; }
      fitLayout();
    } finally {
      $('dashboard-grid').classList.remove('dashboard-grid--loading');
      // Animation is only wanted for user drags and later content changes, not for the first paint.
      requestAnimationFrame(() => grid?.setAnimation(true));
    }
  }

  async function initLayout() {
    try {
      await buildLayout();
    } finally {
      await revealGrid();
    }
  }

  async function buildLayout() {
    grid = window.GridStack.init({
      column: 12,
      cellHeight: CELL_HEIGHT,
      margin: GRID_MARGIN,
      float: true, // no gravity: a tile stays in the free cell it is dropped on, in any row and column
      animate: false,
      disableDrag: true,
      disableResize: true,
      handle: '.dashboard-widget-header', // grab a tile by its header strip, like a Grafana panel
    }, '#dashboard-grid');

    let stored = null;
    try {
      const result = await api('dashboard-layout');
      stored = result.layout;
    } catch (error) {
      // A failed GET falls back to the template default like a missing/invalid stored layout.
      toast(messageFrom(error), 'danger');
    }
    savedLayout = mergeWithDefault(stored);
    applyLayout(savedLayout);
    renderAddWidgetList();

    fitLayout();
    observeContent();

    grid.on('change', onGridChange);
    grid.on('dragstop resizestop', scheduleFit);
    grid.on('resizestop', () => window.RCTDashboardForecast?.resize());
    $('dashboard-edit-toggle').addEventListener('click', () => setEditing(true));
    $('dashboard-edit-done').addEventListener('click', async () => {
      setEditing(false);
      $('dashboard-edit-toggle').disabled = true;
      try { await saveLayout(); } finally { $('dashboard-edit-toggle').disabled = false; }
    });
    // An Escape inside a modal (its own handler hides it before this one runs) must not also cancel the edit.
    document.addEventListener('keydown', (event) => {
      if (!editingNow || event.key !== 'Escape' || event.isComposing ||
        event.ctrlKey || event.metaKey || event.altKey || event.shiftKey ||
        (event.target instanceof Element && event.target.closest('input, textarea, [contenteditable], .modal')) ||
        document.querySelector('.modal.show')) return;
      cancelEditing();
    });
    // Positions are ignored by the stacked phone layout, so editing ends when the viewport shrinks
    // to it. Cancel like Escape (restore savedLayout) rather than just leaving editing: an unsaved
    // drag/resize must not stay visually in place after editing has ended.
    window.matchMedia(MOBILE_QUERY).addEventListener('change', (event) => { if (event.matches && editingNow) cancelEditing(); });
    // Deep link from the Inverters page.
    if (new URLSearchParams(location.search).get('manage') === 'inverters') {
      window.bootstrap.Modal.getOrCreateInstance($('inverters-modal')).show();
    }
    $('dashboard-reset-layout').addEventListener('click', resetLayout);
  }

  window.RCTDashboard = Object.freeze({ initLayout });
  document.dispatchEvent(new CustomEvent('rct:dashboard-ready'));
})();
