'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const source = fs.readFileSync(path.resolve(__dirname, '../../../web/js/shared/terminal-mount.js'), 'utf8');

function harness() {
  const writes = [], callbacks = [];
  let receive;
  const entry = {
    agentId: 'one', sessionId: 'ssh-one', suppressDisplay: true,
    bytesReceived: 20, liveText: '\x1b[HINITIAL SCREEN',
    term: { buffer: { active: { viewportY: 10, baseY: 10 } },
      write(text, cb) { writes.push(text); if (cb) callbacks.push(cb); },
      clear() { writes.push('CLEARED'); }, refresh() {},
      scrollToBottom() { writes.push('BOTTOM'); } },
  };
  const bridge = { onData(fn) { receive = fn; return () => {}; }, onStatus() { return () => {}; } };
  const context = vm.createContext({
    console, Map, Set, Date, Promise, window: { addEventListener() {} },
    setTimeout(fn) { return setImmediate(fn); }, clearTimeout() {},
    getTermBridge: () => bridge,
  });
  vm.runInContext(source.replace(/^import .*;\r?$/gm, '').replace(/^export /gm, '') + `
    globalBridge = getTermBridge();
    fitTerminalEntry = () => true;
    setTerminalStatus = () => {};
    setTerminalConnecting = () => {};
    updateTerminalSizeHint = () => {};
    syncMobileTerminalBackgroundKeepAlive = () => {};
    globalThis.hooks = { terminalSessions, revealTerminalBuffer, setupTerminalEvents };
    termAgentId = 'one';
  `, context);
  context.hooks.terminalSessions.set('one', entry);
  context.hooks.setupTerminalEvents();
  return { context, entry, writes, callbacks,
    receive: data => receive({ sessionId: entry.sessionId, data }) };
}

test('quiet first screen survives revealing at the same remote size', async () => {
  const h = harness();
  const done = h.context.hooks.revealTerminalBuffer(h.entry, {});
  await done;
  assert.equal(h.entry.bytesReceived, 20);
  assert.equal(h.entry.liveText, '\x1b[HINITIAL SCREEN');
  assert.deepEqual(h.writes.filter(w => w !== 'BOTTOM'), ['\x1b[HINITIAL SCREEN']);
  assert.equal(h.entry.suppressDisplay, false);
  assert.equal(h.entry.attachState, 'ready');
});

test('initial screen and concurrent updates are replayed exactly once, in order', async () => {
  const h = harness();
  h.receive('-BEFORE-REVEAL');
  const done = h.context.hooks.revealTerminalBuffer(h.entry, {});
  await done;
  h.receive('-AFTER-REVEAL');
  assert.deepEqual(h.writes.filter(w => w !== 'BOTTOM'), [
    '\x1b[HINITIAL SCREEN-BEFORE-REVEAL', '-AFTER-REVEAL',
  ]);
});

test('fresh output does not yank Mobile history browsing back to the bottom', () => {
  const h = harness();
  h.entry.suppressDisplay = false;
  h.receive('live');
  h.entry.term.buffer.active.viewportY = 2;
  h.callbacks.shift()();
  assert(!h.writes.includes('BOTTOM'));
});

test('Mobile output at the bottom still follows', () => {
  const h = harness();
  h.entry.suppressDisplay = false;
  h.receive('live'); h.callbacks.shift()();
  assert(h.writes.includes('BOTTOM'));
});
