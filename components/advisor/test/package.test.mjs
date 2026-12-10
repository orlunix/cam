import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {ROOT,run,fixture} from './helpers.mjs';
const packaged=fs.existsSync(path.join(ROOT,'release.json'));
test('actual packaged Node, no user PATH/Python/Node, poisoned NODE_OPTIONS stripped',{skip:!packaged},async t=>{
  const f=fixture();t.after(()=>f.close());
  const r=await run(path.join(ROOT,'bin/adv'),['--version'],{env:{HOME:f.home,PATH:'/no-programs',NODE_OPTIONS:'--require /nonexistent/user-preload.cjs'},timeout:5000});
  assert.match(r.stdout,/adv 0\.3\.0-preview/);
  assert.equal(fs.existsSync(path.join(ROOT,'node_modules')),false);assert.equal(fs.existsSync(path.join(ROOT,'legacy-python')),false);
});
test('actual distribution checksums/modes and all pinned SDKs',{skip:!packaged},()=>{
  const m=JSON.parse(fs.readFileSync(path.join(ROOT,'release.json')));assert.deepEqual(m.engines.map(e=>e.pi_version).sort(),['0.73.1','1.6.0','1.7.0']);
  const buffer=Buffer.alloc(1024*1024);
  for(const [name,want] of Object.entries(m.files)) {
    const filename=path.join(ROOT,name),fd=fs.openSync(filename,'r'),sha=crypto.createHash('sha256');let n;
    try{while((n=fs.readSync(fd,buffer,0,buffer.length,null)))sha.update(buffer.subarray(0,n));}finally{fs.closeSync(fd);}
    assert.equal(sha.digest('hex'),want,name);assert.equal(fs.statSync(filename).mode&0o777,['runtime/node','bin/adv'].includes(name)?0o755:0o644,name);
  }
});
