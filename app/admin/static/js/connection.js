//
// app/admin/static/js/connection.js
// Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
// SPDX-License-Identifier: MPL-2.0
//

// Server connection monitor: a heartbeat probes /health, and after repeated failures a blocking
// "Connection lost" modal is shown while a backed-off probe waits for the server to return.
(() => {
  'use strict';

  const RECONNECT_PROBE_TIMEOUT_MS = 10000;
  const DEBUG = window.RCT_DEBUG === true;

  let reconnectModal = null;
  let activeController = null;
  let loginRedirected = false;
   let pageHidden = document.visibilityState === 'hidden';
   let requestEpoch = 0;

  const reconnectState = {
    active: false,
    timer: null,
    inFlight: false,
    delayMs: 2000,
    // /health is token-free and answers 200 until the shutdown begins, so it needs no session.
    pingUrl: '/health',
    failCount: 0,
    failThreshold: 3,
    attempts: 0,
    lastCheck: null,
  };

  // Set by RCTReconnect.applying(): the service re-binds its listener in the background, so the
  // outage is expected. An answer only counts once the service was seen down (or the wait is over).
  const APPLY_GRACE_MS = 25000;
  const APPLY_PATIENCE_MS = 60000;
  const applyState = { active: false, target: null, startedAt: 0, sawDown: false };

  const heartbeatState = {
    timer: null,
    delayMs: 15000,
    timeoutMs: 4000,
    inFlight: false,
  };

  // Consumers of rct:reconnect:start/stop must unregister their own listeners on teardown.
  window.RCTReconnect = Object.freeze({
    isActive: () => reconnectState.active,
    start: () => startReconnectMode(true),
    applying: beginApplying,
    stop: stopReconnectMode,
    destroy: destroyReconnect,
  });

  function getReconnectModal() {
    if (reconnectModal) return reconnectModal;
    const element = document.getElementById('reconnect-modal');
    if (!element || !window.bootstrap?.Modal) return null;
    reconnectModal = new window.bootstrap.Modal(element);
    // Bootstrap ignores hide() while the show transition runs, so a very fast recovery would
    // leave the modal stuck open; close it as soon as the transition has finished.
    element.addEventListener('shown.bs.modal', () => {
      if (!reconnectState.active) safeHideModal(reconnectModal);
    });
    return reconnectModal;
  }

  function redirectToLoginIfNeeded() {
    if (loginRedirected) return;
    if (!window.location.pathname.startsWith('/login')) {
      loginRedirected = true;
      clearDashboardSnapshot();
      window.location.replace('/login');
    }
  }

  function safeHideModal(modal) {
    try {
      document.activeElement?.blur();
      modal?.hide();
    } catch (error) {
      debugError('modal hide failed', error);
    }
  }

  function abortActiveProbe() {
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
  }

  async function fetchPing({ timeoutMs = 0 } = {}) {
    abortActiveProbe();
    const controller = new AbortController();
    activeController = controller;
    const timeoutId = timeoutMs > 0 ? setTimeout(() => controller.abort(), timeoutMs) : null;
    try {
      return await fetch(reconnectState.pingUrl, {
        method: 'GET',
        ...(applyState.target ? { mode: 'no-cors' } : {}), // another origin: only "it answers" is visible
        headers: { 'Cache-Control': 'no-cache' },
        credentials: 'same-origin',
        cache: 'no-store',
        signal: controller.signal,
      });
    } finally {
      if (timeoutId) clearTimeout(timeoutId);
      if (activeController === controller) activeController = null;
    }
  }

   function reloadPage() {
     resetApplyState();
    clearReconnectTimer();
    clearHeartbeatTimer();
    window.location.reload();
  }

  function handlePingResponse(response) {
     if (response.status === 401) {
       resetApplyState();
       clearReconnectTimer();
       clearHeartbeatTimer();
       redirectToLoginIfNeeded();
      return 'handled';
    }
    if (response.ok || response.type === 'opaque') {
      if (applyState.active && !applyState.sawDown && Date.now() - applyState.startedAt < APPLY_GRACE_MS) {
        return 'error'; // still the old listener: keep waiting for the switch
      }
       if (applyState.target) {
         const target = applyState.target;
         resetApplyState();
         window.location.replace(`${target}${window.location.pathname}`);
        return 'handled';
      }
      if (reconnectState.active) {
        // The server is back: reload so the page starts from fresh state instead of resuming stale.
        reloadPage();
        return 'handled';
      }
      stopReconnectMode();
      return 'handled';
    }
     if (applyState.active) applyState.sawDown = true;
     return 'error';
  }

  function debugError(context, error) {
    if (error instanceof DOMException && error.name === 'AbortError') return;
    if (DEBUG) console.debug(`[reconnect] ${context}:`, error);
  }

  function clearReconnectTimer() {
    if (reconnectState.timer) {
      clearTimeout(reconnectState.timer);
      reconnectState.timer = null;
    }
  }

  function clearHeartbeatTimer() {
    if (heartbeatState.timer) {
      clearTimeout(heartbeatState.timer);
      heartbeatState.timer = null;
    }
  }

  function scheduleHeartbeat(delay = heartbeatState.delayMs) {
    clearHeartbeatTimer();
    if (reconnectState.active || pageHidden || document.visibilityState === 'hidden') return;
    heartbeatState.timer = setTimeout(heartbeatCheck, delay);
  }

  function scheduleCompensatedHeartbeat(startedAt) {
    const elapsed = performance.now() - startedAt;
    scheduleHeartbeat(Math.max(1000, heartbeatState.delayMs - elapsed));
  }

  function updateReconnectHint() {
    const hint = document.getElementById('reconnect-hint');
    if (!hint) return;
    if (applyState.active && Date.now() - applyState.startedAt > APPLY_PATIENCE_MS) {
      const where = applyState.target || window.location.origin;
      hint.textContent = `Still waiting for the service at ${where}. If that address is not reachable from this browser, open it directly.`;
      return;
    }
    hint.textContent = reconnectState.lastCheck
      ? `Attempt ${reconnectState.attempts}, last check ${reconnectState.lastCheck.toLocaleTimeString(undefined)}.`
      : 'Waiting for the first attempt …';
  }

   function stopReconnectMode() {
    // An unrelated successful API request cannot confirm the listener switch.
     if (applyState.active) return;
     resetApplyState();
    clearReconnectTimer();
    reconnectState.active = false;
    reconnectState.inFlight = false;
    reconnectState.delayMs = 2000;
    reconnectState.failCount = 0;
    document.body?.classList.remove('is-reconnecting');
    if (reconnectModal) safeHideModal(reconnectModal);
    window.dispatchEvent(new CustomEvent('rct:reconnect:stop'));
    scheduleHeartbeat();
  }

   async function probeReconnect() {
    if (!reconnectState.active) return;
    if (reconnectState.inFlight) return;
    if (navigator.onLine === false) {
      clearReconnectTimer();
      reconnectState.delayMs = Math.min(Math.round(reconnectState.delayMs * 1.5), 30000);
      reconnectState.timer = setTimeout(probeReconnect, reconnectState.delayMs);
      return;
    }

    clearReconnectTimer();
     reconnectState.inFlight = true;
     const epoch = requestEpoch;
     try {
       const response = await fetchPing({ timeoutMs: RECONNECT_PROBE_TIMEOUT_MS });
       if (epoch !== requestEpoch) return;
       if (handlePingResponse(response) === 'handled') return;
     } catch (error) {
       if (epoch !== requestEpoch) return;
      // Keep polling while the server is down.
      if (applyState.active) applyState.sawDown = true;
      debugError('probe error', error);
     } finally {
       if (epoch === requestEpoch) {
         reconnectState.inFlight = false;
         reconnectState.attempts++;
         reconnectState.lastCheck = new Date();
         updateReconnectHint();
       }
     }

    if (reconnectState.active && !pageHidden) {
      const jitter = 0.8 + (Math.random() * 0.4);
      reconnectState.delayMs = Math.min(Math.round(reconnectState.delayMs * 1.5 * jitter), 30000);
      reconnectState.timer = setTimeout(probeReconnect, reconnectState.delayMs);
    }
  }

  async function heartbeatCheck() {
    const startedAt = performance.now();

    if (reconnectState.active || pageHidden || document.visibilityState === 'hidden' || heartbeatState.inFlight) {
      scheduleHeartbeat();
      return;
    }

    if (navigator.onLine === false) {
      startReconnectMode(true);
      return;
    }

     heartbeatState.inFlight = true;
     const epoch = requestEpoch;
     try {
       const response = await fetchPing({ timeoutMs: heartbeatState.timeoutMs });
       if (epoch !== requestEpoch) return;
      if (handlePingResponse(response) === 'handled') {
        if (response.ok) {
          reconnectState.failCount = 0;
          scheduleCompensatedHeartbeat(startedAt);
        }
        return;
      }
     } catch (error) {
       if (epoch !== requestEpoch) return;
      if (!startReconnectMode()) scheduleCompensatedHeartbeat(startedAt);
      debugError('heartbeat error', error);
      return;
     } finally {
       if (epoch === requestEpoch) heartbeatState.inFlight = false;
    }

    if (!startReconnectMode()) scheduleCompensatedHeartbeat(startedAt);
  }

  // Calm status for an intended switch: the page keeps its state and reloads once the service answers.
   function beginApplying(target) {
     if (applyState.active) return;
     requestEpoch++;
     abortActiveProbe();
     heartbeatState.inFlight = false;
     reconnectState.inFlight = false;
    applyState.active = true;
    applyState.target = target || null;
    applyState.startedAt = Date.now();
    applyState.sawDown = false;
    reconnectState.pingUrl = applyState.target ? `${applyState.target}/health` : '/health';
    const title = document.getElementById('reconnect-title');
    const text = document.getElementById('reconnect-text');
    if (title) title.textContent = 'Applying settings …';
    if (text) text.textContent = 'The service is switching over. This page reconnects and reloads automatically.';
     startReconnectMode(true);
     if (reconnectState.active) void probeReconnect();
  }

  function startReconnectMode(force = false) {
    if (reconnectState.active) return true;
    if (!force) reconnectState.failCount++;
    if (!force && reconnectState.failCount < reconnectState.failThreshold) return false;

    enterReconnectMode();
    void probeReconnect();
    return true;
  }

  function enterReconnectMode() {
    reconnectState.active = true;
    reconnectState.inFlight = false;
    reconnectState.attempts = 0;
    reconnectState.lastCheck = null;
    updateReconnectHint();
    clearHeartbeatTimer();
    document.body?.classList.add('is-reconnecting');

    // Stale toasts would describe a connection that is gone; the modal is the one message now.
    document.getElementById('toast-region')?.replaceChildren();

    getReconnectModal()?.show();
    window.dispatchEvent(new CustomEvent('rct:reconnect:start'));
  }

  function onVisibilityChange() {
    pageHidden = document.visibilityState === 'hidden';
    if (reconnectState.active) {
      // A probe that ended while hidden schedules no retry; resume it on return (an in-flight probe
      // reschedules itself, and probeReconnect() ignores a second concurrent call).
      if (!pageHidden) {
        clearReconnectTimer();
        void probeReconnect();
      }
      return;
    }
    if (document.visibilityState === 'visible') scheduleHeartbeat(1000);
    else clearHeartbeatTimer();
  }

  function onOnline() {
    if (reconnectState.active) {
      clearReconnectTimer();
      void probeReconnect();
      return;
    }
    scheduleHeartbeat(500);
  }

  function onOffline() {
    if (reconnectState.active) return;
    startReconnectMode(true);
  }

  function onPageShow(event) {
    // onPageHide() always stops the heartbeat (bfcache or not), so any pageshow that leaves the
    // document visible must resume it — not only a bfcache restore (event.persisted). Guarding on
    // persisted alone left the heartbeat dead after a plain pagehide/pageshow pair (JS-05).
    if (document.visibilityState === 'hidden') return;
    pageHidden = false;
    if (reconnectState.active) {
      void probeReconnect();
      return;
    }
    scheduleHeartbeat(1000);
  }

   function onPageHide() {
     pageHidden = true;
     requestEpoch++;
    abortActiveProbe();
    clearHeartbeatTimer();
    clearReconnectTimer();
    heartbeatState.inFlight = false;
    reconnectState.inFlight = false;
  }

   function destroyReconnect() {
     resetApplyState();
    clearHeartbeatTimer();
    clearReconnectTimer();
    reconnectState.active = false;
    reconnectState.inFlight = false;
    reconnectState.delayMs = 2000;
    reconnectState.failCount = 0;
    heartbeatState.inFlight = false;
    pageHidden = false;
    document.body?.classList.remove('is-reconnecting');
    if (reconnectModal) {
      safeHideModal(reconnectModal);
      reconnectModal.dispose();
      reconnectModal = null;
   }

    document.removeEventListener('visibilitychange', onVisibilityChange);
    window.removeEventListener('online', onOnline);
    window.removeEventListener('offline', onOffline);
    window.removeEventListener('pageshow', onPageShow);
     window.removeEventListener('pagehide', onPageHide);
   }

  function resetApplyState() {
    requestEpoch++;
    abortActiveProbe();
    Object.assign(applyState, { active: false, target: null, startedAt: 0, sawDown: false });
    reconnectState.pingUrl = '/health';
    reconnectState.inFlight = false;
    heartbeatState.inFlight = false;
  }

  document.addEventListener('visibilitychange', onVisibilityChange);
  window.addEventListener('online', onOnline);
  window.addEventListener('offline', onOffline);
  window.addEventListener('pageshow', onPageShow);
  window.addEventListener('pagehide', onPageHide);

  scheduleHeartbeat();
})();
