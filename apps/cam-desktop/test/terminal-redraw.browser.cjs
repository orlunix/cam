'use strict';

// Opt-in real-browser check using the repository's bundled xterm renderer.
// CAM_TEST_PUPPETEER=/path/to/puppeteer node test/terminal-redraw.browser.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const puppeteer = require(process.env.CAM_TEST_PUPPETEER || 'puppeteer');
const root = path.resolve(__dirname, '../../..');
const source = fs.readFileSync(path.join(root, 'web/js/desktop/agent-console.js'), 'utf8');
const trap = fs.readFileSync(path.join(root, 'web/js/shared/terminal-trap.js'), 'utf8');
const mobile = fs.readFileSync(path.join(root, 'web/js/shared/terminal-mount.js'), 'utf8');
function section(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert(a >= 0 && b > a);
  return source.slice(a, b);
}

(async () => {
  const browser = await puppeteer.launch({ headless: true, pipe: true, protocolTimeout: 15000,
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu'] });
  try {
    const page = await browser.newPage();
    await page.goto('data:text/html,<div id="terminal" style="width:1000px;height:600px"></div>');
    await page.addStyleTag({ path: path.join(root, 'web/vendor/xterm/xterm.css') });
    await page.addScriptTag({ path: path.join(root, 'web/vendor/xterm/xterm.js') });
    await page.addScriptTag({ path: path.join(root, 'web/vendor/xterm/addon-fit.js') });
    const helpers = section('  function fitTerminalAndNotify(', '  function terminalEntryCanAutoResize(')
      + section('  function scheduleTerminalFit(', '  function hideTerminalEntries(')
      + section('  function createTerminalEntry(', '  function ensureTerminal(')
      + section('  const TERMINAL_ALT_SCREEN_RE', '  async function reconnectTerminalEntry(');
    const result = await page.evaluate(async ({ helpers, trap }) => {
      const terminalSessions = new Map(), resizes = [];
      const terminalEl = document.getElementById('terminal');
      const termAgentId = 'one', outputMode = 'terminal';
      const TERMINAL_MIN_NOTIFY_COLS = 40, TERMINAL_MIN_NOTIFY_WIDTH = 120;
      let termUnsubData = null, termUnsubStatus = null, receive;
      const bridge = {
        onData(fn) { receive = fn; return () => {}; }, onStatus() { return () => {}; },
        input() {}, resize(payload) { resizes.push(payload); },
      };
      function termBridge() { return bridge; }
      function terminalEntryBySession(id) { return [...terminalSessions.values()].find(e => e.sessionId === id); }
      function terminalEntryCanAutoResize(e) { return !e.hidden; }
      function terminalFontSizeFromCss() { return 14; }
      function terminalThemeFromCss() { return {}; }
      function applyTerminalAppearance() {}
      function ensureTerminalThemeObserver() {}
      function updateTerminalTmuxControls() {}
      function recoverTinyTerminalSize() {}
      function syncActiveTerminalEntry() { return terminalSessions.get('one'); }
      const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
      // Evaluate the actual production handlers in this small DOM fixture.
      const hooks = eval(trap.replace('export function', 'function') + helpers
        + '\n({ createTerminalEntry, setupTerminalEvents, fitTerminalAndNotify })');
      const entry = hooks.createTerminalEntry({ id: 'one' });
      entry.sessionId = 'ssh-one'; entry.needsBottom = false;
      hooks.setupTerminalEvents();
      await new Promise(resolve => entry.term.write(Array.from({ length: 100 }, (_, i) => `history-${i}\r\n`).join(''), resolve));
      entry.term.scrollToBottom();
      receive({ sessionId: 'ssh-one', data: 'queued-new-line\r\n' });
      entry.term.scrollToTop();
      await delay(80);
      const stayedInHistory = entry.term.buffer.active.viewportY < entry.term.buffer.active.baseY;
      const oldest = entry.term.buffer.active.getLine(0).translateToString(true);
      entry.term.scrollToBottom();
      receive({ sessionId: 'ssh-one', data: 'live-bottom\r\n' });
      await delay(80);
      const followsBottom = entry.term.buffer.active.viewportY === entry.term.buffer.active.baseY;
      for (const cols of [90, 100, 110]) {
        entry.fit = { fit: () => entry.term.resize(cols, 30) };
        hooks.fitTerminalAndNotify(entry);
      }
      const immediateResizes = resizes.length;
      await delay(200);
      return { stayedInHistory, followsBottom, oldest, immediateResizes, resizes };
    }, { helpers, trap });
    assert.equal(result.stayedInHistory, true);
    assert.equal(result.followsBottom, true);
    assert.equal(result.oldest, 'history-0');
    assert.equal(result.immediateResizes, 0);
    assert.deepEqual(result.resizes.map(r => [r.sessionId, r.cols, r.rows]), [['ssh-one', 110, 30]]);
    const mobileResult = await page.evaluate(async source => {
      const hooks = eval(source.replace(/^import .*;\r?$/gm, '').replace(/^export /gm, '') + `
        globalBridge = { resize() {} };
        termAgentId = 'mobile';
        ({ createTerminalEntry, fitTerminalEntry, revealTerminalBuffer })`);
      const host = document.createElement('div');
      host.className = 'is-active'; host.style.cssText = 'width:360px;height:600px';
      document.body.appendChild(host);
      const entry = hooks.createTerminalEntry({ id: 'mobile' }, host);
      entry.sessionId = 'mobile-ssh'; entry.suppressDisplay = true;
      hooks.fitTerminalEntry(entry, { notifyRemote: false });
      entry.liveText = '\x1b[2J\x1b[HSTATIC_SCREEN\r\nSECOND_ROW';
      entry.bytesReceived = entry.liveText.length;
      await hooks.revealTerminalBuffer(entry, host);
      await new Promise(resolve => entry.term.write('', resolve));
      const buffer = entry.term.buffer.active;
      const lines = Array.from({ length: buffer.length }, (_, i) => buffer.getLine(i).translateToString(true));
      return { ready: entry.attachState === 'ready', bytes: entry.bytesReceived,
        first: lines[0], second: lines[1] };
    }, mobile);
    assert.equal(mobileResult.ready, true);
    assert(mobileResult.bytes > 0);
    assert.equal(mobileResult.first, 'STATIC_SCREEN');
    assert.equal(mobileResult.second, 'SECOND_ROW');
    const geometry = await page.evaluate(async ({ source, mobile, fitting }) => {
      const bridge = { resize: args => { sent.push(args); return Promise.resolve({ ok: true }); } };
      const sent = [], measurements = [];
      const terminalEntryCanAutoResize = entry => !entry.hidden;
      const terminalFontSizeFromCss = () => 14;
      const termBridge = () => bridge;
      const syncActiveTerminalEntry = () => null;
      const constants = source.match(/const TERMINAL_MIN_NOTIFY_(?:COLS|WIDTH) = \d+;/g).join('\n');
      const desktopHooks = eval(constants + fitting + '\n({ fitTerminalAndNotify })');
      const mobileHooks = (() => eval(mobile.replace(/^import .*;\r?$/gm, '').replace(/^export /gm, '') + `
        globalBridge = bridge; termAgentId = 'geometry';
        ({ createTerminalEntry, fitTerminalEntry })`))();
      const host = document.createElement('div');
      host.className = 'is-active';
      host.style.cssText = 'position:absolute;left:0;top:0;width:360px;height:600px';
      document.body.appendChild(host);
      const m = mobileHooks.createTerminalEntry({ id: 'geometry' }, host);
      m.sessionId = 'mobile-geometry';
      const container = document.createElement('div');
      container.style.cssText = 'position:absolute;left:0;top:0;width:360px;height:600px';
      document.body.appendChild(container);
      const term = new window.Terminal({ fontSize: 14, scrollback: 20000 });
      const fit = new window.FitAddon.FitAddon(); term.loadAddon(fit); term.open(container);
      const d = { term, fit, container, sessionId: 'desktop-geometry' };
      const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
      for (const [width, height, font] of [[1200,700,14],[300,160,14],[180,80,22],[800,200,12],[360,600,12],[360,160,22]]) {
        for (const [kind, entry, box, fittingFn] of [
          ['desktop', d, container, () => desktopHooks.fitTerminalAndNotify(d)],
          ['mobile', m, host, () => mobileHooks.fitTerminalEntry(m)],
        ]) {
          box.style.width = `${width}px`; box.style.height = `${height}px`;
          entry.term.options.fontSize = font;
          // Include xterm padding in the measurement, not just the outer box.
          entry.term.element.style.padding = '4px 0';
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          sent.length = 0; fittingFn(); await delay(190);
          const proposed = entry.fit.proposeDimensions();
          const actual = [entry.term.cols, entry.term.rows];
          const remote = sent.at(-1);
          if (!remote || remote.cols !== actual[0] || remote.rows !== actual[1]
              || actual[0] !== Math.max(2, proposed.cols) || actual[1] !== Math.max(2, proposed.rows)) {
            throw new Error(JSON.stringify({ kind, width, height, font, proposed, actual, remote }));
          }
          await new Promise(resolve => entry.term.write(`\x1b[2J\x1b[H\x1b[1;${actual[0]}HR\x1b[${actual[1]};1HBOTTOM`, resolve));
          const buf = entry.term.buffer.active;
          if (buf.getLine(buf.baseY).getCell(actual[0] - 1).getChars() !== 'R'
              || !buf.getLine(buf.baseY + actual[1] - 1).translateToString().startsWith('BOTTOM')) {
            throw new Error(`edge/cursor mismatch: ${kind} ${actual}`);
          }
          measurements.push({ kind, width, height, font, cols: actual[0], rows: actual[1] });
        }
      }
      return measurements;
    }, { source, mobile, fitting: section('  function terminalMeasuredCellSize(', '  function terminalScrollToBottom(') });
    console.log(JSON.stringify({ browser: await browser.version(), assertions: 9,
      geometryCases: geometry.length, result, mobileResult, geometry }, null, 2));
  } finally {
    // Some older test Chromiums acknowledge Browser.close but keep running.
    // Bound cleanup to this fixture's own child process.
    const closeTimer = setTimeout(() => browser.process()?.kill('SIGTERM'), 3000);
    try { await browser.close(); } finally { clearTimeout(closeTimer); }
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
