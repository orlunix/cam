"""Server CLI wiring in the package and isolated single-file build."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope='module', params=['source', 'built'])
def server_entry(request, tmp_path_factory):
    if request.param == 'source':
        return [sys.executable, '-m', 'camc_pkg']
    spec = importlib.util.spec_from_file_location('server_cli_build', str(ROOT / 'build_camc.py'))
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    artifact = tmp_path_factory.mktemp('server-cli') / 'camc'
    artifact.write_text(builder.build())
    artifact.chmod(0o700)
    return [sys.executable, str(artifact)]


def invoke(entry, home, *argv):
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
               PATH='/usr/bin:/bin', PYTHONPATH=str(ROOT / 'src'))
    for key in ('CAM_SERVER_SOCKET', 'TMUX', 'CAMC_AGENT_ID', 'CAMC_AGENT_ADDRESS'):
        env.pop(key, None)
    return subprocess.run(entry + list(argv), env=env, cwd=str(home),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=30)


@pytest.mark.parametrize('flags', [('server', 'status', '--json'), ('--json', 'server', 'status')])
def test_server_status_is_read_only_and_json_is_clean(server_entry, tmp_path, flags):
    result = invoke(server_entry, tmp_path, *flags)
    assert result.returncode == 3, result.stdout + result.stderr
    value = json.loads(result.stdout)
    assert value['running'] is False and value['pid'] is None
    assert not (tmp_path / '.cam').exists()
    assert not (tmp_path / '.config').exists()


def test_server_help_documents_default_and_release_flags(server_entry, tmp_path):
    result = invoke(server_entry, tmp_path, 'server', '--help')
    assert result.returncode == 0, result.stderr
    for expected in ('start', 'status', 'stop', '--bundle', '--config', '--json'):
        assert expected in result.stdout


def test_server_start_without_release_reports_actionable_error(server_entry, tmp_path):
    result = invoke(server_entry, tmp_path, 'server')
    assert result.returncode == 2, result.stdout + result.stderr
    assert '--bundle' in result.stderr
    assert not (tmp_path / '.config/cam-server').exists()


@pytest.mark.parametrize('command', ['tunnel', '_tunnel_keep'])
def test_legacy_tunnel_commands_are_retired_without_deleting_state(server_entry, tmp_path, command):
    old = tmp_path / '.cam/tunnels/legacy/outbox/request.json'
    old.parent.mkdir(parents=True)
    old.write_text('{"preserve":"pending"}')
    machines = tmp_path / '.cam/machines.json'
    machines.write_text('[{"name":"legacy","type":"ssh"}]')
    result = invoke(server_entry, tmp_path, command)
    assert result.returncode == 2, result.stdout + result.stderr
    assert 'invalid choice' in result.stderr
    assert old.read_text() == '{"preserve":"pending"}'
    assert machines.read_text() == '[{"name":"legacy","type":"ssh"}]'


def test_normal_local_commands_do_not_start_server(server_entry, tmp_path):
    for argv in [('version',), ('--json', 'list', '--local')]:
        result = invoke(server_entry, tmp_path, *argv)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (tmp_path / '.cam/server').exists()


@pytest.fixture
def service_case(server_entry):
    path = ROOT / 'components/cam-router/tests/test_server_setup_standalone.py'
    spec = importlib.util.spec_from_file_location('server_cli_fixture', str(path))
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    case = fixtures.StandaloneSetupTests('runTest')
    case.setUp()
    # Reuse disposable release data and teardown, exercising camc on every call.
    case.call = lambda *argv: invoke(server_entry, case.home, 'server', *argv)
    try:
        yield case
    finally:
        case.tearDown()


def test_server_lifecycle_uses_same_setup_policy(server_entry, service_case):
    case = service_case
    bundle, unused = case.bundle()
    first = case.start(bundle)
    repeated = case.call('--json')
    assert repeated.returncode == 0, repeated.stdout + repeated.stderr
    assert json.loads(repeated.stdout)['pid'] == first['pid']
    stopped = case.call('stop', '--json')
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert not json.loads(stopped.stdout)['running']
    restarted = case.start(bundle)
    assert restarted['node_id'] == first['node_id']
    assert restarted['pid'] != first['pid']


def test_built_camc_finds_adjacent_bundle(server_entry, service_case):
    if '-m' in server_entry:
        pytest.skip('standalone file adjacency is a built artifact behavior')
    case = service_case
    bundle, unused = case.bundle()
    artifact = case.base / 'camc'
    shutil.copyfile(server_entry[-1], str(artifact))
    entry = [sys.executable, str(artifact)]
    case.call = lambda *argv: invoke(entry, case.home, 'server', *argv)
    result = case.call('--json')
    assert result.returncode == 0, result.stdout + result.stderr
    value = json.loads(result.stdout)
    case.runtime = Path(value['socket']).parent
    assert value['running'] and value['pid']


def test_server_restart_preserves_agent_record_tmux_and_processes(server_entry, service_case):
    """Stopping the service must leave an existing agent's resources alone."""
    tmux = shutil.which('tmux')
    if not tmux:
        pytest.skip('real tmux required for the service isolation check')
    case = service_case
    bundle, unused = case.bundle()
    socket_path = str(case.base / 'tmux.sock')
    prefix = [tmux, '-S', socket_path]
    monitor = None
    try:
        subprocess.check_call(prefix + ['new-session', '-d', '-s', 'kept-agent',
                                       'exec /bin/sleep 120'], env=case.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              timeout=8)
        tool_pid = int(subprocess.check_output(
            prefix + ['display-message', '-p', '-t', 'kept-agent', '#{pane_pid}'],
            env=case.env, timeout=8).decode().strip())
        monitor = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],
                                   env=case.env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        record = case.home / '.cam' / 'agents.json'
        record.parent.mkdir(mode=0o700, exist_ok=True)
        original = json.dumps([{'id': 'feed1234', 'status': 'alive',
                                'tmux_session': 'kept-agent', 'pid': tool_pid,
                                'monitor_pid': monitor.pid}]).encode()
        record.write_bytes(original)

        first = case.start(bundle)
        for action, running in [('stop', False), ('start', True)]:
            result = case.call(action, '--json')
            assert result.returncode == 0, result.stdout + result.stderr
            receipt = json.loads(result.stdout)
            assert receipt['running'] is running
            assert receipt['node_id'] == first['node_id']
            assert record.read_bytes() == original
            assert monitor.poll() is None
            os.kill(tool_pid, 0)
            subprocess.check_call(prefix + ['has-session', '-t', 'kept-agent'],
                                  env=case.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, timeout=8)
    finally:
        subprocess.run(prefix + ['kill-server'], env=case.env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
        if monitor is not None:
            monitor.terminate()
            monitor.wait(timeout=8)
