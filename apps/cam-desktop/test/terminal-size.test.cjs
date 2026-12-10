'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const root = path.resolve(__dirname, '../../..');
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
const mobile = read('web/js/shared/terminal-mount.js');
const desktop = read('web/js/desktop/agent-console.js');
function section(source, start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert(a >= 0 && b > a, start);
  return source.slice(a, b);
}

function mobileHarness() {
  const timers = new Map(), sends = [], acknowledgements = [];
  const state = { width: 300, height: 160, visible: true, hold: false, reject: false };
  let seq = 0;
  class Terminal {
    constructor() { this.cols = 80; this.rows = 24; this.options = {}; }
    open() {} onData() {} loadAddon() {} refresh() {}
    onResize(fn) { this.resized = fn; }
    resize(cols, rows) { this.cols = cols; this.rows = rows; this.resized({ cols, rows }); }
  }
  const bridge = { resize(args) {
    sends.push(args);
    if (state.hold) return new Promise(resolve => acknowledgements.push(resolve));
    return Promise.resolve({ ok: !state.reject });
  } };
  const context = vm.createContext({
    console, Date, Map, Set, Promise, state, window: { Terminal, addEventListener() {} },
    document: { createElement: () => ({ style: {}, dataset: {} }) },
    setTimeout(fn) { const id = ++seq; timers.set(id, fn); return id; },
    clearTimeout: id => timers.delete(id), getTermBridge: () => bridge,
  });
  vm.runInContext(mobile.replace(/^import .*;\r?$/gm, '').replace(/^export /gm, '') + `
    globalBridge = getTermBridge(); termAgentId = 'one';
    terminalViewportPixels = () => ({ width: state.width, height: state.height });
    terminalMeasuredCellSize = () => ({ width: 10, height: 20 });
    terminalEntryCanAutoResize = () => state.visible;
    applyTerminalAppearance = () => {}; applyMobileTerminalFont = () => {};
    updateTerminalSizeHint = () => {};
    globalThis.hooks = { createTerminalEntry, fitTerminalEntry, terminalSessions };
  `, context);
  const entry = context.hooks.createTerminalEntry({ id: 'one' }, { appendChild() {} });
  entry.sessionId = 'old';
  entry.fit = { proposeDimensions: () => ({ cols: Math.floor(state.width / 10), rows: Math.floor(state.height / 20) }) };
  const tick = async () => {
    const pending = [...timers.values()]; timers.clear();
    pending.forEach(fn => { void fn(); });
    await Promise.resolve(); await Promise.resolve();
  };
  return { context, entry, state, sends, acknowledgements, tick,
    fit: opts => context.hooks.fitTerminalEntry(entry, opts) };
}

test('Mobile narrow/short/landscape sizes use measured cells, not fixed row/column floors', async () => {
  const h = mobileHarness();
  for (const [width, height, cols, rows] of [[300,160,30,8], [180,80,18,4], [800,200,80,10], [360,600,36,30]]) {
    Object.assign(h.state, { width, height }); h.fit(); await h.tick();
    assert.deepEqual([h.entry.term.cols, h.entry.term.rows], [cols, rows]);
    assert.deepEqual([h.sends.at(-1).cols, h.sends.at(-1).rows], [cols, rows]);
  }
});

test('Mobile local-only fit never releases the native output gate', async () => {
  const h = mobileHarness(); h.fit({ notifyRemote: false }); await h.tick();
  assert.equal(h.sends.length, 0);
});

test('Mobile repeated fits coalesce; acknowledged same-size fits do nothing', async () => {
  const h = mobileHarness();
  for (const width of [300,400,500]) { h.state.width = width; h.fit(); }
  await h.tick(); assert.equal(h.sends.length, 1); assert.equal(h.sends[0].cols, 50);
  h.fit(); await h.tick(); assert.equal(h.sends.length, 1);
});

test('Mobile serializes slow resize replies and then sends the latest grid', async () => {
  const h = mobileHarness(); h.state.hold = true;
  h.fit(); await h.tick();
  h.state.width = 500; h.fit(); await h.tick();
  h.state.width = 600; h.fit(); await h.tick();
  assert.equal(h.sends.length, 1);
  h.acknowledgements.shift()({ ok: true }); await h.tick(); await h.tick();
  assert.deepEqual(h.sends.map(s => s.cols), [30,60]);
  h.acknowledgements.shift()({ ok: true }); await h.tick();
});

test('Mobile failed resize stays unacknowledged and the next fit retries', async () => {
  const h = mobileHarness(); h.state.reject = true;
  h.fit(); await h.tick(); assert.equal(h.entry._notifiedCols, undefined);
  h.state.reject = false; h.fit(); await h.tick();
  assert.equal(h.sends.length, 2); assert.equal(h.entry._notifiedCols, 30);
});

test('Mobile hidden/zero layouts do not resize; returning sends the current size', async () => {
  const h = mobileHarness(); h.fit(); h.state.visible = false; await h.tick();
  assert.equal(h.sends.length, 0);
  Object.assign(h.state, { width: 0, height: 0, visible: true });
  assert.equal(h.fit(), false); await h.tick(); assert.equal(h.sends.length, 0);
  Object.assign(h.state, { width: 300, height: 100 }); h.fit(); await h.tick();
  assert.deepEqual([h.sends[0].cols, h.sends[0].rows], [30,5]);
});

test('Mobile old-channel resize cannot mutate a reconnected channel', async () => {
  const h = mobileHarness(); h.fit(); h.entry.sessionId = 'new'; await h.tick();
  assert.equal(h.sends.length, 0); h.fit(); await h.tick();
  assert.equal(h.sends[0].sessionId, 'new');
});

test('Mobile old in-flight acknowledgement cannot confirm a new channel size', async () => {
  const h = mobileHarness(); h.state.hold = true;
  h.fit(); await h.tick();
  h.entry.sessionId = 'new'; h.state.width = 500; h.fit(); await h.tick();
  assert.equal(h.sends.length, 1);
  h.acknowledgements.shift()({ ok: true }); await h.tick(); await h.tick();
  assert.equal(h.entry._notifiedSession, undefined);
  assert.deepEqual(h.sends.map(s => [s.sessionId, s.cols]), [['old',30],['new',50]]);
  h.acknowledgements.shift()({ ok: true }); await h.tick();
  assert.equal(h.entry._notifiedSession, 'new');
});

test('Desktop recovery respects FitAddon padding/scrollbar measurement and short height', () => {
  const context = vm.createContext({ TERMINAL_MIN_NOTIFY_WIDTH: 120,
    terminalMeasuredCellSize: () => ({ width: 10, height: 20 }) });
  vm.runInContext(section(desktop, '  function recoverTinyTerminalSize(', '  function fitTerminalAndNotify('), context);
  const term = { cols: 80, rows: 24, resize(cols, rows) { this.cols = cols; this.rows = rows; }, refresh() {} };
  const entry = { term, fit: { proposeDimensions: () => ({ cols: 28, rows: 3 }) } };
  context.recoverTinyTerminalSize(entry, { width: 300, height: 80 });
  assert.deepEqual([term.cols, term.rows], [28,3]);
});

test('Electron open/resize accepts the renderer grid and ignores invalid hidden sizes', () => {
  const main = read('apps/cam-desktop/electron/main.cjs');
  const context = vm.createContext({});
  vm.runInContext(section(main, 'const TERM_MIN_COLS', 'function _shellQuote('), context);
  assert.deepEqual(JSON.parse(JSON.stringify(context._terminalOpenSize({ cols: 28, rows: 3 }))), { cols: 28, rows: 3 });
  assert.deepEqual(JSON.parse(JSON.stringify(context._terminalResizeSize({ cols: 18, rows: 2 }))), { cols: 18, rows: 2 });
  assert.equal(context._terminalResizeSize({ cols: 0, rows: 0 }), null);
  assert.equal(context._terminalResizeSize({ cols: NaN, rows: 20 }), null);
  vm.runInContext(section(main, 'function _shellQuote(', '/** Append one line'), context);
  const repair = context._terminalRepairCommand('fixture', 18, 2);
  assert(repair.stdin.includes('cols = max(2, min(500, int(sys.argv[2])))'));
  assert(repair.stdin.includes('if int(width) < 2 or int(height) < 2:'));
});
