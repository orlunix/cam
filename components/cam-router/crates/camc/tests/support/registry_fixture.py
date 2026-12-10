"""Native add/prune/migrate and legacy ownership in the private tmux harness."""
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import types

import management

SID='11111111-2222-3333-4444-555555555555'

def session_type(fixture):
    Parent=management.session_type(fixture)
    class Session(Parent):
        def run(self,*args):
            result=subprocess.run([fixture.BINARY]+list(args),cwd=self.home,env=self.env(),capture_output=True,timeout=40)
            fixture.reap();return result
        def tmux(self,agent,*args):
            record=self.record(agent)
            path=record.get('tmux_socket') or str(Path('/tmp/cam-sockets')/(record['tmux_session']+'.sock'))
            return subprocess.run([str(fixture.SITE/'host-tmux'),'-u','-S',path]+list(args),env=self.env(),capture_output=True,check=True)
    return Session

def external(session,fixture,name='external-agent'):
    path=Path('/tmp/cam-sockets')/(name+'.sock')
    command=shlex.join([str(session.home/'bin/claude'),'--session-id',SID])
    subprocess.run([str(fixture.SITE/'host-tmux'),'-S',str(path),'new-session','-d','-s',name,'-c',str(session.home),command],env=session.env(),check=True,capture_output=True)
    fixture.until(lambda:session.starts())
    return name

def record_file(session):return session.home/'.cam/agents.json'
def write(session,records):record_file(session).write_text(json.dumps(records))

def adopt(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'adopt') as session:
        before=session.records();result=session.run('add','missing-session')
        assert result.returncode==1 and session.records()==before
        name=external(session,fixture)
        output=session.checked('add',name,'--name','Adopted 你好');record=session.records()[0];agent=record['id'];session.ids.append(agent)
        assert b'Adopted' in output.stdout and record['task']['name']=='Adopted 你好' and record['session_id']==SID
        assert not (session.home/'.cam/context.json').exists()
        session.wait(agent,lambda row:row.get('pid') is not None)
        assert len(session.records())==1 and len(session.starts())==1
        records=session.records();records[0]['extension']={'keep':[1,2]};write(session,records)
        output=session.checked('add',name,'--tool','codex','--name','Renamed')
        assert b'Re-adopted' in output.stdout and b'Monitor already running' in output.stdout
        record=session.record(agent);assert record['task']['tool']=='claude' and record['task']['name']=='Renamed' and record['extension']=={'keep':[1,2]}
        jobs=[subprocess.Popen([fixture.BINARY,'add',name],env=session.env(),cwd=session.home,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(2)]
        for job in jobs:
            out,err=job.communicate(timeout=20);assert job.returncode==0,(out,err)
        assert len(session.records())==1 and len(session.starts())==1
        record=session.record(agent);old=record['pid']
        record.update(status='dead',state='stopped',completed_at='old',exit_reason='stale');write(session,[record])
        session.checked('heal','--restart');session.wait(agent,lambda row:row['status']=='alive' and row.get('pid') and row['pid']!=old)
        assert len(session.starts())==1 and session.record(agent)['completed_at'] is None
        session.checked('stop',agent);assert session.record(agent)['state']=='stopped'
        session.empty(agent)
        record=session.record(agent);receipt=session.home/('.cam/pids/'+agent+'.tool-exit');receipt.write_text('0')
        record.setdefault('runtime',{})['custom_launch']=dict(record.get('runtime',{}).get('custom_launch') or {},exit_status_path=str(receipt));write(session,[record])
        session.tmux(agent,'send-keys','-t',name+':0.0','-l',shlex.join([str(session.home/'bin/claude'),'--session-id',SID]))
        session.tmux(agent,'send-keys','-t',name+':0.0','Enter');fixture.until(lambda:len(session.starts())==2)
        session.checked('add',name);session.wait(agent,lambda row:row['status']=='alive')
        assert not receipt.exists() and fixture.live(session.starts()[-1]['pid'])
        sentinel=session.home/'must-keep';sentinel.write_text('0')
        record=session.record(agent);record['runtime']['custom_launch']['exit_status_path']=str(sentinel);record.update(status='dead',state='stopped');write(session,[record])
        session.wait(agent,lambda row:row.get('pid') is None)
        session.checked('add',name)
        assert sentinel.read_text()=='0' and 'exit_status_path' not in session.record(agent)['runtime']['custom_launch']
        assert fixture.live(session.starts()[-1]['pid'])
        # Even a correctly named receipt cannot read through a symlink.
        receipt.symlink_to(sentinel);record=session.record(agent)
        record['runtime']['custom_launch']['exit_status_path']=str(receipt);write(session,[record])
        import time
        time.sleep(1.2)
        assert session.record(agent)['status']=='alive' and receipt.is_symlink() and sentinel.read_text()=='0'

def snapshot(home):
    return {str(p.relative_to(home)):p.read_bytes() for p in home.rglob('*') if p.is_file()}

def prune(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'prune') as session:
        agent=management.start(session);management.ready(session,agent,fixture);session.checked('stop',agent);session.empty(agent)
        records=session.records();records.extend([
            {'id':'dead0001','status':'dead','state':'stopped','task':{'tool':'pi'}},
            {'id':'alive001','status':'alive','state':'running','tmux_session':'missing-alive'},
            {'id':'foreign1','status':'dead','state':'stopped','hostname':'other-node','tmux_session':'missing-foreign'},
            {'id':'unknown1','status':'dead','state':'stopped','tmux_session':'unknown-session','tmux_bin':str(session.home/'bin/bad-tmux')},
        ]);write(session,records)
        bad=session.home/'bin/bad-tmux';bad.write_text('#!/bin/sh\nexit 1\n');bad.chmod(0o700)
        logs=session.home/'.cam/logs';pids=session.home/'.cam/pids';logs.mkdir(exist_ok=True)
        for path in (logs/'monitor-stale.log',logs/'monitor-stale.stderr',pids/'stale.pid',logs/'monitor-dead0001.log'):
            path.write_text('sentinel')
        target=session.home/'target';target.write_text('must survive');(logs/'monitor-link.log').symlink_to(target)
        (pids/'unrelated.lock').write_text('keep')
        socket_root=Path('/tmp/cam-sockets');stale=socket_root/'cam-stale.sock';live=socket_root/'cam-listener.sock';regular=socket_root/'cam-file.sock'
        with socket.socket(socket.AF_UNIX) as old:old.bind(str(stale))
        listener=socket.socket(socket.AF_UNIX);listener.bind(str(live));listener.listen(8);regular.write_text('stale artifact')
        try:
            before=snapshot(session.home);output=session.checked('prune');assert output.stdout==b'nothing to do\n' and snapshot(session.home)==before
            output=session.checked('prune','--orphans','--dry-run');assert b'would remove orphan record dead0001' in output.stdout and snapshot(session.home)==before
            assert stale.exists() and regular.exists() and live.exists()
            output=session.checked('prune','--orphans');assert b'removed 1 orphan' in output.stdout
            assert {r['id'] for r in session.records()}=={agent,'alive001','foreign1','unknown1'}
            assert (logs/'monitor-dead0001.log').exists() and not (logs/'monitor-stale.log').exists()
            assert not (logs/'monitor-link.log').exists() and target.read_text()=='must survive'
            assert not stale.exists() and not regular.exists() and live.exists() and (pids/'unrelated.lock').exists()
            assert session.record(agent)['status']=='dead' and session.record(agent)['state']=='stopped'
            session.checked('prune','--orphans');assert not (logs/'monitor-dead0001.log').exists()
        finally:listener.close()
    # Pause the first tmux probe, then replace the observed dead generation.
    # Prune must not hand the fresh live generation to rm by ID alone.
    with Session(root/'prune-race') as session:
        name=external(session,fixture,'cam-race001');agent='race001'
        marker=session.home/'probe-seen';release=session.home/'probe-release'
        binary=session.home/'bin/slow-tmux'
        binary.write_text('#!'+sys.executable+'\nimport sys,time\nfrom pathlib import Path\nPath('+repr(str(marker))+').touch()\nlimit=time.monotonic()+20\nwhile not Path('+repr(str(release))+').exists() and time.monotonic()<limit:time.sleep(.01)\nprint("no server running",file=sys.stderr)\nsys.exit(1)\n');binary.chmod(0o700)
        old={'id':agent,'launch_id':'old','status':'dead','state':'stopped','tmux_session':name,'tmux_bin':str(binary)}
        write(session,[old]);session.ids.append(agent)
        process=subprocess.Popen([fixture.BINARY,'prune','--orphans'],env=session.env(),cwd=session.home,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            fixture.until(marker.exists)
            new=dict(old,launch_id='new',status='alive',state='idle',tmux_bin=str(fixture.SITE/'host-tmux'))
            write(session,[new]);release.touch()
            out,err=process.communicate(timeout=30);assert process.returncode==0,(out,err)
            assert session.record(agent)['launch_id']=='new' and session.record(agent)['status']=='alive'
            assert fixture.live(session.starts()[0]['pid']) and b'Agent changed during orphan cleanup' in out
        finally:
            if process.poll() is None:process.kill();process.wait()

def migrate(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    for tool in ('claude','codex','cursor','pi'):
        with Session(root/tool,tool) as session:
            agent=management.start(session,'--system-prompt','Retain instructions');old=management.ready(session,agent,fixture)
            output=session.run('migrate',agent,'--to','obsolete');assert output.returncode==2 and session.record(agent)['launch_id']==old['launch_id']
            assert session.run('migrate','missing','--to','obsolete').returncode==1
            if tool=='claude':
                malformed=json.loads(json.dumps(old));malformed['runtime']['custom_launch']['tool_env'].append(42);write(session,[malformed])
                output=session.run('migrate',agent);assert output.returncode==2 and session.record(agent)['launch_id']==old['launch_id']
                assert fixture.live(session.starts()[-1]['pid']);write(session,[old])
            old_panes=session.panes(agent)
            session.checked('migrate',agent,'--tool-env','RETAIN_VALUE=literal space','--tool-args',"--extra 'literal value'")
            record=management.ready(session,agent,fixture,old['launch_id']);fixture.until(lambda:len(session.starts())==2)
            assert record['id']==agent and session.panes(agent)!=old_panes
            assert record['task']['system_prompt']=='Retain instructions' and '--resume' not in session.starts()[-1]['argv']
            assert record['runtime']['custom_launch']['tool_env'][-1]=='RETAIN_VALUE=literal space'
    with Session(root/'legacy') as session:
        name=external(session,fixture,'legacy-migrate');agent='legacy001'
        write(session,[{'id':agent,'tmux_session':name,'status':'alive','state':'idle','context_path':str(session.home),
            'task':{'tool':'claude','name':'Legacy','prompt':'(adopted)'},'runtime':{'custom_launch':{'tool_dir':str(session.home/'bin'),'tool_launcher':'none','tool_env':['HOME='+str(session.home),'PATH='+session.env()['PATH']]}}}]);session.ids.append(agent)
        session.checked('migrate',agent);record=management.ready(session,agent,fixture);assert record['runtime']['engine']=='cam-core/1'
        fixture.until(lambda:len(session.starts())==2)
        record['runtime']['custom_launch'].pop('tool_launcher');record['runtime']['launcher_mode']='custom';write(session,[record])
        result=session.run('migrate',agent);assert result.returncode==2 and b'custom --tool-launcher' in result.stderr
        assert session.record(agent)['launch_id']==record['launch_id'] and fixture.live(session.starts()[-1]['pid'])
        session.checked('migrate',agent,'--tool-launcher','none');record=management.ready(session,agent,fixture,record['launch_id'])
        record['runtime']['custom_launch'].pop('tool_launcher');record['runtime']['launcher_mode']='none';record['runtime'].pop('engine');write(session,[record])
        session.checked('migrate',agent);new=management.ready(session,agent,fixture,record['launch_id'])
        assert new['runtime']['launch_mode']=='current_autorun_allocation'

def legacy(root,fixture):
    fixture.site('self');Session=session_type(fixture)
    with Session(root/'legacy-cleanup','codex') as session:
        script=session.home/'bin/camc';script.write_text('import time\ntime.sleep(100)\n')
        processes=[]
        def spawn(args,home=None):
            env=session.env();env['HOME']=str(home or session.home)
            child=subprocess.Popen([sys.executable,str(script)]+args,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);processes.append(child);return child
        try:
            agent='legacy002'
            owned=spawn(['_monitor',agent]);other=spawn(['_monitor','other-agent']);wrong=spawn(['_monitor',agent],session.home/'foreign-home')
            proxy=spawn(['_api_proxy','--owner',agent,'--upstream-url','http://fixture.invalid','--upstream-model','fixture','--alias','fixture'])
            unrelated=subprocess.Popen([sys.executable,'-c','import time;time.sleep(100)','_monitor',agent,'_api_proxy','--owner',agent,'--upstream-url','http://fixture.invalid','--upstream-model','fixture','--alias','fixture'],env=session.env());processes.append(unrelated)
            foreign_proxy=spawn(['_api_proxy','--owner',agent,'--upstream-url','http://fixture.invalid','--upstream-model','fixture','--alias','fixture'],session.home/'foreign-home')
            other_proxy=spawn(['_api_proxy','--owner','other-agent','--upstream-url','http://fixture.invalid','--upstream-model','fixture','--alias','fixture'])
            write(session,[{'id':agent,'status':'dead','state':'stopped','pid':unrelated.pid,'api':{'proxy_pid':proxy.pid},'launch_id':'old'}])
            request=session.home/('.cam/pids/'+agent+'.launch.json');request.parent.mkdir(exist_ok=True);request.write_text(json.dumps({'_launch_id':'old','tool_launcher':'manual'}));request.chmod(0o600)
            session.checked('rm',agent)
            fixture.until(lambda:not fixture.live(owned.pid) and not fixture.live(proxy.pid))
            assert all(fixture.live(child.pid) for child in (other,wrong,unrelated)) and not request.exists() and not session.records()
            for candidate in (unrelated,foreign_proxy,other_proxy):
                write(session,[{'id':agent,'status':'dead','state':'stopped','pid':unrelated.pid,'api':{'proxy_pid':candidate.pid}}])
                session.checked('rm',agent);assert fixture.live(candidate.pid) and fixture.live(unrelated.pid)
        finally:
            for child in processes:
                if child.poll() is None:child.terminate()
            for child in processes:
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired:child.kill();child.wait()
        # A successful kill command is not exit evidence. Preserve live state
        # and the overlay if a server ignores or delays session destruction.
        agent=management.start(session);record=management.ready(session,agent,fixture)
        wrapper=session.home/'bin/tmux';original=wrapper.read_text()
        wrapper.write_text('#!'+sys.executable+'\nimport os,sys\nif "kill-session" in sys.argv:sys.exit(0)\nos.execv('+repr(str(fixture.SITE/'host-tmux'))+',["tmux"]+sys.argv[1:])\n')
        try:
            output=session.run('rm',agent);assert output.returncode==1
            assert session.record(agent)['status']=='alive' and fixture.live(session.starts()[-1]['pid'])
            assert Path(record['runtime']['storage']['overlay']['path']).is_dir()
        finally:wrapper.write_text(original)

def parity(root,fixture):
    source=Path(fixture.SOURCE)/'camc_pkg/cli.py';tree=ast.parse(source.read_text());node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='cmd_prune')
    sys.path.insert(0,fixture.SOURCE)
    from camc_pkg.storage import AgentStore
    Session=session_type(fixture)
    for dry,orphans in ((False,False),(True,True),(False,True)):
        with Session(root/str((dry,orphans))) as session:
            records=[{'id':'dead0001','status':'dead','state':'stopped'},{'id':'alive001','status':'alive','state':'idle'}]
            write(session,records)
            logs=session.home/'.cam/logs';logs.mkdir(exist_ok=True)
            (logs/'monitor-stale.log').write_text('orphan');(logs/'monitor-dead0001.log').write_text('known snapshot')
            reference=session.home/'reference';reference.mkdir();shutil.copytree(session.home/'.cam',reference/'.cam')
            store=AgentStore(str(reference/'.cam/agents.json'))
            def remove(args):store.remove(args.id);print('Removed agent '+args.id)
            scope={'AgentStore':lambda:store,'_sf':lambda r,k:r.get(k),'tmux_session_exists':lambda s:False,
                'cmd_rm':remove,'argparse':types.SimpleNamespace(Namespace=types.SimpleNamespace),'os':os,
                'LOGS_DIR':str(reference/'.cam/logs'),'PIDS_DIR':str(reference/'.cam/pids'),'SOCKETS_DIR':str(reference/'sockets')}
            exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec'),scope)
            output=io.StringIO()
            with contextlib.redirect_stdout(output):scope['cmd_prune'](types.SimpleNamespace(orphans=orphans,dry_run=dry))
            args=['prune']+(['--orphans'] if orphans else [])+(['--dry-run'] if dry else [])
            result=session.checked(*args)
            # Dry-run paths differ only by the cloned root directory.
            assert result.stdout.decode()==output.getvalue().replace(str(reference),str(session.home))
            assert session.records()==json.loads((reference/'.cam/agents.json').read_text())
            assert sorted(p.name for p in logs.iterdir())==sorted(p.name for p in (reference/'.cam/logs').iterdir())

def run(root,mode,fixture):
    private=root/'driver-home';private.mkdir();os.environ['HOME']=str(private)
    {'registry-adopt':adopt,'registry-prune':prune,'registry-migrate':migrate,'registry-legacy':legacy,'registry-parity':parity}[mode](root,fixture)
