"""Archive CLI interoperability under the existing private mount/user harness."""
import ast
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import types

import management

TOOL=r'''
import datetime,json,os,signal,sys,threading,time,uuid
from pathlib import Path
if '--version' in sys.argv:print('Fixture 1.0');sys.exit(0)
home=Path(os.environ['HOME']);name=Path(sys.argv[0]).name;handles=[]
signal.signal(signal.SIGINT,lambda *_:None)
mode=(home/'mode').read_text() if (home/'mode').exists() else ''
sid=str(uuid.uuid4())
if name=='claude':
 for index,arg in enumerate(sys.argv):
  if arg in ('--session-id','--resume') and index+1<len(sys.argv):sid=sys.argv[index+1]
def history():
 global handles
 if mode=='delayed':time.sleep(6)
 now=datetime.datetime.now(datetime.timezone.utc).isoformat()
 if name=='codex':
  root=Path(os.environ.get('CODEX_HOME',str(home/'.codex')))/'sessions/2026/10/30';root.mkdir(parents=True,exist_ok=True)
  for n in range(2 if mode=='ambiguous' else 1):
   path=root/('rollout-fixture-%s-%s.jsonl'%(n,sid));stream=path.open('w+')
   stream.write(json.dumps({'type':'session_meta','timestamp':now,'payload':{'session_id':sid,'id':sid,'cwd':os.getcwd(),'timestamp':now}})+'\n');stream.flush();handles.append(stream)
  return
 config=Path(os.environ.get('CLAUDE_CONFIG_DIR',str(home/'.claude')))
 encoded='-'+os.getcwd().strip('/').replace('/','-').replace('.','-').replace('_','-')
 root=config/'projects'/encoded;root.mkdir(parents=True,exist_ok=True)
 stream=(root/(sid+'.jsonl')).open('w+')
 for turn in range(15):
  for item in [
   {'type':'user','timestamp':now,'message':{'role':'user','content':'Prompt %s 你好'%turn}},
   {'type':'assistant','timestamp':now,'message':{'content':[{'type':'tool_use','id':'tool-%s'%turn,'name':'Edit','input':{'file_path':'file.rs'}},{'type':'text','text':'Narrative %s\n\nFinal paragraph'%turn}]}},
   {'type':'user','message':{'role':'user','content':[{'type':'tool_result','tool_use_id':'tool-%s'%turn,'is_error':False,'content':'error is just a word in successful output'}]}}
  ]:stream.write(json.dumps(item)+'\n')
 stream.flush();handles.append(stream)
 child=root/sid/'subagents';child.mkdir(parents=True,exist_ok=True);(child/'子会话.jsonl').write_text('fixture child')
if mode=='delayed':threading.Thread(target=history,daemon=True).start()
else:history()
with (home/'starts').open('a') as out:out.write(json.dumps({'pid':os.getpid(),'argv':sys.argv,'sid':sid})+'\n')
print('› READY' if name=='codex' else 'READY',flush=True)
for line in sys.stdin:
 if line.strip() in ('/exit','/quit'):sys.exit(0)
 print('INPUT:'+line.strip(),flush=True)
'''


def session_type(fixture):
    Parent=management.session_type(fixture)
    class Session(Parent):
        def __init__(self,root,tool='claude',current=True):
            super().__init__(root,tool,current)
            for name in ('claude','codex'):
                path=root/'bin'/name;path.write_text('#!'+sys.executable+'\n'+TOOL);path.chmod(0o700)
        def wait(self,agent,predicate):
            try:return fixture.until(lambda:record if predicate(record:=self.record(agent)) else None,45)
            except AssertionError as error:raise AssertionError((self.record(agent),self.run('capture',agent).stdout)) from error
    return Session


def ready(session,agent,fixture):
    record=management.ready(session,agent,fixture)
    if session.tool=='codex':record=session.wait(agent,lambda row:row.get('session_binding')=='bound')
    return record


def members(path):
    with tarfile.open(path,'r:gz') as archive:
        result={item.name:archive.extractfile(item).read() for item in archive.getmembers() if item.isfile()}
    manifest=json.loads(result['MANIFEST.json'])
    for item in manifest['files']:
        data=result[item['path']];assert len(data)==item['size'] and hashlib.sha256(data).hexdigest()==item['sha256']
    return result


def source_scope(session,fixture):
    source=Path(fixture.SOURCE)/'camc_pkg/cli.py';tree=ast.parse(source.read_text())
    names={'cmd_archive','_jsonl_summary','_project_dirs_for_workdir','_parse_iso_timestamp','_codex_rollout_metadata',
        '_read_archive_member','_load_archive_meta','_trunc','cmd_archive_show','cmd_archive_list','cmd_archive_summary',
        '_json_dump','_fmt_dur_iso','_archives_dir','_list_archive_files','_resolve_archive'}
    nodes=[node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in names]
    sys.path.insert(0,fixture.SOURCE)
    from camc_pkg.storage import AgentStore,EventStore
    store=AgentStore(str(session.home/'.cam/agents.json'))
    record=store.get(session.ids[-1]);output=session.home/'legacy-archives'
    def tf(record,key,default=None):
        task=record.get('task');return task.get(key,default) if isinstance(task,dict) else record.get(key,default)
    def sf(record,key,default=None):return record.get(key,record.get({'tmux_session':'session','context_path':'path'}.get(key,''),default))
    def capture(*args,**kwargs):return session.checked('capture',record['id'],'--lines','10000').stdout.decode()
    import re
    scope={'os':os,'sys':sys,'json':json,'re':re,'time':time,'_sock':socket,'__version__':'legacy-fixture',
        'CAM_DIR':str(session.home/'.cam'),'LOGS_DIR':str(session.home/'.cam/logs'),'_ARCHIVES_DIR':str(output),
        '_tf':tf,'_sf':sf,'AgentStore':lambda:store,'EventStore':lambda:EventStore(str(session.home/'.cam/events.jsonl')),
        '_now_iso':lambda:'2026-10-30T10:00:00Z','tmux_session_exists':lambda session:True,'capture_tmux':capture,
        '_find_claude_pid':lambda session:None,'_find_session_id':lambda *args,**kwargs:record.get('session_id'),
        '_CODEX_ROLLOUT_RE':re.compile(r'^rollout-.+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$'),
        'log':types.SimpleNamespace(info=lambda *args:None,warning=lambda *args:None),
        '_fmt_size':lambda size:str(size),'print_table':lambda *args,**kwargs:None}
    for name in ('print_info','print_warning','print_success','print_error'):scope[name]=lambda message:None
    exec(compile(ast.Module(body=nodes,type_ignores=[]),str(source),'exec'),scope)
    # The reference helper is intentionally bound to this fixture's HOME only.
    scope['_project_dirs_for_workdir']=lambda workdir:[str(path) for path in projects(session,record)]
    return scope,output


def projects(session,record):
    work=str(session.home).strip('/');names=[]
    for encoded in (work.replace('/','-').replace('.','-').replace('_','-'),work.replace('/','-').replace('.','-'),work.replace('/','-')):
        if '-'+encoded not in names:names.append('-'+encoded)
    runtime=record.get('runtime') or {};storage=runtime.get('storage') or {};homes=[]
    if (storage.get('overlay') or {}).get('path'):homes.append(Path(storage['overlay']['path']))
    if storage.get('shared_home'):homes.append(Path(storage['shared_home']))
    homes.append(session.home/'.claude')
    return [home/'projects'/name for home in homes for name in names]


def roundtrip(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    for tool in ('claude','codex'):
        with Session(root/tool,tool) as session:
            agent=management.start(session);record=ready(session,agent,fixture)
            output=session.checked('archive',agent);assert b'Archived agent' in output.stdout
            paths=list((session.home/'.cam/archives').glob('*.tar.gz'));assert len(paths)==1
            path=paths[0];content=members(path)
            assert ('claude/session.jsonl' if tool=='claude' else 'codex/session.jsonl') in content
            scope,directory=source_scope(session,fixture)
            assert scope['_read_archive_member'](str(path),'agent.json')==content['agent.json']
            legacy_manifest,legacy_summary=scope['_load_archive_meta'](str(path));assert legacy_manifest['schema']=='camc-archive/1'
            advertised=session.checked('version').stdout.decode().splitlines()[0].split()[1][1:]
            assert legacy_manifest['camc_version']==advertised, (legacy_manifest['camc_version'],advertised)
            if tool=='claude':
                assert legacy_summary['totals']['prompts']==15 and 'claude/session-dir/subagents/子会话.jsonl' in content
                captured=io.StringIO();scope['_resolve_archive']=lambda ref:str(path)
                with contextlib.redirect_stdout(captured):scope['cmd_archive_show'](types.SimpleNamespace(ref='fixture',json=False))
                assert session.checked('archive','show',str(path)).stdout.decode()==captured.getvalue()
                all_turns=json.loads(session.checked('archive','summary',str(path),'--json','--limit','0').stdout)
                assert len(all_turns['turns'])==15
                assert len(json.loads(session.checked('archive','summary',str(path),'--json').stdout)['turns'])==10
                assert len(json.loads(session.checked('archive','summary',str(path),'--search','Prompt 1','--tool',' Edit, Bash ','--json','--limit','0').stdout)['turns'])==6
            with contextlib.redirect_stdout(io.StringIO()):scope['cmd_archive'](types.SimpleNamespace(id=agent,output=str(directory),session_id=None))
            legacy=next(directory.glob('*.tar.gz'));legacy_members=members(legacy)
            info=session.checked('archive','info',str(legacy)).stdout.decode();assert 'legacy-fixture' in info and agent in info
            if tool=='claude':
                assert json.loads(session.checked('archive','summary',str(legacy),'--json','--limit','0').stdout)['turns']==legacy_summary['turns']
            else:assert session.run('archive','summary',str(legacy),'--json').returncode==1
            assert legacy_members['codex/session.jsonl' if tool=='codex' else 'claude/session.jsonl']==content['codex/session.jsonl' if tool=='codex' else 'claude/session.jsonl']


def sessions(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'delayed','codex') as session:
        (session.home/'mode').write_text('delayed');began=time.monotonic();agent=management.start(session)
        management.ready(session,agent,fixture)
        record=session.wait(agent,lambda row:row.get('session_binding')=='bound')
        assert time.monotonic()-began>=5 and Path(record['session_path']).is_file()
        first=record['session_id'];session.checked('reboot',agent)
        second=session.wait(agent,lambda row:row.get('session_binding')=='bound' and row['session_id']!=first)
        assert second['launch_id']!=record['launch_id']
        # A delayed internal binder cannot bind a replaced launch observation.
        result=session.run('_bind_codex_session',agent,record['tmux_session'],record['context_path'],'2000-01-01T00:00:00Z')
        assert result.returncode==1 and session.record(agent)['session_id']==second['session_id']
    with Session(root/'ambiguous','codex') as session:
        (session.home/'mode').write_text('ambiguous');agent=management.start(session);management.ready(session,agent,fixture)
        record=session.wait(agent,lambda row:row.get('session_binding')=='unavailable')
        assert not record.get('session_id') and fixture.live(session.starts()[0]['pid'])
        session.checked('archive',agent)
        assert 'codex/session.jsonl' not in members(next((session.home/'.cam/archives').glob('*.tar.gz')))
    with Session(root/'corrupt','codex') as session:
        (session.home/'mode').write_text('delayed');agent=management.start(session);management.ready(session,agent,fixture)
        state=session.home/'.cam/agents.json';before=state.read_bytes()
        try:
            state.write_text('{broken');time.sleep(1.5)
            assert fixture.live(session.starts()[0]['pid'])
        finally:state.write_bytes(before)
        session.wait(agent,lambda row:row.get('session_binding')=='bound')
        session.checked('send',agent,'--text','STILL_ALIVE');fixture.until(lambda:b'INPUT:STILL_ALIVE' in session.run('capture',agent).stdout)


def remove(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    for archive in (False,True):
        with Session(root/str(archive),'codex') as session:
            target=session.home/'AGENTS.md';target.write_text('Project\n\n<!-- camc:other begin -->\nKeep other\n<!-- camc:other end -->\n')
            agent=management.start(session,'--system-prompt','Remove only this persona');record=ready(session,agent,fixture)
            overlay=Path(record['runtime']['storage']['overlay']['path']);assert overlay.is_dir()
            result=session.checked('rm',agent,*(['--archive'] if archive else ['--kill']));session.ids.remove(agent)
            assert b'Removed agent' in result.stdout and not session.records() and not overlay.exists()
            assert 'Remove only this persona' not in target.read_text() and 'Keep other' in target.read_text()
            assert not Path(record['tmux_socket']).exists()
            archives=list((session.home/'.cam/archives').glob('*.tar.gz'))
            assert len(archives)==int(archive)
            if archive:assert 'codex/session.jsonl' in members(archives[0])
    import managed_api as managed
    managed.BINARY,managed.SOURCE=fixture.BINARY,fixture.SOURCE
    managed.transport.BINARY,managed.transport.SOURCE=fixture.BINARY,fixture.SOURCE
    with managed.transport.Upstream() as upstream:
        with managed.Session(root/'api',upstream) as session:
            agent=session.start('claude','--api','glm52');session.wait(agent,lambda row:row.get('phase')=='started')
            session.checked('rm',agent);session.known.pop(agent,None);session.no_proxy();session.secrets_absent(managed.DUMMY)
    with Session(root/'pending') as session:
        agent=session.start();request=session.home/('.cam/pids/'+agent+'.launch.json');assert request.exists()
        session.checked('rm',agent);session.ids.remove(agent)
        assert not request.exists() and not session.records() and not session.starts()


def failures(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'archive-fails') as session:
        agent=management.start(session);ready(session,agent,fixture)
        (session.home/'.cam/archives').write_text('sentinel')
        output=session.checked('rm',agent,'--archive');session.ids.remove(agent)
        assert b'Archive step failed' in output.stdout and not session.records()
        assert (session.home/'.cam/archives').read_text()=='sentinel'
    with Session(root/'kill-fails','codex') as session:
        agent=management.start(session);record=ready(session,agent,fixture)
        binary=session.home/'bin/tmux';original=binary.read_text()
        binary.write_text('#!'+sys.executable+'\nimport os,sys\nif "kill-session" in sys.argv:sys.exit(1)\nos.execv('+repr(str(fixture.SITE/'host-tmux'))+',["tmux"]+sys.argv[1:])\n')
        result=session.run('rm',agent,'--archive')
        assert result.returncode==1 and len(session.records())==1 and fixture.live(session.starts()[0]['pid'])
        assert Path(record['runtime']['storage']['overlay']['path']).exists()
        assert list((session.home/'.cam/archives').glob('*.tar.gz'))
        binary.write_text(original)


def legacy(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'legacy') as session:
        assert session.checked('archive','list','--json').stdout==('No archives in '+str(session.home/'.cam/archives')+'\n').encode()
        assert session.run('archive','info','missing').returncode==1
        record={'id':'legacy001','task':{'name':'Legacy 你好','tool':'pi'},'status':'dead','state':'stopped','extension':{'keep':[1,2]}}
        (session.home/'.cam/agents.json').write_text(json.dumps([record]))
        session.checked('archive','legacy001');path=next((session.home/'.cam/archives').glob('*.tar.gz'));content=members(path)
        assert json.loads(content['agent.json'])['extension']=={'keep':[1,2]}
        assert len(session.records())==1
        assert session.run('archive','show',str(path)).returncode==1
        assert session.run('archive','summary',str(path),'--json').returncode==1
        assert session.run('archive','legacy001','--session-id','../escape').returncode==1
        (session.home/'.cam/archives/corrupt.tar.gz').write_bytes(b'not gzip')
        rows=json.loads(session.checked('archive','list','--json').stdout);assert len(rows)==1
        session.checked('rm','legacy001');assert not session.records()


def run(root,mode,fixture):
    {'archive-roundtrip':roundtrip,'archive-sessions':sessions,'archive-remove':remove,
        'archive-failures':failures,'archive-legacy':legacy}[mode](root,fixture)
