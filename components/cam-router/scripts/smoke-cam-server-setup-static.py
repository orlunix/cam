#!/usr/bin/env python3
"""Verify static native setup/serve/update with private HOME and machine locks.

The mount namespace gives the fixture its own /tmp and release directory, while
retaining normal Linux /proc for process identity and current_exe. Child PATH
has no interpreter or shell. Python and mount are host test tools only.
No existing Server, user config, provider or scheduler is contacted.
"""
import json
import ctypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time


def inside(root):
    label = root.name
    subprocess.run(['mount', '--make-rprivate', '/'], check=True)
    # The existing /mnt directory is overlaid only inside this namespace. This
    # keeps inputs reachable while replacing /tmp, including machine-wide locks.
    subprocess.run(['mount', '--bind', str(root), '/mnt'], check=True)
    subprocess.run(['mount', '--bind', '/mnt/tmp', '/tmp'], check=True)
    root = Path('/mnt')
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    home = root / 'home' / label
    env = dict(HOME=str(home), PATH='/no-runtime-tools', LANG='C',
               XDG_CONFIG_HOME=str(home / '.config'))

    def call(*args):
        output = subprocess.run([str(root / 'bin/cam-server')] + list(args),
                                env=env, cwd=str(root), text=True, capture_output=True, timeout=35)
        assert output.returncode == 0, (args, output.returncode, output.stderr)
        return json.loads(output.stdout)

    def identity(pid):
        try:
            proc = Path('/proc/%d' % pid)
            if proc.stat().st_uid != os.getuid() or not os.path.samefile(
                    proc / 'ns/mnt', '/proc/self/ns/mnt'):
                return None
            environment = (proc / 'environ').read_bytes().split(b'\0')
            if ('HOME=' + str(home)).encode() not in environment:
                return None
            stat = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
            return None if stat[0] in ('Z', 'X') else int(stat[19])
        except (OSError, ValueError):
            return None

    pids = {}

    def record(pid):
        birth = identity(pid)
        assert pid > 1 and birth is not None, 'Server must belong to this fixture HOME and namespace'
        pids[pid] = birth

    def stop(pid):
        if identity(pid) != pids[pid]:
            return
        os.kill(pid, signal.SIGTERM)
        for unused in range(160):
            try:
                stat = (root / ('proc/%d/stat' % pid)).read_text()
            except FileNotFoundError:
                return
            if stat.rsplit(')', 1)[1].split()[0] in ('Z', 'X'):
                try:
                    os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    pass
                return
            time.sleep(.05)
        raise AssertionError('private Server did not stop')

    try:
        first = call('setup', '--bundle', str(root / 'release/bundle'))
        assert first['server_changed'] is True
        cards = list((home / '.cam/server').glob('service-*.json'))
        assert len(cards) == 1
        card = json.loads(cards[0].read_text())
        record(card['pid'])
        config = Path(card['config'])
        before = config.read_bytes()
        cfg = json.loads(before)
        status = call('status', '--socket', card['socket'])
        assert status['node_id'] == first['node_id'] and status['backend'] is True
        epoch = status['server_epoch']

        current = call('update', '--bundle', str(root / 'release/bundle'))
        assert current['server_changed'] is False
        assert config.read_bytes() == before
        assert call('status', '--socket', card['socket'])['server_epoch'] == epoch
        cli = subprocess.run([str(home / '.cam/camc'), '--json', 'list'],
                             env=env, cwd=str(root), text=True, capture_output=True, timeout=15)
        assert cli.returncode == 0 and json.loads(cli.stdout) == [], cli.stderr
        assert Path(cfg['backend']['executable']).read_bytes()[:4] == b'\x7fELF'

        # Exercise the same private bootstrap entry that SSH uses, including
        # native pairing, without logging or retaining the pairing credential.
        version = call('version', '--json')
        paired = call('_setup', json.dumps(dict(mode='probe', version=version['version'],
            camc_version=version['sdk_version'], sdk_version=version['sdk_version'],
            camc_engine='rust', client_id='rootfs-client')))
        assert paired['node_id'] == first['node_id'] and len(paired['token']) >= 32
        assert paired['server_changed'] is False
        paired.pop('token')

        stop(card['pid'])
        restarted = call('setup', '--bundle', str(root / 'release/bundle'))
        card = json.loads(cards[0].read_text())
        record(card['pid'])
        assert restarted['server_changed'] is True and restarted['node_id'] == first['node_id']
        after = call('status', '--socket', card['socket'])
        assert after['server_epoch'] != epoch and after['backend'] is True
        print(json.dumps(dict(result='passed', cases=6, server_version=version['version'],
            sdk_version=version['sdk_version'],
            checks=['fresh setup and native backend', 'current update without restart',
                    'installed native CLI', 'native bootstrap and pairing',
                    'stopped Server restart', 'stable Node identity'],
            isolation='private HOME and /tmp; normal /proc; no runtime tools in PATH')))
    finally:
        for pid in pids:
            stop(pid)
        # Reap detached SDK descendants. Any cleanup beyond the recorded Server
        # also requires exact mount namespace, HOME, UID and process birth.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    time.sleep(.05)
            except ChildProcessError:
                break
        for proc in Path('/proc').iterdir():
            if proc.name.isdigit():
                pid = int(proc.name)
                birth = identity(pid)
                if birth is not None and identity(pid) == birth:
                    os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    time.sleep(.05)
            except ChildProcessError:
                break
        assert not any(identity(int(p.name)) is not None for p in Path('/proc').iterdir()
                       if p.name.isdigit()), 'private fixture process survived cleanup'


def main():
    if sys.argv[1:2] == ['--inside']:
        inside(Path(sys.argv[2]))
        return
    if len(sys.argv) != 3:
        raise SystemExit('usage: smoke-cam-server-setup-static.py SERVER RELEASE_BUNDLE')
    server, bundle = map(lambda p: Path(p).resolve(), sys.argv[1:])
    for binary in (server,):
        header = subprocess.check_output(['readelf', '-l', str(binary)], text=True)
        dynamic = subprocess.check_output(['readelf', '-d', str(binary)], text=True)
        assert 'INTERP' not in header and '(NEEDED)' not in dynamic
    with tempfile.TemporaryDirectory(prefix='cam-server-setup-rootfs-') as temporary:
        root = Path(temporary)
        for name in ('bin', 'release', 'tmp', 'home/' + root.name):
            (root / name).mkdir(parents=True, exist_ok=True)
        shutil.copy2(server, root / 'bin/cam-server')
        shutil.copy2(bundle, root / 'release/bundle')
        shutil.copy2(str(bundle) + '.json', root / 'release/bundle.json')
        subprocess.run(['unshare', '-Urm', '--', sys.executable, '-B',
                        str(Path(__file__).resolve()), '--inside', str(root)],
                       cwd='/', check=True, timeout=120)


if __name__ == '__main__':
    main()
