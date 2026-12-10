'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');

test('Relay/desktop local Node removal persists, never executes SSH, and isolates endpoints', async t => {
  const hub = require('../electron/embedded-hub.cjs');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cam-node-remove-'));
  const contexts = [
    { id: 'one', name: 'workspace', machine: { type: 'ssh', host: 'offline.invalid', user: 'owner', port: 22 } },
    { id: 'two', name: 'other', machine: { type: 'ssh', host: 'offline.invalid', user: 'owner', port: 2222 } },
    { id: 'three', name: 'other-user', machine: { type: 'ssh', host: 'offline.invalid', user: 'another', port: 22 } },
    { id: 'four', name: 'other-host', machine: { type: 'ssh', host: 'another.invalid', user: 'owner', port: 22 } },
    { id: 'five', name: 'second-workspace', machine: contextsDummy() },
  ];
  function contextsDummy() { return { type: 'ssh', host: 'offline.invalid', user: 'owner', port: 22 }; }
  const agents = contexts.slice(0, 4).map(c => ({ id: 'same-id', name: c.id, status: 'running', context_name: c.name,
    machine_type: 'ssh', machine_host: c.machine.host, machine_user: c.machine.user, machine_port: c.machine.port }));
  agents.push({ id: 'legacy', context_name: 'workspace' }, { id: 'orphan', status: 'running',
    machine_host: 'offline.invalid', machine_user: 'owner', machine_port: 22 });
  fs.writeFileSync(path.join(dir, 'embedded-hub.json'), JSON.stringify({ schema: 1, contexts, agents }));
  let sshCalls = 0;
  hub.configure({ sshTransport: { execRemote: async () => { sshCalls++; throw Error('unexpected SSH'); }, closeAll() {} } });
  t.after(async () => { await hub.stop(); fs.rmSync(dir, { recursive: true, force: true }); });
  const live = await hub.start({ dataDir: dir, apiToken: 'node-removal-test-only', port: 0 });
  assert.ok(live.ok, JSON.stringify(live));
  const req = (method, url, auth = true) => fetch(live.apiUrl + url, { method,
    headers: auth ? { authorization: 'Bearer ' + live.apiToken } : {} });
  assert.equal((await req('DELETE', '/api/contexts/one/local', false)).status, 401);
  assert.equal((await req('DELETE', '/api/contexts/missing/local')).status, 404);
  assert.equal((await req('DELETE', '/api/contexts/one/unsupported')).status, 404);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 'embedded-hub.json'))).agents.length, 6);
  const response = await req('DELETE', '/api/contexts/one/local');
  assert.equal(response.status, 200);
  const result = await response.json();
  assert.equal(result.local_only, true);
  assert.equal(result.agents_removed, 3);
  const saved = JSON.parse(fs.readFileSync(path.join(dir, 'embedded-hub.json')));
  assert.deepEqual(saved.contexts.map(c => c.id), ['two', 'three', 'four', 'five']);
  assert.deepEqual(saved.agents.map(a => a.name), ['two', 'three', 'four']);
  assert.ok(saved.agents.every(a => a.status === 'running'));
  assert.equal(sshCalls, 0);
  assert.equal((await req('DELETE', '/api/contexts/one/local')).status, 404);
  assert.equal((await req('DELETE', '/api/contexts/five/local')).status, 200);
  assert.equal((await (await req('GET', '/api/agents')).json()).agents.length, 3);
});

// Execute the real shared click handler with the persistence boundary mocked.
// Unsupported/failed local removal must not fall back to remote deletion.
for (const fail of [false, true]) test('Nodes click handler is local-only, failure=' + fail, async () => {
  const source = fs.readFileSync(path.resolve(__dirname, '../../../web/js/shared/nodes-mode.js'), 'utf8');
  const begin = source.indexOf("    listEl.querySelectorAll('.host-delete-btn')");
  const end = source.indexOf("    listEl.querySelectorAll('.sync-host-btn')", begin);
  let click;
  const calls = [], toasts = [], meta = [];
  const node = { key: 'node-key', host: 'offline.invalid', user: 'owner', port: 22, isSSH: true,
    contexts: [{ id: 'one', name: 'workspace' }] };
  const button = { dataset: { key: node.key }, textContent: 'Delete Host', addEventListener(event, handler) { click = handler; } };
  const context = { hosts: [node], listEl: { querySelectorAll: () => [button] }, window: { confirm: text => { assert.match(text, /keep running/); return true; } },
    setStatus() {}, showToast: (...args) => toasts.push(args), persistReady: async () => {},
    persistDelete: async (id, opts) => { calls.push({ id, opts }); if (fail) throw Error('404 unsupported'); return { agents_removed: 2 }; },
    lastSync: new Map(), expandedCtxNames: new Set(), contextSyncKey: c => c.id, expandedHostKey: node.key,
    removeHostMeta: key => meta.push(key), loadContextsAndAdapters: async () => {}, loadAgents: async () => {},
    formatOpError: (op, err) => err.message };
  vm.runInNewContext(source.slice(begin, end), context);
  await click({ stopPropagation() {} });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].id, 'one');
  assert.equal(calls[0].opts.localOnly, true);
  assert.equal(meta.length, fail ? 0 : 1);
  assert.equal(toasts.at(-1)[1], fail ? 'warning' : 'success');
});
