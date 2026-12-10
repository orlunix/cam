import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {fixture,ROOT,NODE,CLI,run,provider,model} from './helpers.mjs';
test('read-only commands neither create data nor read other tool skills',async t=>{
  const f=fixture();t.after(()=>f.close());
  for(const dir of ['.claude/skills','.codex/skills','.cam/skills','.agents/skills']){fs.mkdirSync(path.join(f.home,dir),{recursive:true});f.write(path.join(f.home,dir,'ignore.md'),'NEVER LOAD THIS');}
  for(const action of ['status','report','config','skills','plugins','prompt'])await f.call([action]);
  assert.equal(fs.existsSync(f.cfg.data_dir),false);assert.equal(fs.existsSync(f.runtime),false);
});
test('explicit owned skills, plugins, and path escape rejection',async t=>{
  const f=fixture(),p=await provider();t.after(()=>f.close());t.after(()=>p.close());model(f,p);
  const root=path.join(f.home,'extensions');fs.mkdirSync(path.join(root,'skills/rules'),{recursive:true,mode:0o700});f.write(path.join(root,'skills/rules/SKILL.md'),'Extra rule: be brief.');
  f.cfg.extensions={root,skills:['rules']};f.save();assert.equal((await f.call(['once'])).model,'ok');
  f.write(path.join(root,'skills/rules/SKILL.md'),'Changed rule.');assert.equal((await f.call(['once'])).model,'ok');assert.equal(p.calls.length,2);
  fs.unlinkSync(path.join(root,'skills/rules/SKILL.md'));fs.symlinkSync(f.prompt,path.join(root,'skills/rules/SKILL.md'));
  assert.equal((await f.call(['once'])).model,'error');assert.equal(p.calls.length,2);
});
test('corrupt checkpoint fails closed instead of resetting API budget',async t=>{
  const f=fixture(),p=await provider();t.after(()=>f.close());t.after(()=>p.close());model(f,p);await f.call(['once']);
  f.write(path.join(f.cfg.data_dir,'state.json'),{schema:'advisor-state/2',calls:'not-a-number'});
  assert.equal((await f.call(['once'],1)).error_type,'command_failed');assert.equal(p.calls.length,1);
});
test('partial observations do not claim recovery for uninspected target',async t=>{
  const f=fixture();t.after(()=>f.close());await f.call(['once']);
  f.write(f.evidence,{complete:false,agents:[],findings:[]});await f.call(['once']);assert.deepEqual(f.report().recovered,[]);
  f.write(f.evidence,{complete:true,agents:[],findings:[]});await f.call(['once']);assert.deepEqual(f.report().recovered,['service/stale']);
});
test('unsafe config and symlink/FIFO evidence are rejected',async t=>{
  const f=fixture();t.after(()=>f.close());fs.chmodSync(f.file,0o666);assert.equal((await f.call(['status'],1)).error_type,'unsafe_file');f.save();
  fs.unlinkSync(f.evidence);fs.symlinkSync(f.prompt,f.evidence);assert.equal((await f.call(['once'],1)).error_type,'command_failed');
});
test('selected damaged engine cannot run; rollback bypasses damaged engine',async t=>{
  const f=fixture();t.after(()=>f.close());const copy=path.join(f.home,'copy');fs.mkdirSync(copy,{mode:0o700});
  for(const dir of ['lib','engines'])fs.cpSync(path.join(ROOT,dir),path.join(copy,dir),{recursive:true});fs.copyFileSync(path.join(ROOT,'package.json'),path.join(copy,'package.json'));
  for(const dir of ['lib','engines'])for(const item of fs.readdirSync(path.join(copy,dir),{recursive:true,withFileTypes:true}))if(item.isFile())fs.chmodSync(path.join(item.parentPath,item.name),0o644);
  const call=async args=>{try{return JSON.parse((await run(NODE,[path.join(copy,'lib/cli.mjs'),...args,'--config',f.file,'--json'],{env:f.env,timeout:5000})).stdout);}catch(e){return JSON.parse(e.stdout);}};
  await call(['engine','use','1.6.0']);const changed=await call(['engine','use','1.7.0']);
  fs.appendFileSync(path.join(copy,'engines',changed.current+'.cjs'),'\n// corrupt\n');
  assert.equal((await call(['config'])).error_type,'engine_checksum_mismatch');
  assert.match((await call(['engine','rollback'])).current,/pi-1\.6\.0/);assert.equal((await call(['config'])).engine.pi_version,'1.6.0');
});

test('missing --config and surplus action arguments cannot start anything',async t=>{
  const f=fixture();t.after(()=>f.close());
  try{await run(NODE,[CLI,'start','--config'],{env:f.env,timeout:5000});assert.fail('must reject');}catch(e){assert.equal(JSON.parse(e.stdout).error_type,'missing_config_path');}
  assert.equal((await f.call(['stop','not-a-watched-agent'],1)).error_type,'unexpected_arguments');
  assert.equal(fs.existsSync(f.runtime),false);
});
test('extreme intervals are rejected before Node timer overflow',async t=>{
  const f=fixture();t.after(()=>f.close());f.cfg.interval_seconds=1e7;f.save();
  assert.equal((await f.call(['start'],1)).error_type,'excessive_intervals');assert.equal(fs.existsSync(f.runtime),false);
});
