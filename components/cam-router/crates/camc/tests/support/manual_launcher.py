"""Real tmux/native workers; all fixed LSF/SSH paths are privately bind-mounted
to stand-ins before any CLI runs. These namespaces are test harnesses only.
"""
import ctypes
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import api_transport as transport

BINARY = MODE = SOURCE = ""
SITE = None


def until(predicate, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError("fixture condition timed out")


def reap():
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0] == 0:
                return
        except ChildProcessError:
            return


def live(pid):
    try:
        return Path("/proc/%s/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError):
        return False


def private_processes(root):
    """Return positive same-user HOME/birth evidence for this fixture only."""
    result={};prefix=(str(root)+'/').encode()
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():continue
        try:
            if proc.stat().st_uid!=os.getuid():continue
            fields=(proc/'stat').read_text().rsplit(')',1)[1].split()
            if fields[0] in ('Z','X'):continue
            home=next((x[5:] for x in (proc/'environ').read_bytes().split(b'\0') if x.startswith(b'HOME=')),b'')
            if home.startswith(prefix):result[int(proc.name)]=int(fields[19])
        except (OSError,ValueError,IndexError):pass
    return result


def reclaim(root):
    # Failure cleanup is restricted to the unique fixture HOME prefix and
    # verifies birth again before signaling; never touch a production agent.
    for sig in (signal.SIGTERM,signal.SIGKILL):
        for pid,birth in private_processes(root).items():
            if private_processes(root).get(pid)==birth:
                try:os.kill(pid,sig)
                except ProcessLookupError:pass
        deadline=time.monotonic()+2
        while private_processes(root) and time.monotonic()<deadline:time.sleep(.05)
    assert not private_processes(root),'disposable fixture processes survived cleanup'


def site(mode, **extra):
    (SITE / "mode.json").write_text(json.dumps(dict(mode=mode, **extra)))
    (SITE / "trace").write_text("")


LSF = r'''
import json,os,pwd,socket,sys,time
from pathlib import Path
root=Path(__SITE__); mode=json.loads((root/"mode.json").read_text()); args=sys.argv[1:]
name=Path(sys.argv[0]).name
with (root/"trace").open("a") as out:out.write(json.dumps([name]+args)+"\n")
if name=="bjobs":
    if args[0]=="-noheader":
        if mode["mode"]!="qsub": print("123|RUN|autorun|Y|%s|fixture|tcsh|tcsh|CAM_JOB_QUEUE=interactive_16g"%socket.gethostname())
    else:
        app="legacy-container" if mode["mode"]=="ssh" else "example-container"
        print("Job <123>, User <%s>, Service Class <autorun>, Status <RUN>, Application <%s>, Project <fixture>, Queue <interactive>, Interactive pseudo-terminal shell mode\nStarted on <%s>;"%(pwd.getpwuid(os.getuid()).pw_name,app,socket.gethostname()))
    sys.exit(0)
if name=="project-wrapper":
    if args[0]=="resolve_validate":
        if mode.get("missing_project") and not (root/"project-saved").exists():
            print("UnregisteredProjectNameException project_name: ''",file=sys.stderr);sys.exit(1)
        print("fixture");sys.exit(0)
    if args[0]=="save": (root/"project-saved").touch();sys.exit(0)
    if args[0]=="run":os.execv(args[2],args[2:])
if name=="battach":
    if mode["mode"]!="battach":sys.exit(255)
    os.execv(args[1],[args[1]])
if name=="ssh":
    if mode["mode"]!="ssh":sys.exit(255)
    os.execv('/bin/sh',['/bin/sh','-c',args[-1]])
if name=="qsub":
    print("WAITING_FOR_DISPATCH",flush=True)
    if mode.get("wait"):
        while not (root/"queue-release").exists():time.sleep(.05)
    os.execv('/bin/sh',['/bin/sh','-c',args[-1]])
sys.exit(99)
'''

TOOL = r'''
import json,os,sys
from pathlib import Path
if '--version' in sys.argv:print('Fixture 1.0');sys.exit(0)
home=Path(os.environ['HOME']); failure=home/'fail-once'
if failure.exists():failure.unlink();sys.exit(7)
with (home/'starts').open('a') as out:out.write(json.dumps({'argv':sys.argv,'pid':os.getpid(),'mouse':os.environ.get('CLAUDE_CODE_DISABLE_MOUSE'),'alt':os.environ.get('CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN'),'value':os.environ.get('FIXTURE_VALUE')})+'\n')
print('› READY' if Path(sys.argv[0]).name=='codex' else 'READY',flush=True)
for line in sys.stdin:
    if line.strip()=='/quit':sys.exit(0)
    print('INPUT:'+line.strip(),flush=True)
'''


class Session:
    def __init__(self, root, tool='claude', current=True):
        self.home, self.tool, self.current = root, tool, current
        (root / 'bin').mkdir(parents=True)
        (root / '.cam/configs').mkdir(parents=True)
        (root / '.claude.json').write_text('{}')
        (root / '.codex').mkdir()
        (root / '.codex/config.toml').write_text('model="donor"\n')
        (root / '.codex/auth.json').write_text('{"fixture":"donor"}')
        for name in ('claude', 'codex'):
            config = "[adapter]\ncursor_flag_support=false\n[launch]\nready_pattern='^%sREADY'\nready_flags=['MULTILINE']\nstartup_wait=0.1\n" % ('› ' if name == 'codex' else '')
            if name == 'codex':config += '[runtime]\nlocal_links=['+json.dumps('tmp/arg0='+str(root/'local-arg0'))+']\n'
            (root / ('.cam/configs/'+name+'.toml')).write_text(config)
            path = root / 'bin' / name
            path.write_text('#!'+sys.executable+'\n'+TOOL); path.chmod(0o700)
        self.ids = []
        # tmux lives outside the private PATH; the fixture wrapper forwards to
        # the host binary copy and can fail a paste/Enter exactly once.
        path = root/'bin/tmux'
        path.write_text('#!'+sys.executable+'\nimport os,sys\nfrom pathlib import Path\nroot=Path('+repr(str(root))+')\nargs=sys.argv[1:]\nmarker=root/"fail-dispatch"\nif marker.exists():\n kind=marker.read_text()\n if (kind=="paste" and "paste-buffer" in args) or (kind=="enter" and "send-keys" in args and args[-1]=="Enter"):\n  marker.unlink();sys.exit(1)\nos.execv('+repr(str(SITE/'host-tmux'))+',["tmux"]+args)\n')
        path.chmod(0o700)

    def env(self):
        env=transport.environment(self.home)
        env['PATH']=str(self.home/'bin')+':/usr/bin:/bin'
        if self.current:env['LSB_JOBID']='123'
        return env

    def run(self,*args):
        result=subprocess.run([BINARY]+list(args),env=self.env(),capture_output=True,timeout=20)
        reap();return result

    def checked(self,*args):
        result=self.run(*args)
        assert result.returncode==0,(args,result.stdout,result.stderr)
        return result

    def records(self):
        path=self.home/'.cam/agents.json'
        return json.loads(path.read_text()) if path.exists() else []

    def record(self,agent):return next(r for r in self.records() if r['id']==agent)

    def wait(self,agent,predicate):
        try:return until(lambda:r if predicate(r:=self.record(agent)) else None)
        except AssertionError as error:raise AssertionError((self.record(agent),self.run('capture',agent).stdout)) from error

    def starts(self):
        path=self.home/'starts'
        return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []

    def start(self,manual=True,prompt='',extra=()):
        result=self.checked('run','--tool',self.tool,'--path',str(self.home),'--name','Manual '+self.tool,
            '--tool-dir',str(self.home/'bin'),'--tool-env','HOME='+str(self.home),'--tool-env','PATH='+self.env()['PATH'],
            '--tool-env','FIXTURE_VALUE=literal value','--tool-args',"--extra 'literal argument'",'--tag','fixture',
            '--no-default-api','--tool-launcher','manual' if manual else 'none',*extra,prompt)
        agent=self.records()[-1]['id'];self.ids.append(agent)
        if manual:
            assert b'Waiting in pane 0' in result.stdout
            until(lambda:b'Saved settings are reused through the auto launcher chain.' in self.run('capture',agent).stdout)
            self.empty(agent)
        return agent

    def tmux(self,agent,*args):
        record=self.record(agent)
        return subprocess.run([str(SITE/'host-tmux'),'-u','-S',record['tmux_socket']]+list(args),env=self.env(),capture_output=True,check=True)

    def empty(self,agent):
        def check():
            reap();record=self.record(agent)
            worker=(record.get('runtime') or {}).get('worker_identity') or {}
            if worker.get('pid') and live(worker['pid']):return False
            root=self.tmux(agent,'display-message','-p','-t',record['tmux_session']+':0.0','#{pane_pid}').stdout.decode().strip()
            try:return not Path('/proc/%s/task/%s/children'%(root,root)).read_text().strip()
            except FileNotFoundError:return False
        until(check)

    def panes(self,agent):
        r=self.record(agent)
        return self.tmux(agent,'list-panes','-t',r['tmux_session'],'-F','#{pane_id}:#{pane_pid}').stdout

    def inspect(self,agent):
        path=self.home/'.cam/agents.json';request=self.home/('.cam/pids/'+agent+'.launch.json')
        before=path.read_bytes();pending=request.read_bytes() if request.exists() else None
        report=json.loads(self.checked('launcher','inspect','--agent',agent,'--json').stdout)
        assert path.read_bytes()==before and (request.read_bytes() if request.exists() else None)==pending
        assert report['tool']==self.tool and 'literal value' not in json.dumps(report)
        return report

    def close(self):
        for agent in self.ids:
            result=self.run('kill',agent)
            if result.returncode:
                self.tmux(agent,'kill-server')
        until(lambda:all(not live(row['pid']) for row in self.starts()),6)
        until(lambda:(reap() or not private_processes(self.home.parent)),6)

    def __enter__(self):return self
    def __exit__(self,*_):self.close()


def manual(root):
    site('self')
    for tool in ('claude','codex'):
        with Session(root/tool,tool) as s:
            agent=s.start(prompt='ORIGINAL_TASK');first=s.record(agent)
            assert s.inspect(agent)['manual_waiting'] and not s.starts()
            request=s.home/('.cam/pids/'+agent+'.launch.json');before=request.read_bytes()
            assert s.run('_launch_worker',agent).returncode!=0 and request.read_bytes()==before
            path=s.home/'.cam/agents.json';records=s.records();records[0]['started_at']='2020-01-01T00:00:00Z';path.write_text(json.dumps(records))
            s.checked('heal');assert s.record(agent)['status']=='alive' and s.record(agent)['pid'] is None
            s.checked('reboot',agent);s.empty(agent)
            until(lambda:b'Saved settings are reused through the auto launcher chain.' in s.run('capture',agent).stdout)
            s.empty(agent)
            second=s.record(agent);assert second['launch_id']!=first['launch_id'] and s.inspect(agent)['manual_waiting']
            before=s.panes(agent)
            command=shlex.quote(BINARY)+' launcher'
            s.tmux(agent,'send-keys','-t',second['tmux_session']+':0.0','-l','--',command)
            s.tmux(agent,'send-keys','-t',second['tmux_session']+':0.0','Enter')
            s.wait(agent,lambda r:r.get('phase')=='started')
            assert s.panes(agent)==before and len(s.starts())==1
            assert 'ORIGINAL_TASK' not in s.starts()[0]['argv']  # reboot starts fresh
            assert s.run('launcher','--agent',agent).returncode==2
            assert all(row[0] not in ('ssh','battach','qsub') for row in map(json.loads,(SITE/'trace').read_text().splitlines()))


def recovered(root):
    site('self')
    for tool in ('claude','codex'):
        with Session(root/tool,tool) as s:
            (s.home/'fail-once').touch();agent=s.start(False,'ORIGINAL_TASK')
            first=s.wait(agent,lambda r:r['status']=='dead');s.empty(agent)
            assert first['state']=='failed' and not s.starts() and not s.inspect(agent)['manual_waiting']
            s.tmux(agent,'split-window','-d','-t',first['tmux_session']+':0.0','/bin/sh')
            panes=s.panes(agent)
            s.checked('launcher','--agent',agent)
            second=s.wait(agent,lambda r:r.get('phase')=='started')
            assert second['launch_id']!=first['launch_id'] and s.panes(agent)==panes
            row=s.starts()[0];assert row['value']=='literal value' and 'literal argument' in row['argv']
            assert 'ORIGINAL_TASK' not in row['argv'] and '--resume' not in row['argv']
            assert row['argv'].count('--yolo' if tool=='codex' else '--dangerously-skip-permissions')==1
            s.checked('stop',agent);s.empty(agent)
            before=s.panes(agent);s.checked('launcher','--agent',agent)
            s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=second['launch_id'])
            assert len(s.starts())==2 and s.panes(agent)==before


def guards(root):
    site('self')
    with Session(root/'guards') as s:
        agent=s.start();path=s.home/'.cam/agents.json';request=s.home/('.cam/pids/'+agent+'.launch.json')
        original=path.read_bytes();pending=request.read_bytes()
        def refused():
            before=path.read_bytes();body=request.read_bytes()
            result=s.run('launcher','--agent',agent)
            assert result.returncode==2,(result.stdout,result.stderr)
            assert path.read_bytes()==before and request.read_bytes()==body and not s.starts()
        request.chmod(0o644);refused();request.chmod(0o600)
        value=json.loads(pending);value['launch_id']='wrong-generation';request.write_text(json.dumps(value));refused();request.write_bytes(pending)
        records=s.records();records[0]['runtime']['custom_launch']['tool_env_keys'].append('MISSING');path.write_text(json.dumps(records));refused();path.write_bytes(original)
        records=s.records();records[0]['hostname']='foreign-node';path.write_text(json.dumps(records));refused();path.write_bytes(original)
        s.tmux(agent,'send-keys','-t',s.record(agent)['tmux_session']+':0.0','-l','--','/bin/sleep 90')
        s.tmux(agent,'send-keys','-t',s.record(agent)['tmux_session']+':0.0','Enter');time.sleep(.15);refused()
        s.tmux(agent,'send-keys','-t',s.record(agent)['tmux_session']+':0.0','C-c');s.empty(agent)
        # Two actual CLI processes cannot claim one launch twice.
        children=[subprocess.Popen([BINARY,'launcher','--agent',agent],env=s.env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        result=[child.communicate(timeout=20) for child in children]
        assert sorted(child.returncode for child in children)==[0,2],result
        active=s.wait(agent,lambda r:r.get('phase')=='started');assert len(s.starts())==1
        # Missing replay values must reject before reboot destroys a live pane.
        records=s.records();records[0]['runtime']['custom_launch']['tool_env_keys'].append('MISSING')
        path.write_text(json.dumps(records));before=path.read_bytes();panes=s.panes(agent)
        result=s.run('reboot',agent)
        assert result.returncode==2 and b'--tool-env' in result.stderr,(result.returncode,result.stdout,result.stderr)
        assert path.read_bytes()==before and s.panes(agent)==panes and len(s.starts())==1
        s.checked('reboot',agent,'--tool-env','MISSING=restored')
        s.empty(agent)
        assert s.inspect(agent)['manual_waiting'] and len(s.starts())==1
        s.checked('launcher','--agent',agent)
        s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=active['launch_id'])
        assert len(s.starts())==2


def rollback(root):
    site('self')
    for failure in ('paste','enter'):
        with Session(root/failure) as s:
            agent=s.start();(s.home/'fail-dispatch').write_text(failure)
            result=s.run('launcher','--agent',agent)
            assert result.returncode==2,(result.stdout,result.stderr)
            assert s.inspect(agent)['manual_waiting'] and not s.starts()
            s.checked('launcher','--agent',agent)
            s.wait(agent,lambda r:r.get('phase')=='started');assert len(s.starts())==1


def remote(root,method):
    site(method,wait=method=='qsub',missing_project=method=='qsub')
    for tool in ('claude','codex'):
        (SITE/'trace').write_text('')
        (SITE/'project-saved').unlink(missing_ok=True)
        (SITE/'queue-release').unlink(missing_ok=True)
        with Session(root/tool,tool,current=False) as s:
            agent=s.start(prompt='ORIGINAL_TASK');assert s.inspect(agent)['manual_waiting']
            trace=[json.loads(row) for row in (SITE/'trace').read_text().splitlines()]
            assert all(row[0] not in ('battach','ssh','qsub') and row[:2]!=['project-wrapper','save'] for row in trace)
            began=time.monotonic();result=s.checked('launcher','--agent',agent)
            assert time.monotonic()-began<5 and b'WAITING_FOR_DISPATCH' not in result.stdout
            if method=='qsub':
                until(lambda:b'WAITING_FOR_DISPATCH' in s.run('capture',agent).stdout)
                time.sleep(1.2);s.checked('heal')
                assert s.record(agent)['phase']=='initializing' and not s.starts()
                (SITE/'queue-release').touch()
            actual=s.wait(agent,lambda r:r.get('phase')=='started')
            assert actual['runtime']['launcher']['transport']==method and 'ORIGINAL_TASK' in s.starts()[0]['argv']
            trace=[json.loads(row) for row in (SITE/'trace').read_text().splitlines()]
            assert any(row[0]==method for row in trace)
            if method=='ssh':assert not any(row[0]=='battach' for row in trace)
            if method=='qsub':
                submitted=next(row for row in trace if row[0]=='qsub')
                for value in ('interactive_16g','autorun','example-container','affinity','-Is'):assert value in submitted


def api(root):
    import managed_api as managed
    managed.BINARY,managed.SOURCE=BINARY,SOURCE
    managed.transport.BINARY,managed.transport.SOURCE=BINARY,SOURCE
    site('self')
    class ApiSession(managed.Session):
        def env(self):
            env=super().env();env['LSB_JOBID']='123';return env
    with managed.transport.Upstream() as upstream:
        for tool in ('claude','codex'):
            with ApiSession(root/tool,upstream) as s:
                agent=s.start(tool,'--api','glm52')
                first=s.wait(agent,lambda r:r.get('phase')=='started')
                s.checked('stop',agent);s.no_proxy()
                until(lambda:not live(first['runtime']['worker_identity']['pid']))
                before=subprocess.check_output([first['tmux_bin'],'-S',first['tmux_socket'],'display-message','-p','-t',first['tmux_session']+':0.0','#{pane_pid}'])
                s.checked('launcher','--agent',agent)
                second=s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=first['launch_id'])
                assert second['runtime']['launch_mode']=='current_autorun_allocation' and second['api']['name']=='glm-5.2'
                assert second['api']['proxy_pid']!=first['api']['proxy_pid']
                after=subprocess.check_output([second['tmux_bin'],'-S',second['tmux_socket'],'display-message','-p','-t',second['tmux_session']+':0.0','#{pane_pid}'])
                assert before==after
                s.secrets_absent(managed.DUMMY)
            reap()


def prepare(root):
    global SITE
    SITE=root/'site';SITE.mkdir()
    lsf=SITE/'lsf';lsf.write_text('#!'+sys.executable+'\n'+LSF.replace('__SITE__',repr(str(SITE))));lsf.chmod(0o700)
    shutil.copy2(shutil.which('tmux'),SITE/'host-tmux')
    shutil.copy2(shutil.which('getconf'),SITE/'host-getconf')
    getconf=SITE/'getconf';getconf.write_text('#!/bin/sh\nif [ "$1" = GNU_LIBC_VERSION ]; then echo "glibc 2.28"; else exec '+shlex.quote(str(SITE/'host-getconf'))+' "$@"; fi\n');getconf.chmod(0o700)
    release=SITE/'os-release';release.write_text('ID=rocky\nVERSION_ID=8.9\n')
    bindings={}
    setup_ssh=None
    if MODE.startswith('setup-'):
        # Only the installation fixture needs real OpenSSH. Keep every other
        # host blocked while allowing its private loopback Paramiko listener.
        shutil.copy2('/usr/bin/ssh',SITE/'host-ssh')
        setup_ssh=SITE/'loopback-ssh'
        setup_ssh.write_text('#!'+sys.executable+'\nimport os,sys\nargs=sys.argv[1:];i=0\nvalue_options=set("-B -b -c -D -E -e -F -I -i -J -L -l -m -O -o -p -Q -R -S -W -w".split())\nwhile i<len(args):\n a=args[i]\n if a=="--":i+=1;break\n if a in value_options:i+=2;continue\n if a.startswith("-"):i+=1;continue\n break\nif i>=len(args) or args[i].rsplit("@",1)[-1]!="127.0.0.1":sys.exit(99)\nos.execv('+repr(str(SITE/'host-ssh'))+',["ssh"]+args)\n')
        setup_ssh.chmod(0o700)
    for name in ('/opt/lsf/bin/bjobs','/opt/lsf/bin/battach','/opt/cluster/bin/project-wrapper',
                 '/opt/cluster/utils/project-wrapper/bin/project-wrapper','/opt/cluster/bin/qsub','/bin/ssh'):
        path=Path(name)
        if path.exists():bindings[str(path.resolve())]=str(setup_ssh if name=='/bin/ssh' and setup_ssh else lsf)
    bindings[str(Path('/etc/os-release').resolve())]=str(release)
    for name in ('/usr/bin/getconf','/bin/getconf'):
        if Path(name).exists():bindings[str(Path(name).resolve())]=str(getconf)
    # Never expose existing production tmux sockets to this fixture. If this
    # directory is absent there are no existing sockets to hide.
    sockets=Path('/tmp/cam-sockets')
    if sockets.is_dir():
        private=SITE/'sockets';private.mkdir(mode=0o700)
        bindings[str(sockets.resolve())]=str(private)
    (SITE/'bindings.json').write_text(json.dumps(bindings))


def main():
    global BINARY,MODE,SOURCE,SITE
    if sys.argv[1]=='--inside':
        BINARY,MODE,SOURCE,temporary=sys.argv[2:];root=Path(temporary);SITE=root/'site'
        subprocess.run(['mount','--make-rprivate','/'],check=True)
        for target,fixture in json.loads((SITE/'bindings.json').read_text()).items():
            subprocess.run(['mount','--bind',fixture,target],check=True)
        # Reap detached fixture descendants rather than leaving them with PID 1.
        assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
        signal.signal(signal.SIGALRM,transport.deadline);signal.alarm(180)
        if MODE in ('battach','ssh','qsub'):remote(root,MODE)
        elif MODE.startswith('management-'):
            import management
            management.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('archive-'):
            import archive_fixture
            archive_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('registry-'):
            import registry_fixture
            registry_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('legacy-'):
            import legacy_launcher
            legacy_launcher.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('resume-'):
            import resume_fixture
            resume_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('maintenance-'):
            import maintenance_fixture
            maintenance_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('message-'):
            import message_fixture
            message_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('scheduler-'):
            import scheduler_fixture
            scheduler_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('sdk-'):
            import server_sdk_fixture
            server_sdk_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('setup-'):
            import server_setup_fixture
            server_setup_fixture.run(root,MODE,sys.modules[__name__])
        elif MODE.startswith('transition-'):
            import transition_fixture
            transition_fixture.run(root,MODE,sys.modules[__name__])
        else:{'manual':manual,'recovered':recovered,'guards':guards,'rollback':rollback,'api':api}[MODE](root)
        until(lambda:(reap() or not private_processes(root)),6)
        signal.alarm(0);print('PASS '+MODE)
        return
    BINARY,MODE,SOURCE=sys.argv[1:]
    with tempfile.TemporaryDirectory(prefix='camc-launcher-control-') as temporary:
        root=Path(temporary);prepare(root)
        def identity(path):
            stat=Path(path).stat()
            return stat.st_dev,stat.st_ino,None if Path(path).is_dir() else stat.st_size
        targets={p:identity(p) for p in json.loads((SITE/'bindings.json').read_text())}
        try:
            subprocess.run(['unshare','-Urm','--',sys.executable,'-B',__file__,'--inside',BINARY,MODE,SOURCE,str(root)],check=True,timeout=210)
        finally:
            reclaim(root)
            for p,before in targets.items():assert identity(p)==before


if __name__=='__main__':main()
