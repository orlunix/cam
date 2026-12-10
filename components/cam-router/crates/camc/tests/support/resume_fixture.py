"""Resume policy with real tmux/native workers and private tool/LSF stand-ins."""
import hashlib
import json
import subprocess
import sys
import uuid


def selector():
    return str(uuid.uuid4())


def assert_resumed(s, agent, session, prompt=''):
    record=s.wait(agent,lambda r:r.get('phase')=='started')
    argv=s.starts()[-1]['argv']
    assert argv.count('--resume')==1 and argv[argv.index('--resume')+1]==session,argv
    assert '--session-id' not in argv and record['session_id']==session
    assert record['task']['tool_session_id']==session
    if prompt:
        assert argv.count(prompt)==1 and record['task']['prompt_in_command']
    return record


def local(root,h):
    h.site('self')
    for tool in ('claude','codex'):
        with h.Session(root/tool,tool) as s:
            session=selector();agent=s.start(manual=False,prompt='FOLLOWUP_TASK',extra=('--resume',session))
            if tool=='claude':
                first=assert_resumed(s,agent,session,'FOLLOWUP_TASK')
            else:
                first=s.wait(agent,lambda r:r.get('phase')=='started')
                assert '--resume' not in s.starts()[-1]['argv'] and session not in s.starts()[-1]['argv']
            assert len(s.starts())==1
            s.checked('reboot',agent)
            second=s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=first['launch_id'])
            argv=s.starts()[-1]['argv']
            assert len(s.starts())==2 and '--resume' not in argv and session not in argv and 'FOLLOWUP_TASK' not in argv
            if tool=='claude':
                assert argv.count('--session-id')==1 and second['session_id']!=session


def legacy(root,h):
    import legacy_launcher
    h.site('self')
    with h.Session(root/'legacy') as s:
        session=selector();agent=s.start(prompt='PENDING_FOLLOWUP',extra=('--resume',session))
        pending=legacy_launcher.legacy(s,agent)
        assert pending['resume_session']==session and s.inspect(agent)['manual_waiting']
        (s.home/'fail-dispatch').write_text('paste')
        path=s.home/('.cam/pids/'+agent+'.launch.json');before=path.read_bytes()
        assert s.run('launcher','--agent',agent).returncode!=0 and path.read_bytes()==before
        assert not s.starts()
        owner=subprocess.Popen([str(s.home/'bin/claude'),'--resume',session],env=s.env(),
            stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            h.until(lambda:s.starts())
            s.checked('launcher','--agent',agent)
            s.wait(agent,lambda r:(r.get('runtime') or {}).get('manual_launcher')=='waiting')
            s.empty(agent)
            assert s.inspect(agent)['manual_waiting']
            pending=json.loads(path.read_bytes())
            assert pending['options']['resume_session']==session
            assert s.record(agent)['status']=='alive' and s.record(agent)['phase']=='initializing'
            assert len(s.starts())==1 and owner.poll() is None
        finally:
            owner.terminate();owner.wait(timeout=5);owner.stdin.close()
        s.checked('launcher','--agent',agent)
        first=assert_resumed(s,agent,session,'PENDING_FOLLOWUP')
        assert first['runtime']['custom_launch']['tool_launcher']=='manual'
        s.checked('stop',agent);s.empty(agent)
        panes=s.panes(agent)
        # Bare launcher recovery uses saved launch settings and a new session,
        # never the old run request's resume selector or prompt.
        (s.home/'fail-once').touch()
        s.checked('launcher','--agent',agent)
        failed=s.wait(agent,lambda r:r.get('state')=='failed');s.empty(agent)
        # An attempted tool execution is a failed launch, not a pending
        # preparation retry; another launcher invocation starts fresh.
        assert failed['launch_id']!=first['launch_id'] and not path.exists()
        s.checked('launcher','--agent',agent)
        second=s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=failed['launch_id'])
        assert len(s.starts())==3 and s.panes(agent)==panes
        assert '--resume' not in s.starts()[-1]['argv'] and second['session_id']!=session


def guards(root,h):
    h.site('self')
    with h.Session(root/'guards') as s:
        session=selector()
        # Source-era Claude process: no native lease, so /proc evidence must
        # still prevent another writer. Never signal it from the implementation.
        owner=subprocess.Popen([str(s.home/'bin/claude'),'--resume',session],env=s.env(),
            stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            h.until(lambda:s.starts())
            failed=s.start(manual=False,extra=('--resume',session))
            s.wait(failed,lambda r:r.get('state')=='failed');s.empty(failed)
            assert len(s.starts())==1 and owner.poll() is None
            assert str(owner.pid).encode() in s.checked('capture',failed).stdout
        finally:
            owner.terminate();owner.wait(timeout=5);owner.stdin.close()
        # A shell/Python argument containing the same selector is not a writer.
        unrelated=subprocess.Popen([sys.executable,'-c','import time;time.sleep(90)',session],env=s.env())
        try:
            agent=s.start(manual=False,extra=('--resume',session));assert_resumed(s,agent,session)
            assert unrelated.poll() is None
            s.checked('stop',agent);s.empty(agent)
        finally:
            unrelated.terminate();unrelated.wait(timeout=5)
        baseline=len(s.starts());same=selector()
        # Both public CLI calls return after tmux creation. Only one worker may
        # claim the session; failure remains visible in the loser's pane.
        first=s.start(manual=False,extra=('--resume',same))
        second=s.start(manual=False,extra=('--resume',same))
        h.until(lambda:sum(r.get('phase')=='started' for r in (s.record(first),s.record(second)))==1
            and sum(r.get('state')=='failed' for r in (s.record(first),s.record(second)))==1)
        winner=next(a for a in (first,second) if s.record(a).get('phase')=='started')
        assert len(s.starts())==baseline+1
        s.checked('stop',winner);s.empty(winner)
        again=s.start(manual=False,extra=('--resume',same));assert_resumed(s,again,same)
        assert len(s.starts())==baseline+2
        s.checked('stop',again);s.empty(again)
        # Runtime preparation fails after taking the lease; drop must release it.
        session=selector();failed=s.start(manual=False,extra=('--resume',session,'--isolate-tool-home','1'))
        s.wait(failed,lambda r:r.get('state')=='failed');s.empty(failed)
        agent=s.start(manual=False,extra=('--resume',session));assert_resumed(s,agent,session)
        s.checked('stop',agent);s.empty(agent)
        # An unsafe lock path may not alter another file or start a tool.
        session=selector();path=s.home/('.cam/pids/session-locks/'+hashlib.sha256(session.encode()).hexdigest()+'.lock')
        target=s.home/'user-file';target.write_text('KEEP');path.symlink_to(target)
        before=len(s.starts());failed=s.start(manual=False,extra=('--resume',session))
        s.wait(failed,lambda r:r.get('state')=='failed');s.empty(failed)
        assert len(s.starts())==before and target.read_text()=='KEEP' and path.is_symlink()


def transports(root,h):
    for method in ('self','battach','ssh','qsub'):
        h.site(method)
        with h.Session(root/method,current=method=='self') as s:
            session=selector();agent=s.start(extra=('--resume',session))
            s.checked('launcher','--agent',agent)
            record=assert_resumed(s,agent,session)
            if method=='self':assert record['runtime']['launch_mode']=='current_autorun_allocation'
            else:assert record['runtime']['launcher']['transport']==method
            assert len(s.starts())==1


def api(root,h):
    import managed_api as m
    m.BINARY,m.SOURCE=h.BINARY,h.SOURCE
    m.transport.BINARY,m.transport.SOURCE=h.BINARY,h.SOURCE
    h.site('self')
    class CurrentSession(m.Session):
        def env(self):
            env=super().env();env['LSB_JOBID']='123';return env
    with m.transport.Upstream() as upstream:
        with m.Session(root/'api',upstream) as s:
            session=selector();agent=s.start('claude','--api','glm52','--resume',session)
            first=s.wait(agent,lambda r:r.get('phase')=='started')
            argv=json.loads((s.home/'tool-info.json').read_text())['argv']
            assert argv.count('--resume')==1 and session in argv and '--session-id' not in argv
            assert first['session_id']==session and first['api']['proxy_pid']
            s.checked('reboot',agent)
            second=s.wait(agent,lambda r:r.get('phase')=='started' and r['launch_id']!=first['launch_id'])
            argv=json.loads((s.home/'tool-info.json').read_text())['argv']
            assert '--resume' not in argv and '--session-id' in argv and second['session_id']!=session
            assert second['api']['proxy_pid']!=first['api']['proxy_pid']
            s.secrets_absent(m.DUMMY)
        h.reap()
        # User stop wins while selected manual preparation is still fetching
        # a catalog. The retry path may not recreate its request or revive it.
        with CurrentSession(root/'cancel',upstream,enabled=False) as s:
            upstream.block_catalog=True;upstream.release.clear();upstream.catalog_seen.clear()
            try:
                agent=s.start('claude','--api','glm52','--resume',selector(),'--tool-launcher','manual')
                h.until(lambda:b'Saved settings are reused' in s.checked('capture',agent).stdout)
                h.until(lambda:s.run('launcher','--agent',agent).returncode==0)
                assert upstream.catalog_seen.wait(5)
                worker=s.record(agent)['runtime']['worker_identity']['pid']
                s.checked('stop',agent)
            finally:
                upstream.release.set()
            h.until(lambda:(h.reap() or not h.live(worker)))
            assert s.record(agent)['state']=='stopped' and s.record(agent)['status']=='dead'
            assert not (s.home/('.cam/pids/'+agent+'.launch.json')).exists()
            assert not (s.home/'tool-info.json').exists()
            s.no_proxy();s.secrets_absent(m.DUMMY)
        h.reap()


def run(root,mode,h):
    {'resume-local':local,'resume-legacy':legacy,'resume-guards':guards,
     'resume-transports':transports,'resume-api':api}[mode](root,h)
