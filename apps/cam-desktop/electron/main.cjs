/**
 * CAM Desktop — Electron main process (CAM-DESK-DIRECT-010..019,
 * CAM-DESK-HUB-010..012).
 *
 * Loads the WebUI-derived desktop entry (web/desktop.html) into a
 * BrowserWindow with strict renderer isolation. The renderer is a thin
 * HTTP/WS client of either the embedded Direct Hub (CAM-DESK-DIRECT-011)
 * or an external Hub reached through a Relay (CAM-DESK-REMOTE-012).
 *
 * The Direct path is implemented entirely in Node — see
 * `embedded-hub.cjs`. There is no dependency on a host `cam` CLI,
 * Python, WSL, or any shell.
 *
 * Renderer-facing surface lives in `preload.cjs` as
 * `CamBridge.directHub.*`; the IPC handler names below are kept as
 * `local:*` for backwards compatibility with the preload contract.
 */

'use strict';

const { app, BrowserWindow, ipcMain, shell, dialog, safeStorage, Menu, clipboard, powerMonitor } = require('electron');
const fs   = require('node:fs');
const os   = require('node:os');
const path = require('node:path');
const url  = require('node:url');
const http = require('node:http');
const https = require('node:https');

const embeddedHub     = require('./embedded-hub.cjs');
const credentialStore = require('./credential-store.cjs');
const assistantHost   = require('./assistant-host.cjs');
const sshTransport    = require('./ssh-transport.cjs');
const { ClientForwarder } = require('./client-forwarder.cjs');
const { ForwardingManager, desktopClientId, loadSetupScript } = require('./server-onboarding.cjs');
const { tmuxMetadataForAgent, selectOnlyClient, selectNewClient, parseClientState, parseWindowRows, tmuxCommand } = require('./tmux-controls.cjs');

// An SSH PTY can become a tmux client a little after the attach command
// starts (notably on legacy tmux 2.7 fleets). Probe at the renderer's 2s control-refresh cadence
// only while the selected terminal is waiting, never as a global monitor.
const TMUX_CLIENT_RECOVERY_MAX_ATTEMPTS = 10;
const TMUX_CLIENT_RECOVERY_RETRY_DELAY_MS = 30000;

function isSshHandshakeLoss(err) {
  const msg = String(err && (err.message || err) || '');
  const stack = String(err && err.stack || '');
  return /Connection lost before handshake/i.test(msg) && /(node_modules[\\/]ssh2|ssh2)/i.test(stack);
}

process.on('uncaughtException', (err) => {
  if (isSshHandshakeLoss(err)) {
    console.warn('[cam-desktop] swallowed ssh2 handshake loss:', err && err.message || err);
    return;
  }
  throw err;
});

process.on('unhandledRejection', (reason) => {
  if (isSshHandshakeLoss(reason)) {
    console.warn('[cam-desktop] swallowed ssh2 handshake rejection:', reason && reason.message || reason);
    return;
  }
});

/** Locate the bundled web root.
 *
 * - Dev: apps/cam-desktop/electron/main.cjs → ../../../web
 * - Packaged (electron-builder extraResources): process.resourcesPath/web
 */
function resolveWebRoot() {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, 'web');
  }
  return path.resolve(__dirname, '..', '..', '..', 'web');
}


function netProbe(target, timeoutMs = 8000) {
  return new Promise((resolve) => {
    let u;
    try { u = new URL(String(target || '')); }
    catch (e) { resolve({ ok: false, error: 'invalid_url', detail: e && e.message || String(e) }); return; }
    if (u.protocol !== 'http:' && u.protocol !== 'https:') {
      resolve({ ok: false, error: 'unsupported_protocol', detail: u.protocol });
      return;
    }
    const lib = u.protocol === 'https:' ? https : http;
    const started = Date.now();
    const req = lib.request(u, { method: 'GET', timeout: timeoutMs }, (res) => {
      let bytes = 0;
      res.on('data', (chunk) => { bytes += chunk ? chunk.length : 0; });
      res.on('end', () => resolve({
        ok: res.statusCode >= 200 && res.statusCode < 400,
        status: res.statusCode,
        statusText: res.statusMessage || '',
        bytes,
        ms: Date.now() - started,
      }));
    });
    req.on('timeout', () => {
      try { req.destroy(new Error('probe timeout')); } catch {}
    });
    req.on('error', (e) => resolve({
      ok: false,
      error: e && (e.code || e.name) || 'probe_failed',
      detail: e && e.message || String(e),
      ms: Date.now() - started,
    }));
    req.end();
  });
}

let _mainWindow = null;

function createMainWindow() {
  const win = new BrowserWindow({
    width: 1280,
    height: 800,
    minWidth: 720,
    minHeight: 480,
    backgroundColor: '#111111',
    title: 'CAM Desktop',
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  const webRoot = resolveWebRoot();
  const indexPath = path.join(webRoot, 'desktop.html');
  const fileUrl = url.pathToFileURL(indexPath).toString();
  win.loadURL(fileUrl);
  _mainWindow = win;
  win.on('closed', () => { if (_mainWindow === win) _mainWindow = null; });

  // Open http(s) links in the user's default browser.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    if (/^https?:\/\//i.test(target)) {
      shell.openExternal(target);
    }
    return { action: 'deny' };
  });

  // Refuse renderer navigation away from the bundled file.
  win.webContents.on('will-navigate', (event, target) => {
    if (target !== fileUrl) {
      event.preventDefault();
      if (/^https?:\/\//i.test(target)) shell.openExternal(target);
    }
  });

  // Electron does not provide a browser-style context menu by
  // default. Add a narrow native text menu so selected output can be
  // copied with right-click, while editable fields keep normal actions.
  win.webContents.on('context-menu', (_event, params) => {
    const template = [];
    const selected = String(params.selectionText || '');
    if (selected) {
      template.push({
        label: 'Copy',
        accelerator: 'CmdOrCtrl+C',
        click: () => clipboard.writeText(selected),
      });
    }
    if (params.isEditable) {
      if (template.length) template.push({ type: 'separator' });
      template.push(
        { role: 'cut', enabled: !!selected },
        { role: 'copy', enabled: !!selected },
        { role: 'paste' },
        { type: 'separator' },
        { role: 'selectAll' },
      );
    }
    if (!template.length) return;
    Menu.buildFromTemplate(template).popup({ window: win });
  });

  return win;
}

/* ─────────────── Direct Hub IPC bindings ───────────────
 *
 * The renderer-facing names are `CamBridge.directHub.{check,start,
 * stop,restart,logs,getProfile}` (see preload.cjs). The IPC channel
 * names stay `local:*` because the preload contract already uses
 * them; renaming the channels here would be a no-op surface change
 * and break older preload bundles in flight. The actual work
 * delegates straight to `embedded-hub.cjs`.
 */

function userDataDir() {
  return app.getPath('userData');
}

// One-time wiring: configure the credential store with Electron's
// safeStorage backend, and inject the store into the embedded Hub so
// POST /api/contexts can persist remembered secrets without seeing
// the raw bytes in the JSON store. Idempotent — safe to call from
// the start of each Hub lifecycle action.
function _ensureBackendsConfigured() {
  credentialStore.configure({ safeStorage, dataDir: userDataDir() });
  embeddedHub.configure({ credentialStore, sshTransport });
  assistantHost.configure({
    dataDir: userDataDir(),
    credentialStore,
    logger: (m) => _diagLog(`[assistant] ${m}`),
    // Push rail: every assistant event (delta/thinking/done/…) is
    // broadcast to the renderer the moment it exists — the view renders
    // on receipt instead of waiting for a poll tick.
    onEvent: (ev) => {
      try {
        if (_mainWindow && !_mainWindow.isDestroyed()) {
          _mainWindow.webContents.send('assistant:event', ev);
        }
      } catch (_) {}
    },
  });
  if (sshTransport && typeof sshTransport.setLogger === 'function') {
    sshTransport.setLogger((m) => _diagLog(`[ssh] ${m}`));
  }
}

async function localCheck() {
  _ensureBackendsConfigured();
  return embeddedHub.check({ dataDir: userDataDir() });
}

let _clientForwarder = null;

function clientForwarderConfigPath() {
  if (process.env.CAM_CLIENT_FORWARDER_CONFIG) return process.env.CAM_CLIENT_FORWARDER_CONFIG;
  // Same layout as cam-tui (Config::path in cam-tui/src/config.rs):
  // $XDG_CONFIG_HOME/cam-client/<hostname>.json, with ~/.config as fallback.
  const root = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), '.config');
  return path.join(root, 'cam-client', `${os.hostname()}.json`);
}

function startClientForwarder() {
  if (_clientForwarder) {
    if (!_clientForwarder.running) void _clientForwarder.start();
    return _clientForwarder.status();
  }
  _clientForwarder = new ClientForwarder({
    configPath: clientForwarderConfigPath(),
    log: (m) => {
      _diagLog(`[forwarder] ${m}`);
      console.warn(`[cam-desktop] forwarder: ${m}`);
    },
  });
  void _clientForwarder.start();
  return _clientForwarder.status();
}

function stopClientForwarder() {
  if (!_clientForwarder) return;
  try { _clientForwarder.stop(); } catch (_) {}
  _clientForwarder = null;
}

let _forwardingManager = null;

function forwardingBundlePath() {
  if (process.env.CAM_SERVER_BUNDLE) return process.env.CAM_SERVER_BUNDLE;
  if (app.isPackaged) {
    return path.join(process.resourcesPath, 'cam-server', 'cam-server.bundle');
  }
  return path.resolve(__dirname, '..', '..', '..', 'components', 'cam-router', 'dist', 'cam-server.bundle');
}

function startForwardingManager() {
  if (_forwardingManager) return _forwardingManager.status();
  startClientForwarder();
  const script = loadSetupScript({
    isPackaged: app.isPackaged,
    resourcesPath: process.resourcesPath,
    electronDir: __dirname,
  });
  if (!script) {
    _diagLog('[forwarding] server_setup.py not found; automatic forwarding disabled');
    return null;
  }
  _forwardingManager = new ForwardingManager({
    forwarder: _clientForwarder,
    getNodes: () => embeddedHub.getForwardingNodes(),
    credentialStore,
    clientId: desktopClientId(os.hostname()),
    script,
    bundlePath: forwardingBundlePath(),
    execRemote: (opts) => sshTransport.execRemote(opts),
    openExecChannel: (opts, command) => sshTransport.openExecChannel(opts, command),
    log: (m) => {
      _diagLog(`[forwarding] ${m}`);
      console.warn(`[cam-desktop] forwarding: ${m}`);
    },
  });
  _forwardingManager.start();
  return _forwardingManager.status();
}

function stopForwardingManager() {
  if (!_forwardingManager) return;
  try { _forwardingManager.stop(); } catch (_) {}
  _forwardingManager = null;
}

async function localStart() {
  _ensureBackendsConfigured();
  startClientForwarder();
  const r = await embeddedHub.start({ dataDir: userDataDir(), appVersion: app.getVersion() });
  // Feed the assistant the fresh hub pair (the token rotates on every
  // hub start). Main sees it here anyway — it never crosses to the
  // renderer through this path.
  if (r && r.ok) {
    assistantHost.setHub({ url: r.apiUrl, token: r.apiToken });
    startForwardingManager();
  }
  return r;
}

async function localStop() {
  assistantHost.setHub(null);
  stopForwardingManager();
  stopClientForwarder();
  return embeddedHub.stop();
}

async function localRestart() {
  _ensureBackendsConfigured();
  const r = await embeddedHub.restart({ dataDir: userDataDir(), appVersion: app.getVersion() });
  if (r && r.ok) {
    assistantHost.setHub({ url: r.apiUrl, token: r.apiToken });
    stopForwardingManager();
    startForwardingManager();
  }
  return r;
}

function localLogs() {
  return embeddedHub.getLogs();
}

function localGetProfile() {
  return embeddedHub.getProfile();
}

/* ─────────────── File picker (CAM-DESK-DIRECT-017) ───────────────
 * Narrow Electron-main file picker for the Nodes "Add Host" → SSH
 * private-key field. The renderer never passes a path or a command;
 * it just receives the user's selection (or null on cancel). The
 * picker is parameter-less by contract — there are no renderer-
 * controllable filters, default paths, or titles. */
/* ─────────────── Terminal mode (CAM-DESK-TERM-001..005) ───────────────
 * The renderer's xterm.js asks main to open an interactive `~/.cam/camc
 * attach <agent-id>` channel against the agent's owning node. Main:
 *   - resolves the agent → context → SSH opts (incl. decrypted secret)
 *     through embedded-hub.getAttachConnectOpts() — no shell, no system
 *     `ssh`, no child_process.
 *   - opens an ssh2 exec channel WITH a PTY via the existing connection
 *     pool (sshTransport.openTerminalChannel). The same pool serves
 *     execRemote / writeRemoteFile so a sync-warm endpoint costs zero
 *     extra handshakes.
 *   - mints an opaque session id, keeps channel handles in a per-window
 *     Map, and pipes data events to the originating WebContents as
 *     'term:data' / 'term:status'. Multiple agent sessions may stay
 *     open for fast renderer-side switching.
 *   - accepts input/resize/close via 'term:input' / 'term:resize' /
 *     'term:close'. Closing the channel does NOT kill the underlying
 *     agent — `camc attach` is a tmux attach to the agent session.
 *
 * Secrets stay in main only. The renderer sees session id + bytes. */
const _terminals = new Map();   // sessionId → { dispose, contentsId, agentId }
const _tmuxDiscoveryTails = new Map();
// Pending gate releases, so resetApp can force-release a wedged queue.
const _tmuxDiscoveryReleases = new Set();
let _termSeq = 0;
const TERM_MIN_COLS = 2;
const TERM_MIN_ROWS = 2;

function _terminalOpenSize(payload = {}) {
  const rawCols = Number(payload.cols);
  const rawRows = Number(payload.rows);
  return {
    cols: Math.max(TERM_MIN_COLS, Math.min(500, Number.isFinite(rawCols) && rawCols >= TERM_MIN_COLS ? rawCols : 80)),
    rows: Math.max(TERM_MIN_ROWS, Math.min(500, Number.isFinite(rawRows) && rawRows >= TERM_MIN_ROWS ? rawRows : 24)),
  };
}

function _terminalResizeSize(payload = {}) {
  const rawCols = Number(payload.cols);
  const rawRows = Number(payload.rows);
  if (!Number.isFinite(rawCols) || !Number.isFinite(rawRows)) return null;
  if (rawCols < TERM_MIN_COLS || rawRows < TERM_MIN_ROWS) return null;
  return {
    cols: Math.max(TERM_MIN_COLS, Math.min(500, rawCols)),
    rows: Math.max(TERM_MIN_ROWS, Math.min(500, rawRows)),
  };
}

function _shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`;
}

function _terminalRepairCommand(agentId, cols, rows) {
  const safeCols = Math.max(TERM_MIN_COLS, Math.min(500, Math.floor(Number(cols) || 80)));
  const safeRows = Math.max(TERM_MIN_ROWS, Math.min(500, Math.floor(Number(rows) || 24)));
  /* Keep the remote Python 3.4-compatible: no f-strings, no
   * subprocess.run(), universal_newlines instead of text=. The repair
   * used to fail with remote_nonzero on every older-python host, which
   * meant the tiny-client detach and the size re-assert never ran. */
  const py = String.raw`import json
import os
import subprocess
import sys

agent_id = sys.argv[1]
cols = max(2, min(500, int(sys.argv[2])))
rows = max(2, min(500, int(sys.argv[3])))
camc = os.path.expanduser("~/.cam/camc")

try:
    raw = subprocess.check_output(
        [camc, "--json", "status", agent_id],
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
        timeout=5,
    )
    data = json.loads(raw or "{}")
except Exception:
    sys.exit(0)

if isinstance(data, list):
    data = data[0] if data else {}
if not isinstance(data, dict):
    sys.exit(0)

socket = data.get("tmux_socket") or data.get("socket")
session = data.get("tmux_session") or data.get("session") or data.get("tmux_name")
if not socket or not session:
    sys.exit(0)

# Resolve the tmux binary the same way camc does: the agent record's
# tmux_bin (the binary that started the server) first, then the
# environment's tmux via PATH — never a blind /bin/tmux assumption.
tmux_bin = (
    data.get("tmux_bin")
    or (data.get("runtime") or {}).get("tmux", {}).get("bin")
    or ""
)
if not tmux_bin:
    try:
        import shutil
        tmux_bin = shutil.which("tmux") or "tmux"
    except Exception:
        tmux_bin = "tmux"

try:
    out = subprocess.check_output(
        [tmux_bin, "-S", str(socket), "list-clients", "-F", "#{client_name}\t#{client_width}\t#{client_height}"],
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
        timeout=3,
    )
except Exception:
    out = ""

# Record every attached client + size: a reattached phone / second desktop
# (both auto-reconnect by design) is invisible otherwise, which made manual
# detach-client -a look like it "did nothing".
clients = []
for line in out.splitlines():
    parts = line.split("\t")
    if len(parts) != 3:
        continue
    name, width, height = parts
    clients.append("%s=%sx%s" % (name, width, height))
    try:
        if int(width) < 2 or int(height) < 2:
            subprocess.call(
                [tmux_bin, "-S", str(socket), "detach-client", "-t", name],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Evidence for the recurring "window shrank to ~10 cols"
            # mystery: record exactly WHICH client was clamping the
            # window (its name/tty betrays the source device).
            print("REPAIR_DETACHED tiny-client name=%s size=%sx%s" % (name, width, height))
    except Exception:
        pass
print("REPAIR_CLIENTS %s" % (" ".join(clients) if clients else "none"))

# tmux 2.7 (the legacy production environment) has no resize-window command. Use a
# short-lived control-mode client and set its size; tmux then propagates that
# size to the session/window. On tmux >= 3.1 (window-size=latest default)
# the fresh control client is also the "latest" client, so the window snaps
# to this size even when another attached client resized last.
try:
    proc = subprocess.Popen(
        [tmux_bin, "-S", str(socket), "-C", "attach-session", "-t", str(session)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        universal_newlines=True,
    )
    try:
        proc.communicate("refresh-client -C %s,%s\n" % (cols, rows), timeout=1)
    except subprocess.TimeoutExpired:
        try:
            proc.stdin.write("detach-client\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            proc.kill()
except Exception:
    pass
`;
  // No heredoc: the exec channel is interpreted by the remote LOGIN
  // shell, which may be csh/tcsh (e.g. shared.example.com) where `<<` is a
  // syntax error and the whole repair silently no-ops. `python3 -`
  // reads the program from stdin instead — plain command + quoted args
  // parse under any shell.
  return {
    command: `python3 - ${_shellQuote(agentId)} ${_shellQuote(String(safeCols))} ${_shellQuote(String(safeRows))}`,
    stdin: py,
  };
}

/** Append one line to the user-visible diagnostics log (userData).
 * Packaged apps have no stdout, so evidence like REPAIR_DETACHED would
 * otherwise evaporate — this file is where we keep it. */
function _diagLog(line) {
  try {
    const f = path.join(app.getPath('userData'), 'cam-desktop.log');
    fs.appendFileSync(f, `${new Date().toISOString()} ${line}\n`);
  } catch (_) {}
}

async function _repairRemoteTerminalSize(opts, agentId, cols, rows) {
  if (!opts || !agentId) return;
  try {
    const repair = _terminalRepairCommand(agentId, cols, rows);
    const res = await sshTransport.execRemote({
      ...opts,
      command: repair.command,
      stdin: repair.stdin,
      timeout_ms: 8000,
    });
    // Evidence for the recurring "window shrank to ~10 cols" mystery:
    // the repair prints REPAIR_DETACHED lines naming the client it
    // kicked, plus one REPAIR_CLIENTS inventory of every attached client
    // and its size — log them so the culprit is identifiable afterwards.
    const out = (res && res.ok && res.stdout) || '';
    for (const line of String(out).split('\n')) {
      if (line.startsWith('REPAIR_')) {
        console.warn(`[terminal-repair] ${agentId}: ${line}`);
        _diagLog(`[terminal-repair] ${agentId}: ${line}`);
      }
    }
  } catch (_) {
    // Best-effort guard: attach must still proceed if old camc/tmux cannot report metadata.
  }
}

/* A resize must ALSO re-assert the size tmux-side. The SSH setWindow alone
 * relies on SIGWINCH reaching the remote tmux client, and on tmux ≥ 3.1
 * (window-size=latest default) the window belongs to whichever client was
 * active LAST — a reconnected phone / second desktop (both auto-reconnect
 * by design, which is why a manual detach-client -a never sticks) owns it
 * until our client is refreshed. The repair's transient control client
 * re-asserts our size and detaches tiny clients. Debounced: a drag-resize
 * burst must not fire one remote exec per intermediate size. */
function _scheduleRemoteSizeRepair(ent, cols, rows) {
  if (!ent || !ent.opts || !ent.agentId) return;
  if (ent._repairedCols === cols && ent._repairedRows === rows) return;
  if (ent._repairTimer) clearTimeout(ent._repairTimer);
  ent._repairTimer = setTimeout(() => {
    ent._repairTimer = null;
    ent._repairedCols = cols;
    ent._repairedRows = rows;
    void _repairRemoteTerminalSize(ent.opts, ent.agentId, cols, rows);
  }, 800);
  if (ent._repairTimer.unref) ent._repairTimer.unref();
}

function _sessionForAgent(contentsId, agentId) {
  for (const [sid, ent] of _terminals) {
    if (ent && ent.contentsId === contentsId && ent.agentId === agentId) return [sid, ent];
  }
  return [null, null];
}

// Per-endpoint cache of remote tmux binary probes. Older agent records
// carry no tmux_bin; rather than hardcoding /bin/tmux (absent on e.g.
// Homebrew macOS), ask the remote once per endpoint and cache the
// answer — '' means "no tmux found", cached too so we probe at most
// once per endpoint per app run.
const _tmuxBinProbes = new Map();  // endpointKey -> Promise<string>

function _probeRemoteTmuxBin(opts) {
  const key = `${opts.host}|${opts.user}|${opts.port || 22}`;
  if (_tmuxBinProbes.has(key)) return _tmuxBinProbes.get(key);
  const p = (async () => {
    try {
      const res = await sshTransport.execRemote({
        ...opts,
        command: "/bin/sh -c 'command -v tmux || command -v /bin/tmux'",
        timeout_ms: 15000,
      });
      const first = res && res.ok ? String(res.stdout || '').split('\n')[0].trim() : '';
      return /^\/[^\s]+$/.test(first) ? first : '';
    } catch (_) { return ''; }
  })();
  _tmuxBinProbes.set(key, p);
  return p;
}

function _dropSession(sessionId) {
  const ent = _terminals.get(sessionId);
  if (!ent) return;
  _terminals.delete(sessionId);
  try { ent.dispose && ent.dispose(); } catch { /* noop */ }
}

function _beginTmuxDiscovery(sessionKey) {
  const previous = _tmuxDiscoveryTails.get(sessionKey) || Promise.resolve();
  let release;
  const gate = new Promise((resolve) => { release = resolve; });
  const tail = previous.then(() => gate);
  _tmuxDiscoveryTails.set(sessionKey, tail);
  _tmuxDiscoveryReleases.add(release);
  return previous.then(() => () => {
    _tmuxDiscoveryReleases.delete(release);
    release();
    if (_tmuxDiscoveryTails.get(sessionKey) === tail) _tmuxDiscoveryTails.delete(sessionKey);
  });
}

/** Release every queued tmux-discovery gate. Part of resetApp: a wedged
 *  discovery (attach hung mid-flight, e.g. on a VPN DNS flap) otherwise
 *  survives an in-app reset and keeps blocking every later attach to
 *  that session — the "reload后页面卡住" bug. A process restart clears
 *  these implicitly; the in-app reset must do it explicitly. */
function _resetTmuxDiscovery() {
  const n = _tmuxDiscoveryReleases.size;
  for (const release of [..._tmuxDiscoveryReleases]) {
    try { release(); } catch { /* noop */ }
  }
  _tmuxDiscoveryReleases.clear();
  _tmuxDiscoveryTails.clear();
  return n;
}

async function _tmuxExec(ent, args) {
  if (!ent?.tmux || !ent?.opts) return { ok: false, error: 'tmux_unavailable', detail: 'tmux metadata unavailable' };
  let command;
  try { command = tmuxCommand(ent.tmux, args); }
  catch (e) { return { ok: false, error: 'tmux_unavailable', detail: e.message }; }
  const res = await sshTransport.execRemote({ ...ent.opts, command, timeout_ms: 15000 });
  // Evidence for "tmux controls slow/timing out": log the transport
  // timing breakdown on failure so we can see whether the time went to
  // connect (handshake) or to the op itself, and whether the pool was warm.
  if (!res?.ok) {
    const t = res && res.timings ? res.timings : {};
    console.warn(`[tmux-exec] ${ent.agentId} ${args[0]} failed: ${res && res.error} | pooled=${t.pooled} connect=${t.connect_ms}ms op=${t.op_ms}ms total=${t.total_ms}ms | ${String(res && res.detail || '').slice(0, 160)}`);
  }
  return res;
}

function _tmuxFailure(stage, result, ent) {
  const baseDetail = String(result?.detail || result?.error || 'tmux control operation failed');
  const lastProbeError = String(ent?.tmuxLastProbeError || '');
  return {
    ok: false,
    stage,
    error: result?.error || 'tmux_unavailable',
    detail: lastProbeError && !baseDetail.includes(lastProbeError)
      ? `${baseDetail}; last client probe: ${lastProbeError}`
      : baseDetail,
    diagnostics: {
      session: String(ent?.tmux?.session || ''),
      socket: String(ent?.tmux?.socket || ''),
      clientTty: String(ent?.tmuxClientTty || ''),
      initialPending: !!ent?.tmuxInitialDiscoveryPending,
      recoveryAttempts: Number(ent?.tmuxClientRecoveryAttempts || 0),
      beforeClientCount: ent?.tmuxBeforeClients instanceof Set ? ent.tmuxBeforeClients.size : null,
      lastProbeError: lastProbeError,
      lastProbeMs: Number(ent?.tmuxLastProbeMs || 0),
    },
  };
}

async function _tmuxClientSet(opts, tmux, diagnosticsTarget = null) {
  const started = Date.now();
  const record = (error = '') => {
    if (!diagnosticsTarget || typeof diagnosticsTarget !== 'object') return;
    diagnosticsTarget.tmuxLastProbeError = String(error || '');
    diagnosticsTarget.tmuxLastProbeMs = Date.now() - started;
  };
  let command;
  try { command = tmuxCommand(tmux, ['list-clients', '-t', tmux.session, '-F', '#{client_tty}']); }
  catch (e) { record(e?.message || e); return null; }
  const result = await sshTransport.execRemote({ ...opts, command, timeout_ms: 15000 });
  if (!result?.ok) {
    const t = result && result.timings ? result.timings : {};
    console.warn(`[tmux-probe] list-clients failed: ${result && result.error} | pooled=${t.pooled} connect=${t.connect_ms}ms op=${t.op_ms}ms total=${t.total_ms}ms`);
    record(`${result?.error || 'probe_failed'}: ${result?.detail || 'no detail'}`);
    return null;
  }
  record('');
  return new Set(String(result.stdout || '').split(/\r?\n/).filter((tty) => /^\/dev\/pts\/\d+$/.test(tty)));
}

async function _discoverTmuxClient(sessionId, beforeClients) {
  const ent = _terminals.get(sessionId);
  if (!ent?.tmux) return;
  try {
    for (let attempt = 0; attempt < 15; attempt++) {
      const afterClients = await _tmuxClientSet(ent.opts, ent.tmux, ent);
      const tty = afterClients && (beforeClients
        ? selectNewClient(beforeClients, afterClients)
        : selectOnlyClient(afterClients));
      if (tty) {
        ent.tmuxClientTty = tty;
        ent.tmuxControlError = '';
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    ent.tmuxControlError = 'Could not identify this tmux client';
  } finally {
    ent.tmuxInitialDiscoveryPending = false;
  }
}

async function _retryTmuxClientDiscovery(ent) {
  if (!ent?.tmux || ent.tmuxClientTty || ent.tmuxInitialDiscoveryPending
      || ent.tmuxClientRecoveryInFlight || Date.now() < (ent.tmuxClientRecoveryNextAt || 0)) {
    return false;
  }
  ent.tmuxClientRecoveryInFlight = true;
  ent.tmuxClientRecoveryAttempts += 1;
  try {
    const afterClients = await _tmuxClientSet(ent.opts, ent.tmux, ent);
    const tty = afterClients && (ent.tmuxBeforeClients
      ? selectNewClient(ent.tmuxBeforeClients, afterClients)
      : selectOnlyClient(afterClients));
    if (tty) {
      ent.tmuxClientTty = tty;
      ent.tmuxControlError = '';
      return true;
    }
    if (ent.tmuxClientRecoveryAttempts >= TMUX_CLIENT_RECOVERY_MAX_ATTEMPTS) {
      ent.tmuxClientRecoveryAttempts = 0;
      ent.tmuxClientRecoveryNextAt = Date.now() + TMUX_CLIENT_RECOVERY_RETRY_DELAY_MS;
      ent.tmuxControlError = 'Waiting to retry tmux client discovery';
      return false;
    }
    ent.tmuxControlError = 'Waiting for tmux client discovery';
    return false;
  } finally {
    ent.tmuxClientRecoveryInFlight = false;
  }
}

function _ownedTerminal(event, payload = {}) {
  const sid = String(payload && payload.sessionId || '');
  const ent = _terminals.get(sid);
  return (ent && ent.contentsId === event.sender.id) ? ent : null;
}

// Window listing and pane state depend only on the session, not on the
// attached client's tty: the display-message probe targets the session.
// A missing or undiscovered tty must not fail the tab strip — client
// discovery is kicked in the background here and only gates switch-client
// (see _ensureTmuxClientTty).
async function _tmuxClientState(ent) {
  if (!ent?.tmux) return _tmuxFailure('client_discovery', {
    error: 'tmux_unavailable',
    detail: 'tmux metadata unavailable',
  }, ent);
  if (!ent.tmux.bin) return _tmuxFailure('client_discovery', {
    error: 'tmux_unavailable',
    detail: 'no tmux binary recorded or discoverable on this endpoint',
  }, ent);
  if (!ent.tmuxClientTty) void _retryTmuxClientDiscovery(ent).catch(() => {});
  // Target the session (its current window's active pane) instead of the
  // client tty: `display-message -p -c <client>` is rejected as a usage
  // error by tmux < 3.3 (macOS runs 3.2a — the probe failed 100% there,
  // which kept the tab strip permanently hidden). `-p -t <session>` is
  // the oldest portable form and gives the same answer for our
  // single-client attach.
  const result = await _tmuxExec(ent, ['display-message', '-p', '-t', ent.tmux.session, '#{window_index}:#{pane_id}:#{pane_in_mode}']);
  if (!result?.ok) return _tmuxFailure('client_state', result, ent);
  const state = parseClientState(result.stdout);
  return state ? { ok: true, ...state } : _tmuxFailure('client_state', { error: 'tmux_parse_failed', detail: 'invalid client state' }, ent);
}

// switch-client is the one operation that genuinely needs the attached
// client's tty. Unlike window listing, it must wait for discovery and
// report a clear failure when the client still cannot be identified.
async function _ensureTmuxClientTty(ent) {
  if (!ent?.tmuxClientTty) await _retryTmuxClientDiscovery(ent);
  if (!ent?.tmuxClientTty) return _tmuxFailure('client_discovery', {
    error: 'tmux_unavailable',
    detail: ent?.tmuxControlError || 'tmux client discovery pending',
  }, ent);
  return { ok: true };
}

async function termListWindows(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  const state = await _tmuxClientState(ent);
  if (!state.ok) return state;
  const result = await _tmuxExec(ent, ['list-windows', '-t', ent.tmux.session, '-F', '#{window_index}:#{window_name}']);
  if (!result?.ok) return _tmuxFailure('list_windows', result, ent);
  const windows = parseWindowRows(result.stdout).map((window) => ({ ...window, active: window.index === state.activeIndex }));
  return { ok: true, windows, activeIndex: state.activeIndex, paneId: state.paneId, copyMode: state.copyMode };
}

async function termEnterCopyMode(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  const state = await _tmuxClientState(ent);
  if (!state.ok) return state;
  if (state.copyMode) return { ok: true, copyMode: true, paneId: state.paneId };
  const result = await _tmuxExec(ent, ['copy-mode', '-u', '-t', state.paneId]);
  return result?.ok
    ? { ok: true, copyMode: true, paneId: state.paneId }
    : _tmuxFailure('copy_mode_enter', result, ent);
}

async function termCancelCopyMode(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  const state = await _tmuxClientState(ent);
  if (!state.ok) return state;
  if (!state.copyMode) return { ok: true, copyMode: false, paneId: state.paneId };
  const result = await _tmuxExec(ent, ['send-keys', '-X', '-t', state.paneId, 'cancel']);
  return result?.ok
    ? { ok: true, copyMode: false, paneId: state.paneId }
    : _tmuxFailure('copy_mode_cancel', result, ent);
}

/** Drive a window switch through the live attach PTY: the switch is
 *  tmux-internal on the same stream, so key sequences do it in ms with
 *  zero exec round trips. C-b <digit> covers windows 0-9; anything
 *  higher goes through the C-b : command prompt. Returns false when the
 *  write fails (caller then uses the exec fallback). */
function _ptySwitchWindow(ent, index) {
  try {
    if (index <= 9) ent.write(`\x02${index}`);
    else ent.write(`\x02:select-window -t :${index}\r`);
    return true;
  } catch (_) { return false; }
}

async function termSelectWindow(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  const index = Number(payload && payload.index);
  if (!ent) return { ok: false, error: 'not_found' };
  if (!Number.isInteger(index) || index < 0 || index > 9999) return { ok: false, error: 'invalid_args', detail: 'window index is invalid' };
  // Fast path: the switch is tmux-internal on the live attach stream —
  // drive it with key sequences, no exec round trips. The renderer
  // reconciles the strip via its next listWindows poll.
  if (typeof ent.write === 'function' && _ptySwitchWindow(ent, index)) {
    return { ok: true, via: 'pty' };
  }
  // Exec fallback (no live channel): switch-client needs the client tty.
  const client = await _ensureTmuxClientTty(ent);
  if (!client.ok) return client;
  const result = await _tmuxExec(ent, ['switch-client', '-c', ent.tmuxClientTty, '-t', `${ent.tmux.session}:${index}`]);
  return result?.ok ? termListWindows(event, payload) : result;
}

async function termCreateWindow(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  // Fast path: C-b c creates the window on the live stream (see
  // _ptySwitchWindow for the rationale).
  if (typeof ent.write === 'function') {
    try { ent.write('\x02c'); return { ok: true, via: 'pty' }; } catch (_) {}
  }
  const client = await _ensureTmuxClientTty(ent);
  if (!client.ok) return client;
  const created = await _tmuxExec(ent, ['new-window', '-t', ent.tmux.session, '-P', '-F', '#{window_index}']);
  const index = Number(String(created?.stdout || '').trim());
  if (!created?.ok || !Number.isInteger(index) || index < 0 || index > 9999) return created?.ok ? { ok: false, error: 'tmux_parse_failed', detail: 'new window index missing' } : created;
  const selected = await _tmuxExec(ent, ['switch-client', '-c', ent.tmuxClientTty, '-t', `${ent.tmux.session}:${index}`]);
  return selected?.ok ? termListWindows(event, payload) : selected;
}

async function termOpen(event, payload = {}) {
  _ensureBackendsConfigured();
  const agentId = String(payload && payload.agentId || '');
  const { cols, rows } = _terminalOpenSize(payload);
  if (!agentId) return { ok: false, error: 'invalid_args', detail: 'agentId is required' };

  // Multiple terminal sessions may stay warm per renderer. Reopening the
  // same agent returns the existing channel so renderer-side fast switch can
  // show the cached xterm buffer without reconnecting.
  const [existingSid, existingEnt] = _sessionForAgent(event.sender.id, agentId);
  if (existingSid) {
    const sizeChanged = !!(existingEnt && (existingEnt._appliedCols !== cols || existingEnt._appliedRows !== rows));
    if (sizeChanged) {
      try {
        // SSH: skip the setWindow when the size is unchanged (redundant
        // resizes trigger a full tmux redraw for no benefit).
        existingEnt.resize && existingEnt.resize(cols, rows);
        existingEnt._appliedCols = cols;
        existingEnt._appliedRows = rows;
      } catch (_) {}
      // Same rule for the remote repair: a same-size reuse must not touch
      // the network — refresh-client -C forces a full tmux redraw.
      if (existingEnt.opts) void _repairRemoteTerminalSize(existingEnt.opts, agentId, cols, rows);
    }
    return { ok: true, sessionId: existingSid, reused: true };
  }

  const tAttach0 = Date.now();
  _diagLog(`[attach] ${agentId}: getAttachConnectOpts begin`);
  const resolved = await embeddedHub.getAttachConnectOpts(agentId);
  if (!resolved.ok) {
    _diagLog(`[attach] ${agentId}: getAttachConnectOpts failed after ${Date.now() - tAttach0}ms: ${resolved.error} ${resolved.detail || ''}`);
    return { ok: false, error: resolved.error, detail: resolved.detail };
  }
  _diagLog(`[attach] ${agentId}: getAttachConnectOpts ok after ${Date.now() - tAttach0}ms host=${resolved.opts && resolved.opts.host}`);

  // `~/.cam/camc attach <agent>` is the attach contract. The embedded
  // Hub has already prepared that exact remote path before returning.
  const command = resolved.command || `~/.cam/camc attach ${agentId}`;
  const sender = event.sender;
  const sessionId = `t${++_termSeq}-${Date.now().toString(36)}`;
  const tmux = tmuxMetadataForAgent(resolved.agent);
  if (tmux && !tmux.bin) {
    // Older agent records carry no tmux_bin. Probe the remote once per
    // endpoint instead of guessing /bin/tmux. The probe runs in the
    // BACKGROUND (2026-10-14, term-is-first-class): awaiting it here paid
    // a full cold exec-pool handshake before the channel open whenever
    // the camc ready-cache had skipped the probe/ensure path. The answer
    // is cached per endpoint (_tmuxBinProbes), so the session's window-
    // control handlers and later attaches pick it up; THIS attach runs
    // with window controls degraded, exactly like an undiscoverable-tmux
    // endpoint (strip hidden, terminal fine).
    const probeP = _probeRemoteTmuxBin(resolved.opts);
    void Promise.resolve(probeP).then((bin) => {
      if (bin && tmux && !tmux.bin) tmux.bin = bin;
      if (!bin) console.warn(`[tmux-probe] no tmux binary found on ${resolved.opts.host}; window controls disabled`);
    }).catch(() => {});
  }
  // Bounded discovery-queue wait: a wedged or merely busy previous
  // discovery (another attach's post-open client discovery still holds
  // the slot) must not block THIS attach — 2s and we proceed without
  // ordering (discovery falls back to selectOnlyClient on overlap, which
  // is already handled). Window controls are best-effort; the terminal
  // channel is the only first-class citizen on this path.
  const tGate0 = Date.now();
  const discoveryKey = `${resolved.opts.host}|${tmux ? tmux.socket : ''}`;
  const discoveryBeginP = tmux && tmux.bin ? _beginTmuxDiscovery(discoveryKey) : null;
  const releaseTmuxDiscovery = discoveryBeginP
    ? await Promise.race([
        discoveryBeginP,
        new Promise((resolve) => setTimeout(() => resolve(null), 2000)),
      ])
    : null;
  if (discoveryBeginP && !releaseTmuxDiscovery) {
    _diagLog(`[attach] ${agentId}: tmux discovery queue wait exceeded 2s — proceeding without ordering`);
    // The abandoned chain link still resolves one day — release our own
    // gate immediately then, so later attaches are not queued behind us.
    void discoveryBeginP.then((releaseFn) => {
      try { if (releaseFn) releaseFn(); } catch { /* noop */ }
    });
  }
  const initialTmuxProbe = {};

  // Attach fast path: the client-baseline probe runs in PARALLEL with
  // the channel open instead of blocking it, and the remote terminal-
  // size repair is deferred until after the channel is live. The attach
  // critical path is only getAttachConnectOpts + channel open — one
  // warm-pool round trip each. Window-control discovery keeps working
  // because the baseline probe almost always lands before our own
  // client registers; when it loses the race, discovery falls back to
  // selectOnlyClient exactly as before.
  const beforeClientsP = tmux && tmux.bin
    ? _tmuxClientSet(resolved.opts, tmux, initialTmuxProbe)
    : Promise.resolve(null);

  const tOpen0 = Date.now();
  const utf8 = _utf8Stream();
  const hooks = {
    cols, rows,
    onData: (buf) => {
      if (sender.isDestroyed()) { _dropSession(sessionId); return; }
      _termGateSend(sessionId, sender, utf8.decode(buf));
    },
    onClose: ({ code, signal }) => {
      const tail = utf8.flush();
      if (tail) _termGateSend(sessionId, sender, tail);
      _termGateClose(sessionId);
      if (!sender.isDestroyed()) {
        try { sender.send('term:status', { sessionId, kind: 'closed', code, signal }); }
        catch { /* noop */ }
      }
      _terminals.delete(sessionId);
    },
  };
  // Connect-class failures on the primary (context) endpoint retry once
  // with the agent's own machine fields (stale-context case — see
  // embedded-hub getAttachConnectOpts). Auth is included: machine_user
  // may differ from the context user.
  const ATTACH_FALLBACK_ERRORS = new Set(['connect_timeout', 'connect_refused', 'dns_failure', 'connect_lost', 'auth_failed']);
  _diagLog(`[attach] ${agentId}: openTerminalChannel begin host=${resolved.opts.host}`);
  let ch = await sshTransport.openTerminalChannel({ ...resolved.opts, command }, hooks);
  _diagLog(`[attach] ${agentId}: openTerminalChannel primary ${ch.ok ? 'ok' : 'failed ' + ch.error + ' ' + (ch.detail || '')} after ${Date.now() - tOpen0}ms`);
  if (!ch.ok && resolved.fallbackOpts && ATTACH_FALLBACK_ERRORS.has(ch.error)) {
    console.warn(`[cam-desktop] attach via context host ${resolved.opts.host} failed (${ch.error}); retrying via agent machine fields (${resolved.fallbackOpts.host})`);
    _diagLog(`[attach] context-host ${resolved.opts.host} failed (${ch.error}); retry via machine fields ${resolved.fallbackOpts.host}`);
    ch = await sshTransport.openTerminalChannel({ ...resolved.fallbackOpts, command }, hooks);
    _diagLog(`[attach] ${agentId}: openTerminalChannel fallback ${ch.ok ? 'ok' : 'failed ' + ch.error}`);
  }
  const openMs = Date.now() - tOpen0;

  if (!ch.ok) {
    if (releaseTmuxDiscovery) releaseTmuxDiscovery();
    return { ok: false, error: ch.error, detail: ch.detail };
  }
  const beforeClients = await beforeClientsP;
  _terminals.set(sessionId, {
    dispose: ch.dispose,
    write:   ch.write,
    resize:  ch.resize,
    contentsId: sender.id,
    agentId,
    _appliedCols: cols,
    _appliedRows: rows,
    opts: resolved.opts,
    tmux,
    tmuxClientTty: '',
    tmuxControlError: tmux ? '' : 'tmux metadata unavailable',
    tmuxBeforeClients: beforeClients,
    tmuxInitialDiscoveryPending: !!tmux,
    tmuxClientRecoveryAttempts: 0,
    tmuxClientRecoveryNextAt: 0,
    tmuxClientRecoveryInFlight: false,
    tmuxLastProbeError: initialTmuxProbe.tmuxLastProbeError || '',
    tmuxLastProbeMs: initialTmuxProbe.tmuxLastProbeMs || 0,
  });
  // Post-open housekeeping: size repair + window-control discovery are
  // background work — they must never add to the attach latency.
  void _repairRemoteTerminalSize(resolved.opts, agentId, cols, rows);
  if (releaseTmuxDiscovery) void _discoverTmuxClient(sessionId, beforeClients).finally(releaseTmuxDiscovery);
  _termGateOpen(sessionId, sender, payload && payload.historyHoldMs);
  return { ok: true, sessionId, timings: { open_ms: openMs } };
}

function termInput(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  const data = String(payload.data == null ? '' : payload.data);
  ent.write(data);
  return { ok: true };
}

/** Per-channel streaming UTF-8 decoder. A multibyte character split
 *  across transport chunks must not decode to '�' — decode with
 *  {stream: true} so trailing partial bytes carry into the next chunk,
 *  and flush the remainder when the channel closes. (Tabby's
 *  UTF8SplitterMiddleware equivalent.) */
function _utf8Stream() {
  const dec = new TextDecoder('utf-8');
  return {
    decode: (buf) => dec.decode(buf, { stream: true }),
    flush: () => dec.decode(),
  };
}

/* ── Ready-gate (Tabby initialDataBuffer equivalent) ────────────────
 * tmux repaints the whole pane instantly on attach; bytes arriving
 * before the renderer's xterm has opened and fitted garble the first
 * screen. Every session's data is buffered until the renderer signals
 * term:ready, with a hard cap (drop-oldest) and a fallback flush so a
 * stuck renderer can never wedge the channel. */
const TERM_READY_FALLBACK_MS = 2000;
const TERM_READY_BUFFER_CAP = 256 * 1024;
const _termReady = new Map(); // sessionId -> gate

function _rawTermSend(sessionId, sender, data) {
  if (!sender || sender.isDestroyed()) return;
  try { sender.send('term:data', { sessionId, data }); } catch { /* torn down */ }
}

function _termGateOpen(sessionId, sender, holdMs = 0) {
  // historyHoldMs (renderer attach replay): while the renderer is
  // pre-filling scrollback from pane history, the gate must hold past
  // the default 2s fallback or live bytes would interleave with the
  // history block. Capped so a wedged fetch can never hang the channel.
  const hold = Math.min(Math.max(Number(holdMs) || 0, TERM_READY_FALLBACK_MS), 30000);
  const gate = { ready: false, chunks: [], bytes: 0, sender, timer: null };
  gate.timer = setTimeout(() => {
    gate.ready = true; // renderer never signalled — flush anyway
    _termGateFlush(sessionId, gate);
  }, hold);
  if (gate.timer.unref) gate.timer.unref();
  _termReady.set(sessionId, gate);
}

function _termGateSend(sessionId, sender, data) {
  const gate = _termReady.get(sessionId);
  if (!gate || gate.ready) return _rawTermSend(sessionId, sender, data);
  gate.sender = sender;
  gate.chunks.push(data);
  gate.bytes += data.length;
  while (gate.bytes > TERM_READY_BUFFER_CAP && gate.chunks.length > 1) {
    gate.bytes -= gate.chunks.shift().length;
  }
}

function _termGateFlush(sessionId, gate) {
  if (gate.timer) { clearTimeout(gate.timer); gate.timer = null; }
  for (const chunk of gate.chunks) _rawTermSend(sessionId, gate.sender, chunk);
  gate.chunks = [];
  gate.bytes = 0;
}

function _termGateClose(sessionId) {
  const gate = _termReady.get(sessionId);
  if (!gate) return;
  gate.ready = true;
  _termGateFlush(sessionId, gate);
  _termReady.delete(sessionId);
}

function termReady(event, payload = {}) {
  const sid = String(payload && payload.sessionId || '');
  const gate = _termReady.get(sid);
  if (!gate) return { ok: true, ignored: true };
  gate.ready = true;
  _termGateFlush(sid, gate);
  return { ok: true };
}

async function termResize(event, payload = {}) {
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  const size = _terminalResizeSize(payload);
  if (!size) return { ok: true, ignored: true, reason: 'invalid_terminal_size' };
  // Skip the setWindow round trip when the size is unchanged — every
  // resize makes tmux redraw the pane, so redundant resizes add visible
  // churn on tab switches without changing anything.
  if (ent._appliedCols !== size.cols || ent._appliedRows !== size.rows) {
    ent.resize(size.cols, size.rows);
    ent._appliedCols = size.cols;
    ent._appliedRows = size.rows;
    // setWindow alone can lose (lost SIGWINCH, tmux window-size=latest
    // owned by a reattached peer): re-assert the size tmux-side.
    _scheduleRemoteSizeRepair(ent, size.cols, size.rows);
  }
  return { ok: true };
}

function termClose(event, payload = {}) {
  const sid = String(payload && payload.sessionId || '');
  const ent = _ownedTerminal(event, payload);
  if (!ent) return { ok: false, error: 'not_found' };
  _dropSession(sid);
  return { ok: true };
}

async function filesPickPrivateKey() {
  const wins = BrowserWindow.getAllWindows();
  const owner = wins.length > 0 ? wins[0] : null;
  const r = await dialog.showOpenDialog(owner || undefined, {
    title: 'Select SSH private key file',
    properties: ['openFile', 'showHiddenFiles'],
  });
  if (r.canceled || !r.filePaths || r.filePaths.length === 0) {
    return { path: null };
  }
  return { path: r.filePaths[0] };
}

/** Generic file picker (single file). Used by Nodes → Import to choose
 *  an ssh_config from disk (default remains ~/.ssh/config). Pass
 *  { directory: true } to pick a folder instead (Extensions install). */
async function filesPickFile(opts = {}) {
  const wins = BrowserWindow.getAllWindows();
  const owner = wins.length > 0 ? wins[0] : null;
  const r = await dialog.showOpenDialog(owner || undefined, {
    title: String(opts.title || 'Select file'),
    properties: opts && opts.directory
      ? ['openDirectory', 'showHiddenFiles']
      : ['openFile', 'showHiddenFiles'],
  });
  if (r.canceled || !r.filePaths || r.filePaths.length === 0) {
    return { ok: false, canceled: true, path: null };
  }
  return { ok: true, path: r.filePaths[0] };
}

/** Save-dialog + write text. Used by Nodes → Export (ssh_config format)
 *  so node sets move between machines. */
async function filesSaveText(opts = {}) {
  const wins = BrowserWindow.getAllWindows();
  const owner = wins.length > 0 ? wins[0] : null;
  const r = await dialog.showSaveDialog(owner || undefined, {
    title: String(opts.title || 'Save file'),
    defaultPath: String(opts.defaultName || 'export.txt'),
  });
  if (r.canceled || !r.filePath) return { ok: false, canceled: true };
  try {
    fs.writeFileSync(r.filePath, String(opts.content || ''), 'utf8');
    return { ok: true, path: r.filePath };
  } catch (e) {
    return { ok: false, error: 'write_failed', detail: e && e.message || String(e) };
  }
}

/** Save-dialog + write BYTES (base64 in). Used by the Browse workspace
 *  Download button — content arrives from the remote host as base64
 *  (binary-safe) and lands on disk untouched. */
async function filesSaveFile(opts = {}) {
  const wins = BrowserWindow.getAllWindows();
  const owner = wins.length > 0 ? wins[0] : null;
  const r = await dialog.showSaveDialog(owner || undefined, {
    title: String(opts.title || 'Download file'),
    defaultPath: String(opts.defaultName || 'download'),
  });
  if (r.canceled || !r.filePath) return { ok: false, canceled: true };
  try {
    const buf = Buffer.from(String(opts.contentBase64 || ''), 'base64');
    fs.writeFileSync(r.filePath, buf);
    return { ok: true, path: r.filePath, bytes: buf.length };
  } catch (e) {
    return { ok: false, error: 'write_failed', detail: e && e.message || String(e) };
  }
}

function filesReadClipboardText() {
  try {
    return { ok: true, text: clipboard.readText() || '' };
  } catch (e) {
    return { ok: false, error: 'clipboard_text_failed', detail: e && e.message || String(e) };
  }
}

function filesWriteClipboardText(payload) {
  try {
    clipboard.writeText(String((payload && payload.text) || ''));
    return { ok: true };
  } catch (e) {
    return { ok: false, error: 'clipboard_write_failed', detail: e && e.message || String(e) };
  }
}

async function filesPickAttachment() {
  const wins = BrowserWindow.getAllWindows();
  const owner = wins.length > 0 ? wins[0] : null;
  const r = await dialog.showOpenDialog(owner || undefined, {
    title: 'Attach file',
    properties: ['openFile'],
  });
  if (r.canceled || !r.filePaths || r.filePaths.length === 0) {
    return { ok: false, canceled: true };
  }
  const selected = r.filePaths[0];
  try {
    const st = fs.statSync(selected);
    if (!st.isFile()) return { ok: false, error: 'not_file' };
    const maxBytes = 50 * 1024 * 1024;
    if (st.size > maxBytes) return { ok: false, error: 'too_large', size: st.size, maxBytes };
    const buf = fs.readFileSync(selected);
    return {
      ok: true,
      filename: path.basename(selected),
      size: buf.length,
      data: buf.toString('base64'),
    };
  } catch (e) {
    return { ok: false, error: 'read_failed', detail: e && e.message || String(e) };
  }
}

function _attachmentFromPath(selected) {
  try {
    const st = fs.statSync(selected);
    if (!st.isFile()) return { ok: false, error: 'not_file', path: selected };
    const maxBytes = 50 * 1024 * 1024;
    if (st.size > maxBytes) return { ok: false, error: 'too_large', size: st.size, maxBytes, path: selected };
    const buf = fs.readFileSync(selected);
    return {
      ok: true,
      filename: path.basename(selected),
      size: buf.length,
      data: buf.toString('base64'),
    };
  } catch (e) {
    return { ok: false, error: 'read_failed', detail: e && e.message || String(e), path: selected };
  }
}

function _clipboardFilePaths() {
  const formats = process.platform === 'win32' ? ['FileNameW', 'FileName'] : ['text/uri-list'];
  for (const fmt of formats) {
    try {
      const b = clipboard.readBuffer(fmt);
      if (!b || !b.length) continue;
      if (fmt === 'FileNameW') {
        return b.toString('utf16le').split('\u0000').map(v => v.trim()).filter(Boolean);
      }
      if (fmt === 'FileName') {
        return b.toString('utf8').split('\u0000').map(v => v.trim()).filter(Boolean);
      }
      const txt = b.toString('utf8');
      return txt.split(/\r?\n/).map(v => v.trim()).filter(v => v && !v.startsWith('#'))
        .map(v => v.startsWith('file://') ? decodeURIComponent(v.replace(/^file:\/\//, '')) : v);
    } catch (_) {}
  }
  return [];
}

async function filesReadClipboardAttachments() {
  const paths = _clipboardFilePaths();
  if (paths.length) {
    const files = [];
    for (const p of paths.slice(0, 8)) {
      const r = _attachmentFromPath(p);
      if (!r.ok) return r;
      files.push(r);
    }
    return { ok: true, files, source: 'files' };
  }

  try {
    const img = clipboard.readImage();
    if (img && !img.isEmpty()) {
      const buf = img.toPNG();
      const ts = new Date().toISOString().replace(/[-:]/g, '').replace(/\..*/, '').replace('T', '-');
      return {
        ok: true,
        source: 'image',
        files: [{ filename: `clipboard-image-${ts}.png`, size: buf.length, data: buf.toString('base64') }],
      };
    }
  } catch (e) {
    return { ok: false, error: 'clipboard_image_failed', detail: e && e.message || String(e) };
  }

  return { ok: false, error: 'empty_clipboard', detail: 'Clipboard does not contain a file or image.' };
}
/* ─────────────── App lifecycle ─────────────── */

app.whenReady().then(() => {
  ipcMain.on('cam:restart', () => {
    app.relaunch();
    app.exit(0);
  });

  // Full in-app reset ("Reload app" button): restart the backend
  // WITHOUT closing the window — dispose every terminal channel, drop
  // both SSH pools, and restart the embedded hub (its store reloads
  // from disk, so nodes/agents/credentials are untouched). The renderer
  // reloads itself right after. Same end state as quit + reopen, minus
  // the window flash.
  ipcMain.handle('diag:log', (_e, line) => {
    _diagLog(`[renderer] ${String(line || '').slice(0, 300)}`);
    return { ok: true };
  });

  // Diagnostics page: return the last N lines of the app diag log
  // (ssh connects, attach stages, resets, renderer events). Read-only.
  ipcMain.handle('diag:tail', (_e, lines = 300) => {
    try {
      const f = path.join(app.getPath('userData'), 'cam-desktop.log');
      const text = fs.readFileSync(f, 'utf8');
      const all = text.split('\n');
      const n = Math.max(1, Math.min(2000, Number(lines) || 300));
      return { ok: true, lines: all.slice(-n) };
    } catch (e) {
      return { ok: false, error: 'diag_read_failed', detail: e && e.message || String(e), lines: [] };
    }
  });

  ipcMain.handle('app:reset', async () => {
    try {
      const nTerms = _terminals.size;
      for (const sid of [..._terminals.keys()]) _dropSession(sid);
      stopForwardingManager();
      stopClientForwarder();
      sshTransport.closeAll();
      const nGates = _resetTmuxDiscovery();
      _diagLog(`[app:reset] terminals disposed (${nTerms}), forwarding stopped, SSH pools dropped, tmux discovery gates released (${nGates}); restarting hub`);
      _ensureBackendsConfigured();
      const r = await embeddedHub.restart({ dataDir: userDataDir(), appVersion: app.getVersion() });
      if (r && r.ok) {
        assistantHost.setHub({ url: r.apiUrl, token: r.apiToken });
        startForwardingManager();
        _diagLog(`[app:reset] hub restarted on ${r.apiUrl} — reset complete`);
        return { ok: true };
      }
      _diagLog(`[app:reset] hub restart FAILED: ${(r && (r.error || r.detail)) || 'unknown'}`);
      return { ok: false, error: (r && r.error) || 'hub_restart_failed', detail: (r && r.detail) || 'embedded hub restart failed' };
    } catch (e) {
      _diagLog(`[app:reset] FAILED: ${(e && e.message) || e}`);
      return { ok: false, error: 'reset_failed', detail: e && e.message || String(e) };
    }
  });

  // Direct Hub lifecycle (CAM-DESK-DIRECT-010..019). All handlers are
  // argument-free or take a tiny structured payload; main owns every
  // port/token decision. The renderer cannot specify a binary, a
  // path, an environment, or a shell string — there is no shell.
  ipcMain.handle('local:check',      () => localCheck());
  ipcMain.handle('local:start',      () => localStart());
  ipcMain.handle('local:stop',       () => localStop());
  ipcMain.handle('local:restart',    () => localRestart());
  ipcMain.handle('local:logs',       () => localLogs());
  ipcMain.handle('local:getProfile', () => localGetProfile());

  // Narrow file picker for the Nodes "Add Host" key-file field.
  // Argument-free; main owns the dialog config.
  ipcMain.handle('files:pickPrivateKey', () => filesPickPrivateKey());
  ipcMain.handle('files:pickAttachment',  () => filesPickAttachment());
  ipcMain.handle('files:pickFile',        (_e, opts) => filesPickFile(opts));
  ipcMain.handle('files:saveText',        (_e, opts) => filesSaveText(opts));
  ipcMain.handle('files:saveFile',        (_e, opts) => filesSaveFile(opts));
  ipcMain.handle('files:readClipboardText', () => filesReadClipboardText());
  ipcMain.handle('files:writeClipboardText', (_e, payload) => filesWriteClipboardText(payload));
  ipcMain.handle('files:readClipboardAttachments', () => filesReadClipboardAttachments());
  ipcMain.handle('net:probe', (_event, payload) => netProbe(payload && payload.url || '', payload && payload.timeoutMs || 8000));

  // Terminal mode (CAM-DESK-TERM-001..005). Secrets stay in main.
  ipcMain.handle('term:open',   (event, p) => termOpen(event, p));
  ipcMain.handle('term:ready',  (event, p) => termReady(event, p));
  ipcMain.handle('term:input',  (event, p) => termInput(event, p));
  ipcMain.handle('term:resize', (event, p) => termResize(event, p));
  ipcMain.handle('term:close',  (event, p) => termClose(event, p));
  ipcMain.handle('term:listWindows', (event, p) => termListWindows(event, p));
  ipcMain.handle('term:selectWindow', (event, p) => termSelectWindow(event, p));
  ipcMain.handle('term:createWindow', (event, p) => termCreateWindow(event, p));
  ipcMain.handle('term:copyMode', (event, p) => termEnterCopyMode(event, p));
  ipcMain.handle('term:cancelCopyMode', (event, p) => termCancelCopyMode(event, p));

  // Assistant (docs/desktop/assistant-design.md): the scoped surface for
  // the built-in assistant extension. Main owns the child process; the
  // renderer only sends text and polls the event log. The LLM token
  // never crosses the bridge — it lives in the credential store.
  ipcMain.handle('assistant:status',   () => { _ensureBackendsConfigured(); return assistantHost.status(); });
  ipcMain.handle('assistant:configure', (_e, p) => { _ensureBackendsConfigured(); return assistantHost.setConfig(p || {}); });
  ipcMain.handle('assistant:models',   (_e, p) => { _ensureBackendsConfigured(); return assistantHost.listModels(p || {}); });
  ipcMain.handle('assistant:start',    () => { _ensureBackendsConfigured(); return assistantHost.start(); });
  ipcMain.handle('assistant:stop',     () => assistantHost.stop());
  ipcMain.handle('assistant:send',     (_e, p) => assistantHost.send(p || {}));
  ipcMain.handle('assistant:poll',     (_e, p) => assistantHost.poll(p || {}));
  ipcMain.handle('assistant:reset',    () => assistantHost.reset());
  ipcMain.handle('assistant:threads',  () => { _ensureBackendsConfigured(); return assistantHost.threads(); });
  ipcMain.handle('assistant:thread-new', () => assistantHost.newChat());
  ipcMain.handle('assistant:thread-open', (_e, p) => assistantHost.openThread(p || {}));
  ipcMain.handle('assistant:thread-delete', (_e, p) => assistantHost.deleteThread(p || {}));
  startClientForwarder();
  createMainWindow();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) createMainWindow();
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});

// After an OS sleep the pooled SSH sockets that were idle are almost
// certainly half-dead — drop exactly those (busy connections keep their
// live terminals and detect via their own traffic). The next attach
// then reconnects fresh instead of hanging on a corpse for 45-60s.
powerMonitor.on('resume', () => {
  try {
    sshTransport.dropIdleEntries();
    console.warn('[cam-desktop] OS resume: dropped idle pooled SSH entries');
    _diagLog('[cam-desktop] OS resume: dropped idle pooled SSH entries');
  } catch (_) {}
});

// CAM-DESK-DIRECT-011 ownership cleanup: when the app exits, stop the
// embedded Hub we started. Nothing else listens on the loopback port
// we own, so this is a no-op if Start was never clicked.
app.on('before-quit', () => {
  // Dispose every open terminal channel before the embedded Hub
  // teardown so any pooled ssh2 client can flush its END/CLOSE frames
  // cleanly.
  for (const sid of [..._terminals.keys()]) _dropSession(sid);
  try { assistantHost.stop(); } catch (_) {}
  stopForwardingManager();
  stopClientForwarder();
  try {
    // best-effort, synchronous-flavored — the close callback may fire
    // after Electron exits; that's fine because the OS reclaims the
    // socket on process exit.
    embeddedHub.stop();
  } catch (_) {}
});

// Single-instance: focus existing window if user reopens the app.
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    const wins = BrowserWindow.getAllWindows();
    if (wins.length > 0) {
      const w = wins[0];
      if (w.isMinimized()) w.restore();
      w.focus();
    }
  });
}
