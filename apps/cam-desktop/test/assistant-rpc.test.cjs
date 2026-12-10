'use strict';
const test=require('node:test'),assert=require('node:assert/strict');
const {request}=require('../electron/assistant-rpc.cjs');
const contexts=[{id:'ctx1',machine:{type:'ssh',host:'owner1',user:'user',port:22}},{id:'ctx2',machine:{type:'ssh',host:'owner2',user:'user',port:22}}];
const agents=contexts.map(c=>({id:'abcdef12',machine_host:c.machine.host,machine_user:'user',machine_port:22}));
function setup(){const calls=[];return {calls,contexts,agents,sshOptions:(c,timeout_ms)=>({opts:{...c.machine,timeout_ms}}),execRemote:async o=>{calls.push(o);return {ok:true,stdout:'banner\n{"status":"ok","session":{"id":"fixture"}}\n'};}};}
test('global uses selected management Node, only fixed adv command, body via stdin',async()=>{
  const f=setup(),body={context_id:'ctx2',request:{op:'open',scope:{kind:'agent',node:'untrusted',agent_id:'bad'}}};
  const r=await request({...f,body});assert.equal(r.status,'ok');assert.equal(f.calls[0].host,'owner2');
  assert.deepEqual(JSON.parse(f.calls[0].stdin).scope,{kind:'global'});
  assert.match(f.calls[0].command,/adv.*assistant rpc/);assert.ok(!f.calls[0].command.includes('camc'));assert.equal(f.calls[0].timeout_ms,75000);
});
test('agent identity requires disambiguation and pins owner, not execution host',async()=>{
  const f=setup();
  assert.equal((await request({...f,body:{agent_id:'abcdef12',request:{op:'open'}}})).error,'agent_not_found_or_ambiguous');assert.equal(f.calls.length,0);
  const r=await request({...f,body:{agent_id:'abcdef12',hints:{machine_host:'owner2'},request:{op:'open'}}});
  assert.equal(r.status,'ok');assert.deepEqual(JSON.parse(f.calls[0].stdin).scope,{kind:'agent',node:'owner2',agent_id:'abcdef12'});
});
test('transport failure is unknown; never retry or install/replace camc',async()=>{
  const f=setup();let count=0;
  const r=await request({...f,body:{context_id:'ctx1',request:{op:'send',text:'$(touch never)'}},execRemote:async o=>{count++;assert.ok(!o.command.includes('touch'));return {ok:false,error:'timeout'};}});
  assert.equal(r.status,'unknown');assert.equal(count,1);
});
test('actual Relay Hub requires bearer auth and forwards an Assistant request',async t=>{
  const fs=require('node:fs'),os=require('node:os'),path=require('node:path');
  const hub=require('../electron/embedded-hub.cjs');
  const dataDir=fs.mkdtempSync(path.join(os.tmpdir(),'assistant-hub-http-'));
  fs.writeFileSync(path.join(dataDir,'embedded-hub.json'),JSON.stringify({contexts,agents:[],schema:1}));
  const calls=[];
  hub.configure({sshTransport:{execRemote:async opts=>{calls.push(opts);return {ok:true,stdout:'{"status":"ok","session":{"id":"http-test"}}'};},closeAll(){}}});
  t.after(async()=>{await hub.stop();fs.rmSync(dataDir,{recursive:true,force:true});});
  const live=await hub.start({dataDir,apiToken:'fixture-private-token',port:0});assert.ok(live.ok,JSON.stringify(live));
  const opts={method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({context_id:'ctx1',request:{op:'open'}})};
  assert.equal((await fetch(live.apiUrl+'/api/assistant',opts)).status,401);
  const response=await fetch(live.apiUrl+'/api/assistant',{...opts,headers:{...opts.headers,authorization:'Bearer '+live.apiToken}});
  assert.equal(response.status,200);assert.equal((await response.json()).session.id,'http-test');assert.equal(calls.length,1);assert.equal(calls[0].host,'owner1');
});
