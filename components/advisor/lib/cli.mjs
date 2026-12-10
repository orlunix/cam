import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import {config,VERSION} from './config.mjs';
import {read,optional,fail,command,safeEnv} from './io.mjs';
import {list,selected,select} from './engines.mjs';
import {status,start,stop,serve,check} from './service.mjs';
import {cycle} from './cycle.mjs';
async function main() {
  const args=process.argv.slice(2),pos=[];let file,asJson=false,timeout,internal;
  // Assistant owns its small argument grammar; normal health CLI is unchanged.
  if(args[0]==='assistant') {
    const rest=args.slice(1),i=rest.indexOf('--config');
    if(i>=0){file=rest[i+1];if(!file||file.startsWith('-'))fail('missing_config_path');rest.splice(i,2);}
    const base=path.join(os.homedir(),'.advisor'),host=path.join(base,os.hostname()+'.json');
    const cfg=config(file?path.resolve(file):fs.existsSync(host)?host:path.join(base,'config.json'));
    const {assistantCli}=await import('./assistant.mjs');await assistantCli(cfg,rest);return;
  }
  for(let i=0;i<args.length;i++) {
    const a=args[i];
    if(a==='--config'){file=args[++i];if(!file||file.startsWith('-'))fail('missing_config_path');}else if(a==='--json')asJson=true;
    else if(a==='--timeout'){timeout=Number(args[++i])*1000;if(!Number.isFinite(timeout)||timeout<=0||timeout>600000)fail('invalid_timeout');}
    else if(['--serve','--cycle'].includes(a)){if(internal)fail('conflicting_actions');const token=args[++i];if(!token||token.startsWith('-'))fail('missing_generation');internal={op:a,token};}
    else if(a==='--ensure'){if(internal)fail('conflicting_actions');internal={op:a};}
    else if(a==='--version')pos.push('version');
    else if(a==='--help'||a==='-h'){console.log('adv [status|start|stop|check|once|report|prompt|config|skills|plugins|version|engine list|engine use ID|engine rollback|assistant chat|assistant rpc] [--config FILE] [--json]');return;}
    else if(a.startsWith('-'))fail('unknown_option');else pos.push(a);
  }
  const action=pos[0]||'status';
  if(internal&&pos.length)fail('conflicting_actions');
  const count=action==='engine'?(pos[1]==='use'?3:2):1;
  if(pos.length>count)fail('unexpected_arguments');
  if(action==='version'){console.log(asJson?JSON.stringify({name:'advisor',version:VERSION,node:process.version,platform:process.platform,arch:process.arch}):'adv '+VERSION+' (Node '+process.version+')');return;}
  if(action==='engine'&&pos[1]==='list'){console.log(JSON.stringify({status:'ok',engines:list()},null,asJson?0:2));return;}
  const folder=path.join(os.homedir(),'.advisor'),host=path.join(folder,os.hostname()+'.json');
  file=file?path.resolve(file):fs.existsSync(host)?host:path.join(folder,'config.json');
  if(!fs.existsSync(file)){console.log(JSON.stringify({status:'not_configured',config_file:file}));process.exitCode=action==='status'?0:1;return;}
  const cfg=config(file);let result;
  if(internal?.op==='--serve')result=await serve(cfg,internal.token);
  else if(internal?.op==='--cycle')result=await cycle(file);
  else if(internal?.op==='--ensure')result=await start(cfg,true);
  else if(action==='start')result=await start(cfg);
  else if(action==='stop')result=await stop(cfg);
  else if(action==='status')result=status(cfg);
  else if(action==='check'){result=await check(cfg,timeout);if(result.status!=='completed')process.exitCode=1;}
  else if(action==='once')result=JSON.parse(await command([process.execPath,path.join(import.meta.dirname,'cli.mjs'),'--cycle','once','--config',file],{timeout:(cfg.cycle_seconds+cfg.model_timeout_seconds+5)*1000,env:safeEnv(cfg),detached:true}));
  else if(action==='report'){const report=optional(path.join(cfg.data_dir,'report.json'),null);result=report?{status:'ok',report}:{status:'no_report'};}
  else if(action==='prompt')result={status:'ok',prompt_file:cfg.prompt_file,prompt:read(cfg.prompt_file||path.join(import.meta.dirname,'../prompt.md'),16384,false)};
  else if(action==='config')result={status:'ok',enabled:cfg.enabled,adapter:cfg.adapter,model:cfg.model?{id:cfg.model.id,api:cfg.model.api,context_window:cfg.model.context_window,key_env:cfg.model.key_env}:null,engine:selected(cfg),data_dir:cfg.data_dir,camc_watchdog:!!cfg.camc?.cron_watchdog};
  else if(['skills','plugins'].includes(action))result={status:'ok',root:cfg.extensions?.root||path.join(cfg.data_dir,'extensions'),[action]:cfg.extensions?.[action]||[]};
  else if(action==='engine'&&pos[1]==='use'&&pos[2])result=select(cfg,pos[2]);
  else if(action==='engine'&&pos[1]==='rollback')result=select(cfg,null,true);
  else fail('unknown_action');
  console.log(JSON.stringify(result,null,asJson||internal?0:2));
}
main().catch(e=>{console.log(JSON.stringify({status:'error',error_type:/^[\w:]+$/.test(e.message)?e.message:'operation_failed'}));process.exitCode=1;});
