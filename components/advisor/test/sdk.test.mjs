import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {fixture,provider,model} from './helpers.mjs';
for(const version of ['1.7.0','1.6.0','0.73.1'])for(const api of ['openai-completions','anthropic-messages','openai-responses'])test('real Pi '+version+' / '+api,async t=>{
  const f=fixture(),p=await provider('ok',api);t.after(()=>f.close());t.after(()=>p.close());model(f,p,api);
  await f.call(['engine','use',version]);const r=await f.call(['once']);
  assert.equal(r.model,'ok',JSON.stringify(f.report()));assert.equal(f.report().model.sdk_version,version);
  assert.equal(f.report().model.assessment.summary,'检查完成 中文 ✓');assert.equal(p.calls.length,1);
  assert.equal(p.calls[0].body.model,'fixture');assert.ok(!p.calls[0].body.tools?.length);
});
test('upgrade / explicit rollback / legacy / no checkpoint reset',async t=>{
  const f=fixture(),p=await provider();t.after(()=>f.close());t.after(()=>p.close());model(f,p);
  for(const version of ['1.7.0','1.6.0']){await f.call(['engine','use',version]);assert.equal((await f.call(['once'])).model,'ok');assert.equal(f.report().model.sdk_version,version);}
  assert.match((await f.call(['engine','rollback'])).current,/pi-1\.7\.0/);
  assert.equal((await f.call(['once'])).model,'ok');assert.equal(f.report().model.sdk_version,'1.7.0');
  const state=JSON.parse(fs.readFileSync(path.join(f.cfg.data_dir,'state.json')));assert.equal(state.calls,3);assert.equal(p.calls.length,3);
  assert.equal((await f.call(['engine','use','9.9.9'],1)).error_type,'engine_missing_or_ambiguous');
  assert.equal((await f.call(['once'])).model,'not_needed');assert.equal(p.calls.length,3);
});
for(const mode of ['429','500','forged','invalid','tool'])test('model '+mode+' is bounded, no automatic retry',async t=>{
  const f=fixture(),p=await provider(mode);t.after(()=>f.close());t.after(()=>p.close());model(f,p);
  assert.equal((await f.call(['once'])).model,'error');assert.equal(p.calls.length,1);
  assert.equal((await f.call(['once'])).model,'backoff');assert.equal(p.calls.length,1);
  assert.ok(!JSON.stringify(f.report()).includes('do not persist provider diagnostics'));
});
test('budget survives SDK version change',async t=>{
  const f=fixture(),p=await provider();t.after(()=>f.close());t.after(()=>p.close());model(f,p);f.cfg.max_calls_per_day=1;f.save();
  assert.equal((await f.call(['once'])).model,'ok');await f.call(['engine','use','1.6.0']);
  assert.equal((await f.call(['once'])).model,'budget_exhausted');assert.equal(p.calls.length,1);
});
