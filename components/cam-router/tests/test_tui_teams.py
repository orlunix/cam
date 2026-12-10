"""Chats dropdown workflows with real PTYs and disposable CAM/OV state only."""
import json
import os
from pathlib import Path
import select
import shlex
import signal
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch

import test_router_e2e as routing
import test_tui_e2e as baseline
from test_tui_features import UI

FIXTURE=Path(os.environ.get('CAM_OV_PROVIDER_FIXTURE','/nonexistent/fixture'))
NODE=os.environ.get('CAM_OV_PROVIDER_NODE')
STACK=Path(os.environ.get('CAM_OV_PROVIDER_STACK','/nonexistent/stack'))

@unittest.skipUnless(FIXTURE.is_file() and NODE,'OV fixture/runtime must be configured')
class TeamsTests(unittest.TestCase):
    setUp=baseline.TuiTests.setUp
    tearDown=baseline.TuiTests.tearDown
    spawn=baseline.TuiTests.spawn
    until=baseline.TuiTests.until
    node=baseline.TuiTests.node
    managed_node=baseline.TuiTests.managed_node
    start_daemon=baseline.TuiTests.start_daemon
    rpc=baseline.TuiTests.rpc
    operation=baseline.TuiTests.operation
    create_agent=baseline.TuiTests.create_agent
    echo=routing.RouterTests.echo
    answer=routing.RouterTests.answer

    def configure(self,mode='ok'):
        self.fixture_state=self.base/'ov-fixture-state.json'
        self.argv=[str(NODE),str(FIXTURE),'--mode',mode,'--state',str(self.fixture_state)]
        routing.private_json(self.runtime/'teams-provider.json',{'enabled':True,'argv':self.argv})

    def test_ov_server_settings_mask_draft_check_save_and_preserve_live_terminal(self):
        import http.server
        import threading
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'ov-settings-live')
        key='OV_TEST_KEY_MUST_NEVER_APPEAR_IN_TERMINAL'
        state={'down':False,'requests':0}
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                state['requests']+=1
                code=503 if state['down'] else 403 if self.headers.get('X-API-Key')!=key else 200
                if code!=200:body={'error':'service unavailable' if code==503 else 'key refused'}
                elif self.path.endswith('/health'):body={'ov':True,'bridge':True}
                elif self.path.endswith('/msg/chat/tree'):body={'me':{'who':'u:tester','rooms':[]},'agents':[]}
                else:body={'events':[],'max_seq':0}
                raw=json.dumps(body).encode();self.send_response(code);self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        home=self.base/'ov-home';home.mkdir(mode=0o700);self.env['HOME']=str(home)
        credentials=home/'.openviking/ovcli.conf'
        credentials.parent.mkdir(mode=0o700)
        routing.private_json(credentials,{'url':'http://127.0.0.1:%s'%server.server_port,'api_key':'old-key','preserve':42})
        before=credentials.read_bytes();config_before=self.client_config.read_bytes()
        argv=[str(NODE),str(FIXTURE.parent/'provider.mjs'),'--stdio']
        routing.private_json(self.runtime/'teams-provider.json',{'enabled':False,'argv':argv})
        provider_before=(self.runtime/'teams-provider.json').read_bytes()
        ui=UI(self);ui.click('ov-settings-live');ui.until(lambda:'TUI_READY_ov-settings-live' in ui.pump())
        ui.key(b'\x1bOR');ui.click('OV-mem server');ui.until(lambda:'Server URL' in ui.pump() and 'configured (hidden)' in ui.pump())
        self.assertNotIn('Provider argv',ui.pump())
        ui.field('API key (blank keeps existing)',key)
        self.assertNotIn(key,ui.pump());self.assertNotIn(key.encode(),ui.raw)
        ui.click('Advanced');ui.until(lambda:'Advanced provider' in ui.pump())
        ui.click('Back (Esc)');ui.until(lambda:'OV-mem server' in ui.pump())
        ui.click('Test connection');ui.until(lambda:'Connected · Account: tester' in ui.pump())
        self.assertEqual(credentials.read_bytes(),before)
        self.assertEqual((self.runtime/'teams-provider.json').read_bytes(),provider_before)
        ui.save();ui.until(lambda:'Saved · Key configured' in ui.pump())
        self.assertEqual(json.loads(credentials.read_text())['api_key'],key)
        self.assertEqual(json.loads(credentials.read_text())['preserve'],42)
        self.assertEqual(credentials.stat().st_mode&0o777,0o600)
        saved=json.loads((self.runtime/'teams-provider.json').read_text())
        self.assertEqual(set(saved),{'enabled','argv'})
        self.assertNotIn(key,json.dumps(saved));self.assertNotIn(key.encode(),ui.raw)
        ui.click('Test connection');ui.until(lambda:'Connected · Account: tester' in ui.pump())
        state['down']=True;ui.click('Test connection');ui.until(lambda:'not healthy' in ui.pump())
        ui.click('Back (Esc)');ui.click('ov-settings-live');ui.key(b'CAM_AFTER_OV_SETTINGS_FAILURE\r')
        ui.until(lambda:'CAM_AFTER_OV_SETTINGS_FAILURE' in ui.pump())
        self.assertEqual(self.client_config.read_bytes(),config_before);self.assertIsNone(self.daemon.poll())
        ui.close()

    def test_team_command_uses_private_settings_and_keeps_default_configuration(self):
        node=self.managed_node();self.start_daemon([node])
        release=self.base/'team release';release.mkdir()
        launcher=release/'cam-tui-team'
        source=Path(__file__).resolve().parents[1]/'scripts/cam-tui-team'
        launcher.write_bytes(source.read_bytes());launcher.chmod(0o755)
        (release/'cam-tui').symlink_to(baseline.TUI)
        routing.private_json(release/'production-provider.example.json',{'enabled':False,'argv':[]})
        entry=self.base/'cam-tui-team';entry.symlink_to(launcher)
        home=self.base/'private home';home.mkdir(mode=0o700)
        env=dict(self.env,HOME=str(home))
        version=subprocess.run([str(entry),'version'],env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=5)
        self.assertEqual(version.returncode,0,version.stderr)
        self.assertFalse((home/'.config/cam-teams-preview').exists())
        default_config=self.client_config.read_bytes()
        routing.private_json(self.runtime/'teams-provider.json',{'enabled':False,'argv':['preserve-default']})
        default_provider=(self.runtime/'teams-provider.json').read_bytes()
        with patch.dict(self.env,env,clear=True),patch('test_tui_features.TUI',entry):ui=UI(self)
        settings=home/'.config/cam-teams-preview'/os.uname().nodename
        provider=settings/'teams-provider.json'
        self.assertEqual(json.loads(provider.read_text()),{'enabled':False,'argv':[]})
        self.assertEqual(provider.stat().st_mode&0o777,0o600)
        self.assertEqual(settings.stat().st_mode&0o777,0o700)
        ui.close()
        # An existing provider selection survives a second invocation.
        routing.private_json(provider,{'enabled':False,'argv':['preserve-preview']})
        before=provider.read_bytes()
        with patch.dict(self.env,env,clear=True),patch('test_tui_features.TUI',entry):ui=UI(self)
        ui.close()
        self.assertEqual(provider.read_bytes(),before)
        self.assertEqual(self.client_config.read_bytes(),default_config)
        self.assertEqual((self.runtime/'teams-provider.json').read_bytes(),default_provider)
        self.assertIsNone(self.daemon.poll())

    def chats(self,ui,via_menu=False):
        if via_menu:
            ui.click('Agents ▾');ui.click('Chats',exact=True)
        else: ui.key(b'\x1b[18~')  # F7
        ui.until(lambda:'Chats ▾' in ui.pump())

    def agents(self,ui):
        ui.key(b'\x1b[18~');ui.until(lambda:'Terminal 0' in ui.pump())

    def compose(self,ui,text):
        ui.click('Message · Enter')
        ui.paste(text);ui.key(b'\r')
        ui.until(lambda:text in ui.pump() and 'Saved in OV' in ui.pump())

    def dm(self,ui,to,text):
        ui.click('New DM');ui.field('To (person or owner/agent)',to);ui.field('Message',text);ui.save()
        ui.until(lambda:text in ui.pump() and 'Saved in OV' in ui.pump())

    def seed_bound_fixture(self,node,agent):
        process=subprocess.Popen(self.argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        try:
            def ask(method,params):
                process.stdin.write(json.dumps({'v':1,'id':method,'method':method,'params':params})+'\n');process.stdin.flush()
                self.assertTrue(select.select([process.stdout],[],[],5)[0])
                response=json.loads(process.stdout.readline());self.assertIn('result',response,response);return response['result']
            ask('hello',{})
            ask('bindings.bind',{'target':{'node_id':node.node_id,'agent_id':agent},'ov_agent_id':'a-fix1'})
            response=ask('messages.send',{'to':'alice/lsu','text':'BOUND_DM_SEED','operation_key':'fixture-seed'})
            cid=response['message']['conversation_id']
        finally:
            process.stdin.close();process.wait(timeout=5);process.stdout.close()
        state=json.loads(self.fixture_state.read_text())
        seed=dict(state['messages'][-1],message_id='m-agent-dm',author={'principal':'ag:alice/lsu','display':'alice/lsu'},body='OV_BOUND_AGENT_MESSAGE',seq=state['seq']+1)
        state['seq']+=1;state['messages'].append(seed)
        state['conversations']['g-fix03']['name']='observer-only'
        self.fixture_state.write_text(json.dumps(state))
        return cid

    def terminal_latency(self,ui,marker):
        start=time.monotonic();os.write(ui.master,(marker+'\r').encode())
        ui.until(lambda:marker in ui.pump(),timeout=5);return time.monotonic()-start

    def test_dropdown_chat_room_reply_done_and_terminal_input_isolation(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'chats-live');self.configure()
        ui=UI(self);ui.click('chats-live');ui.until(lambda:'TUI_READY_chats-live' in ui.pump())
        self.chats(ui,via_menu=True);ui.until(lambda:'OV chats loaded' in ui.pump())
        screen=ui.pump();self.assertNotIn('Memory',screen);self.assertNotIn('Notes',screen)
        for label in ('New','Settings','Nodes','Filters /','Chats ▾','MY SHARED AGENTS','MY PRIVATE AGENTS'):
            self.assertIn(label,screen)
        ui.click('bob',exact=True);ui.until(lambda:'Lunch at 12?' in ui.pump())
        self.assertNotIn(b'\x1b]52;',ui.raw)
        self.until(lambda:json.loads(self.fixture_state.read_text())['read'].get('m-fix03'))
        ui.click('done',exact=True)
        self.until(lambda:json.loads(self.fixture_state.read_text())['done'].get('m-fix03'))
        ui.click('reply',exact=True);ui.until(lambda:'Reply to bob' in ui.pump())
        self.compose(ui,'CHAT_REPLY_TEST')
        state=json.loads(self.fixture_state.read_text());reply=next(m for m in state['messages'] if m['body']=='CHAT_REPLY_TEST')
        self.assertEqual(reply['reply_to'],'m-fix03');self.assertEqual(reply['author']['principal'],'u:alice')
        self.compose(ui,'CHAT_COMPOSE_TEST')
        self.assertNotIn('CHAT_COMPOSE_TEST',self.operation(node,agent,'capture')['stdout'])
        self.agents(ui);ui.key(b'CAM_AFTER_CHATS\r');ui.until(lambda:'CAM_AFTER_CHATS' in ui.pump());ui.close()

    def test_shortcuts_off_keeps_chat_composer_forms_and_mouse_navigation_local(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'shortcuts-chat');self.configure()
        routing.private_json(self.runtime/'ui-preferences.json',{'theme':'auto','keyboard_shortcuts':False})
        ui=UI(self);ui.click('shortcuts-chat');ui.until(lambda:'TUI_READY_shortcuts-chat' in ui.pump())
        ui.click('Agents ▾');ui.click('Chats',exact=True)
        ui.until(lambda:'OV chats loaded' in ui.pump());ui.click('bob',exact=True)
        ui.until(lambda:'Lunch at 12?' in ui.pump());ui.click('Message · Enter');ui.paste('SHORTCUTS_OFF_CHAT_DRAFT')
        for key in [b'\x11',b'\x16',b'\x1bOP',b'\x1bOQ',b'\x1bOR',b'\x1b[18~']:
            ui.key(key)
        self.assertIn('SHORTCUTS_OFF_CHAT_DRAFT',ui.pump());self.assertIsNone(ui.process.poll())
        self.assertNotIn('SHORTCUTS_OFF_CHAT_DRAFT',self.operation(node,agent,'capture')['stdout'])
        ui.key(b'\r');ui.until(lambda:'Saved in OV' in ui.pump())
        messages=json.loads(self.fixture_state.read_text())['messages']
        self.assertEqual(sum(m['body']=='SHORTCUTS_OFF_CHAT_DRAFT' for m in messages),1)
        ui.click('Settings');ui.click('OV-mem server');ui.until(lambda:'Server URL' in ui.pump())
        ui.key(b'\t');ui.key(b'\x11');ui.key(b'\x1b[18~')
        self.assertIn('Server URL',ui.pump());self.assertIsNone(ui.process.poll())
        ui.click('Back (Esc)');ui.click('Chats ▾');ui.click('Agents',exact=True)
        ui.click('shortcuts-chat');ui.key(b'CAM_AFTER_DISABLED_SHORTCUTS\r')
        ui.until(lambda:'CAM_AFTER_DISABLED_SHORTCUTS' in ui.pump())
        ui.click('Exit',exact=True);ui.process.wait(timeout=5)
        self.assertEqual(ui.process.returncode,0);self.assertIsNone(self.daemon.poll())

    def test_bounded_chat_bubbles_right_click_reply_and_history_return(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'natural-chat');self.configure();self.seed_bound_fixture(node,agent)
        state=json.loads(self.fixture_state.read_text())
        # Keep seeded history in the past: a real reply must sort after it,
        # even when the wider layout makes the keyboard workflow faster.
        timestamp=max(m['ts_ms'] for m in state['messages'])-60000
        texts=['History row %02d'%i for i in range(18)]+['LONG_START '+('readable text '*20)+' LONG_END','MY_RIGHT_BUBBLE']
        for i,body in enumerate(texts):
            stamp=timestamp+(i+1)*1000
            state['messages'].append({'message_id':'natural-%d'%i,'conversation_id':'g-fix02',
                'author':{'principal':'u:alice' if i==len(texts)-1 else 'u:bob','display':'alice' if i==len(texts)-1 else 'bob'},
                'body':body,'ts':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(stamp/1000)),
                'ts_ms':stamp,'reply_to':None,'mentions':[],'seq':state['seq']+i+1})
        state['seq']+=len(texts);self.fixture_state.write_text(json.dumps(state))
        ui=UI(self,rows=44,cols=260);ui.click('natural-chat');ui.until(lambda:'TUI_READY_natural-chat' in ui.pump());self.chats(ui)
        ui.until(lambda:'OV chats loaded' in ui.pump());ui.click('bob',exact=True)
        ui.until(lambda:'LONG_START' in ui.pump() and 'LONG_END' in ui.pump() and 'MY_RIGHT_BUBBLE' in ui.pump())
        compose_x,compose_y=ui.position('Message · Enter')
        border=ui.screen.display[compose_y]
        self.assertEqual(border.index('┐',compose_x)-(compose_x-1)+1,152)
        other_x,other_y=ui.position('LONG_START',min_x=32);own_x,_=ui.position('MY_RIGHT_BUBBLE',min_x=32)
        self.assertGreater(own_x,other_x)
        self.assertGreaterEqual(ui.screen.display[other_y][other_x:].count('readable text'),10)
        ui.key(b'\x1b[5~');ui.until(lambda:'Latest messages' in ui.pump())
        self.assertNotIn('MY_RIGHT_BUBBLE','\n'.join(line[32:] for line in ui.screen.display))
        ui.click('Latest messages');ui.until(lambda:'MY_RIGHT_BUBBLE' in '\n'.join(line[32:] for line in ui.screen.display))
        other_x,other_y=ui.position('LONG_START',min_x=32);ui.mouse(other_x,other_y,button=2)
        ui.until(lambda:'Reply to bob' in ui.pump())
        # Cancel by the inline ×, then reply directly from the bubble again.
        quote_y=next(y for y,line in enumerate(ui.screen.display) if 'Reply to bob' in line)
        ui.mouse(ui.screen.display[quote_y].rindex('×'),quote_y);ui.until(lambda:'Reply to bob' not in ui.pump())
        ui.mouse(other_x,other_y,button=2);ui.until(lambda:'Reply to bob' in ui.pump())
        self.compose(ui,'NATURAL_REPLY_TEST')
        reply=next(m for m in json.loads(self.fixture_state.read_text())['messages'] if m['body']=='NATURAL_REPLY_TEST')
        self.assertEqual(reply['reply_to'],'natural-18')
        ui.resize(44,90);ui.until(lambda:'NATURAL_REPLY_TEST' in ui.pump())
        ui.click('Message · Enter');ui.paste('DRAFT_AFTER_RESIZE')
        self.assertIn('DRAFT_AFTER_RESIZE',ui.pump());self.assertNotIn('NATURAL_REPLY_TEST',self.operation(node,agent,'capture')['stdout'])
        self.agents(ui);ui.key(b'CAM_AFTER_NATURAL_CHAT\r');ui.until(lambda:'CAM_AFTER_NATURAL_CHAT' in ui.pump());ui.close()

    def test_chat_list_and_mentions_with_real_keyboard_mouse_and_resize(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'mentions-live');self.configure()
        ui=UI(self,rows=44,cols=220);ui.click('mentions-live');ui.until(lambda:'TUI_READY_mentions-live' in ui.pump());self.chats(ui)
        ui.until(lambda:'OV chats loaded' in ui.pump());ui.click('lsu review')
        ui.until(lambda:'Test t_fence_7 added.' in ui.pump())
        y=next(y for y,line in enumerate(ui.screen.display) if 'lsu review' in line[:32])
        self.assertIn('group',ui.screen.display[y+1][:32])
        self.assertIn('────────',ui.screen.display[y+2][:32])
        before=len(json.loads(self.fixture_state.read_text())['messages'])
        ui.click('Message · Enter');ui.paste('MENTION_TEST 你好 @')
        ui.until(lambda:'@ members' in ui.pump())
        for candidate in ('@alice · user','@bob · user','@alice/lsu · agent','@bob/rev · agent'):
            self.assertIn(candidate,ui.pump())
        ui.key(b'\x1b[B\r')  # choose bob; this Enter must not send
        ui.until(lambda:'MENTION_TEST 你好 @bob ' in ui.pump() and '@ members' not in ui.pump())
        self.assertEqual(len(json.loads(self.fixture_state.read_text())['messages']),before)
        ui.paste('@ls');ui.until(lambda:'@alice/lsu · agent' in ui.pump());ui.key(b'\t')
        self.assertEqual(len(json.loads(self.fixture_state.read_text())['messages']),before)
        ui.paste('@rev');ui.until(lambda:'@bob/rev · agent' in ui.pump());ui.resize(44,100)
        ui.until(lambda:'@bob/rev · agent' in ui.pump());ui.click('@bob/rev · agent')
        ui.until(lambda:'@ members' not in ui.pump())
        expected='MENTION_TEST 你好 @bob @alice/lsu @bob/rev '
        ui.key(b'\r');ui.until(lambda:'Saved in OV' in ui.pump())
        sent=[m for m in json.loads(self.fixture_state.read_text())['messages'] if m['body']==expected]
        self.assertEqual(len(sent),1);self.assertEqual(sent[0]['author']['principal'],'u:alice')
        self.assertNotIn('MENTION_TEST',self.operation(node,agent,'capture')['stdout'])
        ui.click('Message · Enter');ui.paste('@bob');ui.until(lambda:'@ members' in ui.pump());ui.key(b'\x1b')
        ui.until(lambda:'@ members' not in ui.pump());ui.key(b'\x15');ui.paste('UNSENT_DRAFT')
        ui.resize(28,90);ui.until(lambda:'UNSENT_DRAFT' in ui.pump())
        self.assertEqual(len(json.loads(self.fixture_state.read_text())['messages']),before+1)
        self.agents(ui);ui.key(b'CAM_AFTER_MENTIONS\r');ui.until(lambda:'CAM_AFTER_MENTIONS' in ui.pump());ui.close()

    def test_exact_dm_binding_delivery_dedup_readonly_and_go_to_terminal(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'bound-live');self.configure();self.seed_bound_fixture(node,agent)
        ui=UI(self);ui.click('bound-live');ui.until(lambda:'TUI_READY_bound-live' in ui.pump());self.chats(ui)
        ui.until(lambda:'OV chats loaded' in ui.pump())
        ui.click('observer-only');ui.until(lambda:'Read only:' in ui.pump())
        before=len(json.loads(self.fixture_state.read_text())['messages'])
        ui.paste('MUST_NOT_SEND_AS_AGENT');ui.key(b'\r');ui.pump(0.3)
        self.assertEqual(len(json.loads(self.fixture_state.read_text())['messages']),before)
        y=next(y for y,line in enumerate(ui.screen.display[:-1]) if 'alice/lsu' in line[:32] and 'direct' in ui.screen.display[y+1][:32]);ui.mouse(5,y);ui.until(lambda:'OV_BOUND_AGENT_MESSAGE' in ui.pump() and 'Go to terminal' in ui.pump())
        ui.click('Send to agent');ui.save();ui.until(lambda:'CAM operation accepted' in ui.pump())
        # The provider owns the envelope (OV/OVM naming is not CAM protocol).
        capture=self.operation(node,agent,'capture')['stdout'];needle='OV_BOUND_AGENT_MESSAGE';before_count=capture.count(needle);self.assertGreater(before_count,0)
        key=json.loads((self.runtime/'teams-last-operation.json').read_text())
        ui.click('Send to agent');ui.save();ui.until(lambda:'no new CAM send' in ui.pump())
        self.assertEqual(self.operation(node,agent,'capture')['stdout'].count(needle),before_count)
        self.assertEqual(json.loads((self.runtime/'teams-last-operation.json').read_text()),key)
        ui.click('Go to terminal');ui.until(lambda:'Terminal 0' in ui.pump() and needle in ui.pump())
        self.assertEqual(len(json.loads(self.fixture_state.read_text())['deliveries']),1);ui.close()

    def test_chat_list_loads_later_pages_and_filters_an_offline_agent(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'paged-live');self.configure();self.seed_bound_fixture(node,agent)
        state=json.loads(self.fixture_state.read_text())
        for i in range(65):
            name='paged-%02d'%i
            state['conversations'][name]={'conversation_id':name,'kind':'direct','name':name,'with':'u:bob','members':['u:alice','u:bob']}
        state['agents'].append({'agent_id':'late-agent','name':'late-private','owner':'alice','tool':'codex','shared':False,'online':False})
        self.fixture_state.write_text(json.dumps(state))
        ui=UI(self);ui.click('paged-live');ui.until(lambda:'TUI_READY_paged-live' in ui.pump());self.chats(ui)
        ui.until(lambda:'OV chats loaded' in ui.pump())
        ui.mouse(8,4);ui.paste('paged-64');ui.key(b'\r');ui.until(lambda:'paged-64' in '\n'.join(ui.screen.display[12:]))
        ui.mouse(8,4);ui.key(b'\x15');ui.paste('late-private');ui.key(b'\r');ui.until(lambda:'late-private' in '\n'.join(ui.screen.display[12:]))
        ui.close()

    def test_preview_uses_shared_daemon_but_separate_settings_and_write_journal(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'preview-live');self.configure()
        preview=self.base/'preview-settings';preview.mkdir(mode=0o700)
        routing.private_json(preview/'teams-provider.json',{'enabled':True,'argv':self.argv})
        routing.private_json(self.runtime/'teams-provider.json',{'enabled':False,'argv':[]})
        routing.private_json(self.runtime/'teams-last-operation.json',{'kind':'ov','key':'official-key'})
        before={p:p.read_bytes() for p in (self.client_config,self.runtime/'teams-provider.json',self.runtime/'teams-last-operation.json')}
        wrapper=self.base/'cam-tui-preview';wrapper.write_text('#!/bin/sh\nexec %s --teams-dir %s "$@"\n'%(shlex.quote(str(baseline.TUI)),shlex.quote(str(preview))));wrapper.chmod(0o700)
        with patch('test_tui_features.TUI',wrapper):ui=UI(self)
        ui.click('preview-live');ui.until(lambda:'TUI_READY_preview-live' in ui.pump());self.chats(ui)
        ui.until(lambda:'OV chats loaded' in ui.pump());self.dm(ui,'bob','OV_PREVIEW_ISOLATION_TEST')
        self.assertTrue((preview/'teams-last-operation.json').is_file())
        for path,content in before.items():self.assertEqual(path.read_bytes(),content,str(path))
        ui.close();self.assertIsNone(self.daemon.poll());self.assertEqual(self.operation(node,agent,'status')['exit_code'],0)

    def configure_provider(self,ui,argv):
        ui.click('Configure')
        ui.until(lambda:'OV-mem server' in ui.pump() and 'Loading private OV settings' not in ui.pump())
        ui.click('Advanced');ui.until(lambda:'Provider argv (JSON)' in ui.pump())
        ui.key(b'\x15');ui.paste(json.dumps(argv));ui.save()
        ui.until(lambda:'Provider argv (JSON)' not in ui.pump())
        ui.click('Back (Esc)');ui.until(lambda:'OV-mem server' not in ui.pump())

    def switch_provider(self,ui,mode):
        argv=list(self.argv);argv[argv.index('--mode')+1]=mode
        self.configure_provider(ui,argv)

    def test_faulty_provider_never_blocks_terminal_status_or_node_operations(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'fault-live');self.configure()
        ui=UI(self);ui.click('fault-live');ui.until(lambda:'TUI_READY_fault-live' in ui.pump());self.chats(ui);ui.until(lambda:'OV chats loaded' in ui.pump())
        for mode in ('hang','garbage','wrong-version','crash','slow','oversize','flood','unavailable','unauth','stderr-noise'):
            print('\nTesting OV fault:',mode,flush=True);self.switch_provider(ui,mode)
            if mode=='stderr-noise':ui.until(lambda:'OV chats loaded' in ui.pump(),timeout=8)
            else:ui.until(lambda:any(s in ui.pump() for s in ('unavailable','unauthenticated','invalid_response','too_large','timed out','timeout')),timeout=10)
            self.agents(ui);marker='CAM_SURVIVES_'+mode;ui.key((marker+'\r').encode());ui.until(lambda:marker in ui.pump())
            self.assertEqual(self.operation(node,agent,'status')['exit_code'],0)
            ui.key(b'\x1bOQ');ui.until(lambda:'Local / advanced' in ui.pump());ui.key(b'\x1b');self.chats(ui)
        ui.click('Off',exact=True);ui.until(lambda:'Terminal 0' in ui.pump());ui.key(b'CAM_AFTER_OV_OFF\r');ui.until(lambda:'CAM_AFTER_OV_OFF' in ui.pump());ui.close()

    def test_unknown_write_survives_ui_restart_and_missing_provider(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'unknown-live');self.configure('write-unknown')
        ui=UI(self);ui.click('unknown-live');ui.until(lambda:'TUI_READY_unknown-live' in ui.pump());self.chats(ui);ui.until(lambda:'OV chats loaded' in ui.pump())
        ui.click('New DM');ui.field('To (person or owner/agent)','bob');ui.field('Message','OV_UNKNOWN_WRITE_ONCE');ui.save();ui.until(lambda:'Outcome unknown' in ui.pump())
        key=json.loads((self.runtime/'teams-last-operation.json').read_text());ui.close()
        ui=UI(self);ui.click('unknown-live');ui.until(lambda:'TUI_READY_unknown-live' in ui.pump());self.chats(ui);ui.until(lambda:'OV chats loaded' in ui.pump())
        ui.click('Check write');ui.until(lambda:'Last write:' in ui.pump() and 'unknown' in ui.pump())
        state=json.loads(self.fixture_state.read_text());self.assertEqual(len(state['ops']),1);self.assertEqual(state['ops'][key['key']]['state'],'unknown');self.assertEqual(state['ops'][key['key']]['method'],'messages.send')
        self.assertEqual(json.loads((self.runtime/'teams-last-operation.json').read_text()),key)
        self.configure_provider(ui,[str(self.base/'uninstalled-provider')]);ui.until(lambda:'Cannot start OV provider' in ui.pump())
        self.agents(ui);ui.key(b'CAM_WITHOUT_PROVIDER\r');ui.until(lambda:'CAM_WITHOUT_PROVIDER' in ui.pump());ui.close()

    def test_provider_events_refresh_chat_without_injecting_agent_input(self):
        node=self.managed_node();self.start_daemon([node]);agent=self.create_agent(node,'events-live');self.configure();self.argv+=['--events-ms','250']
        routing.private_json(self.runtime/'teams-provider.json',{'enabled':True,'argv':self.argv})
        ui=UI(self);ui.click('events-live');ui.until(lambda:'TUI_READY_events-live' in ui.pump());self.chats(ui);ui.until(lambda:'lsu review' in ui.pump());ui.click('lsu review')
        ui.until(lambda:'fixture tick' in ui.pump());self.assertNotIn('fixture tick',self.operation(node,agent,'capture')['stdout'])
        self.agents(ui);ui.key(b'CAM_WITH_OV_EVENTS\r');ui.until(lambda:'CAM_WITH_OV_EVENTS' in ui.pump());ui.close()

    @unittest.skipUnless(STACK.is_file(),'disposable OV stack required')
    def test_real_provider_and_coordinator_with_two_nodes_and_service_outage(self):
        a,b=self.managed_node('a','b'),self.managed_node('b','a');self.start_daemon([a,b],stdio=True);agent=self.create_agent(b,'ov-real-live')
        log=open(self.base/'ov-stack.log','wb');self.logs.append(log)
        stack=subprocess.Popen([str(NODE),str(STACK),'--bind',b.node_id+':'+agent,'--dir',str(self.base/'ov-stack')],stdout=subprocess.PIPE,stderr=log,text=True);self.processes.append(stack)
        self.assertTrue(select.select([stack.stdout],[],[],35)[0]);info=json.loads(stack.stdout.readline());stack.stdout.close();routing.private_json(self.runtime/'teams-provider.json',info['tui_config'])
        database=Path(info['dir'])/'bridge.db'
        def rows(sql):
            with sqlite3.connect('file:'+str(database)+'?mode=ro',uri=True) as db:return db.execute(sql).fetchall()
        ui=UI(self);ui.click('ov-real-live');ui.until(lambda:'TUI_READY_ov-real-live' in ui.pump());baseline_latency=[self.terminal_latency(ui,'OV_HEALTHY_%d'%i) for i in range(3)]
        self.chats(ui);ui.until(lambda:'OV chats loaded' in ui.pump());y=next(y for y,line in enumerate(ui.screen.display) if 'direct' in line[:32]);ui.mouse(5,y);ui.until(lambda:'Please review the fence test' in ui.pump())
        # The owner can view an agent's conversation without consuming that
        # agent's inbox. Human read receipts must still advance normally.
        self.until(lambda:rows("select state from deliveries where mid='%s' and who='u:tester'"%info['seed']['direct_message'])==[(2,)])
        self.compose(ui,'OV_REAL_CHAT');self.assertEqual(rows("select count(*) from msgs where body='OV_REAL_CHAT'")[0][0],1)
        ui.pump(0.8)  # allow the automatic receipt request to finish
        agent_receipt=rows("select d.state from deliveries d join msgs m on m.id=d.mid where m.body='OV_REAL_CHAT' and d.who='ag:tester/lsu'")
        self.assertEqual(len(agent_receipt),1)
        self.assertLess(agent_receipt[0][0],2,'Owner UI consumed the agent notification')
        ui.until(lambda:'Send to agent' in ui.pump());ui.click('Send to agent');ui.field('OV message ID',info['seed']['direct_message']);ui.save();ui.until(lambda:'CAM operation accepted' in ui.pump())
        needle='[ov msg#'+info['seed']['direct_message']+']';before_count=self.operation(b,agent,'capture')['stdout'].count(needle);self.assertGreater(before_count,0)
        accepted=rows('select state,cam_msg_id,op from cam_deliveries');self.assertEqual(len(accepted),1);self.assertEqual(accepted[0][:2],('accepted',None))
        ui.click('Send to agent');ui.field('OV message ID',info['seed']['direct_message']);ui.save();ui.until(lambda:'no new CAM send' in ui.pump());self.assertEqual(len(rows('select id from cam_deliveries')),1);self.assertEqual(self.operation(b,agent,'capture')['stdout'].count(needle),before_count)
        paused=[info['pids'][k] for k in ('bridge','v1')]
        try:
            for pid in paused:os.kill(pid,signal.SIGSTOP)
            ui.click('Retry',exact=True);ui.until(lambda:any(s in ui.pump() for s in ('unavailable','timed out','timeout')),timeout=16)
            self.agents(ui);latency=[self.terminal_latency(ui,'OV_DOWN_TERMINAL_%d'%i) for i in range(3)];ui.resize(32,120);ui.key(b'\x1b[5~\x1b[6~\x1b[F')
            for source,target in ((a,b),(b,a)):
                self.until(lambda:any(c['ready'] and target.node_id in c['reachable'] for c in source.status()['clients']))
                message=self.echo(source=source.label,target=target.label,text='CAM_FORWARD_WHILE_OV_DOWN');source.publish(message);self.assertEqual(self.answer(source,message)['payload']['stdout'],'CAM_FORWARD_WHILE_OV_DOWN')
            extra=self.create_agent(a,'ov-down-new');self.operation(a,extra,'stop');self.operation(a,extra,'reboot',tool_launcher='none');self.until(lambda:'TUI_READY_ov-down-new' in self.operation(a,extra,'capture')['stdout'],timeout=20)
            self.assertIsNone(self.daemon.poll())
        finally:
            for pid in paused:os.kill(pid,signal.SIGCONT)
        self.chats(ui);ui.click('Retry',exact=True);ui.until(lambda:'OV chats loaded' in ui.pump(),timeout=15);ui.click('Off',exact=True);ui.until(lambda:'Terminal 0' in ui.pump());ui.close()
        print('\nTerminal round-trip seconds: healthy=',baseline_latency,'OV paused=',latency)
