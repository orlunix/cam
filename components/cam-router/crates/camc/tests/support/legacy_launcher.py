"""Legacy Python launch files handed to native control in private namespaces.

Actual tmux/worker/monitor processes; no real AI, SSH or LSF allocation.
"""
import json
import os
from pathlib import Path
import subprocess
import sys


def paths(s, agent):
    return s.home/'.cam/agents.json', s.home/('.cam/pids/'+agent+'.launch.json')


def legacy(s, agent):
    registry, request = paths(s, agent)
    native = json.loads(request.read_bytes())
    flat = native['options']
    flat['_launch_id'] = native['launch_id']
    flat['tag'] = flat.pop('tags')
    flat['_reboot'] = flat.pop('reboot')
    flat['isolate_tool_home'] = 1 if s.tool == 'codex' else None
    flat.setdefault('resume_session',None)
    flat.update(node=None, api_token='unused-one-shot-secret',
                extension={'newer-client': ['preserve', 123]})
    request.write_text(' \n'+json.dumps(flat, indent=3, ensure_ascii=False)+'\n ')
    records = s.records()
    record = next(r for r in records if r['id'] == agent)
    record['runtime'].pop('engine')
    record['extension'] = {'keep': True}
    registry.write_text(json.dumps(records))
    return flat


def assert_no_secret(s):
    for path in (s.home/'.cam').rglob('*'):
        if path.is_file() and not path.is_symlink() and path.suffix in ('.json', '.jsonl', '.log'):
            assert b'unused-one-shot-secret' not in path.read_bytes(), path


def pending(root, harness):
    harness.site('self')
    for tool in ('claude', 'codex'):
        with harness.Session(root/tool, tool) as s:
            agent = s.start(prompt='ORIGINAL_TASK 中文')
            flat = legacy(s, agent)
            registry, request = paths(s, agent)
            persona = s.home/'persona.txt'; persona.write_text('Saved system instruction')
            flat['system_file'] = str(persona)
            request.write_text(json.dumps(flat)); before = request.read_bytes()
            # Neither native nor an old source worker may claim a manual wait.
            result = s.run('_launch_worker', agent)
            assert result.returncode != 0 and request.read_bytes() == before, (result.returncode, result.stdout, result.stderr)
            assert s.inspect(agent)['manual_waiting']
            panes = s.panes(agent)
            children = [subprocess.Popen([harness.BINARY, 'launcher', '--agent', agent],
                        env=s.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
            output = [p.communicate(timeout=20) for p in children]
            assert sorted(p.returncode for p in children) == [0, 2], output
            record = s.wait(agent, lambda r: r.get('phase') == 'started')
            assert record['launch_id'] == flat['_launch_id']
            assert record['runtime']['engine'] == 'cam-core/1' and not request.exists()
            assert s.panes(agent) == panes and len(s.starts()) == 1
            argv = s.starts()[0]['argv']
            assert 'ORIGINAL_TASK 中文' in argv and 'literal argument' in argv
            assert s.starts()[0]['value'] == 'literal value'
            assert ('--yolo' if tool == 'codex' else '--dangerously-skip-permissions') in argv
            assert record['extension'] == {'keep': True}
            target = s.home/('AGENTS.md' if tool == 'codex' else 'CLAUDE.md')
            assert 'Saved system instruction' in target.read_text()
            assert_no_secret(s)


def rollback(root, harness):
    harness.site('self')
    for failure in ('paste', 'enter', 'concurrent', 'replaced'):
        with harness.Session(root/failure) as s:
            agent = s.start(prompt='PENDING_TASK')
            legacy(s, agent)
            registry, request = paths(s, agent)
            raw = request.read_bytes(); record = s.record(agent)
            if failure in ('paste', 'enter'):
                (s.home/'fail-dispatch').write_text(failure)
            else:
                # Inject changes after publication but before a failed paste.
                # The old source worker's lock-protected _launch_id recheck
                # cannot accept the converted native request at this boundary.
                wrapper = s.home/'bin/tmux'
                wrapper.write_text('#!'+sys.executable+'\n'+r'''
import fcntl,json,os,sys
from pathlib import Path
root=Path(__ROOT__); args=sys.argv[1:]
if 'paste-buffer' in args:
    path=root/'.cam/agents.json'; request=root/'.cam/pids/__AGENT__.launch.json'
    with (root/'.cam/agents.json.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        native=json.loads(request.read_bytes())
        assert '_launch_id' not in native and native['options']['tool_launcher']=='auto'
        (root/'source-worker-rejected').touch()
        if __REPLACED__:
            native['extension']='concurrent-request';request.write_text(json.dumps(native))
        else:
            records=json.loads(path.read_text());record=next(r for r in records if r['id']=='__AGENT__')
            record['task']['tags']=['concurrent-tag']
            record['runtime']['custom_launch']['extension']='concurrent-runtime'
            path.write_text(json.dumps(records))
    sys.exit(1)
os.execv(__TMUX__,['tmux']+args)
'''.replace('__ROOT__', repr(str(s.home))).replace('__AGENT__', agent)
                    .replace('__REPLACED__', repr(failure == 'replaced'))
                    .replace('__TMUX__', repr(str(harness.SITE/'host-tmux'))))
            result = s.run('launcher', '--agent', agent)
            assert result.returncode == 2 and not s.starts(), (result.stdout, result.stderr)
            if failure == 'replaced':
                assert json.loads(request.read_bytes())['extension'] == 'concurrent-request'
                assert s.record(agent)['runtime']['manual_launcher'] == 'starting'
                continue  # A changed request cannot be safely rolled back.
            assert request.read_bytes() == raw
            restored = s.record(agent)
            if failure == 'concurrent':
                assert (s.home/'source-worker-rejected').exists()
                assert restored['task']['tags'] == ['concurrent-tag']
                assert restored['runtime']['custom_launch'].pop('extension') == 'concurrent-runtime'
                restored['task']['tags'] = record['task']['tags']
            assert restored == record, (restored, record)
            assert s.inspect(agent)['manual_waiting']
            # Remove the failing fixture wrapper before retrying once.
            wrapper = s.home/'bin/tmux'
            wrapper.write_text('#!/bin/sh\nexec '+str(harness.SITE/'host-tmux')+' "$@"\n')
            s.checked('launcher', '--agent', agent)
            s.wait(agent, lambda r: r.get('phase') == 'started')
            assert len(s.starts()) == 1 and 'PENDING_TASK' in s.starts()[0]['argv']
            assert_no_secret(s)


def recovery(root, harness):
    harness.site('self')
    for tool in ('claude', 'codex'):
        with harness.Session(root/tool, tool) as s:
            agent = s.start(prompt='DO_NOT_RESUME')
            old = legacy(s, agent)
            registry, request = paths(s, agent); request.unlink()
            records = s.records(); record = records[0]
            record.update(status='dead', state='stopped', phase=None,
                          session_id='old-session', session_path='/old/transcript')
            record['runtime']['preparing'] = False
            record['runtime']['manual_launcher'] = None
            registry.write_text(json.dumps(records))
            s.tmux(agent, 'split-window', '-d', '-t', record['tmux_session'], '/bin/sh')
            panes = s.panes(agent)
            s.checked('launcher', '--agent', agent)
            ready = s.wait(agent, lambda r: r.get('phase') == 'started')
            assert ready['launch_id'] != old['_launch_id'] and s.panes(agent) == panes
            assert 'DO_NOT_RESUME' not in s.starts()[0]['argv']
            assert 'old-session' not in s.starts()[0]['argv']
            assert len(s.starts()) == 1


def guards(root, harness):
    harness.site('self')
    with harness.Session(root/'guards') as s:
        agent = s.start(); flat = legacy(s, agent)
        registry, request = paths(s, agent)
        raw = request.read_bytes(); records_raw = registry.read_bytes()
        for key, value in [('_launch_id','stale-generation'), ('tool_env',[17]),
                           ('node','remote'), ('resume_session',['old-session']),
                           ('isolate_tool_home',3), ('api_token',['secret']),
                           ('options',{})]:
            invalid = dict(flat); invalid[key] = value
            request.write_text(json.dumps(invalid)); before = request.read_bytes()
            result = s.run('launcher', '--agent', agent)
            assert result.returncode == 2 and not s.starts()
            assert b'unused-one-shot-secret' not in result.stdout + result.stderr
            assert request.read_bytes() == before and registry.read_bytes() == records_raw
        request.write_bytes(raw)
        for key, value in [('runtime', ['malformed']), ('hostname', 'another-host'),
                           ('launch_id', 'another-generation')]:
            records = json.loads(records_raw); records[0][key] = value
            registry.write_text(json.dumps(records)); before = registry.read_bytes()
            result = s.run('launcher', '--agent', agent)
            assert result.returncode == 2 and request.read_bytes() == raw
            assert registry.read_bytes() == before and not s.starts()
        registry.write_bytes(records_raw)
        request.unlink(); os.mkfifo(request, 0o600)
        result = s.run('launcher', '--agent', agent)
        assert result.returncode == 2 and not s.starts()
        assert registry.read_bytes() == records_raw and request.is_fifo()
        request.unlink(); request.write_bytes(raw); request.chmod(0o600)
        # A same-generation config change while proving the shell is empty
        # must not be replaced by a request built from the earlier snapshot.
        wrapper = s.home/'bin/tmux'
        wrapper.write_text('#!'+sys.executable+'\n'+r'''
import json,os,sys
from pathlib import Path
root=Path(__ROOT__);args=sys.argv[1:]
if args[-1:] == ['#{pane_pid} #{pane_dead}']:
    path=root/'.cam/agents.json';records=json.loads(path.read_text())
    records[0]['runtime']['custom_launch']['tool_args']=['concurrent-option']
    path.write_text(json.dumps(records))
os.execv(__TMUX__,['tmux']+args)
'''.replace('__ROOT__', repr(str(s.home)))
             .replace('__TMUX__', repr(str(harness.SITE/'host-tmux'))))
        result = s.run('launcher', '--agent', agent)
        assert result.returncode == 2 and request.read_bytes() == raw and not s.starts()
        assert s.record(agent)['runtime']['custom_launch']['tool_args'] == ['concurrent-option']


def run(root, mode, harness):
    {'legacy-pending': pending, 'legacy-rollback': rollback,
     'legacy-recovery': recovery, 'legacy-guards': guards}[mode](root, harness)
