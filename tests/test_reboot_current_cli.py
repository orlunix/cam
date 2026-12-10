"""Real private tmux self-reboot; simulated tool, no LSF or inference calls."""
import json
import os
import shutil
import subprocess
import time

import pytest

from test_launch_worker import candidate


@pytest.mark.skipif(not shutil.which('tmux'), reason='requires tmux')
def test_current_agent_reboots_from_its_tool_with_saved_options(candidate, tmp_path):
    home = tmp_path / 'home'
    (home / '.cam').mkdir(parents=True)
    (home / 'logs').mkdir()
    (home / '.cam' / 'logs').symlink_to(home / 'logs')
    work = tmp_path / 'work'
    work.mkdir()
    tools = tmp_path / 'bin'
    tools.mkdir()
    marker, trigger = tmp_path / 'launches.jsonl', tmp_path / 'reboot.json'
    tool = tools / 'self-reboot-tool'
    tool.write_text('''#!/bin/python3
import json, os, subprocess, sys, time
if '--version' in sys.argv:
    print('self-test 1.0'); sys.exit(0)
with open(os.environ['SELF_MARKER'], 'a') as f:
    f.write(json.dumps(dict(pid=os.getpid(), argv=sys.argv[1:], keep=os.environ.get('SELF_KEEP'))) + '\\n')
print('SELF_TOOL_READY', flush=True)
while True:
    path = os.environ['SELF_TRIGGER']
    if os.path.isfile(path):
        with open(path) as f: options = json.load(f)
        os.unlink(path)
        subprocess.call(['/bin/python3', os.environ['SELF_CAMC'], 'reboot'] + options)
    time.sleep(.1)
''')
    tool.chmod(0o755)
    env = dict(os.environ, HOME=str(home), SHELL='/bin/sh',
               CAMC_PRELUDE_DISABLE='all', SELF_CAMC=str(candidate),
               SELF_MARKER=str(marker), SELF_TRIGGER=str(trigger))
    for key in list(env):
        if key.startswith('CAMC_') and key != 'CAMC_PRELUDE_DISABLE':
            env.pop(key)
    for key in ('TMUX', 'TMUX_PANE', 'CAM_SERVER_SOCKET', 'CAM_SERVER_WORKER_NODE'):
        env.pop(key, None)

    def run(*args):
        return subprocess.run(['/bin/python3', str(candidate)] + list(args),
                              env=env, cwd=str(work), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=20)

    def records():
        try:
            return json.loads((home / '.cam' / 'agents.json').read_text())
        except (OSError, ValueError):
            return []

    def ready(count):
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            try:
                launches = [json.loads(line) for line in marker.read_text().splitlines()]
            except (OSError, ValueError):
                launches = []
            rows = records()
            if len(launches) == count and rows and rows[0].get('phase') == 'started':
                return rows[0], launches
            time.sleep(.1)
        logs = '\n'.join(p.read_text(errors='replace')[-3000:] for p in (home / 'logs').glob('*') if p.is_file())
        pytest.fail('self-reboot did not start tool %s times: %s' % (count, logs))

    try:
        first = run('run', '--tool', tool.name, '--tool-dir', str(tools),
                    '--name', 'self-reboot', '--path', str(work), '--tag', 'keep-tag',
                    '--no-default-api', '--tl', 'none',
                    '--tool-env', 'SELF_KEEP=original', '--tool-args=--keep "two words"')
        assert first.returncode == 0, first.stdout + first.stderr
        original, launches = ready(1)
        trigger.write_text('[]')
        restored, launches = ready(2)
        assert restored['id'] == original['id']
        assert restored['launch_id'] != original['launch_id']
        assert launches[0]['pid'] != launches[1]['pid']
        assert launches[1]['argv'] == ['--keep', 'two words']
        assert launches[1]['keep'] == 'original'
        assert restored['task']['tags'] == ['keep-tag']
        assert restored['context_path'] == str(work)
        saved = restored['runtime']['custom_launch']
        assert saved['tool_launcher'] == 'none' and saved['tool_dir'] == str(tools)
        trigger.write_text(json.dumps(['--tl=none', '--tool-env=SELF_KEEP=changed',
                                       '--tool-args=--replacement']))
        overridden, launches = ready(3)
        assert overridden['id'] == original['id']
        assert overridden['launch_id'] != restored['launch_id']
        assert launches[2]['argv'] == ['--replacement']
        assert launches[2]['keep'] == 'changed'
        assert overridden['runtime']['custom_launch']['tool_dir'] == str(tools)
        assert overridden['task']['tags'] == ['keep-tag']
    finally:
        for agent in records():
            removed = run('rm', agent['id'])
            assert removed.returncode == 0, removed.stdout + removed.stderr
        assert records() == []
        pids = [json.loads(line)['pid'] for line in marker.read_text().splitlines()] if marker.exists() else []
        deadline = time.monotonic() + 3
        while any(os.path.exists('/proc/%s' % pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(.05)
        assert not any(os.path.exists('/proc/%s' % pid) for pid in pids), 'test tool survived cleanup'
