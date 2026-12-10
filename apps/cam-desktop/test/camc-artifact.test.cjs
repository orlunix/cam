'use strict';

// Private Hub, mocked SSH/SFTP, real static release bytes. No user node touched.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const http = require('node:http');
const artifact = require('../electron/camc-artifact.cjs');

async function main() {
  const [binary, sidecar] = process.argv.slice(2);
  assert(binary && sidecar, 'usage: node camc-artifact.test.cjs NATIVE_BINARY SIDECAR');
  const content = fs.readFileSync(binary), metadata = fs.readFileSync(sidecar);
  const native = artifact.inspect(content, metadata);
  assert.equal(native.engine, 'rust');
  assert.equal(artifact.probe(native), 'uname -m');
  assert(artifact.matchesHost(native, native.arch + '\n'));
  assert(!artifact.matchesHost(native, 'unrecognized\n'));
  const legacy = Buffer.from('#!/usr/bin/env python3\n__version__ = "1.2.3"\n');
  const python = artifact.inspect(legacy, null);
  assert.equal(python.version, '1.2.3');
  assert.equal(artifact.probe(python), 'command -v python3');
  assert.throws(() => artifact.inspect(content, null), /metadata/);
  assert.throws(() => artifact.inspect(content, Buffer.from('{')), /metadata/);
  for (const patch of [{ size: 1 }, { sha256: '0'.repeat(64) }, { target: 'unsupported' },
    { target: native.arch === 'aarch64' ? 'x86_64-unknown-linux-musl' : 'aarch64-unknown-linux-musl' },
    { format: 2 }, { format: 1.5 }, { size: content.length + 0.5 },
    { engine: 'python' }, { version: '1.2' }]) {
    assert.throws(() => artifact.inspect(content, Buffer.from(JSON.stringify({ ...JSON.parse(metadata), ...patch }))), /metadata/);
  }

  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'camc-artifact-hub-'));
  const resources = path.join(root, 'resources'), bundleDir = path.join(resources, 'camc');
  fs.mkdirSync(bundleDir, { recursive: true });
  const bundle = path.join(bundleDir, 'camc');
  fs.writeFileSync(bundle, content);
  fs.writeFileSync(bundle + '.json', metadata);
  Object.defineProperty(process, 'resourcesPath', { value: resources, configurable: true });
  const hub = require('../electron/embedded-hub.cjs');
  const calls = [], uploads = [];
  let cpu = native.arch, remoteVersion = '', failProbe = null;
  hub.configure({ sshTransport: {
    async execRemote(opts) {
      const command = String(opts.command || '');
      calls.push(command);
      if (failProbe) return { ok: false, error: failProbe, detail: 'fixture connection error' };
      if (command.includes(' version')) return remoteVersion
        ? { ok: true, stdout: remoteVersion + '\n' }
        : { ok: true, stdout: '__CAMC_MISSING__\n' };
      if (command.includes('uname -m')) return { ok: true, stdout: cpu + '\n' };
      if (command.includes('command -v python3')) return { ok: false, error: 'remote_nonzero' };
      if (command.includes('camc-update ')) {
        remoteVersion = 'camc v' + native.version + ' (rust-candidate)';
        return { ok: true, stdout: 'CAMC_UPDATE installed ' + native.version + '\n' };
      }
      if (command.includes('--json list')) return { ok: true, stdout: '[]' };
      return { ok: true, stdout: '{}' };
    },
    async writeRemoteFile(opts) {
      uploads.push(opts.content);
      return { ok: true, bytes: opts.content.length };
    },
    closeAll() {},
  } });
  try {
    const started = await hub.start({ dataDir: path.join(root, 'data'), apiToken: 'fixture-token' });
    assert(started.ok);
    async function request(method, endpoint, body) {
      return new Promise((resolve, reject) => {
        const url = new URL(endpoint, started.apiUrl);
        const req = http.request(url, { method, headers: {
          Authorization: 'Bearer ' + started.apiToken, 'Content-Type': 'application/json',
        } }, res => {
          let data = '';
          res.on('data', chunk => { data += chunk; });
          res.on('end', () => resolve({ status: res.statusCode, body: JSON.parse(data) }));
        });
        req.setTimeout(15000, () => req.destroy(new Error('private Hub request timed out')));
        req.on('error', reject);
        if (body) req.write(JSON.stringify(body));
        req.end();
      });
    }
    async function sync(name) {
      // Creating a context also starts its first sync; count that deployment.
      calls.length = 0; uploads.length = 0;
      const created = await request('POST', '/api/contexts', {
        name, host: '127.0.0.1', user: 'fixture', port: 22, auth_method: 'agent', path: '/work',
      });
      assert.equal(created.status, 201, JSON.stringify(created));
      return (await request('POST', '/api/contexts/' + name + '/sync', {})).body;
    }

    let result = await sync('native-first');
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(uploads.length, 1, JSON.stringify({ result, calls }));
    assert(uploads[0].equals(content));
    assert(calls.some(c => c.includes('uname -m')));
    assert(!calls.some(c => c.includes('command -v python3')));

    remoteVersion = 'camc v0.0.1'; cpu = 'wrong-cpu';
    result = await sync('wrong-cpu');
    assert.equal(result.error, 'native_arch_mismatch', JSON.stringify(result));
    assert.equal(uploads.length, 0);
    assert.equal(remoteVersion, 'camc v0.0.1');

    remoteVersion = 'camc v99.0.0';
    result = await sync('newer-remote');
    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(uploads.length, 0);
    assert(!calls.some(c => c.includes('uname -m') || c.includes('command -v python3')));

    remoteVersion = ''; cpu = native.arch;
    fs.unlinkSync(bundle + '.json');
    result = await sync('missing-metadata');
    assert(result.error, JSON.stringify(result));
    assert.equal(uploads.length, 0);

    fs.writeFileSync(bundle, legacy);
    result = await sync('legacy-no-python');
    assert.equal(result.error, 'python3_missing', JSON.stringify(result));
    assert(calls.some(c => c.includes('command -v python3')));
    assert.equal(uploads.length, 0);

    failProbe = 'auth_failed';
    result = await sync('auth-failure');
    assert.equal(result.error, 'auth_failed', JSON.stringify(result));
    assert.equal(uploads.length, 0);
    console.log('PASS: artifact validation and 6 private Desktop Hub sync scenarios');
  } finally {
    await hub.stop();
    fs.rmSync(root, { recursive: true, force: true });
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
