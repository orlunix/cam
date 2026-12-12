'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const root = path.resolve(__dirname, '../../..');
const source = fs.readFileSync(path.join(root, 'web/js/desktop/agent-console.js'), 'utf8');
function section(start, end) {
  const a = source.indexOf(start);
  const b = source.indexOf(end, a + start.length);
  assert(a >= 0 && b > a, `missing source section: ${start}`);
  return source.slice(a, b);
}

function harness() {
  const timers = new Map(), frames = [], resizes = [], callbacks = [];
  let nextTimer = 0, receive;
  const bridge = {
    resize: args => resizes.push(args),
    onData(fn) { receive = fn; return () => {}; },
    onStatus() { return () => {}; },
  };
  class Terminal {
    constructor() {
      this.cols = 80; this.rows = 24; this.options = {};
      this.buffer = { active: { viewportY: 10, baseY: 10 } };
      this.bottomCalls = 0;
    }
    open() {} loadAddon() {} focus() {}
    onData() {} onScroll(fn) { this.scrollEvent = fn; } onResize(fn) { this.resizeEvent = fn; }
    resize(cols, rows) { this.cols = cols; this.rows = rows; this.resizeEvent({ cols, rows }); }
    write(data, callback) { if (callback) callbacks.push(callback); }
    scrollToBottom() { this.bottomCalls++; this.buffer.active.viewportY = this.buffer.active.baseY; }
    scrollToTop() { this.buffer.active.viewportY = 0; }
  }
  const context = vm.createContext({
    console, Date, terminalSessions: new Map(), termAgentId: 'one', outputMode: 'terminal',
    termUnsubData: null, termUnsubStatus: null,
    terminalEl: { appendChild() {} },
    window: { Terminal, requestAnimationFrame: fn => frames.push(fn) },
    document: { createElement: () => ({ dataset: {} }) },
    setTimeout(fn) { const id = ++nextTimer; timers.set(id, fn); return id; },
    clearTimeout(id) { timers.delete(id); },
    termBridge: () => bridge,
    terminalFontSizeFromCss: () => 14, terminalThemeFromCss: () => ({}),
    attachTerminalTrap: () => ({}), applyTerminalAppearance() {}, ensureTerminalThemeObserver() {},
    updateTerminalTmuxControls() {}, terminalEntryCanAutoResize: ent => !ent.hidden,
    TERMINAL_MIN_NOTIFY_COLS: 40, TERMINAL_MIN_NOTIFY_WIDTH: 120,
    // The History handler wires tmux copy mode. Model it faithfully: in
    // production the copy-mode repaint takes the local viewport OFF the
    // live tail, which is exactly why a pending write must not follow.
    enterTerminalCopyMode(ent) { if (ent) { ent.copyModeActive = true; try { ent.term && ent.term.scrollToTop(); } catch (_) {} } },
    exitTerminalCopyMode(ent) { if (ent) ent.copyModeActive = false; },
    // The resize notify hands off to the scrollback-rebuild scheduler; the
    // vm slice under test stops before it, so a no-op stub keeps the
    // harness focused on resize semantics (rebuild pins live in
    // terminal-follow.test.cjs).
    scheduleScrollbackRebuild() {},
    sendTerminalKeys() {},
    recoverTinyTerminalSize() {},
    sanitizeTerminalStream: (_ent, data) => data,
    terminalEntryBySession: sid => [...context.terminalSessions.values()].find(e => e.sessionId === sid),
  });
  context.window.setTimeout = context.setTimeout;
  vm.runInContext(section('  function fitTerminalAndNotify(', '  function terminalEntryCanAutoResize(')
    + section('  function scheduleTerminalFit(', '  function hideTerminalEntries(')
    + section('  function createTerminalEntry(', '  function ensureTerminal(')
    + section('  function setupTerminalEvents()', '  async function reconnectTerminalEntry('), context);
  const entry = context.createTerminalEntry({ id: 'one' });
  entry.sessionId = 'ssh-one'; entry.needsBottom = false;
  entry.container.getBoundingClientRect = () => ({ width: 800, height: 500 });
  context.syncActiveTerminalEntry = () => entry;
  context.setupTerminalEvents();
  function runTimers() {
    const pending = [...timers.values()]; timers.clear(); pending.forEach(fn => fn());
  }
  return { context, entry, callbacks, timers, frames, resizes, runTimers,
    receive: data => receive({ sessionId: entry.sessionId, data }) };
}

test('scrolling up while an xterm write is pending wins over its old follow decision', () => {
  const h = harness();
  h.receive('more output');
  h.entry.term.buffer.active.viewportY = 3;
  h.callbacks.shift()();
  assert.equal(h.entry.term.bottomCalls, 0);
});

test('output still follows at the bottom, but old-channel callbacks do not move a reconnected pane', () => {
  const h = harness();
  h.receive('first'); h.callbacks.shift()();
  assert.equal(h.entry.term.bottomCalls, 1);
  h.receive('old-channel output'); h.entry.sessionId = 'ssh-new';
  h.callbacks.shift()();
  assert.equal(h.entry.term.bottomCalls, 1);
});

test('continuous resize events and fitter share one debounced remote resize', () => {
  const h = harness();
  for (const cols of [90, 100, 110]) {
    h.entry.fit = { fit: () => h.entry.term.resize(cols, 30) };
    h.context.fitTerminalAndNotify(h.entry);
  }
  assert.equal(h.resizes.length, 0);
  h.runTimers();
  assert.deepEqual(h.resizes.map(r => [r.sessionId, r.cols, r.rows]), [['ssh-one', 110, 30]]);
});

for (const stale of ['hidden', 'reconnected']) {
  test(`queued resize cannot affect a ${stale} terminal`, () => {
    const h = harness();
    h.entry.term.resize(100, 30);
    if (stale === 'hidden') h.entry.hidden = true;
    else h.entry.sessionId = 'ssh-new';
    h.runTimers();
    assert.equal(h.resizes.length, 0);
  });
}

test('a resize deferred while hidden is sent once when the pane returns', () => {
  const h = harness();
  h.entry.term.resize(100, 30); h.entry.hidden = true; h.runTimers();
  h.entry.hidden = false;
  h.context.fitTerminalAndNotify(h.entry); h.runTimers();
  h.context.fitTerminalAndNotify(h.entry); h.runTimers();
  assert.deepEqual(h.resizes.map(r => [r.cols, r.rows]), [[100, 30]]);
});

test('late layout passes leave the user in history', () => {
  const h = harness();
  h.context.scheduleTerminalFit({ keepBottom: true });
  h.entry.term.buffer.active.viewportY = 2;
  h.frames.shift()();
  h.frames.forEach(fn => fn()); h.runTimers();
  assert.equal(h.entry.term.bottomCalls, 0);
});

test('History button cancels startup forced-follow before scrolling up', () => {
  const h = harness();
  h.entry.needsBottom = true; h.entry.forceBottomUntil = Date.now() + 10000;
  h.context.terminalHistoryBtn = { addEventListener(_name, fn) { fn(); } };
  vm.runInContext(section("    terminalHistoryBtn.addEventListener('click'", "    terminalBottomBtn.addEventListener('click'"), h.context);
  assert.equal(h.entry.needsBottom, false);
  assert.equal(h.entry.forceBottomUntil, 0);
  h.receive('new output'); h.callbacks.shift()();
  assert.equal(h.entry.term.bottomCalls, 0);
});

test('PageUp cancels forced-follow just like the wheel', () => {
  const h = harness();
  let keyHandler;
  const entry = { needsBottom: true, forceBottomUntil: Date.now() + 10000,
    term: { attachCustomKeyEventHandler(fn) { keyHandler = fn; }, scrollPages() {} } };
  const trap = fs.readFileSync(path.join(root, 'web/js/shared/terminal-trap.js'), 'utf8');
  vm.runInContext(trap.replace(/^export /gm, ''), h.context);
  h.context.attachTerminalTrap(entry, { container: { addEventListener() {} } });
  assert.equal(keyHandler({ type: 'keydown', key: 'PageUp', preventDefault() {}, stopPropagation() {} }), false);
  assert.equal(entry.needsBottom, false);
  assert.equal(entry.forceBottomUntil, 0);
});

test('scrollbar history browsing also cancels startup forced-follow', () => {
  const h = harness();
  h.entry.needsBottom = true; h.entry.forceBottomUntil = Date.now() + 10000;
  h.entry.term.buffer.active.viewportY = 1;
  h.entry.term.scrollEvent();
  assert.equal(h.entry.needsBottom, false);
  assert.equal(h.entry.forceBottomUntil, 0);
});
