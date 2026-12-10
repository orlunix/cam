"""Node management reuses Client IPC, without starting a TUI or agent."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import socketserver
import struct
import threading

import pytest

from camc_pkg import cli, client_control as control


def arguments(command='node', action='list', **kwargs):
    value = dict(command=command, node_action=action,
                 client_config=None, clientd=None, host='host-b', name='work',
                 port=2222, user='someone', key='~/.ssh/key', node='work', json=True)
    value.update(kwargs)
    return argparse.Namespace(**value)


@pytest.fixture
def relay(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    path = home / 'client.json'
    config = dict(client_id='test-client', runtime_dir=str(runtime), endpoints=[])
    def save():
        path.write_text(json.dumps(config))
        path.chmod(0o600)
    save()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setattr(control, '_client_peer', lambda connection, path: None)
    calls = []
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            request = json.loads(self.rfile.readline())
            calls.append(request)
            try:
                data = server.answer(request['action'], request['args'])
                reply = dict(id=request['id'] if not server.wrong_id else 'wrong', data=data)
            except ValueError as exc:
                reply = dict(id=request['id'], error=str(exc))
            self.wfile.write(json.dumps(reply).encode() + b'\n')
    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
    server = Server(str(runtime / 'client.sock'), Handler)
    server.wrong_id = False
    def answer(action, args):
        if action == 'node.ssh_add':
            config['endpoints'].append(dict(node_id='beefcafe', name=args['name'], command=[
                'ssh', '-T', '-p', str(args['port']), '--', args['host'], 'private-remote-command'],
                token_file='/private/token-secret'))
            save()
            return dict(ok=True, node_id='beefcafe')
        if action == 'node.sync':
            return dict(ok=True, node_id=args['node_id'], agents_synced=3)
        return dict(daemon='healthy', nodes=[dict(node_id='beefcafe', ready=True)])
    server.answer = answer
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
    thread.start()
    try:
        yield path, config, calls, server, save
    finally:
        server.shutdown()
        server.server_close()
        thread.join(3)


def test_add_connects_and_refreshes_in_one_user_operation(relay):
    path, config, calls, unused, save = relay
    result, code = control.client_control(arguments(action='add', client_config=str(path)))
    assert code == 0 and result == dict(nodes=[dict(node_id='beefcafe', name='work',
        state='ready', agents_synced=3)], synced=1, failed=0)
    assert [c['action'] for c in calls] == ['health', 'node.ssh_add', 'node.sync']
    assert calls[1]['args'] == dict(host='host-b', port=2222, user='someone', name='work',
                                  key=str(path.parent / '.ssh/key'))
    assert len(config['endpoints']) == 1


@pytest.mark.parametrize('reference', ['work', 'WORK', 'host-b.example', 'host-b', 'beefcafe', 'beef'])
def test_sync_accepts_name_host_and_id(relay, reference):
    path, config, calls, unused, save = relay
    config['endpoints'] = [dict(node_id='beefcafe', name='work', command=[
        'ssh', '-T', '--', 'host-b.example', 'cam-server connect'])]
    save()
    result, code = control.client_control(arguments(action='sync', client_config=str(path), node=reference))
    assert code == 0 and result['nodes'][0]['agents_synced'] == 3
    assert [c['action'] for c in calls] == ['health', 'node.sync']
    assert calls[-1]['args'] == dict(node_id='beefcafe')


def test_list_is_public_and_preserves_ssh_and_token_configuration(relay):
    path, config, calls, unused, save = relay
    config['endpoints'] = [dict(node_id='beefcafe', name='work', token_file='/private/token-secret',
                               command=['ssh', '-i', '/private/key-secret', '--', 'host-b', 'secret-command'])]
    save()
    before = path.read_bytes()
    rows, code = control.client_control(arguments(client_config=str(path)))
    assert code == 0 and rows == [dict(node_id='beefcafe', name='work', host='host-b', ready=True)]
    assert 'secret' not in json.dumps(rows)
    assert path.read_bytes() == before
    assert [c['action'] for c in calls] == ['health']


@pytest.mark.parametrize('legacy', [False, True])
def test_partial_add_retains_profile_and_never_repeats_mutation(relay, legacy):
    path, config, calls, server, save = relay
    original = server.answer
    def answer(action, args):
        if action == 'node.sync':
            if legacy:
                return dict(members=[], updated_nodes=[])
            raise ValueError('SSH unavailable')
        return original(action, args)
    server.answer = answer
    result, code = control.client_control(arguments(action='add', client_config=str(path)))
    assert code == 2 and result['failed'] == 1
    assert 'remains configured' in result['nodes'][0]['error']
    assert len(config['endpoints']) == 1
    assert [c['action'] for c in calls].count('node.ssh_add') == 1
    assert [c['action'] for c in calls].count('node.sync') == 1


@pytest.mark.parametrize('reference', ['work', 'missing'])
def test_ambiguous_or_unknown_node_does_not_mutate(relay, reference):
    path, config, calls, unused, save = relay
    config['endpoints'] = [dict(node_id=identity, name='work', socket='/private/socket')
                           for identity in ('aaaaaaaa', 'bbbbbbbb')]
    save()
    with pytest.raises(ValueError, match='ambiguous|unknown'):
        control.client_control(arguments(action='sync', client_config=str(path), node=reference))
    assert calls == []


def test_response_id_mismatch_is_rejected_without_retry(relay):
    path, unused, calls, server, save = relay
    server.wrong_id = True
    with pytest.raises(ValueError, match='ID mismatch'):
        control.client_control(arguments(client_config=str(path)))
    assert len(calls) == 1


def test_lost_add_response_reports_unknown_outcome_without_resubmission(relay):
    path, config, calls, server, unused = relay
    original = server.answer
    def answer(action, args):
        result = original(action, args)
        if action == 'node.ssh_add':
            server.wrong_id = True
        return result
    server.answer = answer
    with pytest.raises(ValueError, match='may have completed'):
        control.client_control(arguments(action='add', client_config=str(path)))
    assert len(config['endpoints']) == 1
    assert [c['action'] for c in calls] == ['health', 'node.ssh_add']


def test_invalid_health_never_starts_a_second_daemon(relay, monkeypatch):
    path, unused, calls, server, unused_save = relay
    server.answer = lambda action, args: []
    def unexpected(*args, **kwargs):
        pytest.fail('malformed health must not start a second daemon')
    monkeypatch.setattr(control.subprocess, 'Popen', unexpected)
    with pytest.raises(ValueError, match='health result'):
        control._client_start(str(path), relay[1])
    assert [c['action'] for c in calls] == ['health']


def test_empty_list_never_creates_config_or_service(tmp_path):
    path = tmp_path / 'absent/client.json'
    result, code = control.client_control(arguments(client_config=str(path)))
    assert code == 0 and result == [] and not path.parent.exists()


def test_missing_sync_config_does_not_create_identity(tmp_path):
    path = tmp_path / 'absent/client.json'
    with pytest.raises(ValueError, match='node add HOST'):
        control.client_control(arguments(action='sync', client_config=str(path), node=None))
    assert not path.parent.exists()


def test_empty_sync_does_not_start_daemon(relay):
    path, unused, calls, unused_server, unused_save = relay
    with pytest.raises(ValueError, match='No configured Nodes'):
        control.client_control(arguments(action='sync', client_config=str(path), node=None))
    assert not calls


def test_sync_all_keeps_successful_nodes_when_another_fails(relay):
    path, config, calls, server, save = relay
    config['endpoints'] = [dict(node_id=identity, name=name, socket='/private/' + name)
                           for identity, name in [('aaaaaaaa', 'offline'), ('beefcafe', 'work')]]
    save()
    before = path.read_bytes()
    original = server.answer
    def answer(action, args):
        if action == 'node.sync' and args['node_id'] == 'aaaaaaaa':
            raise ValueError('SSH unavailable')
        return original(action, args)
    server.answer = answer
    result, code = control.client_control(arguments(action='sync', client_config=str(path), node=None))
    assert code == 2 and result['synced'] == 1 and result['failed'] == 1
    assert [n['state'] for n in result['nodes']] == ['unverified', 'ready']
    assert [c['action'] for c in calls] == ['health', 'node.sync', 'node.sync']
    assert path.read_bytes() == before


def test_sync_all_with_no_failures(relay):
    path, config, calls, unused, save = relay
    config['endpoints'] = [dict(node_id=identity, name=identity, socket='/private/socket')
                           for identity in ('aaaaaaaa', 'beefcafe')]
    save()
    result, code = control.client_control(arguments(action='sync', client_config=str(path), node=None))
    assert code == 0 and result['synced'] == 2 and result['failed'] == 0
    assert [c['args']['node_id'] for c in calls if c['action'] == 'node.sync'] == ['aaaaaaaa', 'beefcafe']


def test_create_reuses_identity_and_existing_configuration(tmp_path):
    path = tmp_path / 'config/client.json'
    name, first = control._client_config(str(path), True)
    before = path.read_bytes()
    unused, second = control._client_config(str(path), True)
    assert first == second and path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('mode', [0o644, 0o660])
def test_nonprivate_config_is_rejected(relay, mode):
    path = relay[0]
    path.chmod(mode)
    with pytest.raises(ValueError, match='owner-only'):
        control.client_control(arguments(client_config=str(path)))
    assert not relay[2]


@pytest.mark.parametrize('port', [0, -1, 65536])
def test_bad_port_has_no_setup_side_effect(tmp_path, port):
    path = tmp_path / 'no/client.json'
    with pytest.raises(ValueError, match='port'):
        control.client_control(arguments(action='add', client_config=str(path), port=port))
    assert not path.parent.exists()


def test_no_node_action_is_actionable_without_startup(tmp_path):
    with pytest.raises(ValueError, match='Choose node'):
        control.client_control(arguments(action=None, client_config=str(tmp_path / 'no.json')))


def test_foreign_uid_is_rejected_before_reading_daemon_configuration():
    class Foreign:
        def getsockopt(self, *args):
            return struct.pack('3i', os.getpid(), os.getuid() + 1, 0)
    with pytest.raises(ValueError, match='not owned'):
        control._client_peer(Foreign(), '/unused')


def test_cli_dispatches_sync_and_preserves_json_result(monkeypatch, capsys):
    answer = dict(nodes=[dict(node_id='beefcafe', state='ready', agents_synced=3)], synced=1, failed=0)
    monkeypatch.setattr(control, 'client_control', lambda args: (answer, 0))
    with pytest.raises(SystemExit) as result:
        cli.cmd_client_control(arguments(action='sync'))
    assert result.value.code == 0
    assert json.loads(capsys.readouterr().out) == answer


@pytest.mark.parametrize('argv,code,expected', [
    (['node', '--help'], 0, '{add,list,sync}'),
    (['node', 'sync', '--help'], 0, '[node]'),
    (['node', 'connect'], 2, 'invalid choice'),
    (['relay'], 2, 'invalid choice'),
])
def test_public_cli_has_only_add_list_sync(tmp_path, argv, code, expected):
    env = dict(os.environ, HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / 'config'),
               PYTHONPATH=str(Path(cli.__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, '-m', 'camc_pkg'] + argv, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    assert result.returncode == code, result.stderr
    assert expected in result.stdout + result.stderr
    assert not (tmp_path / 'config').exists()
