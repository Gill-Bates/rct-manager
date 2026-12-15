//
// app/admin/static/js/admin-inbound.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
//

'use strict';
  const INBOUND_INTERVAL_MS = 10000;
  const INBOUND_TIMEOUT_MS = 8000;
  let inboundTimer = null;
  let inboundBusy = false;
  const inboundTime = (value) => {
    if (!value) return 'n/a';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
  };
  const inboundNumber = (value) => (Number.isFinite(Number(value)) ? new Intl.NumberFormat().format(Number(value)) : 'n/a');
  // One row cell with its column name in data-label for the stacked phone layout.
  function inboundCell(label, text) {
    const cell = element('td');
    cell.dataset.label = label;
    cell.append(element('span', 'data-table-stack-value', text));
    return cell;
  }
  function inboundEmptyRow(columns, text) {
    const row = element('tr');
    const cell = element('td', 'text-secondary', text);
    cell.colSpan = columns;
    row.append(cell);
    return row;
  }
  function gatesText(report) {
    const gates = report.gates;
    if (!gates) return 'Not available';
    const parts = Object.entries(gates).map(([gate, item]) => `${gate} ${item.state}`);
    const unverified = Object.entries(report.features || {}).filter(([, state]) => state !== 'verified').map(([name]) => name);
    const note = unverified.length ? `; unverified: ${unverified.join(', ')}` : '';
    return `${parts.join(', ')}${note}`;
  }
  function eventsText(events) {
    if (!events || !events.enabled) return 'Disabled';
    const dropped = Object.entries(events.dropped || {}).map(([reason, count]) => `${reason} ${inboundNumber(count)}`).join(', ');
    const fill = events.spool_enabled && events.spool_limit ? ` of ${inboundNumber(events.spool_limit)} (${events.spool_fill_percent} %)` : '';
    const spool = events.spool_enabled ? `, spooled ${inboundNumber(events.spooled)}${fill}, in memory ${inboundNumber(events.pending_in_memory)}` : '';
    const state = [events.export_failing ? `export failing (${inboundNumber(events.export_failures)} attempts)` : '',
      events.spool_failing ? 'spool write failing' : ''].filter(Boolean).join(', ');
    return `Queue ${inboundNumber(events.queue_length)}, exported ${inboundNumber(events.exported)}, `
      + `pushes ok ${inboundNumber(events.pushes_ok)} / failed ${inboundNumber(events.pushes_error)}, `
      + `dropped ${dropped || 'none'}${spool}${state ? `; ${state}` : ''}`;
  }
  function profileTexts(profile) {
    if (!profile) return ['n/a', 'n/a'];
    const classes = (profile.allowed_frame_classes || []).join(', ') || 'none';
    // The server text states whether the profile sends; an active profile is never called passive.
    const profileText = `${(profile.profile || []).join(' + ')} (${profile.description}); allowed frame classes: ${classes}`;
    return [profileText, profile.sends_to_inverter ? 'Yes' : 'No'];
  }
  function renderInboundCard(report) {
    const inbound = report.transport_mode === 'inbound';
    const events = report.event_export || {};
    const card = $('inbound-card');
    card.hidden = !(inbound || events.enabled);
    if (card.hidden) return;
    const listener = report.listener || {};
    const [profileText, sendsText] = profileTexts(report.send_profile);
    $('inbound-mode').textContent = inbound ? 'Inbound (the inverter connects to this gateway)' : 'Outbound';
    $('inbound-profile').textContent = profileText;
    $('inbound-sends').textContent = sendsText;
    $('inbound-listener').textContent = inbound
      ? `${listener.listening ? 'Listening' : 'Not listening'} on ${listener.bind_address}:${listener.port}` : 'Not used in outbound mode';
    $('inbound-sessions').textContent = inbound && report.sessions ? `${report.sessions.active} of ${report.sessions.limit}` : 'n/a';
    $('inbound-gates').textContent = gatesText(report);
    $('inbound-events').textContent = eventsText(events);
    const findings = report.audit_findings || [];
    const box = $('inbound-findings');
    box.hidden = findings.length === 0;
    box.textContent = findings.length
      ? `Audit findings: ${findings.map((item) => `${item.kind}${item.device_id ? ` (${item.device_id})` : ''}`).join(', ')}`
      : '';
    const rows = (report.devices || []).map((device) => {
      const row = element('tr');
      row.append(
        inboundCell('Inverter', device.device_id),
        inboundCell('Source IP', device.connected ? device.peer : 'not connected'),
        inboundCell('Connected since', inboundTime(device.connected_since)),
        inboundCell('Epoch', inboundNumber(device.epoch)),
        inboundCell('Frames valid', inboundNumber(device.frames_valid)),
        inboundCell('CRC failed', inboundNumber(device.frames_crc_failed)),
        inboundCell('Framing failed', inboundNumber(device.frames_framing_failed)),
        inboundCell('Discarded bytes', inboundNumber(device.discarded_bytes)),
        inboundCell('Last telemetry', inboundTime(device.last_telemetry)),
        inboundCell('Registrations', inboundNumber(device.periodic_registrations)),
      );
      return row;
    });
    $('inbound-devices').replaceChildren(...(rows.length ? rows : [inboundEmptyRow(10, 'No inverters configured.')]));
  }
  function rangesText(missing) {
    const ranges = (missing && missing.ranges) || [];
    if (!ranges.length) return 'none';
    const text = ranges.map((range) => `${inboundTime(range.start)} to ${inboundTime(range.end)}`).join('; ');
    return missing.ranges_truncated ? `${text}; more not shown` : text;
  }
  function renderHistoryCard(report) {
    const card = $('history-card');
    const devices = report.history || [];
    card.hidden = devices.length === 0 && !report.retention_extension;
    if (card.hidden) return;
    const notes = [];
    const rows = [];
    for (const device of devices) {
      if (device.channel_unverified) notes.push(`${device.device_id}: the history channel is unverified (gate G3 is not go)`);
      if (device.identity_mismatch) notes.push(`${device.device_id}: the inverter serial number changed`);
      for (const series of device.series || []) {
        const row = element('tr');
        const findings = `${inboundNumber(series.collisions)} collisions, ${inboundNumber(series.consistency_findings)} consistency`;
        row.append(
          inboundCell('Inverter', device.device_id),
          inboundCell('Series', series.name),
          inboundCell('Family', series.family),
          inboundCell('Status', series.status),
          inboundCell('Earliest', inboundTime(series.earliest)),
          inboundCell('Latest', inboundTime(series.latest)),
          inboundCell('Missing records', inboundNumber(series.missing_records)),
          inboundCell('Open missing ranges', rangesText(series.missing)),
          inboundCell('Findings', findings),
        );
        rows.push(row);
      }
    }
    $('history-note').textContent = notes.join('. ');
    $('history-series').replaceChildren(...(rows.length ? rows : [inboundEmptyRow(9, 'No logger series discovered yet.')]));
    const extension = report.retention_extension;
    $('history-extension').hidden = !extension;
    if (extension) {
      $('history-extension-text').textContent = `A retention extension waits for approval: ${inboundNumber(extension.recoverable_records)} `
        + 'records are still recoverable from the inverter; the rest is no longer available there.';
    }
  }
  async function loadInbound() {
    if (inboundBusy) return;
    inboundBusy = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), INBOUND_TIMEOUT_MS);
    try {
      const report = await api('inbound', { background: true, signal: controller.signal });
      renderInboundCard(report);
      renderHistoryCard(report);
    } catch {
      // The card is supplementary; the next tick retries and api() already reports a lost connection.
    } finally {
      clearTimeout(timeout);
      inboundBusy = false;
    }
  }
  function scheduleInbound() {
    clearTimeout(inboundTimer);
    inboundTimer = setTimeout(() => {
      if (!document.hidden) loadInbound().finally(scheduleInbound);
      else scheduleInbound();
    }, pollDelay(INBOUND_INTERVAL_MS));
  }
  async function approveRetentionExtension(button) {
    const accepted = await confirmAction({
      title: 'Approve retention extension?',
      message: 'The planner will then fetch the records of the extended range that the inverter still holds.',
      confirmLabel: 'Approve',
    });
    if (!accepted) { button.focus(); return; }
    button.disabled = true;
    try {
      await api('history/approve-extension', { method: 'POST' });
      toast('Retention extension approved.');
      await loadInbound();
    } catch (error) {
      toast(messageFrom(error), 'danger');
    } finally {
      button.disabled = false;
    }
  }
  function initInboundCard() {
    const approve = $('history-extension-approve');
    approve?.addEventListener('click', () => { approveRetentionExtension(approve); });
    loadInbound().finally(scheduleInbound);
  }
