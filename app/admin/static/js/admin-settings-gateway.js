//
// app/admin/static/js/admin-settings-gateway.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
//

'use strict';

  const gatewayFields = [
    { key: 'transport_mode', label: 'Enable inbound gateway', help: 'The inverter pushes its data to this service instead of being polled. Devices are managed on the dashboard (Inverters).', type: 'toggle' },
    { key: 'inbound_allowed_peers', label: 'Allowed peers', help: 'Required. IP addresses or CIDR networks of the inverters allowed to connect, comma separated. Every other peer is closed without a reply.', type: 'list' },
    { key: 'inbound_bind_address', label: 'Listen address', help: 'Address the inbound listener binds to.', type: 'text' },
    { key: 'inbound_port', label: 'Listen port', help: 'Port the inverter connects to, 1 to 65535. It must differ from the HTTP port.', type: 'number', min: 1, max: 65535 },
    { key: 'inbound_push_mode', label: 'Push mode', help: 'Receive only listens passively; Registered push also registers the push interval with the inverter.', type: 'select', options: [['receive_only', 'Receive only'], ['registered_push', 'Registered push']] },
    { key: 'inbound_pas_period_write', label: 'Write PAS period', help: 'Let the gateway write the push period register. Only with Registered push.', type: 'toggle' },
    { key: 'inbound_capture_enabled', label: 'Capture frames', help: 'Record raw frames for diagnostics.', type: 'toggle' },
  ];

  const gatewayKeys = new Set(gatewayFields.map((field) => field.key));
  const CONTAINER_INBOUND_NOTE = 'In a container the published Docker port (RCT_INBOUND_PORT in the compose file) must match this port; the compose file maps container port 8899.';
  let gatewayNode = null;

  function gatewayEnabled() { return settingsDraft.transport_mode === 'inbound'; }

  function gatewayFieldVisible(field) {
    if (field.key === 'transport_mode') return true;
    if (!gatewayEnabled()) return false;
    return field.key !== 'inbound_pas_period_write' || settingsDraft.inbound_push_mode === 'registered_push';
  }

  function gatewayPeersMissing() {
    return !Array.isArray(settingsDraft.inbound_allowed_peers) || settingsDraft.inbound_allowed_peers.length === 0;
  }

  function gatewayReady() { return !gatewayEnabled() || !gatewayPeersMissing(); }

  function gatewayChangedKeys() {
    return gatewayFields.filter((field) => Object.hasOwn(settingsDraft, field.key) && gatewayFieldVisible(field))
      .map((field) => field.key)
      .filter((key) => JSON.stringify(settingsDraft[key]) !== JSON.stringify(settingsCommitted[key]));
  }

  function gatewayDirty() { return page === 'tsdb' && gatewayChangedKeys().length > 0; }

  // The listener and send profile are built at startup, so a save that touches an active gateway restarts the service.
  function gatewayRestarts() {
    return gatewayEnabled() || settingsCommitted.transport_mode === 'inbound';
  }

  function queueGatewaySettings() {
    if (!gatewayDirty()) setSectionState('gateway', 'idle');
    else if (!gatewayReady()) setSectionState('gateway', 'incomplete', 'Not saved yet: Allowed peers is required while the inbound gateway is enabled.');
    else setSectionState('gateway', 'unsaved');
    refreshGatewayBar();
  }

  function refreshGatewayBar() {
    const apply = $('gateway-apply');
    if (!apply) return;
    apply.disabled = settingsSending || !gatewayDirty() || !gatewayReady();
    apply.setAttribute('aria-busy', String(settingsSending));
  }

  function rerenderGateway() {
    if (!gatewayNode?.isConnected) return;
    const next = buildGatewayCard();
    gatewayNode.replaceWith(next);
    gatewayNode = next;
    refreshGatewayBar();
  }

  function gatewayControl(field) {
    const isMode = field.key === 'transport_mode';
    const value = isMode ? gatewayEnabled() : settingsDraft[field.key];
    const { wrap, control: input } = buildFieldControl(field, value);
    if (field.key === 'inbound_port' && runningInContainer) wrap.querySelector('.form-text').textContent = `${field.help} ${CONTAINER_INBOUND_NOTE}`;
    input.addEventListener('change', () => {
      if (field.type === 'number') {
        const invalid = numberFieldInvalid(input, field);
        if (invalid) { reportInvalid(input, invalid); return; }
        clearInvalid(input);
        settingsDraft[field.key] = Number(input.value);
      } else if (isMode) settingsDraft.transport_mode = input.checked ? 'inbound' : 'outbound';
      else if (field.type === 'toggle') settingsDraft[field.key] = input.checked;
      else if (field.type === 'list') settingsDraft[field.key] = input.value.split(',').map((item) => item.trim()).filter(Boolean);
      else settingsDraft[field.key] = input.value;
      if (field.key === 'inbound_push_mode' && input.value !== 'registered_push') settingsDraft.inbound_pas_period_write = false;
      queueGatewaySettings();
      if (isMode || field.key === 'inbound_push_mode') preserveFocus(rerenderGateway);
    });
    return wrap;
  }

  function buildGatewayCard() {
    const section = element('section', 'card gateway-card');
    const body = element('div', 'card-body');
    body.append(element('h2', 'h5 mb-2', 'Inbound Push Gateway'));
    for (const field of gatewayFields) {
      if (Object.hasOwn(settingsDraft, field.key) && gatewayFieldVisible(field)) body.append(gatewayControl(field));
    }
    body.append(buildApplyBar('gateway', { onApply: () => { applyGateway().catch((error) => toast(messageFrom(error), 'danger')); } }));
    section.append(body);
    return section;
  }

  function renderGatewayCard() {
    if (!Object.hasOwn(settingsDraft, 'transport_mode')) { gatewayNode = null; return null; }
    gatewayNode = buildGatewayCard();
    return gatewayNode;
  }

  async function applyGateway() {
    if (settingsSending) return;
    if (!gatewayReady()) { queueGatewaySettings(); return; }
    const keys = gatewayChangedKeys();
    if (!keys.length) return;
    if (gatewayRestarts() && !(await confirmAction({
      title: 'Apply gateway settings?',
      message: 'The service restarts for a few seconds to apply the inbound gateway settings. The inverter session reconnects afterwards.',
      confirmLabel: 'Apply and restart',
    }))) return;
    for (const key of keys) pendingKeys.add(key);
    setSectionState('gateway', 'unsaved');
    await flushSettings({ sections: ['gateway'] });
    refreshGatewayBar();
  }
