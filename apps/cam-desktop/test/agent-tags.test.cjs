'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

// Exercise the production validators without starting Electron or a DOM.
const root = path.resolve(__dirname, '../../..');
const validators = [
  ['apps/cam-desktop/electron/embedded-hub.cjs', '_validTag'],
  ['web/js/desktop/shell.js', '_safeTag'],
  ['web/js/shared/agent-helpers.js', 'safeTag'],
].map(([file, name]) => {
  const source = fs.readFileSync(path.join(root, file), 'utf8');
  const fn = source.match(new RegExp(`function ${name}\\([^)]*\\)\\s*\\{[\\s\\S]*?\\n\\s*\\}`));
  assert(fn, `${file}: missing validator`);
  return [file, vm.runInNewContext(`(${fn[0]})`)];
});

for (const [file, validate] of validators) {
  for (const tag of ['review', 'group:o3tracer-siteb', 'parent:11111111', 'children:22222222', 'parent:node-a:11111111',
    'children:example.com:22222222', 'x'.repeat(64)]) {
    assert.strictEqual(validate(tag), true, `${file}: ${tag}`);
  }
  for (const tag of ['', 'x'.repeat(65), 'bad tag', 'parent:node:$(id)',
    'children:node:id\n', 'tag\r', 'tag\x1b', '../file/name', 'tag;cmd', '中文']) {
    assert.strictEqual(validate(tag), false, `${file}: ${JSON.stringify(tag)}`);
  }
}
console.log('51 tag compatibility cases passed');
