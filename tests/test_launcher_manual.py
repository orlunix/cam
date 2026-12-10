"""Automatic pane-0 recovery; real tmux uses simulated tools/LSF, no farm/API."""
import argparse
import json
import os
import shutil
import shlex
import subprocess
import sys
import time
from pathlib import Path
import pytest
from camc_pkg import cli, transport
from camc_pkg.tool_launcher import default_tool_launcher
from test_launch_worker import queued, candidate


def restore():
    return argparse.Namespace(launcher_action=None,agent='1234abcd')


@pytest.fixture
def waiting(queued,monkeypatch):
    store,calls,args=queued
    args.tool_launcher='manual';cli.cmd_run(args)
    monkeypatch.setattr(cli,'_msg_sender_identity',lambda **_kw:None)
    monkeypatch.setattr(cli,'tmux_session_exists',lambda _s:True)
    monkeypatch.setattr(cli,'_run',lambda *_a,**_kw:(0,'bash'))
    monkeypatch.setattr(cli,'_launcher_empty_shell',lambda *_a:True)
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:True)
    monkeypatch.setattr(cli,'tmux_send_key',lambda *_a:True)
    monkeypatch.setattr(cli,'default_tool_launcher',lambda:'auto')
    return store,calls,args


def test_launcher_uses_real_pane_identity_instead_of_inherited_agent(waiting,monkeypatch):
    store,_,_=waiting
    def identity(tmux_only=False):
        return {'sender_id':'1234abcd' if tmux_only else 'inherited-parent'}
    monkeypatch.setattr(cli,'_msg_sender_identity',identity)
    monkeypatch.setattr(cli,'_run',lambda *_a,**_kw:(0,'0.0'))
    inferred=cli._launcher_agent(argparse.Namespace(agent=None))
    assert inferred['id']=='1234abcd'
    assert cli._launcher_in_pane_zero(store.get('1234abcd'))


def test_launcher_does_not_treat_remote_tool_identity_as_pane_identity(waiting,monkeypatch):
    store,_,_=waiting
    monkeypatch.setattr(cli,'_msg_sender_identity',lambda tmux_only=False:
                        None if tmux_only else {'sender_id':'1234abcd'})
    assert not cli._launcher_in_pane_zero(store.get('1234abcd'))
    with pytest.raises(ValueError,match='Run inside an agent pane'):
        cli._launcher_agent(argparse.Namespace(agent=None))


@pytest.mark.parametrize('failed',[False,True])
def test_restore_uses_environment_default_once_and_keeps_settings(waiting,failed):
    store,calls,args=waiting;old=store.get('1234abcd')
    if failed:
        cli._remove_launch_request('1234abcd')
        store.update('1234abcd',status='dead',state='failed',phase=None,exit_reason='old failure')
    cli.cmd_launcher(restore())
    values=cli._read_launch_request('1234abcd');a=store.get('1234abcd')
    assert values['tool_launcher'] is None and '_launcher_selection' not in values
    assert values['tool']=='claude' and values['path']==args.path and values['tool_env']==args.tool_env
    assert a['runtime']['custom_launch']['tool_launcher'] is None and a['runtime']['launcher_mode']=='auto'
    assert len(calls)==1 and a['tmux_session']==old['tmux_session']
    if failed:assert a['launch_id']!=old['launch_id'] and values['prompt']=='' and values['_reboot']
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())


@pytest.mark.parametrize('blocker',['busy','worker','request','missing-env','foreign-node'])
def test_restore_fails_closed_without_mutation(waiting,monkeypatch,blocker):
    store,_,_=waiting;cli._remove_launch_request('1234abcd')
    store.update('1234abcd',status='dead',state='failed',phase=None)
    if blocker=='busy':monkeypatch.setattr(cli,'_launcher_empty_shell',lambda *_a:False)
    if blocker=='worker':monkeypatch.setattr(cli,'_launch_worker_alive',lambda *_a:True)
    if blocker=='request':cli._write_launch_request('1234abcd',{'_launch_id':'stale'})
    if blocker=='foreign-node':store.update('1234abcd',hostname='another-node')
    if blocker=='missing-env':
        a=store.get('1234abcd');a['runtime']['custom_launch']['tool_env_keys']=['MISSING'];store.update('1234abcd',runtime=a['runtime'])
    before=Path(store._path).read_bytes()
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())
    assert Path(store._path).read_bytes()==before


def test_dispatch_failure_allows_bare_launcher_retry(waiting,monkeypatch):
    store,_,_=waiting
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:False)
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())
    assert cli._manual_launcher_waiting(store.get('1234abcd'))
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:True)
    cli.cmd_launcher(restore())
    assert cli._read_launch_request('1234abcd')['tool_launcher'] is None
    assert store.get('1234abcd')['runtime']['launcher_mode']=='auto'


@pytest.mark.parametrize('saved,default,expected',[
    ('none','auto','none'),('auto','none','auto'),('/custom/launcher','none','/custom/launcher'),
    (None,'none','none'),(None,'auto','auto'),('manual','none','none')])
def test_recovery_keeps_saved_launcher_or_uses_environment_default(waiting,monkeypatch,saved,default,expected):
    store,_,_=waiting;cli._remove_launch_request('1234abcd')
    a=store.get('1234abcd');a['runtime']['custom_launch']['tool_launcher']=saved
    a.update(status='dead',state='stopped',phase=None);store.save(a)
    monkeypatch.setattr(cli,'default_tool_launcher',lambda:default)
    cli.cmd_launcher(restore())
    requested=None if saved in (None,'manual') else saved
    assert cli._read_launch_request('1234abcd')['tool_launcher']==requested
    runtime=store.get('1234abcd')['runtime']
    assert runtime['custom_launch']['tool_launcher']==requested
    assert runtime['launcher_mode']==('custom' if expected.startswith('/') else expected)


def test_non_nv_manual_wait_and_dispatch_retry_stay_local(waiting,monkeypatch):
    store,_,_=waiting;monkeypatch.setattr(cli,'default_tool_launcher',lambda:'none')
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:False)
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())
    assert cli._manual_launcher_waiting(store.get('1234abcd'))
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:True)
    cli.cmd_launcher(restore())
    assert cli._read_launch_request('1234abcd')['tool_launcher'] is None
    assert store.get('1234abcd')['runtime']['launcher_mode']=='none'


def test_recovery_of_old_implicit_auto_uses_current_local_default(waiting,monkeypatch):
    store,_,_=waiting
    cli._remove_launch_request('1234abcd')
    agent=store.get('1234abcd')
    agent['runtime']['launcher_mode']='auto'
    agent['runtime']['custom_launch']['tool_launcher']=None
    agent.update(status='dead',state='stopped',phase=None)
    store.save(agent)
    monkeypatch.setattr(cli,'default_tool_launcher',default_tool_launcher)
    cli.cmd_launcher(restore())
    assert cli._read_launch_request('1234abcd')['tool_launcher'] is None
    assert store.get('1234abcd')['runtime']['launcher_mode']=='none'
    assert cli._restart_run_args(agent,argparse.Namespace()).tool_launcher is None


def test_default_recovery_rechecks_environment_each_time(waiting,monkeypatch):
    store,_,_=waiting
    for default in ('auto','none'):
        cli._remove_launch_request('1234abcd')
        a=store.get('1234abcd');a['runtime']['custom_launch']['tool_launcher']=None
        a.update(status='dead',state='stopped',phase=None);store.save(a)
        monkeypatch.setattr(cli,'default_tool_launcher',lambda:default)
        cli.cmd_launcher(restore())
        assert cli._read_launch_request('1234abcd')['tool_launcher'] is None
        assert store.get('1234abcd')['runtime']['launcher_mode']==default


def test_inspect_is_read_only_and_secret_free(waiting,monkeypatch,capsys):
    store,_,args=waiting;capsys.readouterr()
    before=Path(store._path).read_bytes();pending=Path(cli._launch_request_path('1234abcd')).read_bytes()
    checked=[]
    monkeypatch.setattr(cli,'inspect_tool_launcher',lambda tool,path,env:checked.append((tool,path,env['TOKEN'])) or {})
    cli.cmd_launcher(argparse.Namespace(launcher_action='inspect',agent='1234abcd',json=True))
    report=json.loads(capsys.readouterr().out)
    assert checked==[('claude',args.path,'private-test-value')] and 'private-test-value' not in json.dumps(report)
    assert Path(store._path).read_bytes()==before and Path(cli._launch_request_path('1234abcd')).read_bytes()==pending


def test_cli_is_bare_launcher_or_inspect_and_use_is_removed(monkeypatch):
    calls=[]
    monkeypatch.setattr(cli,'_ensure_logs_on_scratch',lambda:None)
    monkeypatch.setattr(cli,'cmd_launcher',lambda args:calls.append(args))
    monkeypatch.setattr(sys,'argv',['camc','launcher','--agent','1234abcd']);cli.main()
    assert calls[0].launcher_action is None and calls[0].agent=='1234abcd'
    monkeypatch.setattr(sys,'argv',['camc','launcher','use','ssh'])
    with pytest.raises(SystemExit):cli.main()


def test_inspect_cli_skips_storage(waiting,monkeypatch,capsys):
    capsys.readouterr()
    monkeypatch.setattr(cli,'_ensure_logs_on_scratch',lambda:pytest.fail('inspect wrote storage'))
    monkeypatch.setattr(cli,'inspect_tool_launcher',lambda *_a:{})
    monkeypatch.setattr(sys,'argv',['camc','launcher','inspect','--agent','1234abcd','--json']);cli.main()
    assert json.loads(capsys.readouterr().out)['agent']=='1234abcd'


def test_concurrent_reboot_wins(waiting,monkeypatch):
    store,_,_=waiting
    def check(_s):store.update('1234abcd',launch_id='new-generation');return True
    monkeypatch.setattr(cli,'tmux_session_exists',check)
    monkeypatch.setattr(transport,'_tmux_paste_startup_command',lambda *_a:pytest.fail('stale dispatch'))
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())
    assert store.get('1234abcd')['launch_id']=='new-generation'


def test_hidden_worker_outside_pane_zero_cannot_recover(waiting,monkeypatch,capsys):
    monkeypatch.setattr(cli,'_launcher_in_pane_zero',lambda _a:False)
    cli._remove_launch_request('1234abcd');assert cli._run_launch_worker('1234abcd')==1
    out=capsys.readouterr();assert 'No pending launch request' in out.out+out.err and 'camc launcher' in out.out+out.err


@pytest.mark.parametrize('launcher', ['auto', 'none', '/custom/launcher'])
def test_history_entry_consumes_initial_request_without_changing_options(queued,monkeypatch,launcher):
    store,calls,args=queued;args.tool_launcher=launcher;cli.cmd_run(args)
    before=Path(cli._launch_request_path('1234abcd')).read_bytes()
    monkeypatch.setattr(cli,'_launcher_in_pane_zero',lambda _a:True)
    monkeypatch.setattr(cli,'_launcher_empty_shell',lambda *_a:True)
    monkeypatch.setattr(cli,'tmux_session_exists',lambda _s:True)
    class ExecWorker(Exception):pass
    commands=[]
    def execute(_python,argv):commands.append(argv);raise ExecWorker()
    monkeypatch.setattr(os,'execv',execute)
    with pytest.raises(ExecWorker):cli.cmd_launcher(restore())
    assert commands[0][-2:]==['_launch_worker','1234abcd']
    assert calls[0][0][1][-3:]==['launcher','--agent','1234abcd']
    assert Path(cli._launch_request_path('1234abcd')).read_bytes()==before
    assert store.get('1234abcd')['runtime']['custom_launch']['tool_launcher']==launcher


@pytest.mark.parametrize('blocker',['busy','worker','generation','unsafe-request'])
def test_initial_history_entry_rejects_ambiguous_launch(queued,monkeypatch,blocker):
    store,_,args=queued;cli.cmd_run(args)
    monkeypatch.setattr(cli,'_launcher_in_pane_zero',lambda _a:True)
    monkeypatch.setattr(cli,'tmux_session_exists',lambda _s:True)
    monkeypatch.setattr(cli,'_launcher_empty_shell',lambda *_a:blocker!='busy')
    monkeypatch.setattr(os,'execv',lambda *_a:pytest.fail('unsafe launch executed'))
    if blocker=='worker':
        a=store.get('1234abcd');a['runtime']['worker_pid']=123;store.save(a)
    if blocker=='generation':
        values=cli._read_launch_request('1234abcd');values['_launch_id']='stale';cli._write_launch_request('1234abcd',values)
    if blocker=='unsafe-request':os.chmod(cli._launch_request_path('1234abcd'),0o644)
    before=Path(store._path).read_bytes()
    with pytest.raises(SystemExit):cli.cmd_launcher(restore())
    assert Path(store._path).read_bytes()==before


def test_legacy_worker_history_routes_through_public_recovery(waiting,monkeypatch):
    store,_,_=waiting;cli._remove_launch_request('1234abcd')
    store.update('1234abcd',status='dead',state='failed',phase=None)
    monkeypatch.setattr(cli,'_launcher_in_pane_zero',lambda _a:True)
    calls=[];monkeypatch.setattr(cli,'cmd_launcher',lambda args:calls.append(args))
    assert cli._run_launch_worker('1234abcd')==0
    assert len(calls)==1 and calls[0].agent=='1234abcd' and calls[0].launcher_action is None
    assert store.get('1234abcd')['status']=='dead'  # Compatibility does not bypass public guards.


@pytest.mark.skipif(not shutil.which('tmux'),reason='requires tmux')
@pytest.mark.parametrize('tool,first_failure,launcher',[
    ('claude',False,'none'),('codex',True,'none'),('claude',True,'auto')])
def test_pane_zero_up_enter_restarts_after_exit_and_failure(candidate,tmp_path,tool,first_failure,launcher):
    """Real shell history/Up/Enter, isolated HOME and simulated tools/LSF."""
    import pwd
    import socket
    home=tmp_path/'home';home.mkdir();(home/'.claude.json').write_text('{}')
    work=tmp_path/'work';work.mkdir();bindir=tmp_path/'bin';bindir.mkdir()
    marker=tmp_path/'starts.jsonl';fail_once=tmp_path/'fail-once';site_log=tmp_path/'site.jsonl'
    if first_failure:fail_once.touch()
    binary=bindir/tool
    binary.write_text('''#!{python}
import json,os,sys
if '--version' in sys.argv:print('tool 1.0');sys.exit(0)
if os.path.exists({failure!r}):os.unlink({failure!r});sys.exit(7)
with open({marker!r},'a') as f:f.write(json.dumps({{'pid':os.getpid(),'argv':sys.argv}})+'\\n')
print('HISTORY_TOOL_READY\\n> ',flush=True)
for line in sys.stdin:
 if line.strip()=='/exit':sys.exit(0)
'''.format(python=sys.executable,failure=str(fail_once),marker=str(marker)))
    binary.chmod(0o755)
    site='''#!{python}
import json,os,sys
name=os.path.basename(sys.argv[0]);args=sys.argv[1:]
with open({log!r},'a') as f:f.write(json.dumps([name]+args)+'\\n')
if name=='project-wrapper' and args[0]=='resolve_validate':print('proj');sys.exit(0)
if name=='bjobs':
 if '-noheader' in args:print('123|RUN|autorun|Y|{host}|proj|tcsh|tcsh|')
 else:print('Job <123>, User <{user}>, Service Class <autorun>, Status <RUN>, Application <legacy-container>, Project <proj>, Interactive pseudo-terminal shell mode\\nStarted on <{host}>; 16 Processors Requested\\nMEMLIMIT\\n134217728 K')
 sys.exit(0)
if name=='ssh':os.execv('/bin/sh',['/bin/sh','-c',args[-1]])
sys.exit(92)
    '''.format(python=sys.executable,host=socket.gethostname(),user=pwd.getpwuid(os.getuid()).pw_name,log=str(site_log))
    for name in ('project-wrapper','bjobs','battach','ssh','qsub'):
        path=bindir/name;path.write_text(site);path.chmod(0o755)
    release=tmp_path/'os-release';release.write_text('ID=rocky\nVERSION_ID=8.9\n')
    getconf=tmp_path/'getconf';getconf.write_text('#!/bin/sh\necho "glibc 2.28"\n');getconf.chmod(0o755)
    content=(candidate.read_text().replace('/etc/os-release',str(release))
        .replace('/usr/bin/getconf',str(getconf)).replace('/bin/getconf',str(getconf)))
    for old,name in [('/opt/lsf/bin/bjobs','bjobs'),('/opt/lsf/bin/battach','battach'),
        ('/opt/cluster/utils/project-wrapper/bin/project-wrapper','project-wrapper'),
        ('/opt/cluster/bin/project-wrapper','project-wrapper'),('project-wrapper','project-wrapper'),
        ('/opt/cluster/bin/qsub','qsub'),('/bin/ssh','ssh')]:
        content=content.replace('"'+old+'"',repr(str(bindir/name)))
    # Keep the per-account allocation guard inside this isolated test HOME.
    content=content.replace('return os.path.join(pwd.getpwuid(os.getuid()).pw_dir,',
                            'return os.path.join('+repr(str(home))+',')
    artifact=tmp_path/'camc';artifact.write_text(content);artifact.chmod(0o755)
    env=dict(os.environ,HOME=str(home),PATH='/usr/bin:/bin',CAMC_PRELUDE_DISABLE='all',
             CAMC_AGENT_ID='inherited-parent',CAMC_AGENT_LAUNCH_ID='old-generation',
             CAMC_AGENT_ADDRESS='another-node:inherited-parent')
    for name in ('TMUX','TMUX_PANE','CLAUDECODE','CODEX_HOME','CODEX_SQLITE_HOME','LSB_JOBID'):
        env.pop(name,None)
    def run(*args):
        return subprocess.run([sys.executable,str(artifact)]+list(args),env=env,cwd=str(work),
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,universal_newlines=True,timeout=20)
    def record():return json.loads((home/'.cam/agents.json').read_text())[0]
    def wait_for(predicate):
        deadline=time.monotonic()+20
        while time.monotonic()<deadline:
            if predicate():return
            time.sleep(.1)
        pytest.fail(run('capture',aid,'--lines','100').stdout)
    def starts():return [json.loads(l) for l in marker.read_text().splitlines()] if marker.exists() else []
    aid=None;tool_pids=[]
    try:
        selection=['--tool-launcher','auto'] if launcher=='auto' else []
        result=run('run','-t',tool,'-n','history-smoke','-p',str(work),
            '--tool-dir',str(bindir),'--no-default-api',
            '--tool-args=--history-option preserved',*selection)
        assert result.returncode==0,result.stdout+result.stderr
        a=record();aid=a['id'];session=a['tmux_session']
        base=[a['tmux_bin'],'-S',a['tmux_socket'] or str(home/'.cam/sockets'/('cam-'+aid+'.sock'))];target=session+':0.0'
        def tmux(*args):return subprocess.check_output(base+list(args),env=env)
        def key(*args):tmux('send-keys','-t',target,*args)
        def exit_tool():
            key('-l','--','/exit');key('Enter');wait_for(lambda:record()['status']=='dead')
        def history_restart(count):
            key('Up');key('Enter')
            wait_for(lambda:len(starts())==count and record().get('phase')=='started')
            tool_pids.extend(s['pid'] for s in starts())
        wait_for(lambda:record()['status']=='dead' if first_failure else record().get('phase')=='started')
        original_pane=tmux('display-message','-p','-t',target,'#{pane_pid}')
        tmux('split-window','-d','-t',target,'/bin/sh')
        panes=tmux('list-panes','-t',session,'-F','#{pane_id}')
        if not first_failure:tool_pids.extend(s['pid'] for s in starts());exit_tool()
        first_count=0 if first_failure else 1
        history_restart(first_count+1)
        exit_tool();history_restart(first_count+2)
        # Old installations also left the hidden worker in history. Run it,
        # then use the real Up key to replay that exact legacy command.
        exit_tool()
        legacy=' '.join(shlex.quote(v) for v in [sys.executable,str(artifact),'_launch_worker',aid])
        key('-l','--',legacy);key('Enter')
        wait_for(lambda:len(starts())==first_count+3 and record().get('phase')=='started')
        exit_tool();history_restart(first_count+4)
        assert record()['id']==aid and record()['tmux_session']==session
        assert record()['runtime']['custom_launch']['tool_launcher']==('auto' if launcher=='auto' else None)
        assert record()['runtime']['launcher_mode']==launcher
        assert tmux('display-message','-p','-t',target,'#{pane_pid}')==original_pane
        assert tmux('list-panes','-t',session,'-F','#{pane_id}')==panes
        for start in starts():assert '--history-option' in start['argv'] and 'preserved' in start['argv']
        assert ' launcher --agent '+aid in run('capture',aid,'--lines','200').stdout
        if launcher=='none':assert not site_log.exists(), 'local history replay called an LSF/SSH command'
        else:
            events=[json.loads(line)[0] for line in site_log.read_text().splitlines()]
            assert 'ssh' in events and 'battach' not in events and 'qsub' not in events
    finally:
        if aid:
            tool_pids.extend(s['pid'] for s in starts())
            removed=run('rm',aid);assert removed.returncode==0,removed.stdout+removed.stderr
            assert json.loads((home/'.cam/agents.json').read_text())==[]
            deadline=time.monotonic()+4
            while any(Path('/proc/%s'%p).exists() for p in set(tool_pids)) and time.monotonic()<deadline:time.sleep(.05)
            assert not any(Path('/proc/%s'%p).exists() for p in set(tool_pids)), 'test tool survived cleanup'


@pytest.mark.skipif(not shutil.which('tmux'),reason='requires tmux')
@pytest.mark.parametrize('tool,method',[('claude','retry-ssh'),('codex','stop-local')])
def test_real_tmux_manual_flow(candidate, tmp_path, tool, method):
    """Real bundled CLI/tmux/worker; fake tools and LSF, no farm allocation/API."""
    import pwd
    import socket
    recovery = method in ('retry-ssh', 'stop-local')
    failure = method == 'retry-ssh'
    method = 'ssh' if failure else 'local' if recovery else method
    home=tmp_path/'home';home.mkdir();(home/'.claude.json').write_text('{}')
    bindir=tmp_path/'bin';bindir.mkdir();work=tmp_path/'work';work.mkdir()
    marker=tmp_path/'tool.jsonl';site_log=tmp_path/'site.jsonl'
    fail_once=tmp_path/'fail-once'
    if failure: fail_once.touch()
    binary=bindir/tool
    binary.write_text('#!%s\nimport json,os,sys,time\n'
        "if '--version' in sys.argv: print('tool 1.0');sys.exit(0)\n"
        "if os.path.exists(%r): os.unlink(%r);sys.exit(7)\n"
        "with open(os.environ['MANUAL_MARKER'],'a') as f:f.write(json.dumps({'argv':sys.argv,'pid':os.getpid(),'mouse':os.environ.get('CLAUDE_CODE_DISABLE_MOUSE'),'alt':os.environ.get('CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN')})+'\\n')\n"
        "print('MANUAL_TOOL_READY\\n> ',flush=True)\ntime.sleep(90)\n" % (sys.executable, str(fail_once), str(fail_once)))
    binary.chmod(0o755)
    script='''#!{python}
import json,os,sys
name=os.path.basename(sys.argv[0]);args=sys.argv[1:]
with open({log!r},'a') as f:f.write(json.dumps([name]+args)+'\\n')
if name=='bjobs':
 if '-noheader' in args:print('123|RUN|autorun|Y|{host}|proj|tcsh|tcsh|')
 else:print('Job <123>, User <{user}>, Service Class <autorun>, Status <RUN>, Application <legacy-container>, Project <proj>, Queue <interactive>, Interactive pseudo-terminal shell mode\\nStarted on <{host}>; 16 Processors Requested\\nMEMLIMIT\\n134217728 K')
 sys.exit(0)
if name=='project-wrapper':
 if args[0]=='resolve_validate':print('proj');sys.exit(0)
 if args[0]=='save':sys.exit(91)
 if args[0]=='run':os.execv(args[2],args[2:])
if name=='battach':os.execv('/bin/sh',['/bin/sh',args[1]])
if name in ['ssh','qsub']:os.execv('/bin/sh',['/bin/sh','-c',args[-1]])
sys.exit(92)
'''.format(python=sys.executable,log=str(site_log),host=socket.gethostname(),user=pwd.getpwuid(os.getuid()).pw_name)
    for name in ['bjobs','project-wrapper','battach','ssh','qsub']:
        path=bindir/name;path.write_text(script);path.chmod(0o755)
    content=candidate.read_text()
    release=tmp_path/'os-release';release.write_text('ID=rocky\nVERSION_ID=8.9\n')
    getconf=tmp_path/'getconf';getconf.write_text('#!/bin/sh\necho "glibc 2.28"\n');getconf.chmod(0o700)
    content=(content.replace('/etc/os-release',str(release))
             .replace('/usr/bin/getconf',str(getconf)).replace('/bin/getconf',str(getconf)))
    for old,name in [('/opt/lsf/bin/bjobs','bjobs'),('/opt/lsf/bin/battach','battach'),
        ('/opt/cluster/utils/project-wrapper/bin/project-wrapper','project-wrapper'),
        ('/opt/cluster/bin/project-wrapper','project-wrapper'),('/opt/cluster/bin/qsub','qsub'),('/bin/ssh','ssh')]:
        content=content.replace('"'+old+'"',repr(str(bindir/name)))
    # Keep the per-account allocation guard inside this isolated test HOME.
    content=content.replace('return os.path.join(pwd.getpwuid(os.getuid()).pw_dir,',
                            'return os.path.join('+repr(str(home))+',')
    artifact=tmp_path/'camc';artifact.write_text(content);artifact.chmod(0o755)
    env=dict(os.environ,HOME=str(home),PATH='/usr/bin:/bin',CAMC_PRELUDE_DISABLE='all')
    for key in ['TMUX','TMUX_PANE','CLAUDECODE','CODEX_HOME','CODEX_SQLITE_HOME','LSB_JOBID']:
        env.pop(key,None)
    if method=='self':env['LSB_JOBID']='123'
    def run(*args):
        return subprocess.run([str(artifact)]+list(args),cwd=str(work),env=env,
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,universal_newlines=True,timeout=20)
    def record():return json.loads((home/'.cam/agents.json').read_text())[0]
    aid=None;tool_pids=[]
    try:
        result=run('run','-t',tool,'-n','manual-smoke','-p',str(work),'--tool-dir',str(bindir),
                   '--tool-env','MANUAL_MARKER='+str(marker),'--tool-args=--extra value with-spaces',
                   '--no-default-api','--tool-launcher',('auto' if failure else 'none') if recovery else 'manual')
        assert result.returncode==0,result.stdout+result.stderr
        a=record();aid=a['id']
        if recovery:
            limit=time.monotonic()+18
            while time.monotonic()<limit:
                a=record()
                if (a.get('status')=='dead' if failure else a.get('phase')=='started'): break
                time.sleep(.1)
            if not failure:
                assert a.get('phase')=='started'
                tool_pids=[json.loads(line)['pid'] for line in marker.read_text().splitlines()]
                stopped=run('stop',aid);assert stopped.returncode==0,stopped.stderr
                a=record();marker.unlink()
            assert a['status']=='dead' and a['state']==('failed' if failure else 'stopped')
            old_generation=a.get('launch_id')
            base=[a['tmux_bin'],'-S',a['tmux_socket'] or str(home/'.cam/sockets'/('cam-'+aid+'.sock'))]
            pane_pid=subprocess.check_output(base+['display-message','-p','-t',a['tmux_session']+':0.0','#{pane_pid}'],env=env)
            subprocess.check_call(base+['split-window','-d','-t',a['tmux_session']+':0.0','/bin/sh'],env=env)
            panes_before=subprocess.check_output(base+['list-panes','-t',a['tmux_session'],'-F','#{pane_id}'],env=env)
        else:
            assert a['phase']=='initializing' and a['pid'] is None and not marker.exists()
        inspected=run('launcher','inspect','--agent',aid,'--json');assert inspected.returncode==0,inspected.stderr
        report=json.loads(inspected.stdout);assert report['manual_waiting']==(not recovery) and report['tool']==tool
        assert not marker.exists()
        # Heal must keep a manual wait alive, even long past normal startup deadlines.
        if method=='local' and tool=='claude':
            registry=home/'.cam/agents.json';rows=json.loads(registry.read_text());rows[0]['started_at']='2020-01-01T00:00:00Z';registry.write_text(json.dumps(rows))
            healed=run('heal');assert healed.returncode==0,healed.stderr
            assert record()['status']=='alive' and record()['pid'] is None
            failed=run('launcher','use','self','--agent',aid);assert failed.returncode==0,failed.stderr
            limit=time.monotonic()+12
            while record()['runtime'].get('manual_launcher')!='waiting' and time.monotonic()<limit:time.sleep(.1)
            assert record()['runtime'].get('manual_launcher')=='waiting' and not marker.exists()
        if failure:
            text=shlex.quote(str(artifact))+' launcher'
            subprocess.check_call(base+['send-keys','-t',a['tmux_session']+':0.0','-l','--',text],env=env)
            subprocess.check_call(base+['send-keys','-t',a['tmux_session']+':0.0','Enter'],env=env)
        else:
            selected=run('launcher','--agent',aid)
            assert selected.returncode==0,selected.stdout+selected.stderr
        limit=time.monotonic()+18
        while time.monotonic()<limit:
            a=record()
            if marker.exists() and a.get('phase')=='started':break
            time.sleep(.1)
        assert marker.exists() and a.get('phase')=='started',run('capture',aid,'--lines','100').stdout
        if recovery:
            assert a.get('launch_id')!=old_generation
            assert subprocess.check_output(base+['display-message','-p','-t',a['tmux_session']+':0.0','#{pane_pid}'],env=env)==pane_pid
            assert subprocess.check_output(base+['list-panes','-t',a['tmux_session'],'-F','#{pane_id}'],env=env)==panes_before
        expected_launcher='none' if recovery and not failure else 'auto'
        assert a['runtime']['custom_launch']['tool_launcher']==expected_launcher
        assert cli._launch_worker_alive(a['runtime']['worker_pid'],aid)
        actual=[json.loads(line) for line in marker.read_text().splitlines()]
        assert len(actual)==1
        tool_pids.extend(r['pid'] for r in actual)
        argv=actual[0]['argv'];assert '--extra' in argv and 'with-spaces' in argv
        autorun_count = int(expected_launcher != 'none')
        if tool=='claude':
            assert argv.count('--dangerously-skip-permissions')==autorun_count
            assert actual[0]['mouse']=='1' and actual[0]['alt']=='1'
        else:assert argv.count('--yolo')==autorun_count and '--no-alt-screen' in argv
        refused=run('launcher','--agent',aid);assert refused.returncode!=0
        assert len(marker.read_text().splitlines())==1
        if method=='local' and not recovery:
            # Reboot returns to manual selection and reuses the same tool context.
            rebooted=run('reboot',aid);assert rebooted.returncode==0,rebooted.stderr
            assert record()['id']==aid and record()['phase']=='initializing'
            assert record()['runtime']['manual_launcher']=='waiting'
            assert len(marker.read_text().splitlines())==1
        events=[json.loads(line)[0] for line in site_log.read_text().splitlines()] if site_log.exists() else []
        if expected_launcher=='none':assert not any(e in ('ssh','battach','qsub') for e in events)
        else:assert 'ssh' in events and 'battach' not in events and 'qsub' not in events
        assert not list(work.glob('.camc-battach-probe-*'))
    finally:
        if aid:
            removed=run('rm',aid);assert removed.returncode==0,removed.stdout+removed.stderr
            assert json.loads((home/'.cam/agents.json').read_text())==[]
            deadline=time.monotonic()+3
            while any(Path('/proc/%s' % p).exists() for p in tool_pids) and time.monotonic()<deadline:time.sleep(.05)
            assert not any(Path('/proc/%s' % p).exists() for p in tool_pids), 'test tool survived cleanup'
