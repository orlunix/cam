"""Send real bytes to a private tmux raw-input reader and reclaim the server."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

binary, report = os.fsencode(sys.argv[1]), Path(sys.argv[2])
ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # Reap only this fixture's descendants.
rows = []
with tempfile.TemporaryDirectory(prefix='camc-unix-send-') as temporary:
    home = Path(temporary)
    sockets = home / '.local/share/cam/sockets'
    sockets.mkdir(parents=True)
    (home / '.cam').mkdir()
    session = 'send-' + uuid.uuid4().hex[:8]
    socket = sockets / (session + '.sock')
    received, ready = home / 'received', home / 'ready'
    reader = home / 'reader.py'
    reader.write_text('import os,sys,tty\ntty.setraw(0)\nopen(sys.argv[2],"wb").close()\n'
        'with open(sys.argv[1],"ab",buffering=0) as f:\n while True:\n'
        '  b=os.read(0,8192)\n  if not b: break\n  f.write(b)\n')
    env = dict(HOME=str(home), PATH=str(Path(sys.executable).parent) + ':/bin:/usr/bin',
        LANG='C', SHELL='/bin/sh', PYTHONDONTWRITEBYTECODE='1', NO_COLOR='1')
    record = dict(id='sendfixture', status='alive', state='running', tmux_session=session,
        tmux_socket=str(socket), tmux_bin='/bin/tmux')
    registry = home / '.cam/agents.json'
    registry.write_text(json.dumps([record]))
    before = registry.read_bytes()
    command = 'exec ' + ' '.join(__import__('shlex').quote(str(p))
        for p in [sys.executable, reader, received, ready])
    subprocess.run(['/bin/tmux', '-u', '-S', str(socket), '-f', '/dev/null',
        'new-session', '-d', '-s', session, command], env=env, check=True, capture_output=True)
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert time.monotonic() < deadline, 'reader not ready'
            time.sleep(.02)
        raw_file = os.fsencode(home) + b'/input-\xff'
        with open(raw_file, 'wb') as stream:
            stream.write('file🦀\r\nsecond\rthird'.encode())
        invalid_file = home / 'invalid-utf8'
        invalid_file.write_bytes(b'not-utf8-\xff')
        cases = [
            ('argv-bytes', [b'--text', b'argv-\xff-end'], None, b'argv--end', 0),
            ('file-path-bytes', [b'--file', raw_file], None,
                '\x1b[200~file🦀\nsecond\nthird\x1b[201~'.encode(), 0),
            ('stdin-bytes', [b'--stdin'], b'stdin-\xfe\r\nnext\rline',
                b'\x1b[200~stdin-\r\nnext\rline\x1b[201~', 0),
            ('argv-cr-literal', [b'--text', b'literal\rreturn'], None, b'literal\rreturn', 0),
            ('file-invalid-utf8', [b'--file', os.fsencode(invalid_file)], None, b'', 1),
            ('empty-file-source', [b'--file', b''], None, b'', 2),
        ]
        cases += [(label + '-endpoint', flags, stdin, added, code)
            for label, flags, stdin, added, code in cases[:3]]
        expected = b''
        for label, flags, stdin, added, code in cases:
            command_env = dict(env)
            if label.endswith('-endpoint'):
                command_env['CAM_SERVER_SOCKET'] = str(home / 'absent.sock')
            result = subprocess.run([binary, b'send', b'sendfixture', b'--no-enter'] + flags,
                input=stdin, env=command_env, cwd=home, capture_output=True, timeout=30)
            assert result.returncode == code, (label, result.returncode, result.stderr[-1500:])
            expected += added
            deadline = time.monotonic() + 5
            while received.read_bytes() != expected and time.monotonic() < deadline:
                time.sleep(.02)
            assert received.read_bytes() == expected, (label, received.read_bytes(), expected)
            assert registry.read_bytes() == before, (label, 'registry changed')
            rows.append(dict(case=label, result='passed'))
            report.write_text(json.dumps(rows, indent=2) + '\n')
            print('PASS ' + label, flush=True)
    finally:
        subprocess.run(['/bin/tmux', '-S', str(socket), 'kill-server'], env=env, capture_output=True)
        deadline = time.monotonic() + 5
        while True:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            assert time.monotonic() < deadline, 'fixture descendants did not exit'
            if not pid:
                time.sleep(.02)
print('PASS private terminal cases ' + str(len(rows)), flush=True)
