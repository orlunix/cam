"""Adopt only private tmux sessions; reclaim their monitors and descendants."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from manual_launcher import reclaim, reap

binary, report = os.fsencode(sys.argv[1]), Path(sys.argv[2])
ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)
rows = []
cases = ['new-name', 'new-tool', 'new-workdir', 'readopt-name', 'readopt-legacy-name']
with tempfile.TemporaryDirectory(prefix='camc-unix-adopt-') as temporary:
    root = Path(temporary)
    for case in cases:
        home = root / case
        (home / '.cam').mkdir(parents=True)
        sockets = home / '.local/share/cam/sockets'
        sockets.mkdir(parents=True)
        session = 'adopt-' + uuid.uuid4().hex[:8]
        socket = sockets / (session + '.sock')
        workdir = os.fsencode(home) + (b'/work-\xfc' if case == 'new-workdir' else b'/work')
        os.mkdir(workdir)
        env = dict(HOME=str(home), PATH=str(Path(sys.executable).parent) + ':/bin:/usr/bin',
            SHELL='/bin/sh', LANG='C', NO_COLOR='1', PYTHONDONTWRITEBYTECODE='1')
        registry = home / '.cam/agents.json'
        records = []
        if case.startswith('readopt'):
            record = dict(id='adoptfixture', status='dead', state='stopped', tmux_session=session,
                context_path=os.fsdecode(workdir), opaque={'raw': '\udc81', 'integer': 10 ** 80})
            if case == 'readopt-legacy-name':
                record.update(name='Old legacy', tool='claude')
            else:
                record['task'] = dict(name='Old', tool='claude', prompt='Keep this')
            records.append(record)
        registry.write_text(json.dumps(records))
        tool = b'custom-\xfd' if case == 'new-tool' else b'claude'
        name = b'Name-\xff' if case in ['new-name', 'readopt-name', 'readopt-legacy-name'] else b'Adopted'
        subprocess.run(['/bin/tmux', '-u', '-S', str(socket), '-f', '/dev/null',
            'new-session', '-d', '-s', session, 'exec /bin/cat'], env=env, check=True, capture_output=True)
        try:
            result = subprocess.run([binary, b'add', session.encode(), b'--tool', tool,
                b'--name', name], cwd=workdir, env=env, capture_output=True, timeout=40)
            if result.returncode == 0:
                after = json.loads(registry.read_bytes())
                assert len(after) == 1, (case, after)
                record = after[0]
                actual_name = record.get('task', {}).get('name', record.get('name'))
                assert os.fsencode(actual_name) == name, (case, actual_name, result.stdout)
                assert os.fsencode(record['context_path']) == workdir, (case, record['context_path'])
                if not case.startswith('readopt'):
                    assert os.fsencode(record['task']['tool']) == tool, (case, record['task'])
                else:
                    assert record['id'] == 'adoptfixture' and record['opaque'] == records[0]['opaque']
                rows.append(dict(case=case, result='passed'))
            else:
                rows.append(dict(case=case, result='failed', exit_code=result.returncode,
                    stderr=result.stderr.decode('utf-8', 'backslashreplace')[-1500:]))
            report.write_text(json.dumps(rows, indent=2) + '\n')
            print(rows[-1]['result'].upper() + ' ' + case, flush=True)
        finally:
            subprocess.run(['/bin/tmux', '-S', str(socket), 'kill-server'], env=env, capture_output=True)
            reclaim(root)
            reap()
    reclaim(root)
    reap()
assert all(row['result'] == 'passed' for row in rows), rows
print('PASS private adoption cases ' + str(len(rows)), flush=True)
