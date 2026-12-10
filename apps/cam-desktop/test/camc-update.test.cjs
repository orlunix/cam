'use strict';
// Real POSIX installs and the real private Desktop updater; no user Home/SSH.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const vm = require('node:vm');
const { spawn, spawnSync } = require('node:child_process');
const artifact = require('../electron/camc-artifact.cjs');
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'camc-update-test-'));
let passes = 0;
const cli = (version, extra = '') => Buffer.from('#!/bin/sh\n' + extra + '\nprintf "camc v' + version + '\\n"\n');
function fixture() {
  const home = fs.mkdtempSync(path.join(root, 'home-'));
  fs.mkdirSync(path.join(home, '.cam'), { mode: 0o700 });
  return home;
}
function write(home, bytes) { fs.writeFileSync(path.join(home, '.cam/camc'), bytes, { mode: 0o700 }); }
function shell(home, command, login = '/bin/sh') {
  return spawnSync(login, ['-c', command], { env: { ...process.env, HOME: home }, encoding: 'utf8', timeout: 10000 });
}
function staged(home, version, bytes = cli(version), client = 'desktop/fixture') {
  const relative = '.cam/camc-update-' + Math.random().toString(16).slice(2) + '.tmp';
  fs.writeFileSync(path.join(home, relative), bytes, { mode: 0o600 });
  return { relative, command: artifact.installCommand(version, relative, client, bytes) };
}
async function main() {
  for (const [existing, expected] of [[null, '1.2.194'], ['1.2.190', '1.2.194'], ['1.2.194', '1.2.194'], ['1.2.228', '1.2.228'], ['1.2.244', '1.2.244']]) {
    const home = fixture();
    if (existing) write(home, cli(existing));
    const before = existing && fs.statSync(path.join(home, '.cam/camc')).ino;
    const { relative, command } = staged(home, '1.2.194');
    assert(!command.includes('\n'), 'csh-compatible single-line transport');
    const result = shell(home, command);
    assert.equal(result.status, 0, result.stderr);
    assert(shell(home, '"$HOME/.cam/camc" version').stdout.includes(expected));
    if (existing && existing >= '1.2.194') assert.equal(fs.statSync(path.join(home, '.cam/camc')).ino, before);
    assert(!fs.existsSync(path.join(home, relative)));
    if (!existing || existing === '1.2.190') {
      const log = fs.readFileSync(path.join(home, '.cam/camc-updates.log'), 'utf8');
      assert(log.includes('action=installed') && log.includes('client=desktop/fixture') && log.includes('after=1.2.194'));
    }
    passes++;
  }
  for (const body of ['#!/bin/sh\nexit 1\n', '#!/bin/sh\necho Python-3.12.2\n', '#!/bin/sh\necho "camc v1.2.228"; exit 1\n']) {
    const home = fixture(); write(home, Buffer.from(body));
    const before = fs.readFileSync(path.join(home, '.cam/camc'));
    const result = shell(home, staged(home, '1.2.194').command);
    assert.notEqual(result.status, 0);
    assert(fs.readFileSync(path.join(home, '.cam/camc')).equals(before)); passes++;
  }
  {
    const home = fixture(); write(home, cli('1.2.190'));
    const item = staged(home, '1.2.194'); fs.appendFileSync(path.join(home, item.relative), '# corrupted\n');
    assert.notEqual(shell(home, item.command).status, 0);
    assert(shell(home, '"$HOME/.cam/camc" version').stdout.includes('1.2.190')); passes++;
    assert.notEqual(shell(home, staged(home, '1.2.194', cli('1.2.228')).command).status, 0); passes++;
  }
  {
    const home = fixture();
    fs.symlinkSync('/missing-camc-fixture', path.join(home, '.cam/camc'));
    assert.notEqual(shell(home, staged(home, '1.2.194').command).status, 0);
    assert(fs.lstatSync(path.join(home, '.cam/camc')).isSymbolicLink()); passes++;
    const probe = shell(home, artifact.versionProbe());
    assert.notEqual(probe.status, 0); assert(!artifact.missing(probe.stdout)); passes++;
  }
  {
    const home = fixture();
    assert(artifact.missing(shell(home, artifact.versionProbe()).stdout));
    assert.equal(artifact.remoteVersion('Python 3.12.2\n'), null);
    assert.equal(artifact.remoteVersion('1.2.228\n'), null);
    assert.deepEqual(artifact.remoteVersion('banner 3.6.0\ncamc v1.2.228 (build)\n'), [1, 2, 228]);
    assert.equal(artifact.remoteVersion('camc v1.2.228\ncamc v1.2.194\n'), null); passes++;
  }
  {
    const home = fixture(); write(home, cli('1.2.190'));
    fs.mkdirSync(path.join(home, '.cam/server'), { mode: 0o700 });
    const lock = path.join(home, '.cam/server/setup.lock');
    const holder = spawn('flock', ['-n', lock, '/bin/sh', '-c', 'echo ready; read release'], { stdio: ['pipe', 'pipe', 'pipe'] });
    try {
      await new Promise((resolve, reject) => { holder.stdout.once('data', resolve); holder.once('error', reject); });
      assert.notEqual(shell(home, staged(home, '1.2.194').command).status, 0);
      assert(shell(home, '"$HOME/.cam/camc" version').stdout.includes('1.2.190')); passes++;
    } finally { holder.stdin.end('release\n'); await new Promise(resolve => holder.once('close', resolve)); }
  }
  for (const login of ['/bin/bash', '/bin/tcsh']) {
    if (!fs.existsSync(login)) continue;
    const home = fixture(); const result = shell(home, staged(home, '1.2.194').command, login);
    assert.equal(result.status, 0, login + ': ' + result.stderr); passes++;
  }
  const source = fs.readFileSync(path.join(__dirname, '../electron/embedded-hub.cjs'), 'utf8');
  const ensure = source.slice(source.indexOf('async function _ensureRemoteCamc('), source.indexOf('\nfunction _bundledSkillmPath()'));
  const helpers = source.slice(source.indexOf('function _parseCamcVersion('), source.indexOf('function _remoteCamcReadyKey('));
  for (const mode of ['valid', 'empty', 'error', 'race']) {
    const home = fixture(); write(home, cli(mode === 'race' ? '1.2.190' : '1.2.228'));
    let uploads = 0;
    const content = cli('1.2.194');
    const context = { state: { remoteCamcReadyCache: new Map(), store: {} }, crypto: require('node:crypto'), camcArtifact: artifact,
      _readBundledCamc: () => ({ artifact: { engine: 'python' }, version: [1, 2, 194], content, hash: 'fixture' }),
      _remoteCamcReadyKey: () => 'fixture', _markRemoteCamcReady: () => {}, pushLog: () => {}, REMOTE_CAMC: '~/.cam/camc',
      _sshTransport: {
        async execRemote({ command }) {
          if (command === artifact.versionProbe() && mode === 'empty') return { ok: true, stdout: '' };
          if (command === artifact.versionProbe() && mode === 'error') return { ok: false, error: 'remote_nonzero' };
          const r = shell(home, command); return { ok: r.status === 0, stdout: r.stdout, stderr: r.stderr, error: 'remote_nonzero' };
        },
        async writeRemoteFile({ remotePath, content }) {
          uploads++; fs.writeFileSync(path.join(home, remotePath), content);
          if (mode === 'race') write(home, cli('1.2.228')); // another updater completed during upload
          return { ok: true };
        },
      } };
    vm.createContext(context); vm.runInContext(helpers + '\n' + ensure + '\nthis.ensure = _ensureRemoteCamc;', context);
    const result = await context.ensure({}, { force: true });
    assert.equal(result.ok, !['empty', 'error'].includes(mode), JSON.stringify(result));
    assert.equal(uploads, mode === 'race' ? 1 : 0);
    assert(shell(home, '"$HOME/.cam/camc" version').stdout.includes('1.2.228')); passes++;
  }
  console.log('PASS: ' + passes + ' real installer/probe/lock/shell and Desktop updater cases');
}
main().catch(e => { console.error(e); process.exitCode = 1; }).finally(() => fs.rmSync(root, { recursive: true, force: true }));
