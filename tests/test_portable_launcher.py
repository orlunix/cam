"""Operator configuration, rather than a particular company's host layout."""
import pytest
from camc_pkg import tool_launcher as launcher


def test_local_default_never_queries_environment_or_scheduler(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('default selection must not run a probe')
    monkeypatch.setattr(launcher, '_launcher_process', forbidden)
    monkeypatch.setattr(launcher, '_launcher_binary', forbidden)
    assert launcher.default_tool_launcher({}) == 'none'
    assert launcher.default_tool_launcher({'LSB_JOBID': '123'}) == 'none'


def test_submission_requires_an_operator_queue():
    with pytest.raises(ValueError, match='CAMC_LSF_QUEUE'):
        launcher._auto_qsub_options(env={})
    with pytest.raises(ValueError, match='CAMC_LSF_QUEUE'):
        launcher._auto_qsub_options(env={'CAMC_LSF_QUEUE': 'queue; echo bad'})


def test_resources_and_service_class_are_explicit_argv():
    options = launcher._auto_qsub_options('c16g128', env={
        'CAMC_LSF_QUEUE': 'general', 'CAMC_LSF_QUEUE_128G': 'large',
        'CAMC_LSF_SERVICE_CLASS': 'interactive',
        'CAMC_LSF_EXTRA_ARGS': '-app "container with spaces"',
    })
    assert options == ['-q', 'large', '-n', '16', '-R',
        'span[hosts=1] rusage[mem=131072]', '-sla', 'interactive',
        '-app', 'container with spaces', '-Is']


def test_native_submission_has_no_implicit_project_registration(monkeypatch, tmp_path):
    calls = []
    def binary(env, candidates):
        calls.append(candidates)
        return '/usr/bin/bsub' if 'bsub' in candidates else ''
    def forbidden(*args, **kwargs):
        raise AssertionError('native submission must not invoke project tools')
    monkeypatch.setattr(launcher, '_launcher_binary', binary)
    monkeypatch.setattr(launcher, '_launcher_process', forbidden)
    argv, metadata, notices = launcher._qsub_launcher(str(tmp_path), {
        'CAMC_LSF_QUEUE': 'interactive'})
    assert argv[0] == '/usr/bin/bsub'
    assert argv[-1] == '{command}'
    assert metadata['project'] == ''
    assert metadata['_allow_local_fallback'] is True
    assert metadata['require_rocky89'] is False
    assert len(calls) == 1


def test_custom_prefix_is_preserved():
    assert launcher.parse_tool_launcher('bsub -q my_queue -Is') == [
        'bsub', '-q', 'my_queue', '-Is']
    assert launcher.parse_tool_launcher('ssh host {command}') == [
        'ssh', 'host', '{command}']


def test_reuse_verification_uses_configured_service_class(monkeypatch):
    candidate = {'job_id': '123', 'host': 'worker.example.com'}
    text = ('Job <123>, User <testuser>, Service Class <interactive>, '
            'Status <RUN>, Interactive\nStarted on <worker.example.com>')
    monkeypatch.setenv('CAMC_LSF_SERVICE_CLASS', 'interactive')
    assert launcher._verify_autorun_job_long(text, candidate, 'testuser')
    monkeypatch.setenv('CAMC_LSF_SERVICE_CLASS', 'another')
    assert not launcher._verify_autorun_job_long(text, candidate, 'testuser')
