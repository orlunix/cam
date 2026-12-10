import fs from 'node:fs';
import path from 'node:path';
import {ROOT} from './config.mjs';
import {json,optional,read,hash,save,privateDir,fail,lock} from './io.mjs';
const folder=path.join(ROOT,'engines'),pattern=/^pi-[0-9]+\.[0-9]+\.[0-9]+-[a-f0-9]{12}$/;
export function metadata(id) {
  if(!pattern.test(id||''))fail('engine_missing_or_ambiguous');
  const m=json(path.join(folder,id+'.json'),65536,false);
  if(m.schema!=='advisor-engine/1'||m.id!==id||m.entry!==id+'.cjs'||!/^[a-f0-9]{64}$/.test(m.sha256)||!/^\d+\.\d+\.\d+$/.test(m.pi_version)||!/^\d+\.\d+\.\d+$/.test(m.node_min))fail('invalid_engine_manifest');
  return m;
}
function resolveId(value) {
  if(pattern.test(value||''))return value;
  const catalog=json(path.join(folder,'catalog.json'),65536,false);
  const id=value?catalog.profiles?.[value.replace(/^pi-/,'')]:catalog.default;
  if(!pattern.test(id||''))fail('engine_missing_or_ambiguous');return id;
}
export function list() {
  const catalog=json(path.join(folder,'catalog.json'),65536,false);
  // Older immutable builds remain addressable by ID for rollback, but do not
  // appear as duplicate versions in the current distribution catalog.
  return [...new Set(Object.values(catalog.profiles||{}))].map(id=>{
    try{return metadata(id);}catch{return {id,status:'invalid'};}
  }).sort((a,b)=>(b.pi_version||'').localeCompare(a.pi_version||'',undefined,{numeric:true}));
}
export function verify(m) {
  if(m.status==='invalid')fail('invalid_engine_manifest');
  const b=read(path.join(folder,m.entry),16*1024*1024,false);
  if(hash(b)!==m.sha256)fail('engine_checksum_mismatch');
  const current=process.versions.node.split('.').map(Number),minimum=m.node_min.split('.').map(Number);
  for(let i=0;i<3;i++){if(current[i]>minimum[i])break;if(current[i]<minimum[i])fail('node_runtime_too_old');}
  return m;
}
export function selected(cfg) {
  const choice=optional(path.join(cfg.data_dir,'engine.json'),{});
  return verify(metadata(resolveId(choice.current||cfg.engine)));
}
export function select(cfg,id,rollback=false) {
  privateDir(cfg.data_dir);
  return lock(path.join(cfg.data_dir,'engine.lock'),()=>{
    const filename=path.join(cfg.data_dir,'engine.json'),old=optional(filename,{});
    const target=rollback?old.previous:id;if(!target)fail(rollback?'no_previous_engine':'engine_missing_or_ambiguous');
    const m=verify(metadata(resolveId(target)));
    // Do not load/verify the broken current engine to roll back to a good one.
    let current=old.current;try{current??=resolveId(cfg.engine);}catch{}
    if(m.id!==current)save(filename,{schema:'advisor-engine-selection/1',current:m.id,previous:current||null,changed_at:Date.now()});
    return {status:'selected',current:m.id,pi_version:m.pi_version,previous:m.id===current?old.previous:current};
  });
}
