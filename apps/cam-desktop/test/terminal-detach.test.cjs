"use strict";

// Exercise the real close handlers with a fake bridge/timer, no browser/SSH.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const root = path.resolve(__dirname, "../../..");
const mobile = fs.readFileSync(path.join(root, "web/js/shared/terminal-mount.js"), "utf8");
const desktop = fs.readFileSync(path.join(root, "web/js/desktop/agent-console.js"), "utf8");

function harness() {
  const timers = new Map();
  let seq = 0;
  const state = { opens: 0, writes: [], statuses: [], removedKeys: [] };
  const bridge = {
    onData() { return () => {}; },
    onStatus(callback) { state.closed = callback; return () => {}; },
    async close() {},
  };
  const context = vm.createContext({
    console, Map, Set, Date, Promise,
    window: { addEventListener() {} }, document: { removeEventListener(...args) { state.removedKeys.push(args); } },
    setTimeout(fn) { const id = ++seq; timers.set(id, fn); return id; },
    clearTimeout(id) { timers.delete(id); },
    getTermBridge: () => bridge, isAgentHostEnabled: () => true,
    recordStatus(...args) { state.statuses.push(args); },
    mockOpen() { state.opens++; return Promise.resolve({ ok: true }); },
    syncBackground() {},
  });
  const entry = {
    agentId: "one", sessionId: "ssh-one", sessionState: "live", attachState: "ready",
    keepSessionAlive: true, hostEl: {}, agentRef: { id: "one" }, apiRef: {},
    term: { write(text) { state.writes.push(text); }, clear() {} },
  };
  return { timers, state, bridge, context, entry };
}

function mobileHarness() {
  const h = harness();
  vm.runInContext(mobile.replace(/^import .*;\r?$/gm, "").replace(/^export /gm, "") + `
    setTerminalStatus = recordStatus;
    syncMobileTerminalBackgroundKeepAlive = syncBackground;
    showTerminalEntry = () => {};
    remountTerminalContainer = () => { throw new Error('AFTER_MANUAL_RESET'); };
    createTerminalEntry = () => terminalSessions.get('one');
    globalThis.hooks = { terminalSessions, setupTerminalEvents, openTerminalForAgent,
      reattachTerminalForAgent, detachTerminalSession };
    globalBridge = getTermBridge();
  `, h.context);
  h.context.hooks.terminalSessions.set("one", h.entry);
  h.context.hooks.setupTerminalEvents();
  return h;
}

test("Mobile clean detach cancels retries, survives remount and permits explicit Reattach", async () => {
  const h = mobileHarness();
  h.state.closed({ sessionId: "ssh-one", kind: "closed", code: 0 });
  assert.equal(h.entry.sessionId, null);
  assert.equal(h.entry.manualDetached, true);
  assert.equal(h.entry.keepSessionAlive, false);
  assert.equal(h.timers.size, 0);
  const result = await h.context.hooks.openTerminalForAgent({}, { id: "one" }, {});
  assert.equal(result.error, "terminal_detached");
  assert.equal(h.timers.size, 0);
  await assert.rejects(h.context.hooks.reattachTerminalForAgent({}, { id: "one" }, {}), /AFTER_MANUAL_RESET/);
  assert.equal(h.entry.manualDetached, false);
  assert.equal(h.entry.keepSessionAlive, true);
});

for (const status of [
  { code: null, error: "network closed" }, {}, { code: 255 }, { code: 0, signal: "TERM" },
]) {
  test(`Mobile unexpected close schedules reconnect: ${JSON.stringify(status)}`, async () => {
    const h = mobileHarness();
    h.state.closed({ sessionId: "ssh-one", kind: "closed", ...status });
    assert.equal(h.entry.keepSessionAlive, true);
    assert.equal(h.timers.size, 1);
    assert.equal(h.entry.manualDetached, undefined);
    vm.runInContext("openTerminalForAgent = mockOpen;", h.context);
    await [...h.timers.values()][0]();
    assert.equal(h.state.opens, 1);
  });
}

test("Mobile explicit detach disables background reconnect before closing the channel", async () => {
  const h = mobileHarness();
  await h.context.hooks.detachTerminalSession("one");
  assert.equal(h.entry.manualDetached, true);
  assert.equal(h.entry.keepSessionAlive, false);
  assert.equal(h.entry.sessionId, null);
});

function segment(start, end) {
  const a = desktop.indexOf(start), b = desktop.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, start);
  return desktop.slice(a, b);
}
function desktopHarness() {
  const h = harness();
  Object.assign(h.context, {
    termBridge: () => h.bridge, termUnsubData: null, termUnsubStatus: null,
    termAgentId: null, terminalSessions: new Map([["one", h.entry]]),
    terminalEntryBySession: sid => sid === h.entry.sessionId ? h.entry : null,
    setTerminalAttachStatus: h.context.recordStatus,
    alog() {}, armRetryKeyHandler() {}, syncActiveTerminalEntry() {},
    _scheduleAutoReconnect() { h.state.opens++; },
  });
  vm.runInContext(segment("  function setupTerminalEvents()", "  async function reconnectTerminalEntry(") +
    "\nsetupTerminalEvents();", h.context);
  return h;
}

test("Desktop clean detach clears foreground/background retries and retry key", () => {
  const h = desktopHarness();
  h.entry._autoReconnectTimer = h.context.setTimeout(() => {});
  h.entry._bgRetryTimer = h.context.setTimeout(() => {});
  h.entry._retryKeyHandler = () => {};
  h.state.closed({ sessionId: "ssh-one", kind: "closed", code: 0 });
  assert.equal(h.entry.sessionState, "idle");
  assert.equal(h.entry.reconnectOffered, false);
  assert.equal(h.entry.manualDetached, true);
  assert.equal(h.timers.size, 0);
  assert.equal(h.state.opens, 0);
  assert.equal(h.state.removedKeys.length, 1);
});

test("Desktop unknown/network close preserves automatic retry", () => {
  const h = desktopHarness();
  h.state.closed({ sessionId: "ssh-one", kind: "closed", code: null, error: "network lost" });
  assert.equal(h.entry.sessionState, "dead");
  assert.equal(h.state.opens, 1);
});

test("Desktop view rerenders cannot reattach a normally detached terminal", async () => {
  const h = desktopHarness();
  h.context.selectedAgent = () => ({ id: "one" });
  h.context.ensureTerminal = () => true;
  h.context.showTerminalEntry = () => {};
  vm.runInContext(segment("  async function openTerminalForSelected(", "  function renderCachedOutput("), h.context);
  h.state.closed({ sessionId: "ssh-one", kind: "closed", code: 0 });
  const result = await h.context.openTerminalForSelected();
  assert.equal(result.error, "terminal_detached");
  assert.equal(h.entry.manualDetached, true);
  assert.equal(h.state.opens, 0);
});

test("Desktop already-queued automatic retries cannot reclaim a detached terminal", async () => {
  const h = desktopHarness();
  Object.assign(h.context, {
    AUTO_RECONNECT_DELAYS_TRANSPORT: [100], AUTO_RECONNECT_DELAYS_EXIT: [100],
    AUTO_RECONNECT_BG_INTERVAL_MS: 100, AUTO_RECONNECT_BG_FIRST_MS: 100,
    reconnectTerminalEntry: h.context.mockOpen,
  });
  vm.runInContext(segment("  function _scheduleAutoReconnect(", "  async function closeTerminalSession("), h.context);
  h.entry.sessionState = "dead";
  h.context._scheduleAutoReconnect(h.entry, { error: "network lost" });
  const foreground = [...h.timers.values()][0];
  h.state.closed({ sessionId: "ssh-one", kind: "closed", code: 0 });
  await foreground();
  assert.equal(h.state.opens, 0);
  h.entry.sessionState = "dead";
  h.context._startBackgroundRetry(h.entry);
  const background = [...h.timers.values()][0];
  h.entry.sessionState = "idle";
  await background();
  assert.equal(h.state.opens, 0);
});
