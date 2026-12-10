import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import crypto from 'node:crypto';
import {spawn} from 'node:child_process';
import {pathToFileURL} from 'node:url';
import {ROOT,NODE,CLI,fixture,until,provider} from './helpers.mjs';
const {context}=await import(pathToFileURL(path.join(ROOT,'lib/assistant.mjs')));
const {config}=await import(pathToFileURL(path.join(ROOT,'lib/config.mjs')));
const {skill,callCamc}=await import(pathToFileURL(path.join(ROOT,'lib/assistant-camc.mjs')));

function rpc(f,request) {
  return new Promise((resolve,reject)=>{
    const p=spawn(NODE,[CLI,'assistant','rpc','--config',f.file],{env:f.env,stdio:['pipe','pipe','pipe']});let out='',err='';
    const timer=setTimeout(()=>{p.kill('SIGKILL');reject(Error('fixture_timeout'));},12000);
    p.stdout.on('data',b=>out+=b);p.stderr.on('data',b=>err+=b);p.on('error',reject);
    p.on('close',()=>{clearTimeout(timer);try{resolve(JSON.parse(out));}catch{reject(Error(out+' '+err));}});
    p.stdin.end(JSON.stringify({protocol:1,...request}));
  });
}
async function mock(mode='normal') {
  const calls=[],sockets=new Set();
  const server=http.createServer((req,res)=>{
    let b='';req.on('data',p=>b+=p);req.on('end',()=>{
      const body=JSON.parse(b);calls.push(body);
      if(mode==='hang')return;
      if(mode==='429'){res.writeHead(429,{'content-type':'application/json'});res.end('{"error":{"message":"transient secret-free fixture"}}');return;}
      res.writeHead(200,{'content-type':'text/event-stream'});
      const result=body.messages?.find(m=>m.role==='tool');
      const tool=mode==='tool'||mode==='denied';
      const delta=tool&&!result?{role:'assistant',tool_calls:[{index:0,id:'test_call',type:'function',function:{name:'camc',arguments:JSON.stringify({command:mode==='denied'?'stop':'version',args:[]})}}]}:{role:'assistant',content:result?'Read result: '+result.content:'Hello · 你好'};
      const events=[{id:'test',choices:[{index:0,delta,finish_reason:null}]},{id:'test',choices:[{index:0,delta:{},finish_reason:tool&&!result?'tool_calls':'stop'}],usage:{prompt_tokens:60,completion_tokens:10,total_tokens:70}}];
      const wire=events.map(e=>'data: '+JSON.stringify(e)+'\n\n').join('')+'data: [DONE]\n\n';
      const bytes=Buffer.from(wire);for(let i=0;i<bytes.length;i+=9)res.write(bytes.subarray(i,i+9));res.end();
    });
  });
  server.on('connection',s=>{sockets.add(s);s.on('close',()=>sockets.delete(s));});
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  return {calls,url:'http://127.0.0.1:'+server.address().port+'/v1',close:()=>{for(const s of sockets)s.destroy();return new Promise(r=>server.close(r));}};
}
function setup(f,p) {
  f.cfg.model={id:'fixture',api:'openai-completions',base_url:p.url,context_window:65536,keyless:true};
  f.cfg.model_timeout_seconds=5;
  const script=path.join(f.home,'fake-camc.mjs');
  f.write(script,'import fs from "node:fs";fs.appendFileSync('+JSON.stringify(path.join(f.home,'calls'))+',JSON.stringify(process.argv.slice(2))+"\\n");console.log("camc v1.2.244");');
  f.cfg.assistant={camc_argv:[NODE,script]};f.save();
}
const scope={kind:'agent',node:'owner-064',agent_id:'abcdef12'};
test('interactive CLI queues input during replies and exits without losing messages',async t=>{
  const f=fixture(),p=await mock();t.after(()=>f.close());t.after(()=>p.close());setup(f,p);
  const output=await new Promise((resolve,reject)=>{
    const child=spawn(NODE,[CLI,'assistant','chat','--config',f.file],{env:f.env,stdio:['pipe','pipe','pipe']});let out='';
    const timer=setTimeout(()=>{child.kill('SIGKILL');reject(Error('CLI input lost or exit hung'));},10000);
    child.stdout.on('data',b=>out+=b);child.on('error',reject);child.on('close',code=>{clearTimeout(timer);code===0?resolve(out):reject(Error(out));});
    child.stdin.end('First question\nSecond question\n/history\n/exit\n');
  });
  assert.equal(p.calls.length,2);assert.match(output,/Hello · 你好/);assert.match(output,/First question/);assert.match(output,/Second question/);
});
for(const version of ['1.7.0','1.6.0','0.73.1'])for(const api of ['openai-completions','openai-responses','anthropic-messages'])test('Assistant plain chat '+version+' / '+api,async t=>{
  const f=fixture(),p=await provider('ok',api);t.after(()=>f.close());t.after(()=>p.close());setup(f,p);f.cfg.model.api=api;f.save();await f.call(['engine','use',version]);
  const {session}=await rpc(f,{op:'open'});
  const r=await rpc(f,{op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'hello'});
  assert.equal(r.status,'ok',JSON.stringify(r));assert.match(r.text,/检查完成/);assert.equal(p.calls.length,1);
});
test('global and exact Node:ID conversations resume independently; New chat is explicit',async t=>{
  const f=fixture();t.after(()=>f.close());
  const g=await rpc(f,{op:'open'}),a=await rpc(f,{op:'open',scope});
  assert.notEqual(g.session.id,a.session.id);
  assert.equal((await rpc(f,{op:'open',scope})).session.id,a.session.id);
  assert.notEqual((await rpc(f,{op:'open',scope:{...scope,node:'other-owner'}})).session.id,a.session.id);
  assert.notEqual((await rpc(f,{op:'open',scope,fresh:true})).session.id,a.session.id);
  assert.equal((await rpc(f,{op:'list',scope})).sessions.length,2);
  assert.equal((await rpc(f,{op:'history',session_id:g.session.id,scope})).error_type,'session_scope_mismatch');
  assert.equal((await rpc(f,{op:'open',scope:{...scope,agent_id:'friendly-name'}})).error_type,'invalid_scope');
  assert.equal((await rpc(f,{op:'history',session_id:'../../etc/passwd'})).error_type,'invalid_session_id');
  assert.equal(fs.existsSync(f.runtime),false,'opening chats starts no health daemon');
});
for(const version of ['1.7.0','1.6.0','0.73.1'])test('real Pi '+version+' chats, uses CAMC tool and resumes after process exit',async t=>{
  const f=fixture(),p=await mock('tool');t.after(()=>f.close());t.after(()=>p.close());setup(f,p);
  await f.call(['engine','use',version]);
  const {session}=await rpc(f,{op:'open'}),id=crypto.randomUUID();
  const r=await rpc(f,{op:'send',session_id:session.id,request_id:id,text:'Check CAMC version'});
  assert.equal(r.status,'ok',JSON.stringify(r));assert.match(r.text,/camc v1.2.244/);assert.equal(p.calls.length,2);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(f.home,'calls'),'utf8').trim()),['version']);
  const again=await rpc(f,{op:'send',session_id:session.id,request_id:id,text:'Check CAMC version'});
  assert.equal(again.text,r.text);assert.equal(p.calls.length,2,'lost-response retry must not re-execute');
  assert.equal((await rpc(f,{op:'send',session_id:session.id,request_id:id,text:'different'})).error_type,'request_id_conflict');
  const history=await rpc(f,{op:'history',session_id:session.id});assert.equal(history.messages.length,2);
  const second=await rpc(f,{op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'Continue'});
  assert.equal(second.status,'ok');assert.ok(p.calls[2].messages.some(m=>m.role==='assistant'&&(m.content===r.text||Array.isArray(m.content)&&m.content.some(c=>c.text===r.text))),'previous assistant response restored');
});
test('explicit read-only mode cannot be bypassed by model',async t=>{
  const f=fixture(),p=await mock('denied');t.after(()=>f.close());t.after(()=>p.close());setup(f,p);
  const {session}=await rpc(f,{op:'open'});
  const r=await rpc(f,{op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'Look at status',allow_changes:false});
  assert.equal(r.status,'ok',JSON.stringify(r));assert.match(r.text,/changes_require_user_permission/);
  assert.equal(fs.existsSync(path.join(f.home,'calls')),false);
});
test('scope guard, read-only flag guard, no shell, explicit mutation permission',async t=>{
  const f=fixture(),p=await mock();t.after(()=>f.close());t.after(()=>p.close());setup(f,p);const cfg=config(f.file);
  await assert.rejects(callCamc(cfg,scope,{command:'reboot',args:['other:12345678']},true),/outside_agent_scope/);
  await assert.rejects(callCamc(cfg,scope,{command:'status',args:['owner-064:abcdef12','--heal']},false),/unsupported_read_option/);
  await assert.rejects(callCamc(cfg,scope,{command:'run',args:[]},true),/outside_agent_scope/);
  assert.equal(fs.existsSync(path.join(f.home,'calls')),false);
  const r=await callCamc(cfg,scope,{command:'reboot',args:['owner-064:abcdef12','--name','$(touch malicious)']},true);
  assert.equal(r.exit_code,0);assert.equal(fs.existsSync(path.join(f.home,'malicious')),false);
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(f.home,'calls'),'utf8').trim()),['reboot','owner-064:abcdef12','--name','$(touch malicious)']);
});
test('bounded model context retains pinned notes, isolates threads, reads skills progressively',async t=>{
  const f=fixture(),p=await mock();t.after(()=>f.close());t.after(()=>p.close());setup(f,p);f.cfg.assistant.context_bytes=8192;f.save();
  const cfg=config(f.file),messages=[];for(let i=0;i<100;i++)messages.push({role:i%2?'assistant':'user',text:'old-'+i+' '+'.'.repeat(500)});
  messages.push({role:'user',text:'current question'});
  const c=context(cfg,{scope,memory:'keep-important-goal',messages});
  assert.ok(c.trimmed);assert.ok(c.prompt.includes('keep-important-goal'));assert.ok(c.messages.length<100);assert.equal(c.messages.at(-1).text,'current question');
  assert.ok(Buffer.byteLength(JSON.stringify(c.messages))+Buffer.byteLength(c.prompt)<8192);
  assert.ok(skill(cfg).includes('managing-camc'));const page=skill(cfg,'managing-camc/SKILL.md');assert.ok(page.text.length>100);assert.ok(page.next_offset>0);
  assert.throws(()=>skill(cfg,'../config.json'),/invalid_skill_path/);
  const root=path.join(f.home,'skills');fs.mkdirSync(root);fs.symlinkSync(f.file,path.join(root,'escape.md'));cfg.assistant.skills_root=root;
  assert.throws(()=>skill(cfg,'escape.md'),/invalid_skill_path/);
});
test('provider failure and retry keep one durable failed request; no hidden retry',async t=>{
  const f=fixture(),p=await mock('429');t.after(()=>f.close());t.after(()=>p.close());setup(f,p);
  const {session}=await rpc(f,{op:'open'}),r={op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'hello'};
  assert.equal((await rpc(f,r)).status,'error');assert.equal((await rpc(f,r)).status,'error');assert.equal(p.calls.length,1);
  assert.equal((await rpc(f,{op:'history',session_id:session.id})).requests[0].status,'failed');
});
test('concurrent sends are rejected while a thread is busy; timeout is bounded',async t=>{
  const f=fixture(),p=await mock('hang');t.after(()=>f.close());t.after(()=>p.close());setup(f,p);f.cfg.model_timeout_seconds=1;f.save();
  const {session}=await rpc(f,{op:'open'});
  const first=rpc(f,{op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'hang'});
  await until(()=>p.calls.length===1);
  const second=await rpc(f,{op:'send',session_id:session.id,request_id:crypto.randomUUID(),text:'second'});
  assert.equal(second.error_type,'busy');assert.equal((await first).status,'error');assert.equal(p.calls.length,1);
});
