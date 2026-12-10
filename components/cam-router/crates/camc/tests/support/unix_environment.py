"""Actual native CLI, private tmux and an argv/env byte-recording stand-in."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import manual_launcher as fixture


def main():
    binary = sys.argv[1]
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    with tempfile.TemporaryDirectory(prefix='camc-unix-cli-') as temporary:
        root = Path(temporary)
        try:
            for expand in (False, True):
                home = root / str(expand)
                (home / 'bin').mkdir(parents=True)
                tool = home / 'bin/byte-tool'
                tool.write_text('#!' + sys.executable + '\nimport json,os,sys\nfrom pathlib import Path\nPath(os.environ["HOME"],"seen").write_text(json.dumps({"value":os.fsencode(os.environ.get("BYTE_VALUE","")).hex(),"expanded":os.fsencode(os.environ.get("RELAY","")).hex(),"color_absent":"NO_COLOR" not in os.environ}))\nprint("READY",flush=True)\nfor line in sys.stdin: pass\n')
                tool.chmod(0o700)
                env = {b'HOME':os.fsencode(home), b'PATH':os.fsencode(str(Path(sys.executable).parent) + ':/bin:/usr/bin'),
                       b'SHELL':b'/bin/sh', b'LANG':b'C', b'BYTE_VALUE':b"raw'\xff\n$(false)", b'NO_COLOR':b'\xff'}
                command = [binary, 'run', '--tool', 'byte-tool', '--tool-dir', str(home/'bin'),
                           '--path', str(home), '--name', 'byte-env', '--no-default-api', '--tool-launcher', 'none']
                if expand:
                    command += ['--tool-env', 'RELAY=$BYTE_VALUE']
                result = subprocess.run(command, env=env, capture_output=True, timeout=25)
                assert result.returncode == 0, (result.stdout,result.stderr)
                seen = home / 'seen'
                deadline = time.monotonic() + 20
                while not seen.exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                assert seen.exists(), 'stand-in never started'
                data = json.loads(seen.read_bytes())
                assert data['value'] == env[b'BYTE_VALUE'].hex(), data
                assert data['expanded'] == (env[b'BYTE_VALUE'].hex() if expand else ''), data
                assert data['color_absent'], data
                record = json.loads((home/'.cam/agents.json').read_bytes())[0]
                result = subprocess.run([binary,'kill',record['id']],env=env,capture_output=True,timeout=25)
                assert result.returncode == 0, result.stderr
        finally:
            fixture.reclaim(root)
            fixture.until(lambda:(fixture.reap() or not fixture.private_processes(root)),6)
    print('PASS native Unix environment')


if __name__ == '__main__':
    main()
