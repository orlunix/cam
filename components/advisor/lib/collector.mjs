import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import {json,read,command,safeEnv,fail,identity} from './io.mjs';
const same=(a,b)=>typeof a==='string'&&(a===b||(!a.includes('.')||!b.includes('.'))&&a.split('.')[0]===b.split('.')[0]);
export function normalize(value) {
  if(!value||typeof value!=='object'||!Array.isArray(value.findings)||value.findings.length>2000||value.agents&&!Array.isArray(value.agents)||typeof value.complete!=='boolean')fail('invalid_evidence');
  const targets=new Set();
  for(const f of value.findings){if(!f||typeof f.target!=='string'||!/^[-\w:.]{1,128}$/.test(f.target)||typeof f.code!=='string'||!/^[-\w]{1,80}$/.test(f.code)||f.id!==f.target+'/'+f.code||!['info','warning','error'].includes(f.severity))fail('invalid_finding');targets.add(f.target);}
  const data={schema:'advisor-evidence/1',complete:value.complete,agents:value.agents||[],findings:value.findings,coverage:value.coverage||{}};
  for(const k of ['server','tcp'])if(value[k])data[k]=value[k];
  if(Buffer.byteLength(JSON.stringify(data))>2*1024*1024)fail('evidence_limit');
  return data;
}
async function inspect(socket,seconds) {
  const s=fs.lstatSync(socket);if(!s.isSocket()||s.uid!==process.getuid())fail('unsafe_server_socket');
  return await new Promise((resolve,reject)=>{
    const c=net.createConnection(socket);let buffer='',hello=false;
    const end=(e,value)=>{clearTimeout(timer);c.destroy();e?reject(e):resolve(value);};
    const timer=setTimeout(()=>end(new Error('server_timeout')),seconds*1000);
    c.on('error',()=>end(new Error('server_unreachable')));
    c.on('connect',()=>c.write('{"type":"hello","version":1,"role":"camc"}\n'));
    c.on('data',b=>{buffer+=b.toString();if(buffer.length>262144)return end(new Error('server_frame_limit'));let n;
      while((n=buffer.indexOf('\n'))>=0){const line=buffer.slice(0,n);buffer=buffer.slice(n+1);try{const m=JSON.parse(line);if(!hello){if(m.type!=='hello')throw Error();hello=true;c.write('{"type":"inspect"}\n');}else{if(m.type!=='status')throw Error();end(null,m);}}catch{end(new Error('invalid_server_response'));}}});
    c.on('end',()=>{if(!c.destroyed)end(new Error('server_disconnected'));});
  });
}
export async function collect(cfg) {
  if(cfg.adapter==='none')return normalize({complete:true,agents:[],findings:[],coverage:{status:'no_targets'}});
  if(cfg.adapter==='file')return normalize(json(path.resolve(cfg.evidence_file),2*1024*1024));
  if(cfg.adapter==='command')return normalize(JSON.parse(await command(cfg.collector?.argv,{timeout:cfg.cycle_seconds*1000,env:safeEnv(cfg)})));
  const findings=[],agents=[],coverage={unknown_owner:0,excluded:0,skipped:0};let complete=true;
  const issue=(target,code,severity='warning')=>findings.push({id:target+'/'+code,target,code,severity});
  const base=path.join(cfg.home,'.cam');let records=[];
  try{records=json(path.join(base,'agents.json'),16*1024*1024);if(!Array.isArray(records))throw Error();}catch{complete=false;issue('registry','unreadable','error');}
  let server={status:'unknown'};
  try{
    let endpoint;try{endpoint=json(path.join(base,'server','service-'+cfg.host+'.json'));}catch{endpoint=json(path.join(base,'server','endpoint-'+cfg.host+'.json'));}
    const answer=await inspect(endpoint.socket,Math.min(2,cfg.cycle_seconds));server={status:'responsive',backend_configured:!!answer.backend};
    const storage=answer.storage||{};if(storage.max_messages&&storage.active_messages/storage.max_messages>=.8)issue('server','queue_pressure');
  }catch{issue('server','unreachable');}
  for(const r of records) {
    if(!r||typeof r.id!=='string'||!/^[-\w]{1,128}$/.test(r.id)){complete=false;coverage.skipped++;continue;}
    if(!r.hostname){coverage.unknown_owner++;complete=false;continue;}if(!same(r.hostname,cfg.host))continue;
    if(cfg.exclude.includes(r.id)){coverage.excluded++;continue;}
    if(agents.length>=2000){coverage.skipped++;complete=false;continue;}
    const status=['alive','dead'].includes(r.status)?r.status:'unknown';
    const a={id:r.id,status,state:r.state,phase:r.phase,launch_id:r.launch_id,tool:r.task?.tool||r.tool};agents.push(a);
    if(status==='unknown'){issue(r.id,'legacy_status_unknown');continue;}
    if(status==='dead'){if(r.state==='failed')issue(r.id,'recorded_failure','error');continue;}
    const proc=identity(r.pid||r.monitor_pid),started=Date.parse(r.started_at),args=proc?.args||[];
    const bound=args.some((x,i)=>x==='_monitor'&&args[i+1]===r.id);
    if(!bound){if(r.phase==='initializing'&&Date.now()-started<600000)a.monitor='initializing';else issue(r.id,'monitor_missing_or_wrong_generation');}
    if(r.phase==='initializing'&&Date.now()-started>600000)issue(r.id,'startup_timeout');
    if(r.launch_id&&/^[-\w]{1,128}$/.test(r.launch_id)){
      try{const code=read(path.join(base,'pids',r.id+'.'+r.launch_id+'.tool-exit'),32).trim();if(!/^-?\d+$/.test(code))throw Error();a.tool_exit_code=Number(code);issue(r.id,'tool_exited_registry_alive','error');}catch(e){if(e.code!=='ENOENT')issue(r.id,'exit_receipt_unreadable');}
    }
    const transport=r.runtime?.launcher?.transport;a.remote_tool=['ssh','battach','qsub'].includes(transport)?'unknown':'not_checked';
    // Presence of a remote launcher never upgrades remote tool liveness.
  }
  if(!complete)issue('registry','incomplete_coverage');
  return normalize({complete,agents,findings,coverage,server});
}
