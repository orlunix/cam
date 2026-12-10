import path from 'node:path';
import {ROOT} from './config.mjs';
import {command,safeEnv,save,privateDir} from './io.mjs';
export async function peer(cfg,op,extra={}) {
  return JSON.parse(await command([cfg.camc.python,path.join(ROOT,'adapters/camc-peer.py')],{env:safeEnv(cfg),timeout:3000,input:JSON.stringify({op,sdk_root:cfg.camc.sdk_root,...extra})}));
}
export async function enroll(cfg) {
  if(!cfg.camc?.cron_watchdog)return;
  const r=await peer(cfg,'enroll');privateDir(r.runtime);
  // Legacy Cron names this opaque executable field "python". It also accepts
  // Node: argv is executable + external entry + --config FILE --ensure.
  save(path.join(r.runtime,'advisor.json'),{home:cfg.home,host:cfg.host,python:process.execPath,entry:path.join(ROOT,'lib/cli.mjs'),config:cfg.file});
}
export async function reconcile(cfg,state) {
  if(!cfg.camc?.cron_watchdog)return {status:'disabled'};
  const p=await peer(cfg,'inspect'),now=Date.now();
  if(!p.enabled)return {status:'disabled'};
  if(p.alive) {
    if(!p.advisor_watchdog)return {status:'legacy_scheduler_requires_restart'};
    if(now-p.heartbeat*1000<cfg.stale_seconds*1000){delete state.suspect;return {status:'running',pid:p.pid};}
    state.suspect??=now;if(now-state.suspect<cfg.repair_grace_seconds*1000)return {status:'suspect'};
  } else delete state.suspect;
  state.attempts=(state.attempts||[]).filter(t=>t<=now&&t>now-300000);
  if(now<(state.retry_at||0)||state.attempts.length>=5)return {status:'backoff'};
  state.attempts.push(now);state.retry_at=now+Math.min(60000,2**state.attempts.length*1000);
  save(path.join(cfg.runtime_dir,'peer.json'),state);
  return await peer(cfg,'repair',{restart:p.alive});
}
