"""Persistent native history is independent of runtime overlays and hosts."""
import json
import os
import subprocess
import sys

import pytest

from camc_pkg.adapters import AdapterConfig
from camc_pkg.runtime_env import RuntimeEnv, configure_agent_session_storage
from camc_pkg import tool_launcher


def adapter():
    return AdapterConfig({'session_storage': {
        'environment': 'DEVIN_SESSIONS_DIR', 'root': '~/.cam/devin-sessions',
        'backend_environment': 'DEVIN_SESSION_STORE', 'backend': 'files'}})


def test_independent_agents_persistent_reboot_and_shared_auth(tmp_path):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'XDG_CONFIG_HOME': '/auth/config',
                             'XDG_DATA_HOME': '/auth/data'})
    first = configure_agent_session_storage('1234abcd', adapter(), runtime)
    history = os.path.join(first['path'], 'history')
    with open(history, 'w') as stream:
        stream.write('saved')
    assert configure_agent_session_storage('1234abcd', adapter(), runtime) == first
    # A child inherits the parent's env, but must receive a different store.
    child = configure_agent_session_storage('5678abcd', adapter(), runtime)
    assert first['path'] != child['path']
    assert open(history).read() == 'saved'
    assert runtime.env['DEVIN_SESSION_STORE'] == 'files'
    assert runtime.env['HOME'] == str(tmp_path)
    assert runtime.env['XDG_CONFIG_HOME'] == '/auth/config'
    assert runtime.env['XDG_DATA_HOME'] == '/auth/data'
    for path in (first['path'], child['path'], os.path.dirname(first['path'])):
        assert os.stat(path).st_mode & 0o777 == 0o700


def test_explicit_session_override_is_preserved(tmp_path):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'DEVIN_SESSIONS_DIR': '~/custom',
                             'DEVIN_SESSION_STORE': 'sqlite'})
    info = configure_agent_session_storage('1234abcd', adapter(), runtime,
                                           explicit_keys=list(runtime.env))
    assert info['path'] == str(tmp_path / 'custom')
    assert info['source'] == 'explicit' and info['backend'] == 'sqlite'


@pytest.mark.parametrize('bad', ['', 'relative', '../escape'])
def test_bad_explicit_path_fails_without_changing_env(tmp_path, bad):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'DEVIN_SESSIONS_DIR': bad})
    before = dict(runtime.env)
    with pytest.raises(ValueError):
        configure_agent_session_storage('1234abcd', adapter(), runtime,
                                         explicit_keys=['DEVIN_SESSIONS_DIR'])
    assert runtime.env == before


def test_rejects_shared_directory_symlink_and_invalid_owner(tmp_path):
    root = tmp_path / '.cam' / 'devin-sessions'
    root.mkdir(parents=True, mode=0o755)
    root.chmod(0o755)
    runtime = RuntimeEnv(env={'HOME': str(tmp_path)})
    with pytest.raises(ValueError, match='private'):
        configure_agent_session_storage('1234abcd', adapter(), runtime)
    assert root.stat().st_mode & 0o777 == 0o755
    root.chmod(0o700)
    (root / '1234abcd').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match='plain directory'):
        configure_agent_session_storage('1234abcd', adapter(), runtime)
    with pytest.raises(ValueError, match='owner id'):
        configure_agent_session_storage('../escape', adapter(), runtime)


def test_other_adapters_do_not_change_environment(tmp_path):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'DEVIN_SESSION_STORE': 'sqlite'})
    before = dict(runtime.env)
    assert configure_agent_session_storage('1234abcd', AdapterConfig({}), runtime) is None
    assert runtime.env == before and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('mask', [0o000, 0o077])
def test_directory_modes_do_not_depend_on_umask(tmp_path, mask):
    previous = os.umask(mask)
    try:
        info = configure_agent_session_storage('1234abcd', adapter(),
                                               RuntimeEnv(env={'HOME': str(tmp_path)}))
    finally:
        os.umask(previous)
    assert os.stat(info['path']).st_mode & 0o777 == 0o700


def test_invalid_backend_is_rejected_before_creating_storage(tmp_path):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'DEVIN_SESSION_STORE': 'garbage'})
    with pytest.raises(ValueError, match='backend'):
        configure_agent_session_storage('1234abcd', adapter(), runtime,
                                         explicit_keys=['DEVIN_SESSION_STORE'])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('transport', ['custom', 'battach', 'ssh', 'qsub', 'auto-local'])
def test_transport_target_receives_selected_storage_without_secrets(tmp_path, transport):
    runtime = RuntimeEnv(env={'HOME': str(tmp_path), 'API_KEY': 'must-not-forward'})
    info = configure_agent_session_storage('1234abcd', adapter(), runtime)
    target = tool_launcher.launcher_target_environment(
        runtime.env, explicit_keys=info['environment_keys'])
    assert 'HOME' not in target and 'API_KEY' not in target
    tool = [sys.executable, '-c',
            'import os,json;print(json.dumps([os.getenv("DEVIN_SESSIONS_DIR"),'
            'os.getenv("DEVIN_SESSION_STORE")]))']
    if transport == 'battach':
        command, _ = tool_launcher.build_battach_launcher_command(
            ['battach', '-L', '{command}', '123'], tool, str(tmp_path), target_env=target)
        command = [command[2]]  # Execute the actual target script, no real LSF.
    elif transport == 'auto-local':
        command, _ = tool_launcher.build_auto_launcher_command(
            ['/bin/false'], {'transport': 'ssh'}, tool, str(tmp_path),
            sys.executable, target_env=target, local_tool_argv=tool)
    elif transport == 'ssh':
        command, _ = tool_launcher.build_private_launcher_command(
            ['/bin/sh', '-c', '{command}'], tool, str(tmp_path), target_env=target)
    elif transport == 'qsub':
        command, _ = tool_launcher.build_auto_launcher_command(
            ['/bin/sh', '-c', '{command}'],
            {'transport': 'qsub', '_allow_local_fallback': False}, tool,
            str(tmp_path), sys.executable, target_env=target)
    else:
        command = tool_launcher.build_launcher_command(
            ['/bin/sh', '-c', '{command}'], tool, target_env=target)
    # Simulate a target with stale allocation variables and no submit env.
    process_env = {'PATH': '/bin:/usr/bin', 'DEVIN_SESSIONS_DIR': '/old',
                   'DEVIN_SESSION_STORE': 'sqlite'}
    if transport == 'auto-local':
        # The local fallback inherits the already-prepared runtime.env.
        process_env.update(runtime.env)
    result = subprocess.run(command, env=process_env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, timeout=10)
    assert result.returncode == 0, result.stderr
    values = json.loads(result.stdout.splitlines()[-1])
    assert values == [info['path'], 'files']
