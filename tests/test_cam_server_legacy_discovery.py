"""Updating camc alone recovers a legacy remote tool's owner connection."""
import json
import os
from pathlib import Path
import socket
import subprocess

import pytest

from camc_pkg.server_client import (recover_launcher_server_connection,
                                   resolve_server_endpoint, cam_server_socket)
from camc_pkg import server_tcp
from test_cam_server_tcp import tcp
from test_cam_server_protocol import ipc
from test_camc_server import server_entry


@pytest.fixture
def legacy(tmp_path):
    directory = tmp_path / '.cam/server/tcp-owner.example'
    directory.mkdir(parents=True, mode=0o700)
    config = dict(host='owner.example', port=33333, node_id='owner-node', socket='/missing.sock',
                  ca='/private/ca.crt', cert='/private/client.crt', key='/private/client.key')
    server_tcp.write(str(directory / 'client.json'), config)
    server_tcp.write(str(directory / 'server.json'), dict(config, enabled=True))
    record = dict(id='beefcafe', hostname='owner.example', launch_id='launch-1', status='alive')
    server_tcp.write(str(tmp_path / '.cam/agents.json'), [record])
    env = dict(HOME=str(tmp_path), CAMC_AGENT_ID='beefcafe', CAMC_AGENT_ADDRESS='owner.example:beefcafe',
               CAMC_AGENT_LAUNCH_ID='launch-1')
    return env, record, directory


def test_legacy_identity_discovers_owner_without_new_variable(legacy):
    env, record, directory = legacy
    assert recover_launcher_server_connection(env)
    assert env['CAMC_SERVER_CONNECTION'] == str(directory / 'client.json')


def test_every_connection_caller_can_recover_owner_without_cli_bootstrap(legacy, monkeypatch):
    env, record, directory = legacy
    monkeypatch.setattr(socket, 'create_connection',
                        lambda *a, **kw: pytest.fail('endpoint selection must not open a network connection'))
    endpoint = resolve_server_endpoint(env)
    assert endpoint == {'connection_file': str(directory / 'client.json')}
    assert cam_server_socket(env) == endpoint


def test_explicit_socket_precedes_implicit_owner_recovery(legacy):
    env, record, directory = legacy
    env['CAM_SERVER_SOCKET'] = '/explicit/local.sock'
    assert resolve_server_endpoint(env) == '/explicit/local.sock'
    assert 'CAMC_SERVER_CONNECTION' not in env


def test_local_discovery_uses_injected_home_and_preserves_standalone(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, 'gethostname', lambda: 'local-host')
    env = {'HOME': str(tmp_path)}
    assert resolve_server_endpoint(env) is None
    card = tmp_path / '.cam/server/endpoint-local-host.json'
    card.parent.mkdir(mode=0o700, parents=True)
    server_tcp.write(str(card), {'socket': '/local/server.sock'})
    assert resolve_server_endpoint(env) == '/local/server.sock'


def test_generation_only_context_recovers_missing_address(legacy):
    env, record, directory = legacy
    env.pop('CAMC_AGENT_ADDRESS')
    assert recover_launcher_server_connection(env)
    assert env['CAMC_AGENT_ADDRESS'] == 'owner.example:beefcafe'


def test_older_identity_without_generation_does_not_invent_one(legacy):
    env, record, directory = legacy
    env.pop('CAMC_AGENT_LAUNCH_ID')
    assert recover_launcher_server_connection(env)
    assert 'CAMC_AGENT_LAUNCH_ID' not in env


def test_legacy_mailbox_identity_does_not_depend_on_monitor(legacy):
    env, record, directory = legacy
    mailbox = Path(env['HOME']) / '.cam/owner-messages/beefcafe.launch-1'
    mailbox.mkdir(parents=True, mode=0o700)
    server_tcp.write(str(mailbox / 'owner.json'), dict(version=1, agent_id='beefcafe',
                     owner='owner.example', launch_id='launch-1', closed=True, heartbeat=0))
    env = dict(HOME=env['HOME'], CAMC_MESSAGE_MAILBOX=str(mailbox))
    assert recover_launcher_server_connection(env)
    assert env['CAMC_AGENT_ID'] == 'beefcafe' and env['CAMC_AGENT_LAUNCH_ID'] == 'launch-1'


@pytest.mark.parametrize('problem', ['no-identity', 'lsf-only', 'id-only', 'stale-launch', 'wrong-owner', 'dead',
                                    'duplicate', 'unsafe-registry', 'unsafe-connection', 'disabled',
                                    'wrong-node', 'local-owner', 'owner-worker'])
def test_uncertain_identity_does_not_select_a_server(legacy, problem):
    env, record, directory = legacy
    records = Path(env['HOME']) / '.cam/agents.json'
    if problem == 'no-identity':
        env = {'HOME': env['HOME']}
    elif problem == 'lsf-only':
        env = {'HOME': env['HOME'], 'LSB_JOBID': '12345'}
    elif problem == 'id-only':
        env.pop('CAMC_AGENT_ADDRESS')
        env.pop('CAMC_AGENT_LAUNCH_ID')
    elif problem == 'stale-launch':
        env['CAMC_AGENT_LAUNCH_ID'] = 'old-launch'
    elif problem == 'wrong-owner':
        env['CAMC_AGENT_ADDRESS'] = 'other.example:beefcafe'
    elif problem == 'dead':
        server_tcp.write(str(records), [dict(record, status='dead')])
    elif problem == 'duplicate':
        server_tcp.write(str(records), [record, record])
    elif problem == 'unsafe-registry':
        records.chmod(0o666)
    elif problem == 'unsafe-connection':
        (directory / 'client.json').chmod(0o644)
    elif problem == 'disabled':
        server_tcp.write(str(directory / 'server.json'), dict(record, enabled=False))
    elif problem == 'wrong-node':
        config = server_tcp.read(str(directory / 'server.json'))
        server_tcp.write(str(directory / 'server.json'), dict(config, node_id='other-node'))
    elif problem == 'local-owner':
        server_tcp.write(str(records), [dict(record, hostname=socket.gethostname())])
        env['CAMC_AGENT_ADDRESS'] = socket.gethostname() + ':beefcafe'
    elif problem == 'owner-worker':
        env['CAMC_MESSAGE_WORKER'] = '1'
    before = dict(env)
    assert not recover_launcher_server_connection(env)
    assert env == before


def test_explicit_connection_is_preserved(legacy):
    env, record, directory = legacy
    env['CAMC_SERVER_CONNECTION'] = '/explicit/client.json'
    assert not recover_launcher_server_connection(env)
    assert env['CAMC_SERVER_CONNECTION'] == '/explicit/client.json'


@pytest.mark.parametrize('command', ['capture', 'msg'])
def test_source_and_built_cli_use_legacy_context_without_new_env(tcp, server_entry, command):
    ipc, root, receipt, endpoint, cfg = tcp
    # The same saved owner profile is available on shared HOME, but the old
    # tool has never received CAMC_SERVER_CONNECTION and has no tmux context.
    server_tcp.write(receipt['connection_file'], cfg)
    record = dict(id='beefcafe', hostname='localhost', task={'name': 'worker', 'tool': 'claude'},
                  launch_id='legacy-launch', status='alive')
    server_tcp.write(str(ipc.home / '.cam/agents.json'), [record])
    env = dict(ipc.env, CAMC_AGENT_ID='beefcafe', CAMC_AGENT_ADDRESS='localhost:beefcafe',
               CAMC_AGENT_LAUNCH_ID='legacy-launch', CAMC_MESSAGE_MAILBOX='/old/monitor-not-running')
    env.pop('CAMC_SERVER_CONNECTION', None)
    env.pop('CAM_SERVER_SOCKET', None)
    env.pop('TMUX', None)
    env.pop('TMUX_PANE', None)
    args = ['capture', 'beefcafe', '--lines', '5'] if command == 'capture' else [
        'msg', 'send', 'node-b:beefcafe', '--no-wait', '-t', 'disposable fixture only']
    entries = [server_entry]
    if '-m' not in server_entry and command == 'capture':
        entries.append([server_entry[-1]])  # exercise the shell prelude too
    for entry in entries:
        result = subprocess.run(entry + args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout == 'OK\n'
    assert len(ipc.messages) == len(entries)
    assert all(m['source'].get('agent_id') == 'beefcafe' for m in ipc.messages) if command == 'msg' else True
