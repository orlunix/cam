"""Registry I/O failures must retry without retiring a live monitor/tool."""

import builtins
import errno
import json
from unittest.mock import MagicMock

import pytest

import camc_pkg
from camc_pkg import monitor, storage
from camc_pkg.adapters import AdapterConfig


@pytest.mark.parametrize('failure', ['missing', 'json', 'nfs'])
def test_strict_registry_reads_distinguish_failure_from_removed_agent(
        tmp_path, monkeypatch, failure):
    path = tmp_path / 'agents.json'
    if failure != 'missing':
        path.write_text('{' if failure == 'json' else '[]')
    if failure == 'nfs':
        def fail(*args, **kwargs):
            raise OSError(errno.ESTALE, 'Stale file handle')
        monkeypatch.setattr(storage, 'open', fail, raising=False)
    # CLI callers retain their best-effort behavior.
    assert storage.AgentStore(str(path)).get('agent') is None
    with pytest.raises((OSError, ValueError)):
        storage.AgentStore(str(path), strict_reads=True).get('agent')


def test_strict_valid_registry_can_confirm_agent_removal(tmp_path):
    path = tmp_path / 'agents.json'
    path.write_text('[]')
    assert storage.AgentStore(str(path), strict_reads=True).get('agent') is None


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    path = tmp_path / 'agents.json'
    agent = {'id': 'test-001', 'status': 'alive', 'state': 'running',
             'phase': 'started', 'launch_id': 'old',
             'tmux_session': 'test-session',
             'task': {'tool': 'claude', 'auto_exit': False}}
    path.write_text(json.dumps([agent]))
    state = {'captures': 0, 'faults': 0, 'fail_next_read': False,
             'fail_initial': False, 'change_launch': False,
             'stop_on_backoff': False, 'handlers': {}, 'reading_registry': False,
             'persistent_failure': False, 'fault_errno': errno.ESTALE,
             'stop_after_faults': None}
    real_open = builtins.open
    real_read = storage.AgentStore._read

    def registry_read(store):
        state['reading_registry'] = True
        try:
            return real_read(store)
        finally:
            state['reading_registry'] = False

    def open_with_fault(file, mode='r', *args, **kwargs):
        if str(file) == str(path) and mode == 'r' and state['reading_registry']:
            if (state['fail_initial'] or state['fail_next_read'] or
                    (state['persistent_failure'] and state['faults'])):
                state['fail_initial'] = state['fail_next_read'] = False
                state['faults'] += 1
                if state['change_launch']:
                    newer = dict(agent, launch_id='new')
                    path.write_text(json.dumps([newer]))
                raise OSError(state['fault_errno'], 'Storage unavailable')
        return real_open(file, mode, *args, **kwargs)

    def capture(*args, **kwargs):
        state['captures'] += 1
        if state['captures'] == 1:
            state['fail_next_read'] = True
        else:
            state['handlers'][monitor.signal.SIGTERM](monitor.signal.SIGTERM, None)
        return '> '

    def sleep(seconds):
        if ((state['stop_on_backoff'] and state['faults']) or
                (state['stop_after_faults'] and state['faults'] >= state['stop_after_faults'])):
            state['handlers'][monitor.signal.SIGTERM](monitor.signal.SIGTERM, None)

    config = AdapterConfig({'adapter': {'name': 'claude'},
                            'launch': {'command': ['claude'],
                                       'ready_pattern': '^>', 'startup_wait': 30},
                            'monitor': {'health_check_interval': 100000}})
    factory = lambda **kwargs: storage.AgentStore(str(path), **kwargs)
    monkeypatch.setattr(storage.AgentStore, '_read', registry_read)
    monkeypatch.setattr(storage, 'open', open_with_fault, raising=False)
    monkeypatch.setattr(monitor, 'AgentStore', factory)
    monkeypatch.setattr(monitor, 'EventStore', lambda: storage.EventStore(str(tmp_path / 'events')))
    monkeypatch.setattr(monitor, 'LOGS_DIR', str(tmp_path))
    monkeypatch.setattr(camc_pkg, 'PIDS_DIR', str(tmp_path))
    monkeypatch.setattr(monitor, '_load_config', lambda tool: config)
    monkeypatch.setattr(monitor, '_load_boot_config', lambda tool: None)
    monkeypatch.setattr(monitor, 'capture_tmux', capture)
    monkeypatch.setattr(monitor, 'tmux_cursor_flag', lambda session: True)
    monkeypatch.setattr(monitor.time, 'sleep', sleep)
    monkeypatch.setattr(monitor.signal, 'signal', lambda sig, fn: state['handlers'].__setitem__(sig, fn))
    # Keep pytest's handlers; the monitor normally runs in its own process.
    monkeypatch.setattr(monitor.logging.root, 'removeHandler', lambda handler: None)
    monkeypatch.setattr(monitor.logging, 'basicConfig', lambda **kwargs: None)
    logger = MagicMock()
    monkeypatch.setattr(monitor, 'log', logger)
    state.update(path=path, agent=agent, logger=logger)
    return state


@pytest.mark.parametrize('initial', [False, True])
def test_monitor_recovers_initial_and_in_loop_nfs_read_failures(recovery, initial):
    recovery['fail_initial'] = initial
    monitor._run_monitor('test-001')
    assert recovery['faults'] == (2 if initial else 1)
    assert recovery['captures'] == 2  # Resumed actual monitoring after the fault.
    agent = json.loads(recovery['path'].read_text())[0]
    assert agent['status'] == 'alive' and agent['launch_id'] == 'old'
    assert not agent.get('monitor_error')
    assert recovery['logger'].warning.called  # Failure reached the retry wrapper.
    assert not (recovery['path'].parent / 'test-001.pid').exists()


def test_retry_never_adopts_a_new_launch(recovery):
    recovery['change_launch'] = True
    monitor._run_monitor('test-001')
    assert recovery['captures'] == 1
    assert json.loads(recovery['path'].read_text())[0]['launch_id'] == 'new'
    assert any('launch changed' in call[0][0]
               for call in recovery['logger'].info.call_args_list)


def test_sigterm_during_retry_stops_without_restarting(recovery):
    recovery['stop_on_backoff'] = True
    monitor._run_monitor('test-001')
    assert recovery['captures'] == 1
    assert recovery['faults'] == 1
    assert any('received SIGTERM' in call[0][0]
               for call in recovery['logger'].info.call_args_list)


@pytest.mark.parametrize('error', [errno.ESTALE, errno.ENOLCK, errno.EIO, errno.ETIMEDOUT])
def test_persistent_nfs_failure_waits_for_recovery_or_sigterm(recovery, error):
    recovery['persistent_failure'] = True
    recovery['fault_errno'] = error
    recovery['stop_after_faults'] = 12
    monitor._run_monitor('test-001')
    assert recovery['captures'] == 1
    assert recovery['faults'] == 12  # Exceeds the old lifetime restart budget.
    agent = json.loads(recovery['path'].read_text())[0]
    assert agent['status'] == 'alive'
    assert not agent.get('monitor_error')
    assert not (recovery['path'].parent / 'test-001.pid').exists()


def test_many_nfs_interruptions_recover_without_exhausting_monitor(recovery, monkeypatch):
    def capture(*_args, **_kwargs):
        recovery['captures'] += 1
        if recovery['captures'] <= 12:
            recovery['fail_next_read'] = True
        else:
            recovery['handlers'][monitor.signal.SIGTERM](monitor.signal.SIGTERM, None)
        return '> '
    monkeypatch.setattr(monitor, 'capture_tmux', capture)
    monitor._run_monitor('test-001')
    assert recovery['captures'] == 13
    assert recovery['faults'] == 12
    assert not recovery['logger'].error.called


def test_stable_monitor_resets_unexpected_failure_budget(recovery, monkeypatch):
    clock = [0.0]
    calls = []
    monkeypatch.setattr(monitor.time, 'monotonic', lambda: clock[0])
    def run(*_args, **_kwargs):
        calls.append(1)
        if len(calls) <= 10:
            clock[0] += 120  # Healthy polling for two minutes before a fault.
            raise RuntimeError('isolated non-storage failure')
    monkeypatch.setattr(monitor, 'run_monitor_loop', run)
    monitor._run_monitor('test-001')
    assert len(calls) == 11
    assert not json.loads(recovery['path'].read_text())[0].get('monitor_error')


def test_registry_snapshot_reads_do_not_require_nfs_locks(tmp_path, monkeypatch):
    if storage._fcntl is None:
        pytest.skip('requires flock')
    path = tmp_path / 'agents.json'
    path.write_text(json.dumps([{'id': 'agent', 'status': 'alive'}]))
    def lock_unavailable(*_args):
        raise OSError(errno.ENOLCK, 'No locks available')
    monkeypatch.setattr(storage._fcntl, 'flock', lock_unavailable)
    store = storage.AgentStore(str(path), strict_reads=True)
    assert store.get('agent')['status'] == 'alive'
    # Writes must retain mutual exclusion and fail closed when it is unavailable.
    with pytest.raises(OSError):
        store.update('agent', status='dead')
    assert store.get('agent')['status'] == 'alive'


def test_temporarily_missing_registry_recovers_beyond_old_budget(recovery, monkeypatch):
    reads = []
    def intermittently_missing(file, mode='r', *args, **kwargs):
        if str(file) == str(recovery['path']) and mode == 'r':
            reads.append(1)
            if len(reads) <= 12:
                raise FileNotFoundError(errno.ENOENT, 'Registry temporarily missing', str(file))
        return builtins.open(file, mode, *args, **kwargs)
    monkeypatch.setattr(storage, 'open', intermittently_missing, raising=False)
    monkeypatch.setattr(monitor, 'run_monitor_loop', lambda *_a, **_kw: None)
    monitor._run_monitor('test-001')
    assert len(reads) == 13
    assert not recovery['logger'].error.called


def test_pid_cleanup_preserves_a_replacement_monitor(tmp_path):
    path = tmp_path / 'monitor.pid'
    path.write_text('replacement-pid')
    monitor._remove_own_monitor_pid(str(path))
    assert path.read_text() == 'replacement-pid'


def test_same_monitor_reloads_adapter_after_native_tool_switch(recovery, monkeypatch):
    tools = []
    def run(*args, **kwargs):
        tools.append(kwargs['expected_tool'])
        if len(tools) == 1:
            rows = json.loads(recovery['path'].read_text())
            rows[0]['task']['tool'] = 'devin'
            recovery['path'].write_text(json.dumps(rows))
            return 'tool_changed'
    monkeypatch.setattr(monitor, 'run_monitor_loop', run)
    monitor._run_monitor('test-001')
    assert tools == ['claude', 'devin']
    assert not recovery['logger'].warning.called


@pytest.mark.parametrize('record', [[], [{'id': 'test-001', 'status': 'dead',
                                       'state': 'stopped'}]])
def test_verified_removal_or_stop_does_not_retry(recovery, record):
    recovery['path'].write_text(json.dumps(record))
    monitor._run_monitor('test-001')
    assert recovery['captures'] == 0
    assert not recovery['logger'].error.called
    assert any('Monitor stopping:' in call[0][0]
               for call in recovery['logger'].info.call_args_list)
