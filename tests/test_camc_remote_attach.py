"""Remote attach uses saved SSH; ordinary local tmux attach stays untouched."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from camc_pkg import cli, remote, server_client, transport


@pytest.fixture
def saved_nodes(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    monkeypatch.delenv('CAM_SERVER_SOCKET', raising=False)
    monkeypatch.setattr(remote.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(remote.sys.stdout, 'isatty', lambda: True)
    path = tmp_path / 'config/cam-client' / (remote.socket.gethostname() + '.json')
    path.parent.mkdir(parents=True)
    endpoint = {'node_id': 'node-b', 'name': 'Work', 'command': [
        '/bin/ssh', '-T', '-S', '/private/master.sock', '-o', 'ControlMaster=no',
        '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
        '-p', '2222', '-l', 'someone', '-i', '/private/key', '-J', 'jump',
        '--', 'machine.example', "exec '/remote/cam-server' connect --socket /remote/sock"]}

    def write(endpoints=None):
        path.write_text(json.dumps({'endpoints': endpoints if endpoints is not None else [endpoint]}))
        path.chmod(0o600)
        return path

    write()
    calls = []
    monkeypatch.setattr(remote.os, 'execvp', lambda name, argv: calls.append((name, argv)))
    return path, endpoint, write, calls


@pytest.mark.parametrize('node', ['node-b', 'Work', 'work', 'machine.example', 'machine'])
def test_saved_node_attach_preserves_connection_and_discards_transport_command(saved_nodes, node):
    _, endpoint, _, calls = saved_nodes
    remote.ssh_attach(node + ':beefcafe')
    expected = ['/bin/ssh', '-S', '/private/master.sock', '-o', 'ControlMaster=no',
                '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                '-p', '2222', '-l', 'someone', '-i', '/private/key', '-J', 'jump',
                '-tt', '--', 'machine.example', 'exec ~/.cam/camc attach -- beefcafe']
    assert calls == [('/bin/ssh', expected)]
    assert '-T' not in calls[0][1]  # no stdio/control transport left


def test_remote_agent_is_one_quoted_argument(saved_nodes, monkeypatch):
    _, _, _, calls = saved_nodes
    agent = "weird name'; touch /tmp/do-not-create; $(whoami)"
    lookups = []
    def lookup(argv, **kwargs):
        lookups.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps([
            {'id': 'feed1234', 'task': {'name': agent}}]), '')
    monkeypatch.setattr(remote.subprocess, 'run', lookup)
    remote.ssh_attach('Work:' + agent)
    assert shlex.split(calls[0][1][-1]) == ['exec', '~/.cam/camc', 'attach', '--', 'feed1234']
    assert lookups[0][-1] == 'exec ~/.cam/camc --json list --local -n 0'


@pytest.mark.parametrize('reference', ['Work:', ':agent', 'Work:bad\nname', 'Work:bad\x00name'])
def test_invalid_reference_never_executes(saved_nodes, reference):
    with pytest.raises(ValueError, match='NODE:AGENT'):
        remote.ssh_attach(reference)
    assert not saved_nodes[-1]


def test_noninteractive_remote_attach_fails_before_connecting(saved_nodes, monkeypatch):
    monkeypatch.setattr(remote.sys.stdin, 'isatty', lambda: False)
    with pytest.raises(ValueError, match='interactive terminal'):
        remote.ssh_attach('Work:beefcafe')
    assert not saved_nodes[-1]


@pytest.mark.parametrize('mode', [0o644, 0o660])
def test_nonprivate_config_is_rejected(saved_nodes, mode):
    path, _, _, calls = saved_nodes
    path.chmod(mode)
    with pytest.raises(ValueError, match='owner-only'):
        remote.ssh_attach('Work:beefcafe')
    assert not calls


@pytest.mark.parametrize('value', [[], {}, {'endpoints': None}, {'endpoints': 'wrong'}])
def test_invalid_config_is_actionable(saved_nodes, value):
    path, _, _, calls = saved_nodes
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='node configuration'):
        remote.ssh_attach('Work:beefcafe')
    assert not calls


def test_symlink_config_is_not_followed(saved_nodes):
    path, _, _, calls = saved_nodes
    link = path.parent / 'link.json'
    link.symlink_to(path)
    with pytest.raises(ValueError, match='Cannot read'):
        remote.ssh_attach('Work:beefcafe', str(link))
    assert not calls


def test_unknown_node_never_guesses_a_host(saved_nodes):
    with pytest.raises(ValueError, match='unknown'):
        remote.ssh_attach('unconfigured.example:beefcafe')
    assert not saved_nodes[-1]


def test_duplicate_short_host_is_selected_but_node_id_is_exact(saved_nodes, monkeypatch):
    _, endpoint, write, calls = saved_nodes
    other = dict(endpoint, node_id='node-c', name='Other',
                 command=['ssh', '-T', 'machine.other.example', 'cam-server connect'])
    write([endpoint, other])
    monkeypatch.setattr('builtins.input', lambda prompt: '2')
    remote.ssh_attach('machine:beefcafe')
    assert calls[0][1][-2] == 'machine.other.example'
    calls.clear()
    remote.ssh_attach('node-c:beefcafe')
    assert calls[0][1][-2] == 'machine.other.example'


@pytest.mark.parametrize('command', [[], ['sh', '-c', 'ssh host'],
                                   ['ssh', '-N', 'host'], ['ssh', '-f', 'host'],
                                   ['ssh', '-o', 'StdinNull=yes', 'host']])
def test_local_or_opaque_profile_does_not_fall_back(saved_nodes, command):
    _, endpoint, write, calls = saved_nodes
    write([dict(endpoint, command=command)])
    with pytest.raises(ValueError, match='no supported SSH profile'):
        remote.ssh_attach('Work:beefcafe')
    assert not calls


def test_explicit_client_config_and_stdin_flags(saved_nodes, monkeypatch):
    path, endpoint, write, calls = saved_nodes
    endpoint['command'] = ['ssh', '-n', '-T', '-o', 'RequestTTY=no', '--',
                           'machine.example', 'old command']
    write()
    monkeypatch.setattr(remote.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, json.dumps([
                            {'id': 'feed1234', 'task': {'name': '--help'}}]), ''))
    remote.ssh_attach('Work:--help', str(path))
    assert calls == [('ssh', ['ssh', '-tt', '--', 'machine.example',
                              'exec ~/.cam/camc attach -- feed1234'])]


def test_server_alias_resolution_only_then_ssh(saved_nodes, monkeypatch):
    calls = saved_nodes[-1]
    events = []

    class Resolver:
        def __init__(self, path, timeout):
            events.append(('connect', path, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            events.append(('closed',))

        def resolve(self, node, agent):
            events.append(('resolve', node, agent))
            return {'node_id': 'node-b', 'agent_id': 'beefcafe'}

    monkeypatch.setattr(server_client, 'cam_server_socket', lambda: '/private/server.sock')
    monkeypatch.setattr(server_client, 'CamServerConnection', Resolver)
    remote.ssh_attach('server-alias:worker')
    assert events == [('connect', '/private/server.sock', 5),
                      ('resolve', 'server-alias', 'worker'), ('closed',)]
    assert calls[0][1][-1] == 'exec ~/.cam/camc attach -- beefcafe'


def test_bare_remote_name_is_resolved_and_ambiguity_is_chosen(capsys, saved_nodes, monkeypatch):
    _, endpoint, write, calls = saved_nodes
    write([endpoint, dict(endpoint, node_id='node-c', name='Other',
                          command=['ssh', '-T', 'other.example', 'cam-server connect'])])

    class Resolver:
        def __init__(self, path, timeout):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def resolve(self, node, agent):
            assert node is None and agent == 'worker'
            error = ValueError('ambiguous agent')
            error.candidates = [{'node_id': 'node-b', 'node': 'machine',
                                 'agent_id': 'aaaaaaaa', 'name': 'worker'},
                                {'node_id': 'node-c', 'node': 'other',
                                 'agent_id': 'bbbbbbbb', 'name': 'worker'}]
            raise error

    monkeypatch.setattr(server_client, 'cam_server_socket', lambda: '/private/server.sock')
    monkeypatch.setattr(server_client, 'CamServerConnection', Resolver)
    monkeypatch.setattr('builtins.input', lambda prompt: '2')
    monkeypatch.setattr(remote.sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(remote.sys.stdout, 'isatty', lambda: True)
    remote.ssh_attach('worker')
    assert calls == [('ssh', ['ssh', '-tt', '--', 'other.example',
                              'exec ~/.cam/camc attach -- bbbbbbbb'])]
    text = capsys.readouterr().out
    assert 'worker' in text and 'machine' in text and 'other' in text


@pytest.mark.parametrize('answer', ['', '0', '3', 'wrong'])
def test_node_chooser_cancel_or_invalid_never_attaches(saved_nodes, monkeypatch, answer):
    _, endpoint, write, calls = saved_nodes
    write([endpoint, dict(endpoint, node_id='node-c')])
    monkeypatch.setattr('builtins.input', lambda prompt: answer)
    with pytest.raises(ValueError, match='cancelled|Invalid selection'):
        remote.ssh_attach('Work:beefcafe')
    assert not calls


def test_local_ambiguity_is_chosen_without_ssh(monkeypatch, saved_nodes):
    agents = [{'id': identity, 'status': 'alive', 'task': {'name': 'worker'},
               'tmux_session': 'cam-' + identity}
              for identity in ('aaaaaaaa', 'bbbbbbbb')]

    class Store:
        def list(self):
            return agents

        def get(self, value):
            return next((a for a in agents if a['id'] == value), agents[0])

    monkeypatch.setattr(cli, 'AgentStore', Store)
    monkeypatch.setattr(cli, '_find_tmux_socket', lambda session: '/tmp/' + session + '.sock')
    monkeypatch.setattr(cli, 'tmux_session_exists', lambda session: True)
    monkeypatch.setattr(transport, '_tmux_bin_for_session', lambda session: '/recorded/tmux')
    monkeypatch.setattr('builtins.input', lambda prompt: '2')
    cli.cmd_attach(argparse.Namespace(id='worker'))
    assert saved_nodes[-1] == [('/recorded/tmux', ['/recorded/tmux', '-u', '-S',
                                '/tmp/cam-bbbbbbbb.sock', 'attach', '-t', 'cam-bbbbbbbb'])]


def test_qualified_remote_name_chooses_before_attaching_even_with_old_camc(saved_nodes, monkeypatch):
    agents = [{'id': identity, 'task': {'name': 'worker'}}
              for identity in ('aaaaaaaa', 'bbbbbbbb')]
    monkeypatch.setattr(remote.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, json.dumps(agents), ''))
    monkeypatch.setattr('builtins.input', lambda prompt: '2')
    remote.ssh_attach('Work:worker')
    assert saved_nodes[-1][0][1][-1] == 'exec ~/.cam/camc attach -- bbbbbbbb'


def test_remote_legacy_names_with_nonobject_task_can_be_disambiguated(saved_nodes, monkeypatch):
    agents = [{'id': identity, 'name': 'Worker', 'task': 'legacy'}
              for identity in ('aaaaaaaa', 'bbbbbbbb')]
    monkeypatch.setattr(remote.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, json.dumps(agents), ''))
    seen = []
    def choose(options):
        seen.extend(options)
        return options[1]
    monkeypatch.setattr(remote, 'choose_attach_target', choose)
    remote.ssh_attach('Work:worker')
    assert [option['name'] for option in seen] == ['Worker', 'Worker']
    assert saved_nodes[-1][0][1][-1] == 'exec ~/.cam/camc attach -- bbbbbbbb'


@pytest.mark.parametrize('output,code', [('[]', 0), ('not-json', 0), ('{}', 0), ('[]', 255)])
def test_remote_lookup_failure_never_attaches(saved_nodes, monkeypatch, output, code):
    monkeypatch.setattr(remote.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, code, output, 'private diagnostic'))
    with pytest.raises(ValueError):
        remote.ssh_attach('Work:worker')
    assert not saved_nodes[-1]


@pytest.mark.parametrize('reference', [None, 'local-name', '1', 'local:literal'])
@pytest.mark.parametrize('sock', [None, '/tmp/local-tmux.sock'])
def test_local_attach_never_reads_profiles_or_routes(monkeypatch, reference, sock):
    agent = {'id': 'beefcafe', 'status': 'alive', 'started_at': '2026-11-04',
             'task': {'name': 'local-name'}, 'transport': {'tmux_session': 'cam-beefcafe'},
             'tmux_session': 'cam-beefcafe'}

    class Store:
        def get(self, value):
            return agent

        def list(self):
            return [agent]

    monkeypatch.setattr(cli, 'AgentStore', Store)
    monkeypatch.setattr(cli, '_find_tmux_socket', lambda session: sock)
    monkeypatch.setattr(cli, 'tmux_session_exists', lambda session: True)
    monkeypatch.setattr(transport, '_tmux_bin_for_session', lambda session: '/recorded/tmux')

    def forbidden(*args, **kwargs):
        raise AssertionError('local attach entered remote routing')

    monkeypatch.setattr(remote, 'ssh_attach', forbidden)
    calls = []
    monkeypatch.setattr(cli.os, 'execvp', lambda name, argv: calls.append((name, argv)))
    cli.cmd_attach(argparse.Namespace(id=reference, client_config='/broken/config'))
    expected = ['/recorded/tmux', '-u', '-S', sock, 'attach', '-t', 'cam-beefcafe'] if sock else [
        'tmux', 'attach', '-t', 'cam-beefcafe']
    assert calls == [(expected[0], expected)]


def test_local_missing_agent_keeps_existing_error(monkeypatch, capsys):
    monkeypatch.setattr(cli, 'AgentStore', lambda: argparse.Namespace(get=lambda ref: None, list=lambda: []))
    monkeypatch.setattr(server_client, 'cam_server_socket', lambda: None)
    with pytest.raises(SystemExit) as error:
        cli.cmd_attach(argparse.Namespace(id='missing'))
    assert error.value.code == 1
    assert "agent 'missing' not found" in capsys.readouterr().err
