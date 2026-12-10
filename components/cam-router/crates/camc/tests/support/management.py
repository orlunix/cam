"""Native management fixtures, driven inside manual_launcher's private namespace.

All tool programs here are deterministic stand-ins. The real tmux/worker/proxy
paths run unchanged; no production tool, SSH or LSF command is reachable.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

TOOL = r'''
import json,os,signal,sys
from pathlib import Path
if '--version' in sys.argv:print('Fixture 1.0');sys.exit(0)
home=Path(os.environ['HOME']);name=Path(sys.argv[0]).name
signal.signal(signal.SIGINT,lambda *_:None)
instructions=Path('CLAUDE.md' if name=='claude' else 'AGENTS.md')
with (home/'starts').open('a') as out:
 out.write(json.dumps({'pid':os.getpid(),'argv':sys.argv,'instructions':instructions.read_text() if instructions.is_file() else None})+'\n')
print('› READY' if name=='codex' else 'READY',flush=True)
for line in sys.stdin:
 text=line.strip()
 with (home/'commands').open('a') as out:out.write(json.dumps(text)+'\n')
 if text==('/quit' if name=='pi' else '/exit') and not (home/'ignore-exit').exists():sys.exit(0)
 print('INPUT:'+text,flush=True)
'''


def session_type(fixture):
    class Session(fixture.Session):
        def __init__(self,root,tool='claude',current=True):
            super().__init__(root,tool,current)
            for name in ('claude','codex','cursor','pi','helper'):
                config="[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^%sREADY'\nready_flags=['MULTILINE']\nstartup_wait=0.1\n"%('› ' if name=='codex' else '')
                if name=='codex':config+='[runtime]\nlocal_links=['+json.dumps('tmp/arg0='+str(root/'local-arg0'))+']\n'
                (root/('.cam/configs/'+name+'.toml')).write_text(config)
                path=root/'bin'/('cursor-agent' if name=='cursor' else name)
                path.write_text('#!'+sys.executable+'\n'+TOOL);path.chmod(0o700)
        def run(self,*args):
            result=subprocess.run([fixture.BINARY]+list(args),env=self.env(),capture_output=True,timeout=40)
            fixture.reap();return result
    return Session


def start(session,*extra,launcher='none'):
    session.checked('run','--tool',session.tool,'--path',str(session.home),
        '--tool-dir',str(session.home/'bin'),'--tool-env','HOME='+str(session.home),
        '--tool-env','PATH='+session.env()['PATH'],'--tool-launcher',launcher,
        '--tag','original','--no-default-api',*extra)
    agent=session.records()[-1]['id'];session.ids.append(agent);return agent


def ready(session,agent,fixture,generation=None):
    result=session.wait(agent,lambda record:record.get('phase')=='started' and
        (generation is None or record['launch_id']!=generation))
    fixture.until(lambda:len(session.starts())>0)
    return result


def prompt(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    text='Persona: preserve project instructions.\n多行 🦀'
    other='<!-- camc:other begin -->\nOther agent\n<!-- camc:other end -->\n'
    for tool in ('claude','codex','cursor','pi'):
        with Session(root/tool,tool) as session:
            target=session.home/('CLAUDE.md' if tool=='claude' else 'AGENTS.md')
            target.write_text('Project\n\n'+other)
            source=session.home/'persona.txt';source.write_text(text+'\n \t')
            agent=start(session,'--system-prompt','ignored inline','--system-file',str(source))
            first=ready(session,agent,fixture)
            assert first['task']['system_prompt']==text and first['task']['system_prompt_source']=='file:'+str(source)
            assert first['task']['system_prompt_file']==str(target)
            assert text in session.starts()[0]['instructions'] and text not in json.dumps(session.starts()[0]['argv'])
            assert b'System' in session.checked('status',agent).stdout
            target.write_text('Project\n\n'+other);source.unlink()
            retained=None
            if tool=='codex':
                retained=Path(first['runtime']['storage']['overlay']['path'])/'keep-across-reboot'
                retained.write_text('OWNED_HOME_STATE')
            session.checked('reboot',agent);second=ready(session,agent,fixture,first['launch_id'])
            if retained is not None:assert retained.read_text()=='OWNED_HOME_STATE'
            fixture.until(lambda:len(session.starts())==2)
            assert second['task']['system_prompt']==text and second['task']['system_prompt_source']=='inline'
            assert target.read_text().count('camc:'+agent+' begin')==1 and other in target.read_text()
            session.checked('stop',agent);session.empty(agent);panes=session.panes(agent)
            target.write_text('Project\n\n'+other)
            session.checked('launcher','--agent',agent)
            third=ready(session,agent,fixture,second['launch_id']);fixture.until(lambda:len(session.starts())==3)
            assert session.panes(agent)==panes and third['task']['system_prompt']==text
            assert text in target.read_text() and other in target.read_text()
    with Session(root/'unknown','helper') as session:
        agent=start(session,'--system-prompt',text);record=ready(session,agent,fixture)
        assert record['task']['system_prompt']==text and record['task']['system_prompt_file'] is None
        assert not (session.home/'AGENTS.md').exists()
    with Session(root/'missing') as session:
        agent=start(session,'--system-file',str(session.home/'missing'),'--system-prompt','must stay ignored')
        first=session.wait(agent,lambda record:record['status']=='dead');session.empty(agent)
        assert first['state']=='failed' and not session.starts() and first['task']['system_prompt']==''
        assert first['task']['system_prompt_source']=='file:'+str(session.home/'missing')
        session.checked('launcher','--agent',agent)
        retry=session.wait(agent,lambda record:record['launch_id']!=first['launch_id']
            and (record.get('runtime') or {}).get('manual_launcher')=='waiting')
        session.empty(agent)
        assert retry['status']=='alive' and retry['phase']=='initializing'
        pending=json.loads((session.home/('.cam/pids/'+agent+'.launch.json')).read_text())
        assert pending['options']['system_file']==str(session.home/'missing') and pending['options']['tool_launcher']=='manual'
        assert not session.starts() and not (session.home/'CLAUDE.md').exists()
        (session.home/'missing').write_text(text)
        session.checked('launcher','--agent',agent);ready(session,agent,fixture)
        assert text in (session.home/'CLAUDE.md').read_text()
    with Session(root/'empty') as session:
        (session.home/'empty').write_text('');target=session.home/'CLAUDE.md';target.write_text('Project\n')
        agent=start(session,'--system-file',str(session.home/'empty'),'--system-prompt','must stay ignored');record=ready(session,agent,fixture)
        assert record['task']['system_prompt']=='' and target.read_text()=='Project\n'
    with Session(root/'warning') as session:
        (session.home/'CLAUDE.md').mkdir()
        agent=start(session,'--system-prompt',text);record=ready(session,agent,fixture)
        assert record['task']['system_prompt']==text and record['task']['system_prompt_file']==''


def exit_tools(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    for tool in ('claude','codex','cursor','pi','helper'):
        with Session(root/tool,tool) as session:
            agent=start(session);record=ready(session,agent,fixture)
            session.tmux(agent,'split-window','-d','-t',record['tmux_session']+':0.0','/bin/sh')
            panes=session.panes(agent)
            output=session.checked('exit',agent)
            assert b'exited cleanly' in output.stdout,(output.stdout,output.stderr)
            session.empty(agent);after=session.record(agent)
            assert after['status']=='dead' and after['state']=='stopped' and after['exit_reason']=='Exited cleanly'
            assert session.panes(agent)==panes and all(not fixture.live(row['pid']) for row in session.starts())
            assert ('/quit' if tool=='pi' else '/exit') in [json.loads(line) for line in (session.home/'commands').read_text().splitlines()]
    with Session(root/'forced') as session:
        (session.home/'ignore-exit').touch();agent=start(session);record=ready(session,agent,fixture)
        session.tmux(agent,'split-window','-d','-t',record['tmux_session']+':0.0','/bin/sh');panes=session.panes(agent).splitlines()
        output=session.checked('exit',agent);session.empty(agent)
        assert b'did not exit cleanly' in output.stdout
        assert session.record(agent)['state']=='stopped' and session.panes(agent).splitlines()[1:]==panes[1:]
        assert not fixture.live(session.starts()[0]['pid'])
    with Session(root/'pending') as session:
        agent=session.start();output=session.checked('exit',agent);session.empty(agent)
        assert b'Stopped agent' in output.stdout and not session.starts()
        assert session.record(agent)['state']=='stopped' and not (session.home/('.cam/pids/'+agent+'.launch.json')).exists()


def update(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    for remote in (False,True):
        fixture.site('battach' if remote else 'self')
        with Session(root/str(remote),current=not remote) as session:
            agent=start(session,launcher='auto' if remote else 'none');record=ready(session,agent,fixture)
            if remote:assert 'launcher' in record['runtime']
            output=session.checked('update',agent,'--name','','--auto-confirm','true',
                '--tag','new','--tag','new','--untag','original')
            after=session.record(agent)
            assert after['task']['name']=='' and after['task']['tags']==['new']
            assert after['task']['auto_confirm']==(not remote)
            assert after['launch_id']==record['launch_id'] and len(session.starts())==1 and fixture.live(session.starts()[0]['pid'])
            assert (b'remains disabled' in output.stdout)==remote
            result=session.run('update',agent);assert result.returncode==1 and b'Nothing to update' in result.stderr
            session.checked('send',agent,'--text','STILL_RUNNING')
            fixture.until(lambda:b'INPUT:STILL_RUNNING' in session.run('capture',agent).stdout)
            records=session.records();records.append({'id':'legacy001','name':'old','tool':'pi','extra':{'preserve':[1,2]}})
            (session.home/'.cam/agents.json').write_text(json.dumps(records))
            session.checked('update','legacy001','--name','legacy renamed','--tag','legacy')
            legacy=session.record('legacy001');assert legacy['task']['name']=='legacy renamed' and legacy['extra']=={'preserve':[1,2]}


def api(root,fixture):
    import managed_api as managed
    managed.BINARY,managed.SOURCE=fixture.BINARY,fixture.SOURCE
    managed.transport.BINARY,managed.transport.SOURCE=fixture.BINARY,fixture.SOURCE
    fixture.site('self')
    with managed.transport.Upstream() as upstream:
        for tool in ('claude','codex'):
            with managed.Session(root/tool,upstream) as session:
                agent=session.start(tool,'--api','glm52');record=session.wait(agent,lambda row:row.get('phase')=='started')
                output=session.checked('exit',agent);assert b'exited cleanly' in output.stdout
                session.no_proxy();after=session.record(agent)
                assert after['state']=='stopped' and after['exit_reason']=='Exited cleanly'
                fixture.until(lambda:not fixture.live(record['runtime']['worker_identity']['pid']))
                subprocess.run([record['tmux_bin'],'-S',record['tmux_socket'],'has-session','-t',record['tmux_session']],check=True)
                session.secrets_absent(managed.DUMMY)
            fixture.reap()


def operation(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'operation') as session:
        agent=start(session);record=ready(session,agent,fixture)
        with subprocess.Popen(['/bin/sleep','90'],env=session.env()) as unrelated:
            try:
                fields=Path('/proc/%s/stat'%unrelated.pid).read_text().rsplit(')',1)[1].split()
                identity={'pid':unrelated.pid,'start_ticks':int(fields[19])}
                path=session.home/'.cam/agents.json'
                for intent in ({'generation':'stale','owner':identity,'expires':int(time.time())+60},
                    {'generation':record['launch_id'],'owner':identity,'expires':0},
                    {'generation':record['launch_id'],'owner':{'pid':unrelated.pid,'start_ticks':0},'expires':int(time.time())+60}):
                    records=session.records();records[0]['runtime']['operation']=dict(token='orphan',action='exit',**intent)
                    path.write_text(json.dumps(records))
                    fixture.until(lambda:'operation' not in session.record(agent)['runtime'])
                    assert unrelated.poll() is None and fixture.live(session.starts()[0]['pid'])
                records=session.records();records[0]['runtime']['tool_identity']=identity;path.write_text(json.dumps(records))
                session.checked('exit',agent);session.empty(agent)
                assert unrelated.poll() is None and session.record(agent)['state']=='stopped'
            finally:
                unrelated.terminate();unrelated.wait(timeout=5)



def unix_launch_inputs(root,fixture):
    import shutil
    import socket
    fixture.site('self')
    Session=session_type(fixture)
    def reference_run(args,env):
        binary=os.environ.get('CAMC_REFERENCE_BIN')
        command=[binary] if binary else [sys.executable,'-B','-c',
            'import sys;sys.path.insert(0,sys.argv.pop(1));from camc_pkg import cli;cli.main()',fixture.SOURCE]
        return subprocess.run(command+list(args),env=env,capture_output=True,timeout=30)
    with Session(root/'inspection') as session:
        work=session.home/os.fsdecode(b'workspace-\xff');work.mkdir()
        name=os.fsdecode(b'Agent-\xfe')
        opaque_tool=os.fsdecode(b'custom-\xfd')
        registry=session.home/'.cam/agents.json'
        record={'id':'raw00001','hostname':socket.gethostname(),'status':'dead','state':'stopped',
                'phase':None,'tmux_session':'private-inspection-only','context_path':str(work),
                'task':{'name':name,'tool':'others','requested_tool':opaque_tool}}
        registry.write_text(json.dumps([record]))
        for selector in (name,record['id']):
            args=['launcher','inspect','--agent',selector,'--json']
            source=reference_run(args,session.env())
            assert source.returncode==0,source.stderr
            native=session.checked(*args)
            left,right=json.loads(native.stdout),json.loads(source.stdout)
            for key in ('agent','name','tool','path'):
                assert left[key]==right[key],(key,left[key],right[key])
            source=reference_run(['launcher','inspect','--agent',selector],session.env())
            native=session.checked('launcher','inspect','--agent',selector)
            assert source.returncode==0 and native.stdout.splitlines()[:3]==source.stdout.splitlines()[:3],(native.stdout,source.stdout,source.stderr)
        assert json.loads(registry.read_text())==[record]
    for tool in ('claude','codex'):
        with Session(root/tool,tool) as session:
            caller=session.home/'caller';caller.mkdir()
            work=session.home/os.fsdecode(b'workspace-\xff');work.mkdir()
            filename=os.fsdecode(b'persona-\xfe.md')
            source=caller/filename;source.write_bytes(b'CALLER_SOURCE\r\nline\r\n')
            (work/filename).write_text('WRONG_WORKSPACE_SOURCE')
            target=work/('CLAUDE.md' if tool=='claude' else 'AGENTS.md')
            target.write_text('Project\n')
            name=os.fsdecode(b'Agent-\xfd')+'-'+tool
            previous=os.getcwd()
            try:
                os.chdir(caller)
                agent=start(session,'--path',str(work),'--name',name,'--system-file',filename,'--system-prompt','must stay ignored')
            finally:
                os.chdir(previous)
            first=ready(session,agent,fixture)
            assert first['task']['system_prompt']=='CALLER_SOURCE\nline'
            assert first['task']['system_prompt_source']=='file:'+str(source)
            assert first['task']['system_prompt_file']==str(target)
            assert 'CALLER_SOURCE\nline' in session.starts()[0]['instructions']
            assert 'WRONG_WORKSPACE_SOURCE' not in target.read_text()
            inspected=json.loads(session.checked('launcher','inspect','--agent',name,'--json').stdout)
            assert inspected['agent']==agent and inspected['name']==name and inspected['path']==str(work)
            # Restarts use stored text, independent of the original input file.
            source.unlink();target.write_text('Project\n')
            session.checked('reboot',agent)
            second=ready(session,agent,fixture,first['launch_id'])
            fixture.until(lambda:len(session.starts())==2)
            assert second['task']['system_prompt_source']=='inline'
            assert second['task']['system_prompt']=='CALLER_SOURCE\nline'
            session.checked('stop',agent);session.empty(agent);panes=session.panes(agent)
            target.write_text('Project\n')
            session.checked('launcher','--agent',name)
            third=ready(session,agent,fixture,second['launch_id'])
            fixture.until(lambda:len(session.starts())==3)
            assert session.panes(agent)==panes and third['task']['system_prompt']=='CALLER_SOURCE\nline'
    with Session(root/'retry') as session:
        missing=session.home/os.fsdecode(b'missing-\xff')
        name=os.fsdecode(b'Retry-\xfe')
        agent=start(session,'--name',name,'--system-file',str(missing),'--system-prompt','must stay ignored')
        first=session.wait(agent,lambda record:record['status']=='dead')
        session.empty(agent)
        assert not session.starts() and first['task']['system_prompt_source']=='file:'+str(missing)
        session.checked('launcher','--agent',name)
        session.wait(agent,lambda record:record['launch_id']!=first['launch_id'] and
                     (record.get('runtime') or {}).get('manual_launcher')=='waiting')
        session.empty(agent)
        pending=json.loads((session.home/('.cam/pids/'+agent+'.launch.json')).read_text())
        assert pending['options']['system_file']==str(missing)
        missing.write_text('RECOVERED_INPUT')
        session.checked('launcher','--agent',name)
        result=ready(session,agent,fixture)
        assert result['task']['system_prompt']=='RECOVERED_INPUT'
    with Session(root/'literal') as session:
        caller=session.home/'caller';caller.mkdir()
        literal=caller/'@cwd';literal.mkdir()
        shutil.copy2(session.home/'bin/claude',literal/'claude')
        previous=os.getcwd()
        try:
            os.chdir(caller)
            agent=start(session,'--path','@cwd','--tool-dir',str(literal))
        finally:
            os.chdir(previous)
        first=ready(session,agent,fixture)
        assert first['context_path']==str(literal)
        assert session.starts()[0]['argv'][0]==str(literal/'claude')
    with Session(root/'literal-file') as session:
        caller=session.home/'caller';caller.mkdir()
        (caller/'@cwd').write_text('LITERAL_FILENAME')
        previous=os.getcwd()
        try:
            os.chdir(caller)
            agent=start(session,'--system-file','@cwd')
        finally:
            os.chdir(previous)
        first=ready(session,agent,fixture)
        assert first['task']['system_prompt']=='LITERAL_FILENAME'

    with Session(root/'explicit-launcher') as session:
        prefix=session.home/'bin/@launcher_default'
        prefix.write_text('#!/bin/sh\nprintf used > "$HOME/launcher-marker"\nexec /bin/sh -c "$1"\n')
        prefix.chmod(0o700)
        agent=start(session,launcher='@launcher_default')
        ready(session,agent,fixture)
        assert (session.home/'launcher-marker').read_text()=='used'
    with Session(root/'empty-launcher') as session:
        args=['run','--tool','claude','--path',str(session.home),'--tool-launcher','','--no-default-api']
        source=reference_run(args,session.env())
        native=session.run(*args)
        assert source.returncode==native.returncode==1,(source,native)
        assert not session.records() and not session.starts()


def cleanup_failure(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'cleanup','codex') as session:
        agent=start(session);record=ready(session,agent,fixture)
        home=Path(record['runtime']['storage']['overlay']['path'])
        donor=session.home/'held-file';donor.write_text('KEEP')
        busy=home/'busy-file';busy.write_text('owned')
        subprocess.run(['/bin/mount','--bind',str(donor),str(busy)],check=True)
        try:
            result=session.checked('kill',agent)
            assert b'runtime home cleanup deferred' in result.stderr,result.stderr
            assert session.record(agent)['status']=='dead' and session.record(agent)['state']=='killed'
            fixture.until(lambda:all(not fixture.live(row['pid']) for row in session.starts()))
            fixture.until(lambda:(fixture.reap() or not fixture.private_processes(session.home.parent)))
            assert donor.read_text()=='KEEP'
        finally:
            subprocess.run(['/bin/umount',str(busy)],check=True)
        assert (home/'.camc-runtime-home.json').is_file()
        # The same agent can be rebooted after the failed best-effort removal.
        session.checked('reboot',agent)
        ready(session,agent,fixture,record['launch_id'])
        session.checked('kill',agent)


def reboot_home(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'reboot-home','codex') as session:
        agent=start(session);first=ready(session,agent,fixture)
        home=Path(first['runtime']['storage']['overlay']['path'])
        state=home/'keep-runtime-state';state.write_text('PRESERVE_WITHOUT_RESUMING')
        session.checked('reboot',agent);second=ready(session,agent,fixture,first['launch_id'])
        fixture.until(lambda:len(session.starts())==2)
        assert second['id']==agent and state.read_text()=='PRESERVE_WITHOUT_RESUMING'
        assert '--resume' not in session.starts()[1]['argv'] and 'resume' not in session.starts()[1]['argv']


def run(root,mode,fixture):
    methods={'management-prompt':prompt,'management-exit':exit_tools,'management-update':update,
        'management-api':api,'management-operation':operation,'management-unix-launch':unix_launch_inputs,'management-cleanup':cleanup_failure,'management-reboot-home':reboot_home}
    methods[mode](root,fixture)
