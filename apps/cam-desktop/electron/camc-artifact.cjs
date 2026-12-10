'use strict';

// A Linux ELF cannot be executed by Windows/macOS just to obtain its version.
// Its matching sidecar supplies public metadata; verify bytes before trusting it.
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const targets = { x86_64: 62, aarch64: 183, riscv64gc: 243 };

function inspect(content, sidecar) {
  if (!Buffer.isBuffer(content) || content.length === 0) throw new Error('bundled camc is empty');
  if (!content.subarray(0, 4).equals(Buffer.from([127, 69, 76, 70]))) {
    const match = /__version__\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"/.exec(content.toString('utf8'));
    return { engine: 'python', version: match ? match[1] : null, target: null, arch: null };
  }
  try {
    if (!sidecar || sidecar.length > 65536 || content.length < 20 || content[4] !== 2 || content[5] !== 1) throw new Error();
    const info = JSON.parse(sidecar.toString('utf8'));
    const version = typeof info.version === 'string' && /^\d+\.\d+\.\d+$/.test(info.version);
    const arch = typeof info.target === 'string' && info.target.split('-')[0];
    if (info.format !== 1 || info.engine !== 'rust' || !version || !Object.hasOwn(targets, arch)
      || info.target !== `${arch}-unknown-linux-musl` || content.readUInt16LE(18) !== targets[arch]
      || !Number.isSafeInteger(info.size) || info.size !== content.length
      || !/^[a-f0-9]{64}$/.test(info.sha256 || '')
      || crypto.createHash('sha256').update(content).digest('hex') !== info.sha256) throw new Error();
    return { engine: 'rust', version: info.version, target: info.target, arch };
  } catch (_) {
    throw new Error('native camc needs matching, valid camc.json release metadata');
  }
}

function probe(info) {
  return info.engine === 'rust' ? 'uname -m' : 'command -v python3';
}

function matchesHost(info, output) {
  const aliases = { amd64: 'x86_64', arm64: 'aarch64', riscv64: 'riscv64gc' };
  const actual = String(output || '').trim();
  return info.arch === (aliases[actual] || actual);
}

const MISSING = '__CAMC_MISSING__';
const quote = value => "'" + String(value).replace(/'/g, "'\\''") + "'";
function versionProbe() {
  return '/bin/sh -c ' + quote('if [ ! -e "$HOME/.cam/camc" ] && [ ! -L "$HOME/.cam/camc" ]; then printf "%s\\n" ' +
    MISSING + '; else "$HOME/.cam/camc" version; fi');
}
function remoteVersion(output) {
  const lines = String(output || '').split(/\r?\n/).filter(line => /^camc v?\d+\.\d+\.\d+(?:\s|$)/.test(line));
  if (lines.length !== 1 || String(output).split(/\r?\n/).includes(MISSING)) return null;
  const version = lines[0].match(/^camc v?(\d+)\.(\d+)\.(\d+)/).slice(1).map(Number);
  return version.every(Number.isSafeInteger) ? version : null;
}
function missing(output) { return String(output || '').trim() === MISSING; }
function installCommand(version, relative, client, content) {
  const script = fs.readFileSync(path.join(__dirname, 'camc-update.sh'), 'utf8');
  const hash = crypto.createHash('sha256').update(content).digest('hex');
  // Keep the SSH command on one physical line, including for csh logins.
  return '/bin/sh -c ' + quote('printf %s "$1" | base64 -d | /bin/sh -s -- "$2" "$3" "$4" "$5"') +
    ' camc-update ' + [Buffer.from(script).toString('base64'), version, relative, client, hash].map(quote).join(' ');
}
module.exports = { inspect, probe, matchesHost, versionProbe, remoteVersion, missing, installCommand };
