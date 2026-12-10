// Shared headless contract used by Desktop: JSONL configure/send/stop/ping,
// ready/configured/delta/done/status. No Electron, Hub, shell or HOME discovery.
import readline from 'node:readline';
import {Agent} from 'advisor-pi-agent';
import {streamSimple as completions} from 'advisor-pi-completions';
import {streamSimple as responses} from 'advisor-pi-responses';
import {streamSimple as anthropic} from 'advisor-pi-anthropic';
const VERSION=__PI_VERSION__;
const send=m=>process.stdout.write(JSON.stringify(m)+'\n');
let settings,active=false,agent,bytes=0;
const pending=new Map();
const streams={'openai-completions':completions,'openai-responses':responses,'anthropic-messages':anthropic};
async function prompt(text) {
  if(active||!settings)throw Error('invalid_state');active=true;send({type:'status',state:'running'});
  const c=settings;let calls=0;
  const model={...c.model,provider:'advisor',name:c.model.id,baseUrl:c.model.base_url,contextWindow:c.model.context_window,maxTokens:c.max_tokens,reasoning:false,input:['text'],cost:{input:0,output:0,cacheRead:0,cacheWrite:0},compat:{sendSessionAffinityHeaders:true}};
  const stream=streams[c.model.api];if(!stream)throw Error('unsupported_protocol');
  const chat=c.mode==='assistant';
  const tools=chat?(c.tools||[]).map(t=>({...t,label:t.name,execute:async(id,args)=>{
    const result=await new Promise((resolve,reject)=>{pending.set(id,{resolve,reject});send({type:'tool_request',id,name:t.name,args});});
    return {content:[{type:'text',text:JSON.stringify(result.result)}],details:{isError:!!result.isError}};
  }})):[];
  const messages=chat?(c.messages||[]).map(m=>m.role==='user'?{role:'user',content:m.text,timestamp:Date.now()}:{role:'assistant',content:[{type:'text',text:m.text}],api:c.model.api,provider:'advisor',model:c.model.id,stopReason:'stop',timestamp:Date.now(),usage:{input:0,output:0,cacheRead:0,cacheWrite:0,totalTokens:0,cost:{input:0,output:0,cacheRead:0,cacheWrite:0,total:0}}}):[];
  agent=new Agent({initialState:{model,tools,messages,thinkingLevel:'off',systemPrompt:c.prompt},
    streamFn:(m,ctx,options)=>{
      if(++calls>(chat?8:1))throw Error('request_budget_exceeded');
      if(chat&&Buffer.byteLength(JSON.stringify(ctx))+c.max_tokens+1024>Math.floor(c.model.context_window*.9))throw Error('context_limit');
      return stream(m,ctx,{...options,apiKey:c.api_key,maxTokens:c.max_tokens,maxRetries:0,timeoutMs:c.timeout_ms,sessionId:c.session_id});
    },...(chat?{}:{finishTurn:()=>({action:'end'}),beforeToolCall:()=>({block:true,terminate:true})})});
  const timer=setTimeout(()=>agent.abort(),c.timeout_ms);
  try {
    agent.subscribe(event=>{if(event.type==='message_update'&&event.assistantMessageEvent?.type==='text_delta')send({type:'delta',text:event.assistantMessageEvent.delta});});
    await agent.prompt(text);
    const m=agent.state.messages.filter(x=>x.role==='assistant').at(-1);
    if(!m||m.stopReason!=='stop'||m.content.some(x=>x.type==='toolCall'))throw Error('incomplete_result');
    const answerText=m.content.filter(x=>x.type==='text').map(x=>x.text).join('');
    send({type:'done',result:{...(chat?{text:answerText}:{assessment:JSON.parse(answerText)}),usage:m.usage,sdk_version:VERSION}});
  } finally {clearTimeout(timer);agent.abort();for(const p of pending.values())p.reject(Error('cancelled'));pending.clear();active=false;send({type:'status',state:'idle'});}
}
const reader=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
reader.on('line',line=>{
  bytes+=Buffer.byteLength(line);if(bytes>131072){process.exitCode=1;reader.close();process.stdin.destroy();return;}
  try {
    const m=JSON.parse(line);
    if(m.type==='configure'&&!active){settings=m.config;send({type:'configured'});}
    else if(m.type==='send'){prompt(m.text).catch(()=>{send({type:'error',error:'review_failed'});process.exitCode=1;});}
    else if(m.type==='tool_result'&&pending.has(m.id)){pending.get(m.id).resolve(m);pending.delete(m.id);}
    else if(m.type==='stop'){agent?.abort();for(const p of pending.values())p.reject(Error('cancelled'));pending.clear();}
    else if(m.type==='ping')send({type:'pong',version:VERSION});
    else throw Error('invalid_operation');
  } catch {send({type:'error',error:'invalid_request'});process.exitCode=1;}
});
reader.on('close',()=>{if(!active)process.exit();});
send({type:'ready',protocol:1,version:VERSION});
