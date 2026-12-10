"""Actual target runtime checks for Strict-policy launchers, independent of host OS."""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess

import pytest

from camc_pkg import cli, tool_launcher as launcher
from test_tool_launcher import _capture_run


def environment_script(body, tmp_path, system='rocky', version='8.9', libc='glibc 2.28'):
    release = tmp_path/'os-release'
    release.write_text('ID=%s\nVERSION_ID=%s\nID_LIKE="rhel centos rocky"\n' % (system, version))
    getconf = tmp_path/'getconf'
    getconf.write_text('#!/bin/sh\nprintf "%s\\n" '+shlex.quote(libc)+'\n')
    getconf.chmod(0o700)
    return (body.replace('/etc/os-release', str(release))
            .replace('/usr/bin/getconf', str(getconf)).replace('/bin/getconf', str(getconf)))


@pytest.mark.parametrize('system,version,libc,allowed', [
    ('rocky','8.9','glibc 2.28',True),
    ('centos','7.5','glibc 2.17',False),
    ('rocky','8.8','glibc 2.28',False),
    ('rocky','9.5','glibc 2.34',False),
    ('rocky','8.9','glibc 2.17',False),
    ('rocky','8.9','',False),
    ('ubuntu','22.04','glibc 2.35',False),
])
def test_actual_runtime_required_even_when_tool_version_would_work(tmp_path, system, version, libc, allowed):
    called=tmp_path/'tool-called'
    tool=tmp_path/'tool';tool.write_text('#!/bin/sh\ntouch '+shlex.quote(str(called))+'\n')
    tool.chmod(0o700)
    body=launcher._target_tool_probe_script(str(tool),str(tmp_path),require_rocky89=True)
    result=subprocess.run(['/bin/sh','-c',environment_script(body,tmp_path,system,version,libc)],
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE,universal_newlines=True)
    assert result.returncode==(0 if allowed else 125)
    assert called.exists()==allowed
    assert (launcher._ROCKY89_MARKER in result.stdout)==allowed
    if not allowed: assert 'requires Rocky Linux 8.9 / glibc 2.28' in result.stderr


@pytest.mark.parametrize('transport', ['battach','ssh','qsub'])
@pytest.mark.parametrize('allowed', [True,False])
def test_guard_precedes_execution_and_started_receipt(tmp_path, transport, allowed):
    tool=tmp_path/'tool';executed=tmp_path/'executed'
    tool.write_text('#!/bin/sh\n[ "$1" = --version ] && exit 0\ntouch '+str(executed)+'\n')
    tool.chmod(0o700)
    started=tmp_path/'started';receipt=tmp_path/'receipt'
    command=launcher.build_resolved_tool_command([str(tool)],str(tool),str(tmp_path),
        require_rocky89=True,started_path=str(started),started_status_path=str(receipt),started_transport=transport)
    command[2]=environment_script(command[2],tmp_path,'rocky' if allowed else 'centos',
                                  '8.9' if allowed else '7.5')
    result=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    assert result.returncode==(0 if allowed else 125)
    assert executed.exists()==started.exists()==receipt.exists()==allowed
    if allowed: assert receipt.read_text().strip()==transport


def fake_lsf(monkeypatch,tmp_path,ssh_system='rocky'):
    calls=[]
    monkeypatch.setattr(launcher,'_launcher_binary',lambda _e,names:'/fake/'+os.path.basename(names[0]))
    monkeypatch.setattr(launcher,'_current_username',lambda _e:'tester')
    def process(argv,**_kwargs):
        calls.append(argv)
        if 'resolve_validate' in argv:return 0,'proj\n',''
        if '-noheader' in argv:return 0,'123|RUN|autorun|Y|host-a|proj|tcsh|tcsh|',''
        if '-UF' in argv:return 0,('Job <123>, User <tester>, Service Class <autorun>, Status <RUN>, '
            'Application <legacy-container>, Interactive pseudo-terminal shell mode\nStarted on <host-a>;\n16 Processors Requested\nMEMLIMIT\n 134217728 K\n'),' '
        if argv[0]=='/fake/battach':pytest.fail('known legacy-container must not be attached')
        if argv[0]=='/fake/ssh':
            assert '\n' not in argv[-1]
            body=Path(shlex.split(argv[-1])[1]).read_text()
            result=subprocess.run(['/bin/sh','-c',environment_script(body,tmp_path,ssh_system,
                '8.9' if ssh_system=='rocky' else '7.5')],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                universal_newlines=True)
            return result.returncode,result.stdout,result.stderr
        pytest.fail('unexpected launcher call')
    monkeypatch.setattr(launcher,'_launcher_process',process)
    return calls


@pytest.mark.parametrize('system,transport', [('rocky','ssh'),('centos','qsub')])
def test_c75_container_skipped_but_its_host_is_independently_checked(monkeypatch,tmp_path,system,transport):
    calls=fake_lsf(monkeypatch,tmp_path,system)
    tool=tmp_path/'claude';tool.write_text('#!/bin/sh\nexit 0\n');tool.chmod(0o700)
    progress=[]
    argv,metadata,_=launcher.resolve_named_tool_launcher(('auto',''),'claude',str(tmp_path),
        {'USER':'tester','PATH':'/bin:/usr/bin'},target_tool=str(tool),progress=progress.append)
    assert metadata['transport']==transport and metadata['require_rocky89']
    assert any('legacy-container' in line and 'skipped' in line for line in progress)
    assert any(a[0]=='/fake/ssh' for a in calls)
    assert not any(a[0]=='/fake/battach' for a in calls)
    if transport=='qsub':
        assert argv[argv.index('-q')+1]=='interactive_128g'
        assert 'example-container' in argv and 'autorun' in argv


def test_inspect_keeps_c75_host_for_ssh_but_excludes_container(monkeypatch,tmp_path):
    calls=fake_lsf(monkeypatch,tmp_path)
    report=launcher.inspect_tool_launcher('claude',str(tmp_path),{'USER':'tester'})
    assert report['battach']['jobs']==[] and report['battach']['status']=='unavailable'
    assert report['battach']['skipped_jobs'][0]['application']=='legacy-container'
    assert report['ssh']['hosts']==['host-a']
    assert not any(a[0] in ['/fake/ssh','/fake/battach','/fake/qsub'] for a in calls)


@pytest.mark.parametrize('rc,output', [(0,''),(1,launcher._ROCKY89_MARKER),(124,'timed out')])
def test_current_runtime_check_fails_closed(monkeypatch,rc,output):
    monkeypatch.setattr(launcher,'_launcher_process',lambda *_a,**_kw:(rc,output,''))
    assert not launcher.verify_launcher_environment({'OS':'rocky','VERSION_ID':'8.9'})


def test_current_c75_job_rejected_without_trusting_host(monkeypatch):
    monkeypatch.setattr(launcher,'_launcher_process',lambda *_a,**_kw:pytest.fail('known c75 allocation'))
    assert not launcher.verify_launcher_environment({}, {'application':'legacy-container'})


def test_self_bad_environment_continues_to_remote_launcher(monkeypatch,tmp_path):
    monkeypatch.setattr(cli,'detect_current_autorun_allocation',lambda _e:{'job_id':'123','host':'host-a'})
    monkeypatch.setattr(cli,'verify_launcher_environment',lambda *_a:False)
    monkeypatch.setattr(cli,'resolve_named_tool_launcher',lambda *_a,**_kw:
        (['qsub','{command}'],{'transport':'qsub','preset':'auto'},[]))
    captured=_capture_run(tmp_path,monkeypatch,'claude','auto',strict_policy=True)
    assert 'allocation' not in captured['record']['runtime']
    assert captured['record']['runtime']['launcher']['transport']=='qsub'


@pytest.mark.parametrize('value',['none','/custom/launcher'])
def test_explicit_local_and_custom_are_not_subject_to_nv_guard(monkeypatch,tmp_path,value):
    monkeypatch.setattr(cli,'verify_launcher_environment',lambda *_a:pytest.fail('explicit override checked'))
    captured=_capture_run(tmp_path,monkeypatch,'claude',value,strict_policy=True)
    assert 'requires Rocky Linux' not in repr(captured['launch'][1])


def test_r89_application_name_does_not_replace_actual_container_check(monkeypatch,tmp_path):
    calls=fake_lsf(monkeypatch,tmp_path)
    original=launcher._launcher_process
    def process(argv,**kwargs):
        if '-UF' in argv:
            rc,out,err=original(argv,**kwargs)
            return rc,out.replace('legacy-container','example-container'),err
        if argv[0]=='/fake/battach':
            calls.append(argv)
            body=environment_script(Path(argv[2]).read_text(),tmp_path,'centos','7.5','glibc 2.17')
            p=subprocess.run(['/bin/sh','-c',body],stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                             universal_newlines=True)
            assert p.returncode==125
            return p.returncode,p.stdout,p.stderr
        return original(argv,**kwargs)
    monkeypatch.setattr(launcher,'_launcher_process',process)
    tool=tmp_path/'claude';tool.write_text('#!/bin/sh\nexit 0\n');tool.chmod(0o700)
    _,metadata,_=launcher.resolve_named_tool_launcher(('auto',''),'claude',str(tmp_path),
        {'USER':'tester','PATH':'/usr/bin:/bin'},target_tool=str(tool))
    assert metadata['transport']=='ssh'
    assert any(a[0]=='/fake/battach' for a in calls)


@pytest.mark.parametrize('ssh_allowed',[True,False])
def test_runtime_rechecks_environment_before_receipt_and_falls_through(tmp_path,ssh_allowed):
    executed=tmp_path/'executed';status=tmp_path/'tool-exit'
    tool=tmp_path/'claude'
    tool.write_text('#!/bin/sh\n[ "$1" = --version ] && exit 0\nprintf done > '+str(executed)+'\n')
    tool.chmod(0o700)
    battach=tmp_path/'battach';battach.write_text('#!/bin/sh\nexec /bin/sh "$2"\n');battach.chmod(0o700)
    ssh=tmp_path/'ssh';ssh.write_text('#!/bin/sh\nfor arg; do :; done\nexec /bin/sh -c "$arg"\n');ssh.chmod(0o700)
    command,directory=launcher.build_auto_launcher_command(
        [str(battach),'-L','{command}','123'],
        {'transport':'battach','require_rocky89':True,
         '_auto_plan':[{'transport':'ssh','argv':[str(ssh),'{command}']}]},
        [str(tool)],str(tmp_path),str(tool),exit_status_path=str(status))
    # The earlier probe passed. The allocation now resolves to a bad runtime.
    for index,allowed in [(0,False),(1,ssh_allowed)]:
        assets=tmp_path/('environment-'+str(index));assets.mkdir()
        path=Path(directory)/('target-'+str(index))
        path.write_text(environment_script(path.read_text(),assets,
            'rocky' if allowed else 'centos','8.9' if allowed else '7.5'))
    p=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,universal_newlines=True)
    assert p.returncode==0
    assert executed.exists()
    receipt=Path(str(status)+'.launcher')
    assert receipt.exists()
    assert receipt.read_text().strip()==('ssh' if ssh_allowed else 'local')
    assert 'battach: failed (exit 125)' in p.stdout
    assert not Path(directory).exists()


@pytest.mark.skipif(not shutil.which('tcsh'),reason='requires tcsh')
def test_ssh_probe_is_safe_for_tcsh_login_shell(monkeypatch,tmp_path):
    fake_lsf(monkeypatch,tmp_path)
    original=launcher._launcher_process
    paths=[]
    def process(argv,**kwargs):
        if argv[0]=='/fake/ssh':
            assert '\n' not in argv[-1]
            path=Path(shlex.split(argv[-1])[1]);paths.append(path)
            assert path.stat().st_mode & 0o777==0o700
            path.write_text(environment_script(path.read_text(),tmp_path))
            p=subprocess.run([shutil.which('tcsh'),'-f','-c',argv[-1]],stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,universal_newlines=True)
            assert p.returncode==0,p.stderr
            return p.returncode,p.stdout,p.stderr
        return original(argv,**kwargs)
    monkeypatch.setattr(launcher,'_launcher_process',process)
    tool=tmp_path/'claude';tool.write_text('#!/bin/sh\nexit 0\n');tool.chmod(0o700)
    _,metadata,_=launcher.resolve_named_tool_launcher(('auto',''),'claude',str(tmp_path),
        {'USER':'tester','PATH':'/usr/bin:/bin'},target_tool=str(tool))
    assert metadata['transport']=='ssh' and paths
    assert all(not path.exists() and not path.parent.exists() for path in paths)
