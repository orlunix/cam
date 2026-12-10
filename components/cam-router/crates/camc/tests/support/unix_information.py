"""Local CLI metadata/alias behavior; no live tools, servers or user records."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

binary = os.fsencode(sys.argv[1])
report = Path(sys.argv[2])
rows = []
with tempfile.TemporaryDirectory(prefix='camc-unix-info-') as temporary:
    root = Path(temporary)
    ids = ['byte-' + str(index) + '-' + uuid.uuid4().hex for index in range(3)]
    raw_name, raw_tag = b'Name-\xff', b'a-\xfe'
    cases = ['list-order', 'list-human', 'status-human', 'list-tag', 'rename', 'rename-alias', 'tag-add',
             'tag-remove', 'tag-duplicate', 'kill-name', 'kill-prefix',
             'kill-missing', 'kill-ambiguous']
    for case in cases:
        home = root / case
        (home / '.cam').mkdir(parents=True)
        path = home / '.cam/agents.json'
        records = [dict(id=ids[index], status='dead', state='stopped', phase=None,
            task=dict(name=os.fsdecode(raw_name) if index == 0 else 'Other' + str(index),
                      tool='codex', prompt=os.fsdecode(b'Prompt-\xfd') if index == 0 else '', tags=[[os.fsdecode(raw_tag)], ['b'], []][index]),
            opaque={'raw': '\udc81', 'large': 10 ** 80}) for index in range(3)]
        command = {
            'list-order': [b'--json', b'list'],
            'list-human': [b'list'],
            'status-human': [b'status', ids[0].encode()],
            'list-tag': [b'--json', b'list', b'--tag', raw_tag],
            'rename': [b'update', ids[0].encode(), b'--name', b'New-\xff'],
            'rename-alias': [b'update', b'NAME-\xff', b'--name', b'New-\xff'],
            'tag-add': [b'update', ids[0].encode(), b'--tag', b'new-\xff'],
            'tag-remove': [b'update', ids[0].encode(), b'--untag', raw_tag],
            'tag-duplicate': [b'update', ids[0].encode(), b'--tag', raw_tag],
            'kill-name': [b'kill', b'NAME-\xff'],
            'kill-prefix': [b'kill', b'nAME-'],
            'kill-missing': [b'kill', b'missing-\xff'],
            'kill-ambiguous': [b'kill', b'name-\xff'],
        }[case]
        if case == 'status-human':
            records[0]['context_path'] = os.fsdecode(b'/workspace-\xfc')
            records[0]['tmux_session'] = 'private-inactive'
            records[0]['session_id'] = 'unused'
            records[0]['task']['system_prompt'] = os.fsdecode(b'System-\xfb\nsecond')
        if case == 'kill-ambiguous':
            records[0]['task']['name'] = os.fsdecode(raw_name + b'-A')
            records[1]['task']['name'] = os.fsdecode(raw_name + b'-B')
        path.write_text(json.dumps(records))
        before = path.read_bytes()
        env = {b'HOME': os.fsencode(home), b'PATH': os.fsencode(str(Path(sys.executable).parent) + ':/bin:/usr/bin'),
               b'SHELL': b'/bin/sh', b'LANG': b'C', b'NO_COLOR': b'1', b'PYTHONDONTWRITEBYTECODE': b'1'}
        result = subprocess.run([binary] + command, cwd=home, env=env, capture_output=True, timeout=30)
        expected_code = 1 if case in ['tag-duplicate', 'kill-missing', 'kill-ambiguous'] else 0
        assert result.returncode == expected_code, (case, result.returncode, result.stdout[-1000:], result.stderr[-1000:])
        after = json.loads(path.read_bytes())
        if case == 'list-human':
            assert all(value in result.stdout for value in [raw_name, raw_tag, b'Prompt-\xfd']), (case, result.stdout)
        if case == 'status-human':
            assert all(value in result.stdout for value in [raw_name, b'Prompt-\xfd',
                b'/workspace-\xfc', b'System-\xfb second']), (case, result.stdout)
        if case in ['list-order', 'list-tag']:
            wanted = ids if case == 'list-order' else ids[:1]
            assert [value['id'] for value in json.loads(result.stdout)] == wanted, case
        if case.startswith(('list', 'status')) or expected_code:
            assert path.read_bytes() == before, (case, 'unexpected registry mutation')
        else:
            assert after[1:] == records[1:], (case, 'unrelated agents changed')
            assert after[0]['opaque'] == records[0]['opaque'], (case, 'opaque data changed')
            task = after[0]['task']
            if case.startswith('rename'):
                assert os.fsencode(task['name']) == b'New-\xff', case
                assert b'New-\xff' in result.stdout, (case, 'output lost name bytes')
                assert task['tags'] == records[0]['task']['tags']
            elif case.startswith('tag-'):
                wanted = [raw_tag, b'new-\xff'] if case == 'tag-add' else []
                assert [os.fsencode(tag) for tag in task['tags']] == wanted, case
                assert task['name'] == records[0]['task']['name']
                assert (b'new-\xff' if case == 'tag-add' else raw_tag) in result.stdout
            else:
                assert after[0]['status'] == 'dead' and after[0]['state'] == 'killed', case
                assert task == records[0]['task'], case
        rows.append(dict(case=case, result='passed'))
        report.write_text(json.dumps(rows, indent=2) + '\n')
        print('PASS ' + case, flush=True)
print('PASS private local metadata cases ' + str(len(rows)), flush=True)
