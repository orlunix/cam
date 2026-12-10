import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import http from 'node:http';
export const run=promisify(execFile);
export const ROOT=process.env.ADV_TEST_RELEASE||path.resolve(import.meta.dirname,'..');
export const NODE=fs.existsSync(path.join(ROOT,'runtime/node'))?path.join(ROOT,'runtime/node'):process.execPath;
export const CLI=path.join(ROOT,'lib/cli.mjs');
export const wait=ms=>new Promise(r=>setTimeout(r,ms));
export async function until(fn,ms=5000){const end=Date.now()+ms;let last;while(Date.now()<end){try{last=await fn();if(last)return last;}catch{}await wait(30);}throw Error('condition_timeout:'+JSON.stringify(last));}
export function fixture() {
  const home=fs.mkdtempSync(path.join(os.tmpdir(),'advisor-node-test-')),file=path.join(home,'config.json'),evidence=path.join(home,'evidence.json'),prompt=path.join(home,'prompt.md');
  const write=(p,v)=>{fs.writeFileSync(p,typeof v==='string'?v:JSON.stringify(v),{mode:0o600});fs.chmodSync(p,0o600);};
  write(prompt,'Use only the facts. Do not invent actions.');
  write(evidence,{complete:true,agents:[{id:'service'}],findings:[{id:'service/stale',target:'service',code:'stale',severity:'warning'}]});
  const cfg={enabled:true,home,data_dir:path.join(home,'data'),adapter:'file',evidence_file:evidence,prompt_file:prompt,model:null,interval_seconds:60,heartbeat_seconds:.1,stale_seconds:1,repair_grace_seconds:.1,cycle_seconds:1,model_timeout_seconds:3};
  const tmp=path.join(home,'tmp');fs.mkdirSync(tmp,{mode:0o700});cfg.tmp_dir=tmp;
  const env={HOME:home,TMPDIR:tmp,PATH:'/no-system-programs',LANG:'C.UTF-8'};
  const save=()=>write(file,cfg);save();
  const call=async(args=[],expected=0)=>{
    let r;try{r=await run(NODE,[CLI,...args,'--config',file,'--json'],{env,timeout:15000,maxBuffer:1024*1024});r.code=0;}catch(e){r=e;r.code=e.code;}
    if(r.code!==expected)throw Error('CLI exit '+r.code+' expected '+expected+': '+r.stdout+' '+r.stderr);
    return JSON.parse(r.stdout);
  };
  const runtime=path.join(tmp,'advisor-node-'+process.getuid(),crypto.createHash('sha256').update(home+'|'+cfg.data_dir).digest('hex').slice(0,20));
  return {home,file,evidence,prompt,cfg,env,write,save,call,runtime,
    report:()=>JSON.parse(fs.readFileSync(path.join(cfg.data_dir,'report.json'))),
    async close(){save();try{await call(['stop']);}catch{}fs.rmSync(home,{recursive:true,force:true});fs.rmSync(runtime,{recursive:true,force:true});}};
}
export async function provider(mode='ok',api='openai-completions') {
  const calls=[],sockets=new Set();let release;
  const server=http.createServer((req,res)=>{
    let body='';req.on('data',b=>{body+=b;});req.on('end',()=>{
      calls.push({body:JSON.parse(body),headers:req.headers});
      if(mode==='hang'){release=()=>res.end();return;}
      if(mode==='429'||mode==='500'){res.writeHead(Number(mode),{'content-type':'application/json','retry-after':'0'});res.end('{"error":{"message":"do not persist provider diagnostics"}}');return;}
      res.writeHead(200,{'content-type':'text/event-stream'});
      const value=mode==='invalid'?'not json':JSON.stringify({summary:'检查完成 中文 ✓',findings:[{id:mode==='forged'?'unknown/fault':'service/stale',explanation:'Saved finding only',suggestion:'Ask owner to inspect'}]});
      let events=[{id:'test',choices:[{index:0,delta:{role:'assistant',content:value},finish_reason:null}]},{id:'test',choices:[{index:0,delta:{},finish_reason:'stop'}],usage:{prompt_tokens:100,completion_tokens:50,total_tokens:150}}];
      if(mode==='tool')events=[{id:'test',choices:[{index:0,delta:{role:'assistant',tool_calls:[{index:0,id:'call1',type:'function',function:{name:'bash',arguments:'{"command":"must not execute"}'}}]},finish_reason:null}]},{id:'test',choices:[{index:0,delta:{},finish_reason:'tool_calls'}]}];
      if(api==='anthropic-messages')events=[{type:'message_start',message:{id:'test',type:'message',role:'assistant',model:'fixture',content:[],usage:{input_tokens:100,output_tokens:0}}},{type:'content_block_start',index:0,content_block:{type:'text',text:''}},{type:'content_block_delta',index:0,delta:{type:'text_delta',text:value}},{type:'content_block_stop',index:0},{type:'message_delta',delta:{stop_reason:'end_turn'},usage:{output_tokens:50}},{type:'message_stop'}];
      if(api==='openai-responses'){
        const item={id:'msg',type:'message',role:'assistant',status:'completed',content:[{type:'output_text',text:value,annotations:[]}]};
        events=[{type:'response.created',response:{id:'test',output:[],status:'in_progress'}},{type:'response.output_item.added',output_index:0,item:{id:'msg',type:'message',role:'assistant',content:[]}},{type:'response.content_part.added',item_id:'msg',output_index:0,content_index:0,part:{type:'output_text',text:'',annotations:[]}},{type:'response.output_text.delta',item_id:'msg',output_index:0,content_index:0,delta:value},{type:'response.output_item.done',output_index:0,item},{type:'response.completed',response:{id:'test',status:'completed',output:[item],usage:{input_tokens:100,output_tokens:50,total_tokens:150}}}];
      }
      const wire=events.map(e=>(e.type?'event: '+e.type+'\n':'')+'data: '+JSON.stringify(e)+'\n\n').join('')+(api==='openai-completions'?'data: [DONE]\n\n':'');
      // Split UTF-8 and JSON frames across writes, as a real stream may do.
      const bytes=Buffer.from(wire);for(let i=0;i<bytes.length;i+=7)res.write(bytes.subarray(i,i+7));res.end();
    });
  });
  server.on('connection',s=>{sockets.add(s);s.on('close',()=>sockets.delete(s));});
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  return {calls,url:'http://127.0.0.1:'+server.address().port+'/v1',close:async()=>{release?.();for(const s of sockets)s.destroy();await new Promise(r=>server.close(r));}};
}
export function model(f,p,api='openai-completions'){f.cfg.model={id:'fixture',api,base_url:p.url,context_window:32768,keyless:true};f.save();}
