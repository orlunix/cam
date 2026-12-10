"""Headless Node onboarding with real OpenSSH, Client and Server processes.

Set CAMC_NODE_TEST_BIN_DIR to a complete router test release containing
examples/router_test_client, examples/router_test_node and the matching
Server bundle. Only disposable Homes, credentials and services are used.
"""
import json
import os
from pathlib import Path
import pwd
import shlex
import signal
import subprocess
import sys

import pytest


def test_add_sync_list_without_tui_and_reuse_daemon(monkeypatch):
    bindir = os.environ.get('CAMC_NODE_TEST_BIN_DIR')
    if not bindir:
        pytest.skip('set CAMC_NODE_TEST_BIN_DIR to the isolated router test release')
    monkeypatch.setenv('CAM_ROUTER_BIN_DIR', bindir)
    monkeypatch.setenv('CAM_CLIENT_TEST_DAEMON_BIN', str(Path(bindir) / 'examples/router_test_client'))
    helpers = Path(__file__).resolve().parents[1] / 'components/cam-router/tests'
    monkeypatch.syspath_prepend(str(helpers))
    import test_router_e2e as routing
    import test_tui_e2e as baseline
    from test_tui_ssh_nodes import SSHService
    import paramiko

    suite = baseline.TuiTests()
    suite.setUp()
    service = None
    cold_config = None
    try:
        node = suite.managed_node()
        config_dir = node.home / '.config/cam-server'
        config_dir.mkdir(parents=True)
        node.env['XDG_CONFIG_HOME'] = str(node.home / '.config')
        routing.private_json(config_dir / (routing.socket.gethostname() + '.json'), node.config)
        remote_bin = node.home / '.local/bin'
        remote_bin.mkdir(parents=True)
        # Serve uses the isolated test Node even when bootstrap restarts it;
        # version/connect continue to exercise the real released Server.
        server_entry = remote_bin / 'cam-server'
        server_entry.write_text('#!/bin/sh\nif [ "$1" = serve ]; then exec %s "$@"; fi\nexec %s "$@"\n' %
                               (shlex.quote(str(routing.TEST_NODE)), shlex.quote(str(routing.SERVER))))
        server_entry.chmod(0o700)
        cold_config = config_dir / (routing.socket.gethostname() + '.json')
        routing.private_json(node.home / '.cam/agents.json', [dict(id='beefcafe',
            hostname=routing.socket.gethostname(), status='dead', state='stopped',
            task=dict(name='node-e2e-worker', tool='codex'))])
        key = paramiko.RSAKey.generate(2048)
        keyfile = suite.base / 'test-key'
        key.write_private_key_file(str(keyfile))
        keyfile.chmod(0o600)
        service = SSHService(node, pwd.getpwuid(os.getuid()).pw_name, key=key)
        known = suite.base / 'known-hosts'
        known.write_text('[127.0.0.1]:%d %s %s\n' % (service.port, service.hostkey.get_name(), service.hostkey.get_base64()))
        # OpenSSH sees only this test's known host and generated key.
        ssh_config = suite.base / 'ssh-config'
        ssh_config.write_text('Host *\n  UserKnownHostsFile %s\n  GlobalKnownHostsFile /dev/null\n'
                              '  StrictHostKeyChecking yes\n  IdentitiesOnly yes\n' % known)
        wrapper = suite.base / 'bin'
        wrapper.mkdir()
        (wrapper / 'ssh').write_text('#!/bin/sh\nexec /usr/bin/ssh -F "$CAM_TEST_SSH_CONFIG" "$@"\n')
        (wrapper / 'ssh').chmod(0o700)
        home = suite.base / 'client-home'
        home.mkdir(mode=0o700)
        env = dict(suite.env, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                   PATH=str(wrapper) + ':' + os.environ['PATH'],
                   CAM_TEST_SSH_CONFIG=str(ssh_config), SSH_AUTH_SOCK='',
                   PYTHONPATH=str(Path(__file__).resolve().parents[1] / 'src'))
        routing.private_json(suite.client_config, dict(client_id='c1', runtime_dir=str(suite.runtime),
                                                      endpoints=[], poll_seconds=60))
        artifact = os.environ.get('CAMC_NODE_TEST_CAMC')
        interpreter = os.environ.get('CAMC_NODE_TEST_PYTHON', sys.executable)
        command = [interpreter, artifact] if artifact else [interpreter, '-m', 'camc_pkg']

        def invoke(*args):
            result = subprocess.run(command + ['node'] + list(args) + ['--client-config', str(suite.client_config), '--json'],
                                    env=env, cwd=str(home), stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, universal_newlines=True, timeout=90)
            assert result.returncode == 0, result.stdout + result.stderr
            return json.loads(result.stdout)

        added = invoke('add', '127.0.0.1', '--port', str(service.port), '--key', str(keyfile),
                       '--name', 'test-node', '--clientd', str(baseline.DAEMON))
        assert added['synced'] == 1 and added['failed'] == 0
        assert added['nodes'][0]['node_id'] == node.node_id
        config_before = suite.client_config.read_bytes()
        epoch = suite.rpc('snapshot')['epoch']
        assert invoke('sync', 'test-node', '--clientd', '/must-not-start-another-client')['synced'] == 1
        assert invoke('sync')['synced'] == 1  # no argument means every saved Node
        rows = invoke('list')
        assert len(rows) == 1 and rows[0]['ready'] and rows[0]['host'] == '127.0.0.1'
        assert suite.client_config.read_bytes() == config_before
        assert suite.rpc('snapshot')['epoch'] == epoch
        assert service.logins
        assert 'token' not in json.dumps(rows) and str(keyfile) not in json.dumps(rows)
        other_config = suite.base / 'different-client.json'
        other_config.write_bytes(config_before)
        other_config.chmod(0o600)
        collision = subprocess.run(command + ['node', 'sync', 'test-node',
            '--client-config', str(other_config), '--clientd', '/must-not-start-a-second-client'],
            env=env, cwd=str(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=10)
        assert collision.returncode == 2 and 'Another Client configuration' in collision.stderr
        assert suite.rpc('snapshot')['epoch'] == epoch

        # Use a second real Server as the management Node, then remove only
        # this test's target connection. Local commands must remain usable.
        source = suite.managed_node('b', 'a')
        suite.rpc('node.upsert', dict(node_id=source.node_id, socket=str(source.socket),
                                      token_file=str(suite.tokens['c1']), name='source'))
        suite.until(lambda: any(n['node_id'] == source.node_id and n['ready']
                                for n in suite.rpc('snapshot')['nodes']))
        routed_env = dict(env, CAM_SERVER_SOCKET=str(source.socket), CAM_SERVER_TIMEOUT='5')
        def routed(*args):
            return subprocess.run(command + list(args), env=routed_env, cwd=str(home),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=25)
        def visible():
            result = routed('--json', 'list', '--all')
            assert result.returncode == 0, result.stdout + result.stderr
            return any(a['id'] == 'beefcafe' for a in json.loads(result.stdout))
        suite.until(visible)
        target = node.node_id + ':beefcafe'
        initial_status = routed('--json', 'status', target)
        assert initial_status.returncode == 0, initial_status.stdout + initial_status.stderr
        suite.rpc('node.disconnect', dict(node_id=node.node_id))
        suite.until(lambda: not visible())
        unavailable = routed('--json', 'status', target)
        assert unavailable.returncode != 0, unavailable.stdout + unavailable.stderr
        assert routed('--json', 'list', '--local').returncode == 0
        old_epoch = node.status()['server_epoch']
        node.stop()
        suite.until(lambda: not node.socket.exists())
        restored = invoke('add', '127.0.0.1', '--port', str(service.port), '--key', str(keyfile),
                           '--name', 'test-node')
        assert restored['synced'] == 1 and restored['failed'] == 0
        assert node.status()['server_epoch'] != old_epoch, 'add did not restart the cold Server'
        suite.until(visible)
        restored_status = routed('--json', 'status', target)
        assert restored_status.returncode == 0, restored_status.stdout + restored_status.stderr
        assert json.loads(restored_status.stdout)['id'] == 'beefcafe'
    finally:
        if suite.client_socket.exists():
            suite.rpc('shutdown')
            suite.until(lambda: not suite.client_socket.exists())
        if service:
            service.close()
        # Cold bootstrap creates a detached Server. Select only this test's
        # exact config argv; never signal a user/production Server.
        if cold_config:
            for entry in Path('/proc').iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    if entry.stat().st_uid != os.getuid():
                        continue
                    argv = (entry / 'cmdline').read_bytes().split(b'\0')
                    if b'serve' in argv and b'--config' in argv and os.fsencode(str(cold_config)) in argv:
                        os.kill(int(entry.name), signal.SIGTERM)
                except (OSError, ValueError):
                    pass
        suite.tearDown()
