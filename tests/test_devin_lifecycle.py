"""Real private tmux, packaged CAMC, simulated Devin; no auth/LSF/inference."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import pytest
from test_launch_worker import candidate


@pytest.mark.skipif(not shutil.which('tmux'), reason='requires tmux')
@pytest.mark.parametrize('launcher,permission', [('none', ''), ('custom', ''), ('custom', 'smart')])
def test_devin_run_reboot_stop_and_remove(candidate, tmp_path, launcher, permission):
    home = tmp_path / 'home';home.mkdir()
    tools = tmp_path / 'tools';tools.mkdir()
    work = tmp_path / 'work';work.mkdir()
    marker = tmp_path / 'launches.jsonl'
    tool = tools / 'devin'
    tool.write_text('#!%s\nimport os,sys,json,time\n'
                    'if "--version" in sys.argv: print("devin 3000.14.30821");sys.exit(0)\n'
                    'with open(os.environ["DEVIN_TEST_MARKER"],"a") as f: '
                    'f.write(json.dumps({"argv":sys.argv[1:],"pid":os.getpid(),'
                    '"sessions":os.environ.get("DEVIN_SESSIONS_DIR"),'
                    '"backend":os.environ.get("DEVIN_SESSION_STORE"),'
                    '"home":os.environ.get("HOME")})+"\\n")\n'
                    'print("❭ Ask Devin to build features, fix bugs, or work on your code",flush=True)\n'
                    'time.sleep(120)\n' % sys.executable)
    tool.chmod(0o700)
    prefix = tools / 'launcher';prefix.write_text('#!/bin/sh\nexec /bin/sh -c "$1"\n');prefix.chmod(0o700)
    env = dict(os.environ, HOME=str(home), CAMC_PRELUDE_DISABLE='all',
               DEVIN_TEST_MARKER=str(marker), SHELL='/bin/sh',
               DEVIN_SESSIONS_DIR=str(tmp_path / 'parent-sessions'),
               DEVIN_SESSION_STORE='sqlite')
    for key in ('TMUX','TMUX_PANE','CAMC_AGENT_ID','CAMC_AGENT_ADDRESS','LSB_JOBID'):
        env.pop(key, None)

    def run(*args):
        r = subprocess.run([str(candidate)] + list(args), cwd=str(work), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           universal_newlines=True, timeout=25)
        assert r.returncode == 0, r.stdout + r.stderr
        return r

    def records():
        try:return json.loads((home / '.cam/agents.json').read_text())
        except (OSError, ValueError):return []

    def wait_started(previous=None):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            rows = records()
            if rows and rows[0].get('phase') == 'started' and rows[0].get('launch_id') != previous:
                return rows[0]
            time.sleep(.2)
        pytest.fail('Devin did not start: ' + run('capture', 'devin-test').stdout)

    try:
        run('run','--tool','devin','--name','devin-test','--path',str(work),
            '--tool-dir',str(tools),'--no-default-api', '--tl',
            str(prefix) if launcher == 'custom' else 'none',
            *(['--tool-args=--permission-mode ' + permission] if permission else []))
        first = wait_started()
        assert first['task']['tool'] == 'devin'
        storage = Path(first['runtime']['sessions']['path'])
        assert storage == home / '.cam' / 'devin-sessions' / first['id']
        sentinel = storage / 'retained-history'
        sentinel.write_text('keep across reboot/stop/rm')
        run('reboot',first['id'])
        second = wait_started(first['launch_id'])
        assert first['id'] == second['id']
        assert first['runtime']['sessions'] == second['runtime']['sessions']
        assert sentinel.read_text() == 'keep across reboot/stop/rm'
        launches = [json.loads(row) for row in marker.read_text().splitlines()]
        assert len(launches) == 2 and launches[0]['pid'] != launches[1]['pid']
        for entry in launches:
            assert entry['sessions'] == str(storage)
            assert entry['backend'] == 'files'
            assert entry['home'] == str(home)
            assert entry['argv'][:2] == ['--process-model','in-process']
            assert ('dangerous' in entry['argv']) == (launcher == 'custom' and not permission)
            if permission:
                assert entry['argv'][-2:] == ['--permission-mode', permission]
        run('stop',first['id'])
        assert records()[0]['state'] == 'stopped'
        for entry in launches:
            assert not os.path.exists('/proc/%s' % entry['pid'])
    finally:
        for row in records():run('rm',row['id'])
        assert records() == []
        if 'sentinel' in locals():
            assert sentinel.read_text() == 'keep across reboot/stop/rm'
