import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import crypto from 'node:crypto';
import {spawn} from 'node:child_process';
import {config,ROOT} from './config.mjs';
import {optional,save,identity,matches,lock,privateDir,safeEnv,fail} from './io.mjs';
import {enroll,reconcile} from './peer.mjs';
export const statePath=cfg=>path.join(cfg.runtime_dir,'service.json');
const controlPath=cfg=>path.join(cfg.runtime_dir,'control.json');
const socketPath=cfg=>path.join(cfg.runtime_dir,'wake.sock');
const delay=ms=>new Promise(r=>setTimeout(r,ms));
async function controlLock(cfg,fn){
  const end=Date.now()+4000;
  for(;;){try{return await lock(path.join(cfg.runtime_dir,'control.lock'),fn);}catch(e){if(e.message!=='busy'||Date.now()>=end)throw e;await delay(20);}}
}
export function status(cfg) {
  const control=optional(controlPath(cfg)),state=optional(statePath(cfg));
  return {status:control.desired!=='running'?'stopped':!matches(state)?'not_running':Date.now()-state.heartbeat>cfg.stale_seconds*1000?'stale':'running',...Object.fromEntries(['pid','heartbeat','token','cycle','cron','last_result','config_error','engine_id'].filter(k=>state[k]!==undefined).map(k=>[k,state[k]]))};
}
function killWorker(state) {
  const w=state.worker;if(matches(w))try{process.kill(-w.pid,'SIGKILL');}catch{}
}
async function terminate(state) {
  if(matches(state))try{process.kill(state.pid,'SIGTERM');}catch{}
  const end=Date.now()+1000;while(matches(state)&&Date.now()<end)await delay(20);
  if(matches(state))try{process.kill(state.pid,'SIGKILL');}catch{}
  killWorker(state);
}
export async function start(cfg,ensure=false) {
  if(!cfg.enabled)return {status:'disabled'};
  if(ensure&&!cfg.camc?.cron_watchdog)return {status:'watchdog_disabled'};
  privateDir(cfg.runtime_dir);
  return await controlLock(cfg,async()=>{
    let control=optional(controlPath(cfg)),state=optional(statePath(cfg));
    if(ensure&&control.desired!=='running')return {status:'stopped'};
    if(control.desired==='running'&&control.config!==cfg.file)fail('different_config_active');
    if(matches(control.starting)&&!matches(state))state=control.starting;
    const now=Date.now();
    if(matches(state)) {
      if(now-(state.heartbeat||now)<=cfg.stale_seconds*1000)return {status:'running',pid:state.pid};
      control.suspect??=now;if(now-control.suspect<cfg.repair_grace_seconds*1000){save(controlPath(cfg),control);return {status:'suspect'};}
    }
    control.attempts=(control.attempts||[]).filter(t=>t<=now&&t>now-300000);
    if(now<(control.retry_at||0)||control.attempts.length>=5)return {status:'backoff'};
    if(!ensure)await enroll(cfg);
    control={...control,desired:'running',config:cfg.file,token:crypto.randomUUID(),attempts:[...control.attempts,now],retry_at:now+Math.min(60000,2**(control.attempts.length+1)*1000)};
    delete control.suspect;save(controlPath(cfg),control);await terminate(state);
    const child=spawn(process.execPath,['--v8-pool-size=2',path.join(ROOT,'lib/cli.mjs'),'--serve',control.token,'--config',cfg.file],{env:safeEnv(cfg),stdio:'ignore',detached:true});
    await new Promise((resolve,reject)=>{child.once('spawn',resolve);child.once('error',reject);});
    control.starting={...identity(child.pid),token:control.token,heartbeat:now};save(controlPath(cfg),control);child.unref();
    return {status:'starting',pid:child.pid};
  });
}
export async function stop(cfg) {
  privateDir(cfg.runtime_dir);
  return await controlLock(cfg,async()=>{
    const control=optional(controlPath(cfg));if(control.config&&control.config!==cfg.file)fail('different_config_active');
    control.desired='stopped';save(controlPath(cfg),control);
    await terminate(optional(statePath(cfg)));await terminate(control.starting||{});return {status:'stopped'};
  });
}
export function request(cfg,op,timeout=1000) {
  return new Promise((resolve,reject)=>{
    const client=net.createConnection(socketPath(cfg));let data='';
    const end=(error,value)=>{clearTimeout(timer);client.destroy();error?reject(error):resolve(value);};
    const timer=setTimeout(()=>end(new Error('request_timeout')),timeout);
    client.on('error',()=>end(new Error('not_running')));client.on('connect',()=>client.write(JSON.stringify({op})+'\n'));
    client.on('data',b=>{data+=b.toString();if(data.length>65536)return end(new Error('response_limit'));if(data.includes('\n')){try{end(null,JSON.parse(data));}catch{end(new Error('invalid_response'));}}});
  });
}
export async function serve(initial,token) {
  let cfg=initial,control=optional(controlPath(cfg));
  if(control.desired!=='running'||control.token!==token)return {status:'stopped'};
  const old=optional(statePath(cfg));if(matches(old)&&old.pid!==process.pid)return {status:'already_running'};
  const state={...identity(process.pid),token,heartbeat:Date.now(),cycle:'idle'};
  let worker=null,pending=false,next=0,nextBeat=0,stopping=false,ticking=false,timer;
  const peerState=optional(path.join(cfg.runtime_dir,'peer.json'));
  const wake=()=>{pending=true;void tick();};
  const server=net.createServer(client=>{
    let raw='';client.setTimeout(1000,()=>client.destroy());
    client.on('error',()=>{});client.on('data',b=>{
      raw+=b.toString();if(raw.length>1024){client.destroy();return;}if(!raw.includes('\n'))return;
      try{const m=JSON.parse(raw);if(Object.keys(m).join()!=='op')throw Error();
        if(m.op==='wake'){client.end(JSON.stringify({status:'accepted',coalesced:!!worker})+'\n');wake();}
        else if(m.op==='status')client.end(JSON.stringify({status:'running',...state})+'\n');
        else client.destroy();
      }catch{client.destroy();}
    });
  });
  try{const s=fs.lstatSync(socketPath(cfg));if(!s.isSocket()||s.uid!==process.getuid())fail('unsafe_socket');fs.unlinkSync(socketPath(cfg));}catch(e){if(e.code!=='ENOENT')throw e;}
  await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(socketPath(cfg),resolve);});fs.chmodSync(socketPath(cfg),0o600);
  async function tick() {
    if(ticking||stopping)return;ticking=true;
    try {
      if(Date.now()>=nextBeat){
      try{const updated=config(cfg.file);if(updated.data_dir!==cfg.data_dir||updated.home!==cfg.home)fail('service_context_changed');cfg=updated;delete state.config_error;}catch{state.config_error='invalid_config';}
      if(!cfg.enabled||optional(controlPath(cfg)).desired!=='running'){await shutdown();return;}
      state.heartbeat=Date.now();save(statePath(cfg),state);
      try{state.cron=await reconcile(cfg,peerState);}catch{state.cron={status:'error',error_type:'peer_unavailable'};}
      save(path.join(cfg.runtime_dir,'peer.json'),peerState);
      nextBeat=Date.now()+cfg.heartbeat_seconds*1000;
      }
      if(worker&&Date.now()-worker.started>(cfg.cycle_seconds+cfg.model_timeout_seconds+5)*1000)killWorker(state);
      if(Date.now()>=next)pending=true;
      if(!worker&&pending&&!state.config_error) {
        const childToken=crypto.randomUUID();const child=spawn(process.execPath,['--v8-pool-size=2',path.join(ROOT,'lib/cli.mjs'),'--cycle',childToken,'--config',cfg.file],{env:safeEnv(cfg),stdio:'ignore',detached:true});
        worker={child,started:Date.now()};state.cycle='running';state.worker={...identity(child.pid),token:childToken};pending=false;next=Date.now()+cfg.interval_seconds*1000;
        child.once('error',()=>{state.last_result={exit_code:null,error_type:'cycle_spawn_failed'};worker=null;state.cycle='failed';delete state.worker;});
        child.once('close',code=>{if(stopping)return;state.last_result={exit_code:code,at:Date.now()};worker=null;state.cycle='idle';delete state.worker;save(statePath(cfg),state);if(pending)void tick();});
      }
      save(statePath(cfg),state);
    } finally {
      ticking=false;
      if(!stopping){clearTimeout(timer);const due=pending&&!worker&&!state.config_error?Date.now():Math.min(nextBeat,worker?worker.started+(cfg.cycle_seconds+cfg.model_timeout_seconds+5)*1000:Math.max(next,Date.now()+10));timer=setTimeout(()=>void tick().catch(()=>shutdown()),Math.max(10,due-Date.now()));}
    }
  }
  let finish;const done=new Promise(resolve=>{finish=resolve;});
  async function shutdown() {
    if(stopping)return;stopping=true;clearTimeout(timer);killWorker(state);server.close(()=>finish());
    for(const client of clients)client.destroy();
  }
  const clients=new Set();server.on('connection',c=>{clients.add(c);if(clients.size>8)c.destroy();c.on('close',()=>clients.delete(c));});
  process.once('SIGTERM',shutdown);process.once('SIGINT',shutdown);
  await tick();await done;return {status:'exited'};
}
export async function check(cfg,timeout=2*(cfg.cycle_seconds+cfg.model_timeout_seconds)*1000+10000) {
  if(status(cfg).status!=='running')return {status:'not_running'};
  const at=Date.now(),end=at+timeout;
  try{await request(cfg,'wake',Math.min(timeout,1000));}catch(e){if(e.message==='request_timeout')return {status:'timeout',outcome:'unknown'};throw e;}
  while(Date.now()<end){const report=optional(path.join(cfg.data_dir,'report.json'));if(report.observed_at>=at)return {status:'completed',...report};await delay(Math.min(100,Math.max(1,end-Date.now())));}
  return {status:'timeout',outcome:'unknown'};
}
