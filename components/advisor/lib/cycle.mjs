import fs from 'node:fs';
import path from 'node:path';
import {config,ROOT} from './config.mjs';
import {optional,privateDir,save,hash,read,lock} from './io.mjs';
import {collect} from './collector.mjs';
import {selected} from './engines.mjs';
import {extensions,review} from './review.mjs';
export async function cycle(file) {
  const cfg=config(file);privateDir(cfg.data_dir);privateDir(cfg.runtime_dir);
  return await lock(path.join(cfg.runtime_dir,'cycle.lock'),async()=>{
    if(!cfg.enabled)return {status:'disabled'};
    const now=Date.now(),statefile=path.join(cfg.data_dir,'state.json');let state=optional(statefile,{});
    if(Object.keys(state).length&&state.schema!=='advisor-state/2')throw Error('unsupported_checkpoint');
    if(Object.keys(state).length&&(state.calls!==undefined&&!Number.isInteger(state.calls)||state.calls<0||state.day!==undefined&&!Number.isInteger(state.day)||state.active!==undefined&&(!state.active||typeof state.active!=='object'||Array.isArray(state.active))))throw Error('invalid_checkpoint');
    const snapshot=await collect(cfg);snapshot.observed_at=now;save(path.join(cfg.data_dir,'snapshot.json'),snapshot);
    const previous=state.adapter===cfg.adapter?state.active||{}:{};
    const inspected=new Set(snapshot.agents.map(a=>a.id));
    for(const key of ['server','tcp'])if(snapshot[key])inspected.add(key);
    if(cfg.adapter==='camc')inspected.add('registry');
    const active=snapshot.complete?{}:Object.fromEntries(Object.entries(previous).filter(([k])=>!inspected.has(k.split('/')[0])));
    for(const f of snapshot.findings)active[f.id]=hash(f);
    const changed=Object.keys(active).filter(k=>active[k]!==previous[k]),recovered=Object.keys(previous).filter(k=>!(k in active));
    const report={schema:'advisor-report/2',adapter:cfg.adapter,observed_at:now,findings:snapshot.findings,coverage:snapshot.coverage,changed,recovered,model:{status:cfg.model?'not_needed':'disabled'}};
    state={...state,schema:'advisor-state/2',adapter:cfg.adapter,active,last_started:now};
    if(cfg.model&&Object.keys(active).length) {
      try {
        const extension=extensions(cfg),engine=selected(cfg);cfg.selected_engine=engine;
        const prompt=read(cfg.prompt_file?path.resolve(cfg.prompt_file.replace(/^~\//,cfg.home+'/')):path.join(ROOT,'prompt.md'),16384,false)+'\n\n'+extension.instructions;
        const signature=hash({active,prompt,engine:engine.id,model:cfg.model,extensions:extension.fingerprint});
        const due=state.signature!==signature||now-(state.last_review||0)>=cfg.model_interval_seconds*1000;
        const day=Math.floor(now/86400000);if(state.day!==day){state.day=day;state.calls=0;}
        if(due) {
          if(state.calls>=cfg.max_calls_per_day)report.model={status:'budget_exhausted'};
          else if(now<(state.retry_at||0))report.model={status:'backoff'};
          else {
            const selectedFacts=[...snapshot.findings].sort((a,b)=>Number(changed.includes(b.id))-Number(changed.includes(a.id))).slice(0,50);
            const targets=new Set(selectedFacts.map(f=>f.target));
            const evidence={findings:selectedFacts,agents:snapshot.agents.filter(a=>targets.has(a.id)),coverage:snapshot.coverage,omitted_findings:snapshot.findings.length-selectedFacts.length};
            if(snapshot.server)evidence.server=snapshot.server;
            if(Buffer.byteLength(JSON.stringify({prompt,evidence}))>cfg.max_input_bytes)throw Error('model_input_limit');
            state.calls=(state.calls||0)+1;state.retry_at=now+cfg.retry_seconds*1000;save(statefile,state);
            report.model={status:'ok',...await review(cfg,prompt,evidence,extension)};
            state.signature=signature;state.last_review=now;state.retry_at=0;
          }
        }
      } catch(e) {report.model={status:'error',error_type:/^[\w:]+$/.test(e.message)?e.message:'review_failed'};state.retry_at=now+cfg.retry_seconds*1000;}
    }
    state.last_completed=Date.now();state.status=['error','backoff','budget_exhausted'].includes(report.model.status)?'degraded':'ready';
    save(path.join(cfg.data_dir,'report.json'),report);if(changed.length||recovered.length)save(path.join(cfg.data_dir,'changes.json'),report);save(statefile,state);
    return {status:state.status,observed_at:now,findings:Object.keys(active).length,model:report.model.status};
  });
}
