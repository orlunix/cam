"""Maintenance behavior in manual_launcher's private Linux namespace only."""
import fcntl
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import pwd
import shlex
import subprocess
import sys
import time


def reference(fixture, home, *args, env=None):
    environment = dict(env or fixture.transport.environment(home), PYTHONPATH=fixture.SOURCE)
    return subprocess.run([sys.executable, '-B', '-m', 'camc_pkg', *args],
                          env=environment, capture_output=True, timeout=25)


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}


def inventory(root, fixture):
    home = root/'inventory'
    environment = fixture.transport.environment(home)
    def call(*args):
        return subprocess.run([fixture.BINARY, *args], env=environment, capture_output=True, timeout=10)
    version = call('version')
    assert version.returncode == 0 and b'rust-candidate' in version.stdout
    assert all(b'  '+tool+b' (embedded)' in version.stdout for tool in (b'claude', b'codex', b'cursor', b'pi'))
    actual = call('--json', 'skills', 'list')
    expected = reference(fixture, home, '--json', 'skills', 'list')
    assert actual.returncode == expected.returncode == 0, (actual.stderr, expected.stderr)
    assert json.loads(actual.stdout) == json.loads(expected.stdout)
    assert not home.exists(), 'read-only inventory created HOME or state'
    home.mkdir(); (home/'.cam/configs').mkdir(parents=True)
    config = home/'.cam/configs/claude.toml'; config.write_text('invalid user file; do not parse for version')
    before = snapshot(home)
    version = call('--json', 'version')
    assert version.returncode == 0 and ('(config: '+str(config)+')').encode() in version.stdout
    assert snapshot(home) == before
    assert call('skills').returncode == 1


def init(root, fixture):
    with fixture.Session(root/'init') as session:
        before = (session.home/'.cam/configs/claude.toml').read_bytes()
        result = session.checked('init')
        assert b'Setup complete!' in result.stdout
        assert (session.home/'.cam/configs/claude.toml').read_bytes() == before
        assets = Path(fixture.SOURCE)/'cam/adapters/configs'
        for source in assets.glob('*.toml'):
            target = session.home/'.cam/configs'/source.name
            assert target.exists()
            if source.name not in ('claude.toml', 'codex.toml'):
                assert target.read_bytes() == source.read_bytes()
        session.checked('init', '--force')
        for source in assets.glob('*.toml'):
            assert (session.home/'.cam/configs'/source.name).read_bytes() == source.read_bytes()
        assert not (session.home/'.cam/context.json').exists()
        assert not (session.home/'.cam/machine.json').exists()
    # init must not silently use /bin/tmux when PATH lacks its dependency.
    home = root/'init-missing'
    result = subprocess.run([fixture.BINARY, 'init'], env=dict(fixture.transport.environment(home), PATH='/missing'),
                            capture_output=True, timeout=10)
    assert result.returncode == 1 and b'tmux' in result.stderr
    assert not home.exists()


def env(root, fixture):
    with fixture.Session(root/'env') as session:
        shell = session.home/'login-shell'
        path = str(session.home/'bin')+':/bin:/usr/bin'
        shell.write_text('#!/bin/sh\nexport PATH='+shlex.quote(path)+'\nfor arg; do command=$arg; done\nexec /bin/sh -c "$command"\n')
        shell.chmod(0o700)
        # Both implementations prefer passwd over $SHELL. Change only this
        # private mount namespace's passwd view, never the host account.
        account = pwd.getpwuid(os.getuid()).pw_name
        rows = []
        for row in Path('/etc/passwd').read_text().splitlines():
            fields = row.split(':')
            if fields[0] == account:
                fields[-1] = str(shell)
            rows.append(':'.join(fields))
        passwd = session.home/'fixture-passwd';passwd.write_text('\n'.join(rows)+'\n')
        subprocess.run(['mount','--bind',str(passwd),'/etc/passwd'],check=True)
        environment = dict(session.env(), SHELL=str(shell), PATH='/not-the-login-path')
        # A retired context file must not execute its former env_setup.
        sentinel = session.home/'must-not-exist'
        (session.home/'.cam/context.json').write_text(json.dumps({'env_setup':'touch '+str(sentinel)}))
        configured = session.home/'.cam/configs/claude.toml'
        configured.write_text('[launch]\ncommand=['+json.dumps(str(session.home/'bin/claude'))+']\n')
        def call(*args):
            return subprocess.run([fixture.BINARY, *args], env=environment, capture_output=True, timeout=20)
        def reports(tool):
            before = snapshot(session.home)
            actual = call('env', 'check', '--tool', tool, '--json')
            expected = reference(fixture, session.home, 'env', 'check', '--tool', tool, '--json', env=environment)
            assert actual.returncode == expected.returncode == 0, (actual.stderr, expected.stderr)
            actual, expected = json.loads(actual.stdout), json.loads(expected.stdout)
            assert set(actual) == set(expected), (actual, expected)
            for key in ('tool', 'tool_binary', 'env_setup', 'source', 'shell', 'path', 'readiness_source'):
                assert actual[key] == expected[key], (key, actual, expected)
            for key in ('tool', 'tmux', 'tmux_source'):
                assert actual['resolved'].get(key) == expected['resolved'].get(key), (key, actual, expected)
            assert snapshot(session.home) == before
            assert not sentinel.exists()
            return actual, expected
        actual, expected = reports('claude')
        assert not [i for i in actual['issues'] if i['level']=='error'], actual
        assert actual['path'] == path
        (session.home/'.claude.json').unlink()
        actual, expected = reports('claude')
        assert any(i['level']=='error' for i in actual['issues']) == any(i['level']=='error' for i in expected['issues'])
        actual, expected = reports('missing-tool')
        assert actual['resolved']['tool'] == 'missing-tool'
        assert not [i for i in actual['issues'] if i['level']=='error']
        human = call('env', 'check', '--tool', 'missing-tool')
        assert human.returncode == 0 and b'Effective env source:' in human.stdout and b'Readiness issues:' in human.stdout


def tmux(root, fixture):
    home = root/'tmux'; home.mkdir()
    (home/'.cam').mkdir()
    user_config = home/'.tmux.conf'; user_config.write_text('# user sentinel\n')
    socket = home/'custom.sock'
    tmux = str(fixture.SITE/'host-tmux')
    def command(*args, check=True):
        return subprocess.run([tmux, '-S', str(socket), *args], env=fixture.transport.environment(home),
                              capture_output=True, check=check, timeout=10)
    try:
        command('-f', '/dev/null', 'new-session', '-d', '-s', 'fixture', '/bin/sh')
        command('split-window', '-d', '-t', 'fixture', '/bin/sh')
        panes = command('list-panes', '-t', 'fixture', '-F', '#{pane_id}:#{pane_pid}').stdout
        record = {'id':'maint001', 'name':'maint', 'status':'dead', 'state':'stopped',
                  'tmux_session':'fixture', 'tmux_socket':str(socket), 'tmux_bin':tmux}
        records = [record, dict(record,id='duplicate'), dict(record,id='foreign',hostname='foreign.invalid'),
                   {'id':'missing'}, dict(record,id='failed',tmux_socket=str(home/'absent.sock'))]
        (home/'.cam/agents.json').write_text(json.dumps(records))
        environment = fixture.transport.environment(home)
        # capture cannot discover this custom socket from conventional paths.
        actual = subprocess.run([fixture.BINARY,'capture','maint001'],env=environment,capture_output=True,timeout=10)
        assert actual.returncode == 0, actual.stderr
        result = subprocess.run([fixture.BINARY,'heal','--tmux'],env=environment,capture_output=True,timeout=10)
        assert result.returncode == 0 and b'2 server(s) reloaded, 1 failed, 2 skipped' in result.stdout, (result.stdout,result.stderr)
        config = home/'.cam/configs/tmux.conf'
        policy = json.loads((Path(fixture.SOURCE).parent/'components/cam-router/crates/cam-core/assets/maintenance-policy.json').read_text())
        assert config.read_text() == policy['tmux_config'] and config.stat().st_mode & 0o777 == 0o600
        assert command('show-options','-g','-v','mouse').stdout.strip() == b'off'
        assert command('show-options','-g','-v','history-limit').stdout.strip() == b'50000'
        assert command('list-panes','-t','fixture','-F','#{pane_id}:#{pane_pid}').stdout == panes
        assert user_config.read_text() == '# user sentinel\n'
    finally:
        command('kill-server',check=False)
        fixture.until(lambda:(fixture.reap() or not fixture.private_processes(root)),6)


def skills(root, fixture):
    import management
    fixture.site('self')
    assets = Path(fixture.SOURCE)/'camc_pkg/skills'
    for tool, directory in (('claude','.claude'),('codex','.codex')):
        with fixture.Session(root/tool,tool) as session:
            skill = session.home/directory/'skills/managing-camc/SKILL.md'
            agent = management.start(session)
            management.ready(session,agent,fixture)
            assert skill.read_bytes() == (assets/'managing-camc/SKILL.md').read_bytes()
            session.checked('stop',agent);session.empty(agent)
            skill.write_text('custom skill');extra = skill.parent/'user-extra';extra.write_text('keep')
            session.checked('reboot',agent);management.ready(session,agent,fixture)
            assert skill.read_text() == 'custom skill'
            session.checked('heal')
            assert skill.read_bytes() == (assets/'managing-camc/SKILL.md').read_bytes() and extra.read_text() == 'keep'
            session.checked('stop',agent);session.empty(agent)
            # Install lock contention must remain interruptible and must not
            # hold the per-agent operation lock needed by stop.
            lock = session.home/'.cam/pids'/('skills-'+hashlib.sha256(str(skill.parent.parent.resolve()).encode()).hexdigest()+'.lock')
            with lock.open('a+') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                previous = len(session.starts())
                session.checked('reboot',agent)
                time.sleep(.4)
                started=time.monotonic();session.checked('stop',agent)
                assert time.monotonic()-started < 8
                session.empty(agent)
                assert len(session.starts()) == previous
            # A bad workspace skills target is an enhancement failure, not a
            # reason to fail a functional tool launch.
            import shutil
            shutil.rmtree(skill.parent.parent);skill.parent.parent.write_text('unwritable skills directory')
            session.checked('reboot',agent);management.ready(session,agent,fixture)


def legacy_session_type(fixture):
    class Session(fixture.Session):
        def close(self):
            if not self.ids and (self.home/'custom.sock').exists():
                subprocess.run([str(fixture.SITE/'host-tmux'),'-S',str(self.home/'custom.sock'),'kill-server'],capture_output=True,timeout=10)
            super().close()
    return Session


def legacy_session(session, fixture, name='legacy-pane'):
    sock = session.home/'custom.sock'
    command = shlex.join([str(session.home/'bin/claude'), '--session-id', '11111111-2222-3333-4444-555555555555'])
    subprocess.run([str(fixture.SITE/'host-tmux'), '-f','/dev/null','-S',str(sock),
                    'new-session','-d','-s',name,'-c',str(session.home),command],
                   env=session.env(),check=True,capture_output=True)
    fixture.until(lambda:session.starts())
    return {'id':'old-agent','session':name,'path':str(session.home),'name':'旧 agent',
            'tool':'claude','prompt':'continue','monitor_pid':None,'status':'alive',
            'tmux_socket':str(sock),'tmux_bin':str(fixture.SITE/'host-tmux'),'tmux_version':'fixture-v3',
            'runtime':{'future':[1,2]},'extension':{'future':'preserve'}}


def write_records(session, records):
    path=session.home/'.cam/agents.json';path.write_text(json.dumps(records,ensure_ascii=False)+'\n\n')
    return path, path.read_bytes()


def migrate(root, fixture):
    with legacy_session_type(fixture)(root/'migrate') as session:
        old=legacy_session(session,fixture)
        current={'id':'current1','status':'dead','state':'stopped','phase':None,'tmux_session':'absent',
                 'task':{'name':'keep','tool':'pi','unknown':True},'extension':{'untouched':True}}
        absent=dict(old,id='gone0001',session='gone')
        foreign=dict(old,id='foreign1',hostname='foreign.invalid')
        remote=dict(old,id='remote01',transport_type='ssh')
        path,raw=write_records(session,[current,old,absent,foreign,remote])
        panes=subprocess.check_output([str(fixture.SITE/'host-tmux'),'-S',old['tmux_socket'],'list-panes','-t',old['session'],'-F','#{pane_id}:#{pane_pid}'],env=session.env())
        conflict=session.run('heal','--tmux','--agents','--upgrade')
        assert conflict.returncode==2 and path.read_bytes()==raw
        result=session.checked('heal','--agents')
        assert b'1 migrated, 3 skipped' in result.stdout,(result.stdout,result.stderr)
        rows=session.records();new=rows[1];agent=new['id'];session.ids.append(agent)
        assert len(agent)==8 and new['tmux_session']=='cam-'+agent+'-m'
        assert rows[0]==current and rows[2]['session']=='gone'
        assert rows[3]['hostname']=='foreign.invalid' and rows[4]['transport_type']=='ssh'
        assert 'session' not in new and 'path' not in new and 'monitor_pid' not in new
        assert new['extension']==old['extension'] and new['runtime']==old['runtime']
        assert new['tmux_bin']==old['tmux_bin'] and new['tmux_version']==old['tmux_version']
        assert new['task']['name']==old['name'] and new['task']['prompt']=='continue'
        assert new['pid'] is None and not (session.home/('.cam/pids/'+agent+'.pid')).exists()
        alias=Path(new['tmux_socket']);assert alias.is_symlink() and alias.readlink().name=='custom.sock'
        assert len(session.starts())==1 and fixture.live(session.starts()[0]['pid'])
        assert session.tmux(agent,'list-panes','-t',new['tmux_session'],'-F','#{pane_id}:#{pane_pid}').stdout==panes
        backups=list(path.parent.glob('agents.json.legacy-*'));assert len(backups)==1 and backups[0].read_bytes()==raw
        assert backups[0].stat().st_mode & 0o777==0o600
        # Differential check the Source schema projection with the same ID,
        # socket and dynamic activity result; native also retains extensions.
        code='import json,sys;sys.path.insert(0,sys.argv[1]);from camc_pkg import cli;from camc_pkg.storage import normalize_agent;a,new=json.load(sys.stdin);out=cli._agent_to_cam_json(normalize_agent(a),_updated_at_override=new["updated_at"]);out.update(id=new["id"],tmux_session=new["tmux_session"],tmux_socket=new["tmux_socket"]);print(json.dumps(out))'
        expected=subprocess.run([sys.executable,'-B','-c',code,fixture.SOURCE],input=json.dumps([old,new]).encode(),env=session.env(),capture_output=True,check=True,timeout=20)
        for key,value in json.loads(expected.stdout).items():assert new[key]==value,(key,new[key],value)
        after=path.read_bytes();result=session.checked('heal','--agents')
        assert b'0 migrated, 3 skipped' in result.stdout and path.read_bytes()==after
        assert len(list(path.parent.glob('agents.json.legacy-*')))==1
        assert not (session.home/'.claude/skills').exists()


def deny_rename():
    """Only the test child gets this seccomp fault; its pre-existing tmux does not."""
    import platform
    numbers={'x86_64':(82,264,316),'aarch64':(38,276)}[platform.machine()]
    class Filter(ctypes.Structure):
        _fields_=[('code',ctypes.c_ushort),('jt',ctypes.c_ubyte),('jf',ctypes.c_ubyte),('k',ctypes.c_uint)]
    class Program(ctypes.Structure):
        _fields_=[('len',ctypes.c_ushort),('filter',ctypes.POINTER(Filter))]
    rows=[Filter(0x20,0,0,0)]
    for number in numbers:rows.extend([Filter(0x15,0,1,number),Filter(0x06,0,0,0x00050000|errno.EIO)])
    rows.append(Filter(0x06,0,0,0x7fff0000));array=(Filter*len(rows))(*rows);program=Program(len(rows),array)
    libc=ctypes.CDLL(None,use_errno=True)
    assert libc.prctl(38,1,0,0,0)==0
    assert libc.prctl(22,2,ctypes.byref(program),0,0)==0


def migrate_failure(root, fixture):
    Session=legacy_session_type(fixture)
    with Session(root/'missing') as session:
        path,raw=write_records(session,[{'id':'missing1','session':'absent'}])
        before=snapshot(session.home);result=session.checked('heal','--agents')
        assert b'0 migrated, 1 skipped' in result.stdout and snapshot(session.home)==before
        assert path.read_bytes()==raw
    with Session(root/'preparing') as session:
        record=legacy_session(session,fixture);record['runtime']['preparing']=True
        path,raw=write_records(session,[record]);before=snapshot(session.home)
        assert b'0 migrated, 1 skipped' in session.checked('heal','--agents').stdout
        assert snapshot(session.home)==before and fixture.live(session.starts()[0]['pid'])
    with Session(root/'prefix') as session:
        record=legacy_session(session,fixture,name='legacy-long')
        record['session']='legacy';path,raw=write_records(session,[record]);before=snapshot(session.home)
        assert b'0 migrated, 1 skipped' in session.checked('heal','--agents').stdout
        assert snapshot(session.home)==before
        subprocess.run([str(fixture.SITE/'host-tmux'),'-S',record['tmux_socket'],'kill-server'],check=True,capture_output=True)
    for kind in ('alias','commit'):
        with Session(root/kind) as session:
            record=legacy_session(session,fixture);path,raw=write_records(session,[record])
            if kind=='alias':
                wrapper=session.home/'race-tmux'
                wrapper.write_text('#!'+sys.executable+'\nimport os,subprocess,sys\nfrom pathlib import Path\nargs=sys.argv[1:]\nprogram='+repr(str(fixture.SITE/'host-tmux'))+'\np=subprocess.run([program]+args)\nif "rename-session" in args and args[-1].startswith("cam-") and subprocess.run([program,"-S",args[args.index("-S")+1],"has-session","-t","="+args[-1]],capture_output=True).returncode==0:\n Path('+repr(str(session.home))+').joinpath(args[-1]+".sock").write_text("user collision")\nsys.exit(p.returncode)\n')
                wrapper.chmod(0o700);record['tmux_bin']=str(wrapper);path,raw=write_records(session,[record])
                result=session.checked('heal','--agents')
                assert b'0 migrated, 1 skipped' in result.stdout
                aliases=list(session.home.glob('cam-*.sock'));assert len(aliases)==1 and aliases[0].read_text()=='user collision'
            else:
                result=subprocess.run([fixture.BINARY,'heal','--agents'],env=session.env(),capture_output=True,preexec_fn=deny_rename,timeout=20)
                assert result.returncode==1,(result.stdout,result.stderr)
                assert not list(session.home.glob('cam-*.sock'))
            assert path.read_bytes()==raw and len(list(path.parent.glob('agents.json.legacy-*')))==1
            assert len(session.starts())==1 and fixture.live(session.starts()[0]['pid'])
            subprocess.run([str(fixture.SITE/'host-tmux'),'-S',record['tmux_socket'],'has-session','-t','=legacy-pane'],check=True,capture_output=True)
            subprocess.run([str(fixture.SITE/'host-tmux'),'-S',record['tmux_socket'],'kill-server'],check=True,capture_output=True)


def upgrade(root, fixture):
    import management
    Session=management.session_type(fixture);fixture.site('self')
    with Session(root/'upgrade') as session:
        agent=management.start(session);management.ready(session,agent,fixture)
        initial=session.wait(agent,lambda row:row.get('phase')=='started' and row.get('pid'))
        pid=initial['pid'];toolpid=session.starts()[0]['pid']
        script=session.home/'camc';script.write_text('import time\ntime.sleep(180)\n')
        innocent=session.home/'innocent.py';innocent.write_text(script.read_text())
        other=root/'other-home';other.mkdir()
        processes=[subprocess.Popen([sys.executable,str(script),'_monitor','orphan01','old-generation'],env=session.env()),
                   subprocess.Popen([sys.executable,str(script),'_monitor',agent],env=dict(session.env(),HOME=str(other))),
                   subprocess.Popen([sys.executable,str(innocent),'_monitor',agent],env=session.env())]
        try:
            fixture.until(lambda:all(fixture.live(p.pid) for p in processes))
            # Poisoning the record's PID cannot authorize signalling the innocent.
            records=session.records();records[0]['pid']=processes[2].pid;records[0]['extension']={'keep':True}
            for prefix,folder in (('aaaa','one'),('bbbb','two')):
                work=session.home/folder/'project';work.mkdir(parents=True)
                records.append({'id':prefix+'0001','status':'dead','state':'stopped','context_path':str(work),'task':{'name':'','tool':'pi'},'future':[1,2]})
            write_records(session,records)
            configs=session.home/'.cam/configs';before=(configs/'claude.toml').read_bytes()
            (configs/'pi.toml').unlink();(configs/'cursor.toml').unlink()
            context=session.home/'.cam/context.json';context.write_text('user legacy metadata')
            cron=session.home/'.cam/cron/config.json';cron.parent.mkdir();cron.write_text('{"tasks":[],"future":true}')
            result=session.checked('upgrade')
            assert b'Upgrade: killed 2 old monitor' in result.stdout,(result.stdout,result.stderr)
            assert b'2 unnamed agent(s)' in result.stdout and b'scheduler repair is not migrated' not in result.stdout
            now=session.wait(agent,lambda row:row.get('pid') and row['pid']!=pid and row['pid']!=processes[2].pid)
            assert now['launch_id']==initial['launch_id'] and now['extension']=={'keep':True}
            assert len(session.starts())==1 and fixture.live(toolpid)
            assert processes[0].poll() is not None and processes[1].poll() is None and processes[2].poll() is None
            assert (configs/'claude.toml').read_bytes()==before
            for name in ('pi.toml','cursor.toml'):assert (configs/name).is_file()
            assert context.read_text()=='user legacy metadata' and cron.read_text()=='{"tasks":[],"future":true}'
            rows={r['id']:r for r in session.records()}
            assert rows['aaaa0001']['task']['name']=='project-aaaa' and rows['bbbb0001']['task']['name']=='project-bbbb'
            assert rows['aaaa0001']['future']==[1,2]
            assert (session.home/'one/project/.agents/skills/managing-camc/SKILL.md').exists()
            prior=now['pid'];result=session.checked('heal','--upgrade')
            assert b'deprecated' in result.stdout
            session.wait(agent,lambda row:row.get('pid') and row['pid']!=prior)
            assert processes[1].poll() is None and processes[2].poll() is None and len(session.starts())==1
            prior=session.record(agent)['pid'];result=session.run('heal','--restart','--upgrade')
            assert result.returncode==2 and session.record(agent)['pid']==prior
        finally:
            for process in processes:
                if process.poll() is None:process.terminate()
                process.wait(timeout=5)


def run(root, mode, fixture):
    {'maintenance-inventory':inventory, 'maintenance-init':init, 'maintenance-env':env,
     'maintenance-tmux':tmux, 'maintenance-skills':skills,
     'maintenance-migrate':migrate,'maintenance-migrate-failure':migrate_failure,
     'maintenance-upgrade':upgrade}[mode](root,fixture)
