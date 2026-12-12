/**
 * Assistant mode — built-in chat surface for the CAM Desktop assistant
 * (docs/desktop/assistant-design.md). Native app mode since 0.2.48;
 * formerly the built-in `assistant` extension iframe view.
 *
 * Import-free on purpose: this module talks ONLY to
 * window.CamBridge.assistant (Electron preload → assistant-host.cjs in
 * the main process). No CamApi/state imports, so no `?v=` module-instance
 * coupling with the rest of the desktop renderer, and nothing breaks when
 * other desktop modules rev. The bridge owns the child process, threads,
 * config and credentials; this file is a pure renderer.
 *
 * Bridge availability: plain-browser / container WebUI sessions have no
 * CamBridge — assistantAvailable() reports false, app.js drops the mode
 * from MODES and hides the nav button, and mountAssistantMode() no-ops.
 */

const DEFAULT_URL = 'https://inference-api.example.com/v1';
const DEFAULT_MODEL = 'models/moonshotai/kimi-k3';

function bridge() {
  return (typeof window !== 'undefined' && window.CamBridge && window.CamBridge.assistant) || null;
}

export function assistantAvailable() {
  return !!bridge();
}

export function mountAssistantMode() {
  const A = bridge();
  if (!A) return; // nav button + panel stay hidden; nothing to wire.

  const $ = (id) => document.getElementById(id);

  /* ── tabs ── */
  const TABS = ['chat', 'threads', 'settings'];
  function showTab(which) {
    for (const t of TABS) {
      const btn = document.querySelector(`.settings-tab[data-asst-tab="${t}"]`);
      if (btn) btn.setAttribute('aria-pressed', t === which ? 'true' : 'false');
      const pane = $(`asst-pane-${t}`);
      if (pane) pane.hidden = t !== which;
    }
  }
  for (const t of TABS) {
    const btn = document.querySelector(`.settings-tab[data-asst-tab="${t}"]`);
    if (btn) btn.addEventListener('click', () => {
      showTab(t);
      if (t === 'threads') loadThreads();
    });
  }

  /* ── transcript ── */
  let cursor = 0;
  let configured = false;
  let streaming = false;
  let currentBubble = null;  // the in-flight assistant .msg element (LAZY —
                             // created by the first content event of a turn)
  let currentThink = null;   // its .think sub-element (reasoning text)
  const pendingUser = [];    // locally-rendered user texts awaiting their
                             // echoed 'user' event (dedupe on replay/push)
  const toolLines = new Map(); // toolCallId → tool .msg element (start/end collapse)

  function fmtStamp(ts) {
    const d = ts ? new Date(ts) : new Date();
    const pad = (n) => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function stampTime(el, ts) {
    const t = el && el.querySelector('.asst-msg-time');
    if (t) t.textContent = fmtStamp(ts);
  }
  function addMsg(kind, text, ts) {
    const el = document.createElement('div');
    el.className = 'asst-msg ' + kind;
    const who = { user: 'you', assistant: 'assistant', tool: 'tool', sys: 'system', error: 'error' }[kind] || kind;
    el.innerHTML = '<div class="asst-msg-who"></div><div class="asst-msg-body"></div>';
    el.querySelector('.asst-msg-who').textContent = who;
    const t = document.createElement('span');
    t.className = 'asst-msg-time';
    t.textContent = fmtStamp(ts);
    el.querySelector('.asst-msg-who').appendChild(t);
    el.querySelector('.asst-msg-body').textContent = text || '';
    $('asst-transcript').appendChild(el);
    $('asst-transcript').scrollTop = $('asst-transcript').scrollHeight;
    return el;
  }

  function ensureBubble() {
    if (!currentBubble) {
      currentBubble = addMsg('assistant', '');
      currentThink = null;
    }
    return currentBubble;
  }
  function setBubble(el, text) {
    el.querySelector('.asst-msg-body').textContent = text || '';
    $('asst-transcript').scrollTop = $('asst-transcript').scrollHeight;
  }
  function setThinking(el, text) {
    if (!currentThink) {
      currentThink = document.createElement('div');
      currentThink.className = 'asst-think';
      el.insertBefore(currentThink, el.querySelector('.asst-msg-body'));
    }
    currentThink.textContent = text || '';
    $('asst-transcript').scrollTop = $('asst-transcript').scrollHeight;
  }
  function updatePending() {
    $('asst-pending').hidden = !(streaming && !currentBubble);
  }

  let runSince = 0;
  let lastModel = '';
  function setStatus(status, model) {
    $('asst-status-dot').className = 'asst-dot ' + (status === 'idle' ? 'idle' : status === 'running' ? 'running' : (status === 'error' ? 'error' : ''));
    let text = status + (model ? ' · ' + model : '');
    if (status === 'running' && runSince) text += ' · ' + Math.max(1, Math.round((Date.now() - runSince) / 1000)) + 's';
    $('asst-status-text').textContent = text;
  }

  function applyEvent(ev) {
    if (ev.type === 'turn') {
      // Turn boundary: detach the current bubble (its content is complete);
      // the next thinking/delta opens a fresh one BELOW any tool lines.
      currentBubble = null;
      currentThink = null;
      updatePending();
    } else if (ev.type === 'thinking') {
      setThinking(ensureBubble(), ev.text);
      updatePending();
    } else if (ev.type === 'delta') {
      setBubble(ensureBubble(), ev.text);
      updatePending();
    } else if (ev.type === 'done') {
      if (currentBubble) {
        if (ev.text) setBubble(currentBubble, ev.text);
        // Replay path: a persisted stream replays through this same bubble
        // flow, so without this every past reply shows the REPLAY time after
        // a restart — pin the bubble to the event's own stamp.
        if (ev.ts) stampTime(currentBubble, ev.ts);
      } else if (ev.text) {
        addMsg('assistant', ev.text, ev.ts);
      }
      if (ev.errorMessage) addMsg('error', ev.errorMessage, ev.ts);
      currentBubble = null;
      currentThink = null;
      streaming = false;
      updatePending();
    } else if (ev.type === 'user') {
      // Own messages render instantly at send time; the echoed event is
      // skipped unless it arrives without a local render (transcript
      // restore after page navigation / app restart).
      const i = pendingUser.indexOf(ev.text);
      if (i >= 0) pendingUser.splice(i, 1);
      else addMsg('user', ev.text, ev.ts);
    } else if (ev.type === 'queued') {
      addMsg('sys', 'queued — will be answered after the current reply', ev.ts);
    } else if (ev.type === 'tool') {
      // One line per call: start writes "⟳ cam GET /api/…", end flips the
      // marker to ✓/✗ in place — no start/end pairs piling up.
      const label = `${ev.name || 'tool'}${ev.summary ? ' ' + ev.summary : ''}`;
      if (ev.phase === 'start') {
        const el = addMsg('tool', `⟳ ${label}`, ev.ts);
        toolLines.set(ev.id || label, el);
      } else {
        const key = ev.id || label;
        const el = toolLines.get(key);
        if (el) {
          const b = el.querySelector('.asst-msg-body');
          b.textContent = b.textContent.replace(/^⟳/, ev.isError ? '✗' : '✓') + (ev.isError ? ' (error)' : '');
          toolLines.delete(key);
        } else {
          addMsg('tool', `${ev.isError ? '✗' : '✓'} ${label}${ev.isError ? ' (error)' : ''}`, ev.ts);
        }
        $('asst-transcript').scrollTop = $('asst-transcript').scrollHeight;
      }
    } else if (ev.type === 'error') {
      addMsg('error', ev.error + (ev.detail ? ': ' + ev.detail : ''), ev.ts);
      currentBubble = null;
      currentThink = null;
      streaming = false;
      updatePending();
    } else if (ev.type === 'status') {
      if (ev.state === 'running') { streaming = true; runSince = runSince || Date.now(); }
      else { runSince = 0; streaming = false; }
      setStatus(ev.state, lastModel);
      updatePending();
    } else if (ev.type === 'sys') {
      // Host-side notices — informational one-liners in the transcript.
      addMsg('sys', ev.text || '', ev.ts);
    }
  }

  async function poll() {
    try {
      const r = await A.poll({ since: cursor });
      if (!r) return;
      for (const ev of (r.events || [])) {
        if (typeof ev.seq === 'number' && ev.seq <= cursor) continue; // push rail may have applied it already
        if (ev.seq > cursor) cursor = ev.seq;
        applyEvent(ev);
      }
      if (r.seq > cursor) cursor = r.seq;
      if (r.status) setStatus(r.status, lastModel);
    } catch (_) { /* bridge hiccup — next tick retries */ }
  }

  /* Server-push rail: the host broadcasts every event the moment it
   * exists (assistant:event → preload onEvent). Apply it immediately;
   * fall back to a poll resync when the seq says we missed one (e.g. the
   * panel was hidden mid-turn). */
  if (typeof A.onEvent === 'function') {
    A.onEvent((ev) => {
      if (ev && typeof ev.seq === 'number') {
        if (ev.seq <= cursor) return;
        if (ev.seq > cursor + 1) { poll(); return; }
        cursor = ev.seq;
      }
      applyEvent(ev);
    });
  }

  /* ── chat actions ── */
  function clearChatView() {
    $('asst-transcript').innerHTML = '';
    currentBubble = null;
    currentThink = null;
    pendingUser.length = 0;
    toolLines.clear();
    cursor = 0;
    updatePending();
  }

  async function waitForIdle(timeoutMs = 10000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const st = await A.status();
      if (st.status === 'idle') return true;
      if (st.status === 'error') throw { error: 'assistant_error', detail: st.lastError || 'unknown' };
      await new Promise((r) => setTimeout(r, 80));
    }
    throw { error: 'start_timeout', detail: 'assistant did not become ready in time' };
  }

  async function saveFromForm() {
    const apiUrl = $('asst-f-url').value.trim();
    const model = $('asst-f-model').value.trim();
    const token = $('asst-f-token').value; // blank = keep the saved token
    const r = await A.configure({ apiUrl, model, token });
    if (!r || !r.ok) throw { error: (r && r.error) || 'unknown', detail: (r && r.detail) || '' };
    configured = true;
    fillModels(r.models);
    $('asst-token-hint').textContent = 'token saved (encrypted) — leave blank to keep it';
    try { await A.start(); } catch (_) {}
    await waitForIdle();
    poll();
    return r;
  }

  async function sendCurrent() {
    const text = $('asst-input').value.trim();
    if (!text) return;
    if (!configured) {
      // First message: try to save & validate the current Settings form
      // instead of forcing the user to click Save & validate manually.
      try {
        const r = await saveFromForm();
        setSettingsStatus(`saved & validated — ${(r.models || []).length} model(s) available`, 'is-ok');
      } catch (e) {
        showTab('settings');
        setSettingsStatus((e.error || 'save failed') + (e.detail ? ': ' + e.detail : ''), 'is-error');
        return;
      }
    }
    const sentAt = Date.now();
    addMsg('user', text, sentAt);
    pendingUser.push(text);
    $('asst-input').value = '';
    streaming = true; // optimistic; the status events correct it
    updatePending();
    try {
      const r = await A.send({ text });
      if (r && r.ok === false) {
        streaming = false;
        updatePending();
        addMsg('error', 'send failed: ' + (r.error || 'unknown'));
      }
    } catch (e) {
      streaming = false;
      updatePending();
      addMsg('error', 'send failed: ' + (e && e.message || e));
    }
    poll();
  }
  $('asst-btn-send').addEventListener('click', sendCurrent);
  $('asst-input').addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendCurrent(); }
  });
  $('asst-btn-newchat').addEventListener('click', async () => {
    try {
      const r = await A.newChat();
      if (r && r.ok === false) { addMsg('error', 'new chat failed: ' + (r.error || 'unknown') + (r.detail ? ' — ' + r.detail : '')); return; }
    } catch (e) { addMsg('error', 'new chat failed: ' + (e && e.message || e)); return; }
    clearChatView();
    poll();
  });

  /* ── threads tab ── */
  async function loadThreads() {
    const el = $('asst-thread-list');
    const st = $('asst-thread-status');
    st.textContent = '';
    el.innerHTML = '<div class="form-hint">Loading…</div>';
    try {
      const r = await A.threads();
      const list = (r && r.threads) || [];
      if (!list.length) { el.innerHTML = '<div class="form-hint">No threads yet.</div>'; return; }
      el.innerHTML = '';
      for (const t of list.slice().reverse()) { // newest first
        const row = document.createElement('div');
        row.className = 'asst-thread-row' + (t.id === r.active ? ' active' : '');
        const when = String(t.updated_at || '').replace('T', ' ').slice(5, 16);
        row.innerHTML = '<div class="asst-thread-main"><span class="asst-thread-title"></span><span class="asst-thread-when"></span></div>'
          + '<button type="button" class="btn-secondary btn-sm asst-thread-del" title="Delete thread">✕</button>';
        row.querySelector('.asst-thread-title').textContent = t.title || 'New chat';
        row.querySelector('.asst-thread-when').textContent = when + (t.id === r.active ? ' · active' : '');
        row.querySelector('.asst-thread-main').addEventListener('click', async () => {
          const rr = await A.openThread(t.id);
          if (rr && rr.ok === false) { st.textContent = 'open failed: ' + (rr.error || '') + (rr.detail ? ' — ' + rr.detail : ''); return; }
          clearChatView();
          showTab('chat');
          poll();
        });
        row.querySelector('.asst-thread-del').addEventListener('click', async () => {
          const wasActive = t.id === r.active;
          const rr = await A.deleteThread(t.id);
          if (rr && rr.ok === false) { st.textContent = 'delete failed: ' + (rr.error || '') + (rr.detail ? ' — ' + rr.detail : ''); return; }
          if (wasActive) { clearChatView(); poll(); }
          loadThreads();
        });
        el.appendChild(row);
      }
    } catch (e) {
      el.innerHTML = '';
      st.textContent = 'load failed: ' + (e && e.message || e);
    }
  }

  /* ── settings tab ── */
  function setSettingsStatus(text, cls) {
    const el = $('asst-settings-status');
    el.textContent = text || '';
    el.className = 'settings-status' + (cls ? ' ' + cls : '');
  }

  /* Empty field + Tab (or just empty at save time, host-side) = default. */
  [['asst-f-url', DEFAULT_URL], ['asst-f-model', DEFAULT_MODEL]].forEach(([id, def]) => {
    $(id).addEventListener('keydown', (e) => {
      if (e.key === 'Tab' && !e.target.value.trim()) e.target.value = def;
    });
  });

  /* model dropdown: filtered, scrollable, anchored under the input */
  let modelList = [];
  function renderDrop(filter) {
    const drop = $('asst-model-drop');
    const q = String(filter || '').toLowerCase();
    const items = modelList.filter((m) => !q || m.toLowerCase().includes(q));
    drop.innerHTML = '';
    if (!items.length) {
      drop.innerHTML = '<div class="asst-model-empty">no matches — Fetch list to reload</div>';
    } else {
      for (const m of items.slice(0, 200)) {
        const d = document.createElement('div');
        d.className = 'asst-model-opt';
        d.textContent = m;
        d.title = m;
        d.addEventListener('mousedown', (e) => { // mousedown: fires before the input's blur
          e.preventDefault();
          $('asst-f-model').value = m;
          drop.hidden = true;
        });
        drop.appendChild(d);
      }
    }
    drop.hidden = false;
  }
  function fillModels(models) {
    modelList = Array.isArray(models) ? models : [];
    // Store only — the dropdown opens on focus/typing, never as a side
    // effect of Save/Fetch (a popup after save read as "not selected").
  }
  $('asst-f-model').addEventListener('focus', () => { if (modelList.length) renderDrop($('asst-f-model').value); });
  $('asst-f-model').addEventListener('input', () => renderDrop($('asst-f-model').value));
  $('asst-f-model').addEventListener('keydown', (e) => { if (e.key === 'Escape') $('asst-model-drop').hidden = true; });
  $('asst-f-model').addEventListener('blur', () => { setTimeout(() => { $('asst-model-drop').hidden = true; }, 120); });

  $('asst-btn-fetch-models').addEventListener('click', async () => {
    // Probe with the FORM values (unsaved edits included); a blank token
    // falls back to the saved one on the host side, a blank URL to the
    // default endpoint.
    const apiUrl = $('asst-f-url').value.trim();
    const token = $('asst-f-token').value;
    setSettingsStatus('fetching model list…');
    try {
      const r = await A.models({ apiUrl, token });
      if (r && r.ok) {
        fillModels(r.models);
        renderDrop($('asst-f-model').value); // explicit user ask: open the list
        setSettingsStatus(`${r.models.length} model(s) from endpoint`, 'is-ok');
      } else {
        setSettingsStatus((r && r.error) + (r && r.detail ? ': ' + r.detail : ''), 'is-error');
      }
    } catch (e) { setSettingsStatus('fetch failed: ' + (e && e.message || e), 'is-error'); }
  });

  $('asst-btn-save').addEventListener('click', async () => {
    setSettingsStatus('validating…');
    try {
      const r = await saveFromForm();
      setSettingsStatus(`saved & validated — ${(r.models || []).length} model(s) available`, 'is-ok');
    } catch (e) {
      setSettingsStatus((e.error || 'save failed') + (e.detail ? ': ' + e.detail : ''), 'is-error');
    }
  });

  /* Adaptive polling: fast while a turn streams (300 ms — near-realtime
     rendering), slow when idle (1.2 s). With the push rail this is only a
     resync fallback. The panel is never unmounted (mode switching only
     toggles `hidden`), so one scheduler for the app lifetime is correct. */
  function schedulePoll() {
    setTimeout(async () => { await poll(); schedulePoll(); }, streaming ? 300 : 1200);
  }

  /* ── boot ── */
  (async function boot() {
    try {
      const st = await A.status();
      configured = !!(st && st.configured);
      lastModel = (st && st.model) || '';
      const defUrl = (st && st.defaults && st.defaults.apiUrl) || DEFAULT_URL;
      const defModel = (st && st.defaults && st.defaults.model) || DEFAULT_MODEL;
      // Prefill with the defaults when nothing is saved yet — the user can
      // just paste a token and save.
      $('asst-f-url').value = (st && st.apiUrl) || defUrl;
      $('asst-f-model').value = lastModel || defModel;
      $('asst-token-hint').textContent = (st && st.hasToken) ? 'token saved (encrypted) — leave blank to keep it' : 'no token saved yet';
      setStatus((st && st.status) || 'stopped', lastModel);
      if (configured) {
        // Auto-validate the saved key on open; don't block startup on it.
        A.models({ apiUrl: $('asst-f-url').value, token: '' })
          .then((vr) => {
            if (vr && vr.ok) {
              fillModels(vr.models);
              setSettingsStatus(`validated — ${vr.models.length} model(s) available`, 'is-ok');
            } else {
              const detail = (vr && vr.detail) ? ': ' + vr.detail : '';
              addMsg('sys', `Saved key looks invalid (${(vr && vr.error) || 'unknown'}${detail}). Open Settings and check the token.`);
            }
          })
          .catch((e) => addMsg('sys', 'Could not validate saved key automatically: ' + (e && e.message || e)));
        if (st && (st.status === 'stopped' || st.status === 'error')) {
          try { await A.start(); } catch (_) {}
        }
      } else {
        addMsg('sys', 'Assistant is not configured yet — open the Settings tab, paste your token (URL and model are prefilled with the ACME defaults), and save.');
      }
    } catch (e) {
      addMsg('error', 'assistant bridge unavailable: ' + (e && e.message || e));
    }
    poll();
    schedulePoll();
  })();
}
