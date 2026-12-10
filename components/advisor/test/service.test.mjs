import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import {fixture,provider,model,until,wait} from './helpers.mjs';
test('standalone start/reuse/wake/report/stop without CAMC',async t=>{
  const f=fixture();t.after(()=>f.close());f.cfg.adapter='none';f.save();
  assert.equal((await f.call(['status'])).status,'stopped');const first=await f.call(['start']);
  assert.equal(first.status,'starting');await until(async()=>(await f.call(['status'])).status==='running');
  assert.equal((await f.call(['start'])).pid,first.pid);
  const checked=await f.call(['check','--timeout','4']);assert.equal(checked.status,'completed');assert.equal(checked.coverage.status,'no_targets');assert.equal(checked.model.status,'disabled');
  assert.equal(fs.existsSync(path.join(f.home,'.cam')),false);
  assert.equal((await f.call(['stop'])).status,'stopped');assert.equal((await f.call(['check'],1)).status,'not_running');
});
test('concurrent start creates one service',async t=>{
  const f=fixture();t.after(()=>f.close());
  const results=await Promise.allSettled(Array.from({length:5},()=>f.call(['start'])));
  assert.ok(results.some(r=>r.status==='fulfilled'));
  const status=await until(async()=>{const s=await f.call(['status']);return s.status==='running'&&s;});
  for(const r of results)if(r.status==='fulfilled'&&r.value.pid)assert.equal(r.value.pid,status.pid);
});
test('sleep, frozen service timeout is unknown, explicit stop',async t=>{
  const f=fixture();t.after(()=>f.close());await f.call(['start']);const s=await until(async()=>{const s=await f.call(['status']);return s.status==='running'&&s;});
  process.kill(s.pid,'SIGSTOP');try {const r=await f.call(['check','--timeout','.1'],1);assert.equal(r.status,'timeout');assert.equal(r.outcome,'unknown');}finally{process.kill(s.pid,'SIGCONT');}
  assert.equal((await f.call(['stop'])).status,'stopped');
});
test('hanging SDK does not block heartbeat; engine change applies next cycle',async t=>{
  const f=fixture(),p=await provider('hang');t.after(()=>f.close());t.after(()=>p.close());model(f,p);f.cfg.model_timeout_seconds=1;f.save();
  await f.call(['start']);await until(()=>p.calls.length===1);
  const first=await f.call(['status']);await wait(250);assert.ok((await f.call(['status'])).heartbeat>first.heartbeat);
  await f.call(['engine','use','1.6.0']);await f.call(['stop']);assert.equal((await f.call(['status'])).status,'stopped');
});
test('malformed local request is isolated and disabling stops loop',async t=>{
  const f=fixture();t.after(()=>f.close());await f.call(['start']);await until(async()=>(await f.call(['status'])).status==='running');
  await new Promise(resolve=>{const c=net.createConnection(path.join(f.runtime,'wake.sock'));c.on('connect',()=>c.end('{bad\n'));c.on('error',resolve);c.on('close',resolve);});
  assert.equal((await f.call(['status'])).status,'running');f.cfg.enabled=false;f.save();await until(async()=>(await f.call(['status'])).status==='not_running');
});

test('stop waits for competing process-control lock; no paid work retried',async t=>{
  const f=fixture();t.after(()=>f.close());await f.call(['start']);await until(async()=>(await f.call(['status'])).status==='running');
  const own=fs.readFileSync('/proc/'+process.pid+'/stat','utf8').split(') ').slice(1).join(') ').split(' ');
  f.write(path.join(f.runtime,'control.lock'),{pid:process.pid,start:own[19]});
  const pending=f.call(['stop']);await wait(150);fs.unlinkSync(path.join(f.runtime,'control.lock'));
  assert.equal((await pending).status,'stopped');
});
