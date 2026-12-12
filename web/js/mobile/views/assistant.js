// The phone renders conversations; the selected management Node owns the core,
// credentials, tools and threads. No model API key is sent to this view.
import { api } from '../../api.js?v=2.4.97';
import { parseAgentRouteHints } from '../../shared/agent-helpers.js';

export function renderAssistant(container, agentId = '', routeSearch = '') {
  // A global route passes only its search argument.
  if (agentId.startsWith('?')) { routeSearch = agentId; agentId = ''; }
  let disposed = false, busy = false, session = null, contextId = '';
  const hints = parseAgentRouteHints(routeSearch);
  container.innerHTML = `<section id="cam-assistant">
    <style>
    #cam-assistant{display:flex;flex-direction:column;gap:12px;max-width:960px;margin:auto;padding:12px}
    #cam-assistant .as-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
    #cam-assistant .as-toolbar h2{margin:0;flex:1}
    #cam-assistant .as-history{display:flex;flex-direction:column;gap:12px;min-height:100px}
    #cam-assistant .as-message{white-space:pre-wrap;overflow-wrap:anywhere;padding:12px;border:1px solid currentColor;border-radius:10px;max-width:90%}
    #cam-assistant .as-user{align-self:flex-end;border-style:dashed}
    #cam-assistant .as-assistant{align-self:flex-start}
    #cam-assistant .as-role{font-size:.8em;opacity:.7;margin-bottom:6px}
    #cam-assistant textarea{width:100%;box-sizing:border-box;min-height:90px;font:inherit;color:inherit;background:transparent}
    #cam-assistant select{max-width:100%;font:inherit}
    #cam-assistant .as-status{white-space:pre-wrap;font-size:.9em}
    </style>
    <div class="as-toolbar"><button type="button" data-back>Back</button><h2>Assistant${agentId ? ' · Agent' : ''}</h2><button type="button" data-close aria-label="Close">×</button></div>
    <div class="as-toolbar"><label data-node-label>Node <select data-node></select></label><select data-threads aria-label="Conversations"></select><button type="button" data-new>New chat</button><button type="button" data-refresh>Refresh</button></div>
    <div class="as-status" role="status" data-status>Loading…</div>
    <details><summary>Pinned goal / context</summary><textarea data-notes aria-label="Pinned goal and context" maxlength="1200"></textarea><button type="button" data-save-notes>Save notes</button></details>
    <div class="as-history" data-history></div>
    <form data-compose><textarea data-message aria-label="Message to Assistant" placeholder="Ask about your agents…" maxlength="8000" required></textarea>
      <button type="submit" data-send>Send</button>
    </form>
    <small>Conversations stay on the selected Node. Closing this page preserves the thread. Refresh after an uncertain outcome; do not resend automatically.</small>
  </section>`;
  const el = s => container.querySelector(s);
  const status = text => { if (!disposed) el('[data-status]').textContent = text; };
  const disable = value => {
    busy = value;
    if (!disposed) for (const s of ['[data-send]','[data-new]','[data-threads]','[data-node]','[data-refresh]','[data-save-notes]']) el(s).disabled = value;
  };
  const rpc = async request => {
    const result = await api.request('POST', '/api/assistant', {context_id:contextId,agent_id:agentId,hints,request});
    if (result.status !== 'ok') throw new Error(result.error || result.status || 'Assistant unavailable');
    return result;
  };
  const render = data => {
    if (disposed) return;
    const history = el('[data-history]'); history.replaceChildren();
    el('[data-notes]').value = data.memory || '';
    for (const message of data.messages || []) {
      const row = document.createElement('div'); row.className = 'as-message as-' + (message.role === 'user' ? 'user' : 'assistant');
      const role = document.createElement('div'); role.className = 'as-role'; role.textContent = message.role === 'user' ? 'You' : 'Assistant';
      const text = document.createElement('div'); text.textContent = message.text;
      row.append(role,text); history.append(row);
    }
    status(data.session?.context_trimmed ? 'Older turns are outside model context; pinned notes are retained.' : (agentId ? 'This conversation operates only on this agent.' : 'Global conversation · queries agents on demand.'));
    const last = data.requests?.at(-1);
    if (last && last.status !== 'done') status('Previous request: '+last.status+'. '+(last.result?.error || 'Outcome unknown; do not automatically resend.'));
  };
  const refresh = async () => { render(await rpc({op:'history',session_id:session.id})); };
  const open = async (fresh = false) => {
    disable(true);
    try {
      const result = await rpc({op:'open',fresh}); session = result.session;
      const all = await rpc({op:'list'});
      if (disposed) return;
      const select = el('[data-threads]'); select.replaceChildren();
      for (const t of all.sessions) { const option = document.createElement('option'); option.value = t.id; option.textContent = t.title || 'New conversation'; select.append(option); }
      select.value = session.id; await refresh();
    } catch(e) { status(e.message); }
    finally { disable(false); }
  };
  el('[data-back]').onclick = () => { history.back(); };
  el('[data-close]').onclick = () => { location.hash = agentId ? '/agent/' + encodeURIComponent(agentId) + routeSearch : '/'; };
  el('[data-new]').onclick = () => open(true);
  el('[data-save-notes]').onclick = async () => {if(!session||busy)return;disable(true);try{await rpc({op:'memory',session_id:session.id,memory:el('[data-notes]').value});status('Pinned notes saved for this conversation.');}catch(e){status(e.message);}finally{disable(false);} };
  el('[data-refresh]').onclick = async () => { disable(true);try{if(session)await refresh();else await open();}catch(e){status(e.message);}finally{disable(false);} };
  el('[data-threads]').onchange = async () => {session={id:el('[data-threads]').value};disable(true);try{await refresh();}catch(e){status(e.message);}finally{disable(false);} };
  el('[data-node]').onchange = () => { contextId=el('[data-node]').value;session=null;localStorage.setItem('cam_assistant_node',contextId);open(); };
  el('[data-compose]').onsubmit = async event => {
    event.preventDefault(); if (busy || !session) return;
    const box = el('[data-message]'), text = box.value.trim(); if (!text) return;
    disable(true);status('Assistant is working…');
    try {
      await rpc({op:'send',session_id:session.id,request_id:crypto.randomUUID(),text});
      if (disposed) return;
      box.value='';await refresh();
    } catch(e) {status(e.message+' · Check history before sending again.');}
    finally {disable(false);}
  };
  void (async () => {
    if (agentId) {el('[data-node-label]').hidden=true;await open();return;}
    try {
      const result=await api.request('GET','/api/contexts');
      if(disposed)return;
      const nodes=(result.contexts||[]).filter(c=>c.machine?.type==='ssh');
      const select=el('[data-node]');
      for(const node of nodes){const option=document.createElement('option');option.value=node.id;option.textContent=node.name||node.machine.host;select.append(option);}
      contextId=nodes.some(c=>c.id===localStorage.getItem('cam_assistant_node'))?localStorage.getItem('cam_assistant_node'):nodes[0]?.id||'';
      if(!contextId){status('Add a Node, then install/configure Advisor there.');el('[data-send]').disabled=true;return;}
      select.value=contextId;await open();
    }catch(e){status(e.message);}
  })();
  return () => {disposed=true;};
}
