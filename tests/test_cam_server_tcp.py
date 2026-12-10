"""Real mutual-TLS transport and launcher isolation; disposable Unix backend."""
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time

import pytest

from camc_pkg import server_tcp, tool_launcher
from camc_pkg.server_client import (CamServerConnection, cam_server_socket,
                                   launcher_server_environment, _same_server_host)
from camc_pkg.server_protocol import CamProtocolError, cam_read_frame
from test_cam_server_protocol import ipc, message
from test_camc_server import server_entry, service_case


@pytest.mark.parametrize('owner,local,expected', [
    ('node-a', 'node-a', True),
    ('node-a.example', 'node-a', True),
    ('node-a', 'node-a.example', True),
    ('node-a.lan-one', 'node-a.lan-two', False),
    ('node-a', 'node-b', False),
])
def test_owner_locality_does_not_infer_a_network_route(owner, local, expected):
    assert _same_server_host(owner, local) is expected


@pytest.fixture
def tcp(ipc):
    root = ipc.home / '.cam/server'
    root.mkdir(mode=0o700)
    source = Path(server_tcp.__file__).read_text()
    receipt = server_tcp.start(str(root), 'localhost', ipc.server_address, 'node-a', source, enable=True)
    config = server_tcp.read(receipt['connection_file'])
    # Simulate the real LSF boundary: the owner's Unix socket is not visible.
    config['socket'] = str(root / 'invisible.sock')
    connection = root / 'lsf-client.json'
    server_tcp.write(str(connection), config)
    try:
        yield ipc, root, receipt, {'connection_file': str(connection)}, config
    finally:
        server_tcp.stop(str(root), 'localhost')


def test_tls_carries_real_cam_operations_and_stdout(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    with CamServerConnection(endpoint, 3) as server:
        assert server.node_id == 'node-a'
        assert server.resolve(None, 'worker')['agent_id'] == 'beefcafe'
        output, errors, code = server.submit(message())
        assert (output, errors, code) == ('OK\n', '', 0)
    assert len(ipc.messages) == 1


def test_failure_after_submission_does_not_replay(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    ipc.respond = lambda request: {'type': 'error', 'error': 'unknown outcome'}
    with pytest.raises(CamProtocolError, match='unknown outcome'):
        with CamServerConnection(endpoint, 3) as server:
            server.submit(message())
    assert len(ipc.messages) == 1


def test_unix_is_preferred_when_visible(tcp, monkeypatch):
    ipc, root, receipt, endpoint, cfg = tcp
    endpoint = {'connection_file': receipt['connection_file']}
    monkeypatch.setattr(socket, 'gethostname', lambda: 'localhost')
    monkeypatch.setattr(socket, 'create_connection', lambda *a, **kw: pytest.fail('unexpected TCP fallback'))
    with CamServerConnection(endpoint) as server:
        assert server.node_id == 'node-a'


def test_wrong_unix_node_does_not_fall_back(tcp, monkeypatch):
    ipc, root, receipt, endpoint, cfg = tcp
    monkeypatch.setattr(socket, 'gethostname', lambda: 'localhost')
    cfg.update(socket=ipc.server_address, node_id='other-node')
    server_tcp.write(endpoint['connection_file'], cfg)
    monkeypatch.setattr(socket, 'create_connection', lambda *a, **kw: pytest.fail('identity mismatch must fail closed'))
    with pytest.raises(CamProtocolError, match='identity mismatch'):
        with CamServerConnection(endpoint):
            pass


@pytest.mark.parametrize('collision', ['visible-socket', 'ordinary-file'])
def test_remote_owner_skips_same_path_on_execution_host(tcp, monkeypatch, collision):
    ipc, root, receipt, endpoint, cfg = tcp
    monkeypatch.setattr(socket, 'gethostname', lambda: 'execution-host')
    if collision == 'visible-socket':
        cfg['socket'] = ipc.server_address
    else:
        local_file = root / 'not-a-socket'
        local_file.write_text('belongs to the execution host')
        cfg['socket'] = str(local_file)
    server_tcp.write(endpoint['connection_file'], cfg)
    with CamServerConnection(endpoint, 3) as server:
        assert server.socket.family == socket.AF_INET
        assert server.node_id == 'node-a'
        assert server.submit(message()) == ('OK\n', '', 0)
    assert len(ipc.messages) == 1


def test_client_certificate_is_required(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    context = ssl.create_default_context(cafile=cfg['ca'])
    with pytest.raises((OSError, ValueError)):
        with socket.create_connection(('localhost', cfg['port']), 3) as raw:
            with context.wrap_socket(raw, server_hostname='localhost') as stream:
                stream.sendall(b'{"type":"hello","version":1,"role":"camc"}\n')
                cam_read_frame(stream.makefile('rb'))
    assert not ipc.messages


def test_tls_credential_cannot_register_a_forwarding_client(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    with server_tcp.connect(cfg) as stream:
        stream.sendall(b'{"type":"hello","version":1,"role":"client"}\n')
        assert stream.recv(4096) == b''
    assert not ipc.messages


def test_launcher_context_routes_owner_operations_without_tmux(tcp, server_entry):
    ipc, root, receipt, endpoint, cfg = tcp
    record = dict(id='beefcafe', hostname='localhost', task={'name': 'worker', 'tool': 'claude'})
    (ipc.home / '.cam/agents.json').write_text(json.dumps([record]))
    env = dict(ipc.env, CAMC_SERVER_CONNECTION=endpoint['connection_file'])
    env.pop('TMUX', None)
    env.pop('TMUX_PANE', None)
    result = subprocess.run(server_entry + ['capture', 'beefcafe', '--lines', '5'],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == 'OK\n' and len(ipc.messages) == 1
    assert ipc.resolutions[-1]['node'] == 'node-a'
    assert ipc.messages[0]['operation'] == 'agent.capture'


def test_server_hostname_and_private_credentials_are_checked(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    cfg['host'] = '127.0.0.1'
    server_tcp.write(endpoint['connection_file'], cfg)
    with pytest.raises(ssl.SSLError):
        with CamServerConnection(endpoint):
            pass
    cfg['host'] = 'localhost'
    server_tcp.write(endpoint['connection_file'], cfg)
    os.chmod(cfg['key'], 0o644)
    try:
        with pytest.raises(CamProtocolError, match='credential'):
            with CamServerConnection(endpoint):
                pass
    finally:
        os.chmod(cfg['key'], 0o600)


def test_stop_restart_reuse_and_high_port(tcp):
    ipc, root, first, endpoint, cfg = tcp
    source = Path(server_tcp.__file__).read_text()
    again = server_tcp.start(str(root), 'localhost', ipc.server_address, 'node-a', source)
    assert again['pid'] == first['pid'] and again['port'] == first['port'] > 1024
    server_tcp.stop(str(root), 'localhost')
    assert not server_tcp.state(str(root), 'localhost')['running']
    restarted = server_tcp.start(str(root), 'localhost', ipc.server_address, 'node-a', source)
    assert restarted['pid'] != first['pid'] and restarted['port'] == first['port']
    disabled = server_tcp.start(str(root), 'localhost', ipc.server_address, 'node-a', source, enable=False)
    assert not disabled['enabled'] and not disabled['running']
    assert not server_tcp.start(str(root), 'localhost', ipc.server_address, 'node-a', source)['running']


def test_connection_context_is_opt_in_and_launcher_uses_owner(tcp, monkeypatch):
    ipc, root, receipt, endpoint, cfg = tcp
    monkeypatch.setenv('HOME', str(ipc.home))
    monkeypatch.setattr(socket, 'gethostname', lambda: 'localhost')
    assert cam_server_socket({}) is None  # enabling TCP does not alter ordinary camc
    context = launcher_server_environment({})
    assert context == {'CAMC_SERVER_CONNECTION': receipt['connection_file']}
    assert cam_server_socket(context) == {'connection_file': receipt['connection_file']}


def test_local_fallback_does_not_inherit_remote_endpoint(tmp_path):
    tool = tmp_path / 'tool'
    tool.write_text('#!/bin/sh\n[ "$1" = --version ] && exit 0\n'
                    '[ -z "$CAMC_SERVER_CONNECTION" ] || exit 91\necho local-ok\n')
    tool.chmod(0o700)
    command, unused = tool_launcher.build_auto_launcher_command(
        ['/bin/false', '{command}'], {'transport': 'ssh', '_auto_plan': []},
        [str(tool)], str(tmp_path), 'tool', preferred_tool_path=str(tool),
        local_tool_argv=[str(tool)], target_env={'CAMC_SERVER_CONNECTION': '/owner/private/client.json'},
        target_unset=['CAMC_SERVER_CONNECTION'])
    result = subprocess.run(command, env=dict(os.environ, CAMC_SERVER_CONNECTION='/stale/parent'),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    assert result.returncode == 0, result.stderr
    assert 'local-ok' in result.stdout


@pytest.mark.parametrize('mode', ['local', 'current', 'remote', 'fallback'])
def test_connection_injection_is_confined_to_remote_launcher(tmp_path, monkeypatch, mode):
    from camc_pkg import cli
    from test_tool_launcher import _capture_run
    monkeypatch.setenv('CAMC_SERVER_CONNECTION', '/stale/parent')
    monkeypatch.setattr('camc_pkg.server_client.launcher_server_environment',
                        lambda: {'CAMC_SERVER_CONNECTION': '/owner/client.json'})
    launcher = 'none'
    if mode == 'current':
        launcher = 'auto'
        monkeypatch.setattr(cli, 'detect_current_autorun_allocation', lambda _env: {'job_id': '123', 'host': 'host'})
    elif mode == 'fallback':
        launcher = 'auto'
        monkeypatch.setattr(cli, 'resolve_named_tool_launcher', lambda *_a, **_kw:
                            ([], {'preset': 'auto', 'transport': 'local', 'fallback': True}, []))
    elif mode == 'remote':
        launcher = 'ssh execution.example {command}'
    result = _capture_run(tmp_path, monkeypatch, 'claude', launcher)
    assert 'CAMC_SERVER_CONNECTION' not in result['launch'][3]['env']
    command = result['launch'][1]
    assert ('/owner/client.json' in ' '.join(command)) == (mode == 'remote')


def test_cli_manages_tcp_with_server_without_duplicate_listener(server_entry, service_case):
    case = service_case
    bundle, unused = case.bundle()
    first = case.start(bundle)
    result = case.call('start', '--tcp', '--tcp-port', '0', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    value = json.loads(result.stdout)
    tcp = value['tcp']
    assert tcp['enabled'] and tcp['running']
    if tcp.get('mode') == 'integrated':
        # Enabling the in-process listener restarts the existing Server once.
        assert value['pid'] != first['pid'] and value['pid'] == tcp['pid']
    else:
        assert value['pid'] == first['pid']
    assert tcp['bind'] == '0.0.0.0' and tcp['port'] > 1024
    result = case.call('start', '--json')
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)['tcp']['pid'] == tcp['pid']
    stopped = case.call('stop', '--json')
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert not json.loads(stopped.stdout)['tcp']['running']
    restarted = case.call('start', '--json')
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    value = json.loads(restarted.stdout)
    assert value['tcp']['port'] == tcp['port'] and value['tcp']['running']
    assert value['node_id'] == first['node_id']
    previous_server, previous_tcp = value['pid'], value['tcp']['pid']
    restarted = case.call('restart', '--json')
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    value = json.loads(restarted.stdout)
    assert value['pid'] != previous_server and value['tcp']['pid'] != previous_tcp
    assert value['tcp']['port'] == tcp['port'] and value['node_id'] == first['node_id']
    # In particular, do not reuse a transport tied to the previous backend PID.
    time.sleep(.7)
    checked = case.call('status', '--json')
    assert checked.returncode == 0 and json.loads(checked.stdout)['tcp']['running']


def test_cli_tcp_flags_do_not_apply_to_status(server_entry, tmp_path):
    from test_camc_server import invoke
    result = invoke(server_entry, tmp_path, 'server', 'status', '--tcp', '--json')
    assert result.returncode == 2 and 'tcp_options_require_start' in result.stdout
