'use strict';
// Mobile Relay / future client transport only. Model/tools/state live in adv.
async function request({body,contexts,agents,sshOptions,execRemote}) {
  let agent=null,ctx=null;
  if(body.agent_id) {
    const h=body.hints||{};
    const candidates=agents.filter(a=>a.id===body.agent_id
      &&(!h.machine_host||a.machine_host===h.machine_host)
      &&(!h.machine_user||a.machine_user===h.machine_user)
      &&(!h.machine_port||Number(a.machine_port||22)===Number(h.machine_port)));
    if(candidates.length!==1)return {status:'error',error:'agent_not_found_or_ambiguous'};
    agent=candidates[0];
    ctx=contexts.find(c=>c.machine?.host===agent.machine_host
      &&(c.machine.user||'')===(agent.machine_user||'')
      &&Number(c.machine.port||22)===Number(agent.machine_port||22));
    if(!ctx&&agent.machine_host)ctx={machine:{type:'ssh',host:agent.machine_host,user:agent.machine_user||'',port:agent.machine_port||22,
      auth_method:agent.machine_auth_method||'agent',key_file:agent.machine_key_file||'',credential_ref:agent.machine_credential_ref||'',jump:agent.machine_jump}};
  }else ctx=contexts.find(c=>c.id===body.context_id);
  if(!ctx)return {status:'error',error:'assistant_node_required'};
  const resolved=sshOptions(ctx,75000);
  if(resolved.error)return {status:'error',error:resolved.error};
  if(!body.request||typeof body.request!=='object'||Array.isArray(body.request))return {status:'error',error:'invalid_assistant_request'};
  const scope=agent?{kind:'agent',node:resolved.opts.host,agent_id:agent.id}:{kind:'global'};
  const input=Buffer.from(JSON.stringify({...body.request,protocol:1,scope}),'utf8');
  if(input.length>32768)return {status:'error',error:'assistant_request_limit'};
  // No camc bootstrap/sync: querying Assistant must never replace camc.
  let result;
  try{result=await execRemote({...resolved.opts,command:'/bin/sh -c \'exec "$HOME/.local/bin/adv" assistant rpc\'',stdin:input});}
  catch{return {status:'unknown',error:'assistant_remote_unavailable_or_timeout'};}
  if(!result?.ok)return {status:'unknown',error:'assistant_remote_unavailable_or_timeout',detail:'Check conversation history before resending; remote execution may have completed.'};
  try{const reply=JSON.parse(String(result.stdout||'').trim().split('\n').at(-1));if(!reply||typeof reply!=='object'||typeof reply.status!=='string')throw Error('invalid_response');return reply;}
  catch{return {status:'unknown',error:'assistant_invalid_response'};}
}
module.exports={request};
