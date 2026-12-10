import path from 'node:path';
import fs from 'node:fs';
import os from 'node:os';
import {json,hash,expand,fail} from './io.mjs';
export const ROOT=path.resolve(import.meta.dirname,'..');
export const VERSION=JSON.parse(fs.readFileSync(path.join(ROOT,'package.json'),'utf8')).version;
export function config(file) {
  const v=json(file,65536);
  const allowed=['enabled','home','tmp_dir','data_dir','adapter','evidence_file','collector','camc','engine','prompt_file','model','extensions','assistant','interval_seconds','heartbeat_seconds','stale_seconds','repair_grace_seconds','cycle_seconds','model_timeout_seconds','model_interval_seconds','retry_seconds','max_calls_per_day','max_output_tokens','max_input_bytes','exclude'];
  if(!v||typeof v!=='object'||Array.isArray(v)||Object.keys(v).some(k=>!allowed.includes(k)))fail('invalid_config');
  const c={enabled:false,adapter:'none',interval_seconds:300,heartbeat_seconds:10,stale_seconds:180,repair_grace_seconds:10,cycle_seconds:60,model_timeout_seconds:30,model_interval_seconds:3600,retry_seconds:900,max_calls_per_day:24,max_output_tokens:1024,max_input_bytes:32768,exclude:[],...v};
  for(const k of ['interval_seconds','heartbeat_seconds','stale_seconds','repair_grace_seconds','cycle_seconds','model_timeout_seconds','model_interval_seconds','retry_seconds','max_calls_per_day','max_output_tokens','max_input_bytes'])if(typeof c[k]!=='number'||!Number.isFinite(c[k])||c[k]<=0||c[k]>1e7)fail('invalid_'+k);
  for(const k of ['max_calls_per_day','max_output_tokens','max_input_bytes'])if(!Number.isInteger(c[k]))fail('invalid_'+k);
  if(c.interval_seconds>86400||c.heartbeat_seconds>60||c.stale_seconds>86400||c.repair_grace_seconds>600||c.model_interval_seconds>604800||c.retry_seconds>86400)fail('excessive_intervals');
  if(c.model_timeout_seconds>60||c.cycle_seconds>120||c.max_calls_per_day>100||c.max_output_tokens>4096||c.max_input_bytes>65536||c.stale_seconds<3*c.heartbeat_seconds)fail('excessive_limits');
  if(typeof c.enabled!=='boolean'||!['none','file','command','camc'].includes(c.adapter)||!Array.isArray(c.exclude)||c.exclude.some(x=>typeof x!=='string'))fail('invalid_scope');
  c.home=path.resolve(expand(c.home||os.homedir()));c.host=os.hostname();
  c.data_dir=path.resolve(expand(c.data_dir||path.join(c.home,'.advisor',c.host)));
  c.tmp_dir=path.resolve(expand(c.tmp_dir||os.tmpdir()));
  c.runtime_dir=path.join(c.tmp_dir,'advisor-node-'+process.getuid(),hash(c.home+'|'+c.data_dir).slice(0,20));
  c.file=path.resolve(file);
  if(c.assistant!==undefined) {
    const a=c.assistant;
    if(!a||typeof a!=='object'||Array.isArray(a)||Object.keys(a).some(k=>!['camc_argv','skills_root','context_bytes','prompt_file'].includes(k)))fail('invalid_assistant_config');
    if(a.camc_argv!==undefined&&(!Array.isArray(a.camc_argv)||!a.camc_argv.length||a.camc_argv.length>3||a.camc_argv.some(s=>typeof s!=='string'||!path.isAbsolute(s)||s.includes('\0'))))fail('invalid_assistant_camc_argv');
    if(a.skills_root!==undefined&&(typeof a.skills_root!=='string'||!path.isAbsolute(a.skills_root)))fail('invalid_assistant_skills_root');
    if(a.prompt_file!==undefined&&(typeof a.prompt_file!=='string'||!path.isAbsolute(a.prompt_file)))fail('invalid_assistant_prompt');
    if(a.context_bytes!==undefined&&(!Number.isInteger(a.context_bytes)||a.context_bytes<8192||a.context_bytes>65536))fail('invalid_assistant_context_limit');
  }
  if(c.model) {
    if(typeof c.model!=='object'||Object.keys(c.model).some(k=>!['id','api','base_url','context_window','key_env','keyless'].includes(k)))fail('invalid_model');
    const m=c.model; let url;try{url=new URL(m.base_url);}catch{fail('invalid_api_url');}
    if(url.username||url.password||url.search||url.hash||!(url.protocol==='https:'||url.protocol==='http:'&&['127.0.0.1','localhost','[::1]'].includes(url.hostname)))fail('unsafe_api_url');
    if(!m.id||typeof m.id!=='string'||!['openai-completions','openai-responses','anthropic-messages'].includes(m.api)||!Number.isInteger(m.context_window)||m.context_window<=c.max_output_tokens||m.context_window>1e7||m.key_env&&!/^[A-Za-z_][A-Za-z0-9_]*$/.test(m.key_env)||m.keyless!==undefined&&typeof m.keyless!=='boolean')fail('invalid_model');
  }
  if(c.camc&&(typeof c.camc!=='object'||Array.isArray(c.camc)||Object.keys(c.camc).some(k=>!['cron_watchdog','python','sdk_root'].includes(k))||c.camc.cron_watchdog!==undefined&&typeof c.camc.cron_watchdog!=='boolean'))fail('invalid_camc_integration');
  if(c.camc?.cron_watchdog && (c.adapter!=='camc'||!path.isAbsolute(c.camc?.python||'')||!path.isAbsolute(c.camc?.sdk_root||'')))fail('explicit_camc_runtime_required');
  return c;
}
