"""Scheduler e2e fixtures: private HOME/TMPDIR, real native processes and tmux.

The parent launcher harness provides a mount namespace, LSF/SSH stand-ins and a
subreaper. No installed scheduler, crontab, real agent or live tool is touched.
"""
import datetime
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import management


def session_type(fixture):
    Parent=management.session_type(fixture)
    class Session(Parent):
        def env(self):
            env=super().env();temporary=self.home/'runtime';temporary.mkdir(exist_ok=True)
            env['TMPDIR']=str(temporary);return env
        def state_path(self):return Path(self.env()['TMPDIR'])/('camc-'+str(os.getuid()))/'cron/state.json'
        def scheduler(self):
            path=self.state_path();return json.loads(path.read_text()) if path.exists() else {}
        def stop_scheduler(self):
            state=self.scheduler();pid=state.get('pid');generation=state.get('generation')
            if not pid or not fixture.live(pid):return
            command=Path('/proc/%s/cmdline'%pid).read_bytes().split(b'\0')
            environment=Path('/proc/%s/environ'%pid).read_bytes().split(b'\0')
            assert command[1:3]==[b'_cron_scheduler',generation.encode()] and (b'HOME='+str(self.home).encode()) in environment
            identity=state.get('identity')
            if identity:assert int(Path('/proc/%s/stat'%pid).read_text().rsplit(')',1)[1].split()[19])==identity['start_ticks']
            os.kill(pid,signal.SIGTERM);fixture.until(lambda:not fixture.live(pid),4);fixture.reap()
        def close(self):
            self.stop_scheduler();super().close()
    return Session


def runs(s):
    path=s.home/'.cam/cron/runs.jsonl'
    return [json.loads(row) for row in path.read_text().splitlines() if row.startswith('{')] if path.exists() else []


def jobs(s):
    return [json.loads(path.read_text()) for path in sorted((s.home/'.cam/cron/jobs.d').glob('*.json'))]


def job_path(s,job):return s.home/('.cam/cron/jobs.d/'+job['id']+'.json')


def past(s,job,number=1):
    job=dict(job);job['host']=socket.gethostname();job['schedule']=dict(job['schedule']);job['schedule']['next_due_at']='2000-01-%02dT00:00:00+00:00'%number
    job_path(s,job).write_text(json.dumps(job));return job


def add(s,*args):
    result=s.checked('cron','add','--host','foreign-fixture-host','--name','Job '+str(len(runs(s)))+' '+str(len(jobs(s))),'--every','1h','--no-expire',*args)
    jid=result.stdout.decode().strip().rsplit('(',1)[1].rstrip(')')
    return next(job for job in jobs(s) if job['id']==jid)


def terminal(s,fixture,job_id,event=None):
    def done():
        found=[r for r in runs(s) if r.get('job_id')==job_id and r.get('event') in ('run_succeeded','run_failed','run_timed_out')]
        return found[-1] if found and (event is None or found[-1]['event']==event) else None
    return fixture.until(done,8)


def parity(root,fixture):
    Session=session_type(fixture)
    with Session(root/'parity') as s:
        reference_home=s.home/'reference';(reference_home/'.cam').mkdir(parents=True)
        def reference(args,record=None,loop=False):
            env=s.env();env['HOME']=str(reference_home)
            setup="import sys;from datetime import datetime;sys.path.insert(0,sys.argv.pop(1));from camc_pkg import cron,cron_loop,cli;cli.ensure_cron_scheduler=lambda **kw:None;"
            if record:
                setup+="now=datetime.fromisoformat(%r);cron._now_local=lambda:now;cron_loop._now_local=lambda:now;cron._new_job_id=lambda:%r;cron_loop._new_loop_id=lambda:%r;"%(record['state']['created_at'],record['id'],record['id'])
            return subprocess.run([sys.executable,'-B','-c',setup+'cli.main()',fixture.SOURCE,*args],env=env,capture_output=True,timeout=20)
        work=s.home/'work dir';work.mkdir()
        for name,extra in [('interval',('--every','30m','--ttl-days','2')),('daily',('--daily','9:05','--no-expire')),('once',('--at','2030-01-01T10:00:00-07:00','--max-attempts','5'))]:
            args=('cron','add','--host','foreign-fixture-host','--name',name,'--cwd',str(work),*extra,'--','literal','argument with spaces','--','你好 $HOME')
            actual=s.checked(*args);jid=actual.stdout.decode().strip().rsplit('(',1)[1].rstrip(')');record=json.loads((s.home/('.cam/cron/jobs.d/'+jid+'.json')).read_text());expected=reference(args,record)
            assert expected.returncode==0 and actual.stdout==expected.stdout,(actual.stdout,expected.stdout,expected.stderr)
            source=json.loads((reference_home/('.cam/cron/jobs.d/'+jid+'.json')).read_text());assert record==source,(record,source)
            assert record['command']['argv']==['literal','argument with spaces','--','你好 $HOME']
        for args in [('cron','list'),('cron','list','--json')]:
            actual=s.checked(*args);expected=reference(args);assert expected.returncode==0
            assert (json.loads(actual.stdout)==json.loads(expected.stdout)) if '--json' in args else actual.stdout==expected.stdout,(actual.stdout,expected.stdout)
        owner={'id':'owner001','name':'Loop Owner','status':'alive','state':'idle','hostname':'foreign-fixture-host','tmux_session':'cam-owner001'}
        for home in (s.home,reference_home):(home/'.cam/agents.json').write_text(json.dumps([owner]))
        args=('cron','add','--loop','--owner','Loop Owner','--name','Loop','--every','15m','--prompt','prompt\n你好')
        actual=s.checked(*args);record=json.loads((s.home/'.cam/loops/owner001/agent.loop.json').read_text())['loops'][0];expected=reference(args,record)
        assert expected.returncode==0 and actual.stdout==expected.stdout,(actual.stdout,expected.stdout,expected.stderr)
        assert record==json.loads((reference_home/'.cam/loops/owner001/agent.loop.json').read_text())['loops'][0]
        for args in [('cron','list','--loop','--owner','Loop Owner','--json'),('cron','list','--loop','--owner','Loop Owner'),('cron','list','--loop','--owner','unknown','--json')]:
            actual=s.run(*args);expected=reference(args);assert actual.returncode==expected.returncode
            assert (json.loads(actual.stdout)==json.loads(expected.stdout)) if '--json' in args else actual.stdout==expected.stdout,(actual.stdout,expected.stdout)
        for args in [('cron','add','--name','bad','--every','0m','--shell','true'),('cron','add','--name','bad','--every','1h','--owner','owner001','--shell','true'),('cron','add','--name','bad','--every','1h'),('cron','add','--loop','--name','bad','--every','1h','--prompt','x')]:
            actual=s.run(*args);expected=reference(args);assert actual.returncode==expected.returncode==1,(args,actual.stdout,actual.stderr,expected.stderr)
        # List/rm for foreign work never needs a daemon or system crontab.
        assert not s.scheduler()
        result=s.checked('cron','rm','--loop','--owner','Loop Owner','Loop');assert b'removed agent loop' in result.stdout
        assert not json.loads((s.home/'.cam/loops/owner001/agent.loop.json').read_text())['loops']


def execute(root,fixture):
    Session=session_type(fixture)
    with Session(root/'run') as s:
        action=s.home/'action.py';marker=s.home/'argv.json'
        action.write_text('import json,sys\nfrom pathlib import Path\nPath(sys.argv[1]).write_text(json.dumps(sys.argv[2:],ensure_ascii=False))\nprint("STDOUT_NATIVE")\nprint("STDERR_NATIVE",file=sys.stderr)\n')
        job=add(s,'--',sys.executable,str(action),str(marker),'literal $HOME; touch MUST_NOT_EXIST','--','你好')
        job=past(s,job);job['schedule']['type']='once';job_path(s,job).write_text(json.dumps(job))
        began=time.monotonic();s.checked('cron','tick');assert time.monotonic()-began<2
        event=terminal(s,fixture,job['id']);assert event['event']=='run_succeeded'
        assert json.loads(marker.read_text())==['literal $HOME; touch MUST_NOT_EXIST','--','你好']
        assert not (s.home/'MUST_NOT_EXIST').exists()
        # The terminal event is published before successful-once archival.
        fixture.until(lambda:not job_path(s,job).exists(),3)
        log=s.home/('.cam/cron/logs/'+event['run_id']+'.log');assert all(v in log.read_text() for v in ('STDOUT_NATIVE','STDERR_NATIVE')) and log.stat().st_mode&0o777==0o600
        before=marker.stat().st_mtime_ns;s.checked('cron','run',event['run_id']);assert marker.stat().st_mtime_ns==before
        failed=add(s,'--max-attempts','2','--shell','exit 17');failed=past(s,failed);s.checked('cron','tick');terminal(s,fixture,failed['id'],'run_failed')
        fixture.until(lambda:json.loads(job_path(s,failed).read_text())['state']['attempts']==1)
        failed=past(s,json.loads(job_path(s,failed).read_text()),2);s.checked('cron','tick');fixture.until(lambda:not job_path(s,failed).exists())
        assert sum(r.get('event')=='run_failed' and r.get('job_id')==failed['id'] for r in runs(s))==2
        descendants=s.home/'descendant'
        script=s.home/'timeout.py';script.write_text('import subprocess,time\nfrom pathlib import Path\np=subprocess.Popen(["/bin/sleep","30"])\nPath('+repr(str(descendants))+').write_text(str(p.pid))\ntime.sleep(30)\n')
        timeout=add(s,'--name','timeout/job','--timeout','1','--max-attempts','1','--',sys.executable,str(script));timeout=past(s,timeout);s.checked('cron','tick')
        event=terminal(s,fixture,timeout['id'],'run_timed_out');assert event['exit_code']==124
        child=int(descendants.read_text());fixture.until(lambda:not fixture.live(child));fixture.reap()
        # Source and native publish the terminal event before recycling the job.
        fixture.until(lambda:not job_path(s,timeout).exists(),3)
        missing=s.run('cron','run','missing-run')
        assert missing.returncode==1,(missing.returncode,missing.stdout,missing.stderr)


def tick(root,fixture):
    Session=session_type(fixture)
    with Session(root/'tick') as s:
        marker=s.home/'executions';gate=s.home/'release';ready=s.home/'ready'
        command='printf x >> '+str(marker)+'; touch '+str(ready)+'; while [ ! -f '+str(gate)+' ]; do /bin/sleep .02; done'
        job=past(s,add(s,'--timeout','5','--shell',command))
        children=[subprocess.Popen([fixture.BINARY,'cron','tick'],env=s.env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        results=[child.communicate(timeout=10) for child in children];assert all(child.returncode==0 for child in children),results
        fixture.until(ready.exists);queued=[r for r in runs(s) if r.get('event')=='run_queued'];assert len(queued)==1
        rid=queued[0]['run_id'];s.checked('cron','run',rid);assert marker.read_text()=='x'
        s.checked('cron','rm',job['id']);gate.touch();terminal(s,fixture,job['id']);assert not job_path(s,job).exists()
        assert len([r for r in runs(s) if r.get('event')=='run_started'])==1


def daemon(root,fixture):
    Session=session_type(fixture)
    with Session(root/'daemon') as s:
        s.checked('cron','add','--name','future','--every','1h','--shell','true')
        fixture.until(lambda:s.scheduler().get('pid') and fixture.live(s.scheduler()['pid']))
        fixture.until(lambda:(s.home/'.cam/cron/state.json').exists());first=s.scheduler();saved=jobs(s)[0]
        s.checked('cron','list','--json');assert s.scheduler()['pid']==first['pid']
        duplicate=subprocess.run([fixture.BINARY,'_cron_scheduler',first['generation']],env=s.env(),capture_output=True,timeout=5);assert duplicate.returncode==0 and s.scheduler()['pid']==first['pid']
        s.stop_scheduler();s.checked('heal');fixture.until(lambda:s.scheduler().get('pid')!=first['pid'] and fixture.live(s.scheduler()['pid']));second=s.scheduler()
        s.checked('upgrade');fixture.until(lambda:s.scheduler().get('pid')!=second['pid'] and fixture.live(s.scheduler()['pid']));third=s.scheduler()
        assert not fixture.live(second['pid']) and job_path(s,saved).exists()
        s.stop_scheduler()
        with subprocess.Popen(['/bin/sleep','90'],env=s.env()) as innocent:
            s.state_path().write_text(json.dumps({'pid':innocent.pid,'generation':'reused-innocent-pid'}))
            children=[subprocess.Popen([fixture.BINARY,'cron','list','--json'],env=s.env(),stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(3)]
            result=[child.communicate(timeout=10) for child in children];assert all(child.returncode==0 for child in children),result
            fixture.until(lambda:s.scheduler().get('pid')!=innocent.pid and fixture.live(s.scheduler()['pid']))
            assert innocent.poll() is None
            innocent.terminate();innocent.wait(timeout=5)
        assert s.scheduler()['generation'] not in (first['generation'],second['generation'],third['generation'])


def loops(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'loop') as s:
        agent=management.start(s);management.ready(s,agent,fixture);s.wait(agent,lambda r:r['state']=='idle')
        s.checked('cron','add','--loop','--owner',agent,'--name','real prompt','--at','2000-01-01T00:00:00Z','--prompt','LOOP_NATIVE_ONE')
        path=s.home/('.cam/loops/'+agent+'/agent.loop.json')
        fixture.until(lambda:json.loads(path.read_text())['loops'][0]['state']['last_status']=='sent')
        loop=json.loads(path.read_text())['loops'][0];assert loop['state']['last_msg_id']
        fixture.until(lambda:'LOOP_NATIVE_ONE' in (s.home/'commands').read_text());assert (s.home/'commands').read_text().count('LOOP_NATIVE_ONE')==1
        listed=json.loads(s.checked('cron','list','--loop','--owner',agent,'--json').stdout);assert listed['loops'][0]['last_run_id']==loop['state']['last_msg_id']
        s.stop_scheduler();s.checked('cron','rm','--loop','--owner',agent,'real prompt');assert not json.loads(path.read_text())['loops']
        virtual={'id':'virtual1','name':'Virtual','hostname':'foreign-fixture-host','status':'alive','state':'running','tmux_session':'not-a-real-session'}
        registry=s.home/'.cam/agents.json';existing=json.loads(registry.read_text());existing.append(virtual);registry.write_text(json.dumps(existing))
        s.checked('cron','add','--loop','--owner','virtual1','--name','guard','--at','2000-01-01T00:00:00Z','--prompt','MUST_NOT_SEND','--max-attempts','1')
        target=s.home/'.cam/loops/virtual1/agent.loop.json';before=target.read_bytes();s.checked('cron','tick');assert target.read_bytes()==before
        virtual['state']='idle';registry.write_text(json.dumps([*existing[:-1],virtual]));s.checked('cron','tick');assert target.read_bytes()==before
        registry.write_text(json.dumps(existing[:-1]));s.checked('cron','tick');assert target.read_bytes()==before
        fail_tmux=s.home/'bin/failing-tmux';fail_tmux.write_text('#!/bin/sh\nexit 1\n');fail_tmux.chmod(0o700)
        virtual.update(hostname=socket.gethostname(),tmux_bin=str(fail_tmux));registry.write_text(json.dumps([*existing[:-1],virtual]));envelope=json.loads(target.read_text());envelope['loops'][0]['owner']['hostname']=socket.gethostname();target.write_text(json.dumps(envelope))
        s.checked('cron','tick');updated=json.loads(target.read_text())['loops'][0];assert updated['enabled'] is False and updated['state']['last_status']=='recycled_too_many_failures'


def guards(root,fixture):
    Session=session_type(fixture)
    with Session(root/'guards') as s:
        foreign=add(s,'--shell','touch MUST_NOT_EXECUTE');foreign['policy']['expires_at']='2000-01-01T00:00:00Z';job_path(s,foreign).write_text(json.dumps(foreign));before=job_path(s,foreign).read_bytes();s.checked('cron','tick');assert job_path(s,foreign).read_bytes()==before
        job=past(s,add(s,'--shell','touch MUST_NOT_EXECUTE'));config=s.home/'.cam/cron/config.json';config.write_text('{broken');s.checked('cron','tick');assert not (s.home/'MUST_NOT_EXECUTE').exists();assert json.loads((s.home/'.cam/cron/state.json').read_text())['last_tick_status']=='error'
        config.write_text(json.dumps({'enabled':False}));s.checked('cron','tick');assert json.loads((s.home/'.cam/cron/state.json').read_text())['last_tick_status']=='disabled'
        config.write_text('{}');corrupt=s.home/'.cam/cron/jobs.d/broken.json';corrupt.write_text('{broken');s.checked('cron','tick');assert s.run('cron','list','--json').returncode==1
        assert corrupt.read_text()=='{broken' and job_path(s,job).exists() and not (s.home/'MUST_NOT_EXECUTE').exists();corrupt.unlink()
        runtime=s.state_path().parent;runtime.mkdir(parents=True,exist_ok=True)
        with (runtime/'tick.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);s.checked('cron','tick')
        assert runs(s)[-1]['event']=='tick_skipped_locked'
        # Recycle only this node's expired jobs and keep archival data.
        job['policy']['expires_at']='2000-01-01T00:00:00Z';job_path(s,job).write_text(json.dumps(job));s.checked('cron','tick');assert not job_path(s,job).exists() and job_path(s,foreign).exists()
        assert list((s.home/'.cam/cron/archive').glob('*.json'))



def unix_paths(root,fixture):
    """Exercise the public CLI, ordinary JSON schema and actual subprocess."""
    import shlex
    Session=session_type(fixture)
    with Session(root/'unix-paths') as s:
        reference_home=s.home/'reference'
        (reference_home/'.cam').mkdir(parents=True)
        def reference(args,record=None):
            env=s.env();env['HOME']=str(reference_home)
            setup="import sys;from datetime import datetime;sys.path.insert(0,sys.argv.pop(1));from camc_pkg import cron,cron_loop,cli;cli.ensure_cron_scheduler=lambda **kw:None;"
            if record:
                setup+="now=datetime.fromisoformat(%r);cron._now_local=lambda:now;cron_loop._now_local=lambda:now;cron._new_job_id=lambda:%r;cron_loop._new_loop_id=lambda:%r;"%(record['state']['created_at'],record['id'],record['id'])
            return subprocess.run([sys.executable,'-B','-c',setup+'cli.main()',fixture.SOURCE,*args],env=env,capture_output=True,timeout=20)
        work=s.home/os.fsdecode(b'workspace-\xff');work.mkdir()
        executable=s.home/os.fsdecode(b'program-\xfe')
        marker=s.home/'literal-argv'
        executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$PWD\" \"$@\" > "+shlex.quote(str(marker))+"\n")
        executable.chmod(0o700)
        argument=os.fsdecode(b'argument-\xfd $HOME; touch MUST_NOT_EXECUTE')
        job_name=os.fsdecode(b'Unix \xff argv')
        args=('cron','add','--host','foreign-fixture-host','--name',job_name,'--every','1h','--no-expire','--cwd',str(work),'--',str(executable),argument,'--')
        native=s.checked(*args)
        job=next(j for j in jobs(s) if j['name']==job_name)
        expected=reference(args,job)
        assert expected.returncode==0 and expected.stdout==native.stdout,(native.stdout,expected.stderr)
        assert json.loads((reference_home/('.cam/cron/jobs.d/'+job['id']+'.json')).read_text())==job
        assert job['command']['cwd']==str(work)
        assert job['command']['argv']==[str(executable),argument,'--']
        extension={'byte'+os.fsdecode(b'\xff'):[184467440737095516160,'\ud800']}
        job['extension']=extension
        job=past(s,job);job['schedule']['type']='once'
        job_path(s,job).write_text(json.dumps(job))
        s.checked('cron','tick')
        terminal(s,fixture,job['id'],'run_succeeded')
        fixture.until(lambda:not job_path(s,job).exists(),3)
        assert marker.read_bytes()==os.fsencode(str(work)+'\n'+argument+'\n--\n')
        assert not (work/'MUST_NOT_EXECUTE').exists()
        archived=next(json.loads(p.read_text()) for p in (s.home/'.cam/cron/archive').glob('*.json') if json.loads(p.read_text())['id']==job['id'])
        assert archived['command']==job['command'] and archived['extension']==extension

        # A byte-valued current directory also needs the ordinary default.
        previous=os.getcwd()
        try:
            os.chdir(work)
            s.checked('cron','add','--host','foreign-fixture-host','--name','Default cwd','--in','1h','--','/bin/true')
        finally:
            os.chdir(previous)
        assert next(j for j in jobs(s) if j['name']=='Default cwd')['command']['cwd']==str(work)

        shell_marker=work/os.fsdecode(b'shell-\xfc')
        shell='printf shell-ok > '+shlex.quote(str(shell_marker))
        shell_job=add(s,'--name','Unix shell','--shell',shell)
        assert shell_job['command']['shell']==shell
        shell_job=past(s,shell_job)
        s.checked('cron','tick')
        terminal(s,fixture,shell_job['id'],'run_succeeded')
        assert shell_marker.read_bytes()==b'shell-ok'

        owner={'id':'owner001','name':os.fsdecode(b'Owner-\xfe'),'status':'alive','state':'idle','hostname':'foreign-fixture-host','tmux_session':os.fsdecode(b'cam-owner-\xfd'),'context_path':str(work)}
        for home in (s.home,reference_home):
            (home/'.cam/agents.json').write_text(json.dumps([owner]))
        prompt=s.home/os.fsdecode(b'prompt-\xfb.txt')
        prompt.write_bytes(b'FIRST\r\nSECOND\rTHIRD\n')
        loop_name=os.fsdecode(b'File loop-\xfc')
        args=('cron','add','--loop','--owner',owner['name'],'--name',loop_name,'--every','1h','--prompt-file',str(prompt))
        native=s.checked(*args)
        envelope=json.loads((s.home/'.cam/loops/owner001/agent.loop.json').read_text())
        loop=envelope['loops'][0]
        expected=reference(args,loop)
        assert expected.returncode==0 and expected.stdout==native.stdout,(native.stdout,expected.stderr)
        assert loop==json.loads((reference_home/'.cam/loops/owner001/agent.loop.json').read_text())['loops'][0]
        assert loop['action']['text']=='FIRST\nSECOND\nTHIRD\n'
        listed=json.loads(s.checked('cron','list','--loop','--owner','owner001','--json').stdout)
        assert listed['loops'][0]['prompt']==loop['action']['text']
        invalid=[
            ('cron','add','--name','not-loop','--every','1h','--prompt-file',str(prompt),'--shell','true'),
            ('cron','add','--loop','--name','missing-file','--owner','owner001','--every','1h','--prompt-file',str(prompt)+'-missing')]
        for args in invalid:
            native=s.run(*args);expected=reference(args)
            assert native.returncode==expected.returncode==1,(args,native.stderr,expected.stderr)
        assert not s.scheduler()

        for args in [('cron','list','--loop','--owner',owner['name']),
                     ('cron','list','--loop','--owner',owner['name'],'--json')]:
            actual=s.checked(*args);expected=reference(args)
            assert expected.returncode==0,(args,expected.stderr)
            assert (json.loads(actual.stdout.decode('utf-8','surrogateescape'))==json.loads(expected.stdout.decode('utf-8','surrogateescape'))) if '--json' in args else actual.stdout==expected.stdout,(actual.stdout,expected.stdout)
        args=('cron','rm','--loop','--owner',owner['name'],loop_name)
        actual=s.checked(*args);expected=reference(args)
        # Python removes this record, then its UTF-8-only event writer raises.
        # Native keeps the accepted name bytes through successful removal.
        assert expected.returncode==1 and b'UnicodeEncodeError' in expected.stderr,expected
        assert os.fsencode(loop_name) in actual.stdout
        assert not json.loads((reference_home/'.cam/loops/owner001/agent.loop.json').read_text())['loops']
        archive=list((s.home/'.cam/loops/owner001/archive').glob('*.json'))
        assert len(archive)==1 and loop_name in archive[0].name
        assert json.loads(archive[0].read_text())['owner']['agent_name']==owner['name']
        raw_name=os.fsdecode(b'Job-\xfb')
        args=('cron','add','--host','foreign-fixture-host','--name',raw_name,'--every','1h','--shell','true')
        actual=s.checked(*args);job=next(j for j in jobs(s) if j['name']==raw_name)
        expected=reference(args,job)
        assert expected.returncode==0 and actual.stdout==expected.stdout
        # Keep source records aligned after the native-only execution checks.
        source_jobs=reference_home/'.cam/cron/jobs.d'
        for path in source_jobs.glob('*.json'):path.unlink()
        for item in jobs(s):
            item['host']='foreign-fixture-host'
            job_path(s,item).write_text(json.dumps(item))
            (source_jobs/(item['id']+'.json')).write_text(json.dumps(item))
        for args in [('cron','list'),('cron','list','--json')]:
            actual=s.checked(*args);expected=reference(args)
            assert expected.returncode==0,(args,expected.stderr)
            assert (json.loads(actual.stdout.decode('utf-8','surrogateescape'))==json.loads(expected.stdout.decode('utf-8','surrogateescape'))) if '--json' in args else actual.stdout==expected.stdout,(actual.stdout,expected.stdout)
        args=('cron','rm',raw_name)
        actual=s.checked(*args);expected=reference(args)
        assert expected.returncode==0 or (expected.returncode==1 and b'UnicodeEncodeError' in expected.stderr),expected
        if expected.returncode==0:assert actual.stdout==expected.stdout
        assert os.fsencode(raw_name) in actual.stdout
        assert any(raw_name in path.name for path in (s.home/'.cam/cron/archive').glob('*.json'))
        assert not s.scheduler()


def run(root,mode,fixture):
    {'scheduler-parity':parity,'scheduler-run':execute,'scheduler-tick':tick,'scheduler-daemon':daemon,'scheduler-loop':loops,'scheduler-guards':guards,'scheduler-unix':unix_paths}[mode](root,fixture)
