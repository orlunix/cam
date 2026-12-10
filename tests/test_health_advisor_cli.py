"""Advisor queries/slash helper: private fixtures, no live services or model."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from advisor_test_support import ADVISOR_SOURCE, CAMC_SOURCE, ENTRY, HELPER
from advisor import core as health
from advisor.adapters import camc as camc_adapter

ROOT = Path(__file__).resolve().parents[1]
SOURCE = CAMC_SOURCE



class QueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cam-advisor-query-')
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.file = self.home / 'config.json'
        self.prompt = self.home / 'prompt.md'
        self.prompt.write_text('Use incremental evidence and report unknowns.')
        self.prompt.chmod(0o600)
        self.reports = self.home / 'reports'
        self.reports.mkdir(mode=0o700)
        self.cfg = dict(enabled=True, home=str(self.home), report_dir=str(self.reports),
                        prompt_file=str(self.prompt), model=None)
        self.write()

    def write(self):
        self.file.write_text(json.dumps(self.cfg))
        self.file.chmod(0o600)

    def call(self, action, expected=0, config=None, extra=()):
        env = dict(os.environ, HOME=str(self.home), PYTHONPATH=str(ADVISOR_SOURCE))
        argv = [sys.executable, str(HELPER), action, '--json']
        if config is not False:
            argv += ['--config', str(config or self.file)]
        result = subprocess.run(argv + list(extra), env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, timeout=6)
        self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def fingerprints(self):
        return {str(p.relative_to(self.home)): (p.stat().st_mtime_ns,
                hashlib.sha256(p.read_bytes()).hexdigest())
                for p in self.home.rglob('*') if p.is_file()}

    def test_read_only_queries_do_not_start_or_write_anything(self):
        before = self.fingerprints()
        for action, status in (('status', 'stopped'), ('report', 'no_report'),
                               ('prompt', 'ok'), ('config', 'ok')):
            result = self.call(action)
            self.assertEqual(status, result['status'])
        self.assertEqual(before, self.fingerprints())
        self.assertFalse(Path(health.lock_path(health.config(str(self.file)))[:-5] + '.service').exists())

    def test_config_query_never_prints_keys_or_credential_bearing_url(self):
        self.cfg['model'] = dict(id='configured-model', api='configured-protocol',
            key_env='MY_KEY', api_key='secret-inline-value', base_url='https://' + 'user:private' + '@host/?key=private')
        self.write()
        text = json.dumps(self.call('config'))
        self.assertIn('configured-model', text)
        self.assertNotIn('secret-inline-value', text)
        self.assertNotIn('private', text)
        self.assertNotIn('base_url', text)

    def test_report_is_saved_evidence_with_its_original_timestamp(self):
        health.save(str(self.reports / 'report.json'), dict(observed_at=1, findings=[
            dict(id='server/unavailable', severity='error')], model=dict(status='disabled')))
        result = self.call('report')
        self.assertEqual(1, result['report']['observed_at'])
        self.assertEqual('server/unavailable', result['report']['findings'][0]['id'])

    def test_prompt_query_observes_edits(self):
        self.assertIn('incremental', self.call('prompt')['prompt'])
        self.prompt.write_text('New rule, next review.')
        self.assertEqual('New rule, next review.', self.call('prompt')['prompt'])

    def test_check_does_not_start_a_stopped_service(self):
        before = self.fingerprints()
        self.assertEqual('not_running', self.call('check', expected=1)['status'])
        self.assertEqual(before, self.fingerprints())

    def test_default_config_selects_this_host_not_another_host(self):
        folder = self.home / '.advisor'
        folder.mkdir(parents=True)
        (folder / 'other-host.json').write_text(json.dumps(self.cfg))
        self.assertEqual('not_configured', self.call('status', config=False)['status'])
        host = folder / (socket.gethostname() + '.json')
        host.write_text(json.dumps(self.cfg)); host.chmod(0o600)
        self.assertEqual('stopped', self.call('status', config=False)['status'])

    def test_camc_sdk_location_is_not_a_cli_option(self):
        result = subprocess.run([sys.executable, str(HELPER), 'status', '--sdk-root', '/missing'],
            env=dict(os.environ, HOME=str(self.home), PYTHONPATH=str(ADVISOR_SOURCE)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=5)
        self.assertEqual(2, result.returncode)
        self.assertIn('unrecognized arguments', result.stderr)

    def test_harness_skills_plugins_query_is_configuration_only(self):
        self.cfg.update(harness=dict(type='codex'),
                        extensions=dict(root=str(self.home / 'advisor-only'), skills=['health'], plugins=['review']))
        self.write()
        before = self.fingerprints()
        self.assertEqual('codex', self.call('harness')['harness']['type'])
        self.assertEqual(['health'], self.call('skills')['skills'])
        self.assertEqual(['review'], self.call('plugins')['plugins'])
        self.assertEqual(before, self.fingerprints())


if __name__ == '__main__':
    unittest.main()
