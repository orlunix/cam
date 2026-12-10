"""Archive private stopped records and read private bundles; no live agents."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

binary, report = os.fsencode(sys.argv[1]), Path(sys.argv[2])
cases = ['create-metadata', 'create-alias', 'create-output', 'create-transcript', 'create-codex', 'list-metadata',
         'summary-path', 'info-prefix', 'missing-ref', 'empty-list']
rows = []
with tempfile.TemporaryDirectory(prefix='camc-unix-archive-') as temporary:
    root = Path(temporary)
    for case in cases:
        home = root / case
        directory = home / '.cam/archives'
        directory.mkdir(parents=True)
        raw_name = os.fsdecode(b'Name-\xff')
        record = dict(id='archivefixture', session_id='sidfixture', status='dead', state='stopped',
            context_path=str(home), task=dict(name=raw_name, tool='others'),
            opaque={'raw': '\udc81', 'integer': 10 ** 80})
        transcript_bytes = None
        codex_bytes = None
        raw_prompt, raw_reply = os.fsdecode(b'Prompt-\xfc'), os.fsdecode(b'Reply-\xfb')
        raw_target, raw_error = os.fsdecode(b'/file-\xfa'), os.fsdecode(b'Error-\xf9')
        if case == 'create-transcript':
            record['task']['tool'] = 'claude'
            record['context_path'] = os.fsdecode(os.fsencode(home) + b'/workspace-\xf7')
            os.mkdir(record['context_path'])
            messages = [
                dict(type='user', timestamp='2026-10-31T00:00:00Z', message=dict(role='user', content=raw_prompt)),
                dict(type='assistant', timestamp='2026-10-31T00:00:01Z', message=dict(content=[
                    dict(type='text', text=raw_reply),
                    dict(type='tool_use', id='call', name='Edit', input=dict(file_path=raw_target))])),
                dict(type='user', message=dict(role='user', content=[dict(type='tool_result', tool_use_id='call', is_error=True, content=raw_error)])),
            ]
            transcript_bytes = ''.join(json.dumps(message) + '\n' for message in messages).encode()
            work = record['context_path'].strip('/')
            for encoded in {work.replace('/','-').replace('.','-').replace('_','-'),
                            work.replace('/','-').replace('.','-'), work.replace('/','-')}:
                project = home / '.claude/projects' / ('-' + encoded)
                project.mkdir(parents=True)
                (project / 'sidfixture.jsonl').write_bytes(transcript_bytes)
                children = project / 'sidfixture/subagents'
                children.mkdir(parents=True)
                with open(os.fsencode(children) + b'/child-\xf8.jsonl', 'wb') as stream:
                    stream.write(b'child transcript')
        if case == 'create-codex':
            record['task']['tool'] = 'codex'
            record['session_id'] = '019f6919-3328-7d53-bc32-71523711d9ae'
            record['context_path'] = os.fsdecode(os.fsencode(home) + b'/workspace-\xf7')
            os.mkdir(record['context_path'])
            session_dir = os.fsencode(home) + b'/codex-\xf6/sessions'
            os.makedirs(session_dir)
            session_path = session_dir + b'/rollout-fixture-' + record['session_id'].encode() + b'.jsonl'
            record['session_path'] = os.fsdecode(session_path)
            codex_bytes = (json.dumps(dict(type='session_meta', payload=dict(session_id=record['session_id'],
                cwd=record['context_path'], timestamp='2026-10-31T00:00:00Z'))) + '\n').encode()
            with open(session_path, 'wb') as stream:
                stream.write(codex_bytes)
        registry = home / '.cam/agents.json'
        registry.write_text(json.dumps([record]))
        before = registry.read_bytes()
        filename = b'archivefixture-name-\xfe.tar.gz'
        path = os.fsencode(directory) + b'/' + filename
        summary = dict(totals=dict(prompts=1, tool_uses=0), turns=[dict(idx=1, line=1,
            prompt='fixture', tools=[], ts='', end_ts='', summary_paragraph='reply')])
        if not case.startswith('create') and case != 'empty-list':
            manifest = dict(schema='camc-archive/1', agent_id='archivefixture', agent_name=raw_name,
                session_id='sidfixture', files=[])
            with open(path, 'wb') as stream, tarfile.open(fileobj=stream, mode='w:gz') as tar:
                for name, value in [('MANIFEST.json', manifest), ('summary.json', summary)]:
                    data = json.dumps(value).encode()
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        output = os.fsencode(home) + b'/output-\xfd'
        command = {
            'create-metadata': [b'archive', b'create', b'archivefixture'],
            'create-alias': [b'archive', os.fsencode(raw_name)],
            'create-output': [b'archive', b'create', b'archivefixture', b'--output', output],
            'create-transcript': [b'archive', b'create', b'archivefixture'],
            'create-codex': [b'archive', b'create', b'archivefixture'],
            'list-metadata': [b'archive', b'list', b'--json'],
            'summary-path': [b'archive', b'summary', path, b'--json'],
            'info-prefix': [b'archive', b'info', b'name-\xfe'],
            'missing-ref': [b'archive', b'info', b'absent-\xff'],
            'empty-list': [b'archive', b'list', b'--json'],
        }[case]
        env = dict(HOME=str(home), PATH=str(Path(sys.executable).parent) + ':/bin:/usr/bin',
            LANG='C', SHELL='/bin/sh', NO_COLOR='1', PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run([binary] + command, cwd=home, env=env, capture_output=True, timeout=30)
        try:
            assert result.returncode == (1 if case == 'missing-ref' else 0), (result.returncode, result.stderr[-1200:])
            if case.startswith('create'):
                out_dir = Path(os.fsdecode(output)) if case == 'create-output' else directory
                files = list(out_dir.glob('*.tar.gz'))
                assert len(files) == 1, files
                with tarfile.open(files[0]) as tar:
                    manifest = json.load(tar.extractfile('MANIFEST.json'))
                    saved = json.load(tar.extractfile('agent.json'))
                assert manifest['agent_name'] == raw_name, manifest
                assert saved['opaque'] == record['opaque'] and saved['task'] == record['task']
                if codex_bytes is not None:
                    with tarfile.open(files[0]) as tar:
                        assert tar.extractfile('codex/session.jsonl').read() == codex_bytes
                if transcript_bytes is not None:
                    with tarfile.open(files[0]) as tar:
                        assert tar.extractfile('claude/session.jsonl').read() == transcript_bytes
                        assert tar.extractfile(os.fsdecode(b'claude/session-dir/subagents/child-\xf8.jsonl')).read() == b'child transcript'
                        generated = json.load(tar.extractfile('summary.json'))
                    assert generated['turns'][0]['prompt'] == raw_prompt
                    assert generated['turns'][0]['reply'] == raw_reply
                    assert generated['tool_calls'][0]['target'] == raw_target and generated['tool_calls'][0]['error'] == raw_error
                    assert raw_target in generated['files_changed']
                    selected = subprocess.run([binary, b'archive', b'summary', os.fsencode(files[0]), b'--json', b'--search', os.fsencode(raw_prompt)], env=env, capture_output=True, timeout=30)
                    assert selected.returncode == 0 and len(json.loads(selected.stdout)['turns']) == 1, selected.stderr
                    human = subprocess.run([binary, b'archive', b'show', os.fsencode(files[0])], env=env, capture_output=True, timeout=30)
                    assert human.returncode == 0 and all(os.fsencode(text) in human.stdout for text in [raw_name, raw_prompt, raw_reply, raw_target, raw_error]), (human.stdout, human.stderr)
                    raw = subprocess.run([binary, b'archive', b'show', os.fsencode(files[0]), b'--json'], env=env, capture_output=True, timeout=30)
                    assert raw.returncode == 0 and raw.stdout == transcript_bytes, (raw.stdout, raw.stderr)
            elif case == 'list-metadata':
                listed = json.loads(result.stdout)
                assert len(listed) == 1 and listed[0]['name'] == raw_name
                assert os.fsencode(listed[0]['file']) == filename, listed
            elif case == 'summary-path':
                payload = json.loads(result.stdout)
                assert os.fsencode(payload['archive']) == filename and payload['turns'] == summary['turns'], payload
            elif case == 'info-prefix':
                assert os.fsencode(raw_name) in result.stdout and filename in result.stdout, result.stdout
            elif case == 'empty-list':
                assert result.stdout == b'No archives in ' + os.fsencode(directory) + b'\n', result.stdout
            assert registry.read_bytes() == before, 'registry changed'
            rows.append(dict(case=case, result='passed'))
        except (AssertionError, KeyError, ValueError, OSError) as error:
            rows.append(dict(case=case, result='failed', detail=str(error),
                stdout=result.stdout.decode('utf-8','backslashreplace')[-1500:]))
        report.write_text(json.dumps(rows, indent=2) + '\n')
        print(rows[-1]['result'].upper() + ' ' + case, flush=True)
assert all(row['result'] == 'passed' for row in rows), rows
print('PASS private archive cases ' + str(len(rows)), flush=True)
