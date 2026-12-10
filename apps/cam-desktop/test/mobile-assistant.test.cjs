'use strict';
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),crypto=require('node:crypto');
const source=fs.readFileSync(path.resolve(__dirname,'../../../web/js/mobile/views/assistant.js'),'utf8').replace(/^import .*;\n/gm,'').replace('export function renderAssistant','function renderAssistant')+'\nglobalThis.renderAssistant=renderAssistant;';
class Element {
  constructor(){this.value='';this.children=[];this.disabled=false;this.checked=false;this.textContent='';}
  append(...c){this.children.push(...c);}replaceChildren(...c){this.children=[...c];}
}
const until=async f=>{for(let i=0;i<100;i++){if(f())return;await new Promise(r=>setTimeout(r,5));}throw Error('timeout');};
function fixture(agentId=''){
  const elements=new Map(),calls=[],threads=new Map();let seq=0;
  const get=s=>{if(!elements.has(s))elements.set(s,new Element());return elements.get(s);};
  const container={innerHTML:'',querySelector:get};
  const api={request:async(method,url,body)=>{
    calls.push({method,url,body});if(method==='GET')return {contexts:[{id:'node2',name:'Node Two',machine:{type:'ssh',host:'owner2'}}]};
    const r=body.request;
    if(r.op==='open'){let t=[...threads.values()].at(-1);if(!t||r.fresh){t={id:'t'+(++seq),messages:[],memory:''};threads.set(t.id,t);}return {status:'ok',session:{id:t.id}};}
    if(r.op==='list')return {status:'ok',sessions:[...threads.values()]};
    const t=threads.get(r.session_id);
    if(r.op==='history')return {status:'ok',session:{id:t.id},messages:t.messages,memory:t.memory};
    if(r.op==='memory'){t.memory=r.memory;return {status:'ok'};}
    if(r.op==='send'){t.messages.push({role:'user',text:r.text},{role:'assistant',text:'<script>literal answer</script>'});return {status:'ok'};}
  }};
  const ctx={api,document:{createElement:()=>new Element()},crypto,URLSearchParams,parseAgentRouteHints:()=>agentId?{machine_host:'owner2'}:null,localStorage:{getItem:()=>null,setItem(){}},history:{back(){}},location:{hash:''},console};
  vm.createContext(ctx);vm.runInContext(source,ctx);const cleanup=ctx.renderAssistant(container,agentId,agentId?'?host=owner2':'');
  return {get,calls,threads,cleanup};
}
test('global page opens on selected Node, chats, pins notes, switches to New chat',async()=>{
  const f=fixture();await until(()=>f.calls.some(c=>c.body?.request.op==='history'));
  assert.equal(f.calls.find(c=>c.body?.request.op==='open').body.context_id,'node2');
  f.get('[data-message]').value='Please inspect agents';await f.get('[data-compose]').onsubmit({preventDefault(){}});
  const sent=f.calls.find(c=>c.body?.request.op==='send');assert.equal(sent.body.request.allow_changes,undefined);assert.ok(sent.body.request.request_id);
  const history=f.get('[data-history]');assert.equal(history.children.length,2);assert.equal(history.children[1].children[1].textContent,'<script>literal answer</script>');
  f.get('[data-notes]').value='My current goal';await f.get('[data-save-notes]').onclick();assert.equal([...f.threads.values()][0].memory,'My current goal');
  await f.get('[data-new]').onclick();assert.equal(f.threads.size,2);assert.equal(f.get('[data-history]').children.length,0);f.cleanup();
});
test('agent page passes exact target and endpoint hints, and does not select an LSF host',async()=>{
  const f=fixture('abcdef12');await until(()=>f.calls.some(c=>c.body?.request.op==='history'));
  const open=f.calls.find(c=>c.body?.request.op==='open');assert.equal(open.body.agent_id,'abcdef12');assert.equal(open.body.hints.machine_host,'owner2');assert.equal(f.get('[data-node-label]').hidden,true);
  f.get('[data-message]').value='Restart this agent';await f.get('[data-compose]').onsubmit({preventDefault(){}});
  assert.equal(f.calls.find(c=>c.body?.request.op==='send').body.request.text,'Restart this agent');f.cleanup();
});
