"""Independent package tests: no checkout, CAMC, Server, tmux or user config."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
# -I excludes ambient PYTHONPATH/CWD. Refuse CAMC imports even if installed.
BOOT = '''import importlib.abc,runpy,sys
class NoCam(importlib.abc.MetaPathFinder):
 def find_spec(self, fullname, path=None, target=None):
  if fullname == 'camc_pkg' or fullname.startswith('camc_pkg.'):
   raise AssertionError('Standalone Advisor imported CAMC')
sys.meta_path.insert(0, NoCam())
entry=sys.argv[1]
sys.argv=sys.argv[1:]
runpy.run_path(entry, run_name='__main__')
'''


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='advisor-independent-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.archive = self.root / 'advisor.tar'
        subprocess.check_output([sys.executable, str(ROOT / 'package.py'), str(self.archive)])
        with tarfile.open(str(self.archive)) as package:
            package.extractall(str(self.root / 'install'))
        self.component = self.root / 'install/advisor'
        self.entry = self.component / 'adv'
        self.home = self.root / 'home'
        self.home.mkdir(mode=0o700)
        self.file = self.home / 'config.json'
        self.cfg = dict(enabled=True, home=str(self.home), report_dir=str(self.home / 'reports'),
                        interval_seconds=60, model=None, service=dict(
                            heartbeat_seconds=.1, stale_seconds=2, repair_grace_seconds=.2))
        self.write()
        self.env = dict(HOME=str(self.home), PATH='/usr/bin:/bin', LANG='C.UTF-8')
        self.addCleanup(self.stop)

    def write(self):
        self.file.write_text(json.dumps(self.cfg))
        self.file.chmod(0o600)

    def call(self, action, expected=0, extra=()):
        result = subprocess.run([sys.executable, '-I', '-c', BOOT, str(self.entry), action,
            '--config', str(self.file), '--json'] + list(extra), env=self.env,
            cwd=str(self.home), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=8)
        self.assertEqual(expected, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def stop(self):
        # No peer exists. Stop only this disposable Home's owned service/group.
        try:
            self.call('stop')
        finally:
            suffix = hashlib.sha256(os.path.realpath(str(self.home)).encode()).hexdigest()[:24]
            base = Path('/tmp/advisor-%d' % os.getuid())
            shutil.rmtree(str(base / (suffix + '.service')), ignore_errors=True)
            try:
                (base / (suffix + '.lock')).unlink()
            except FileNotFoundError:
                pass

    def test_package_has_own_manifest_and_no_camc_payload(self):
        files = json.loads((self.component / 'manifest.json').read_text())['files']
        self.assertTrue(files)
        self.assertTrue('src/advisor/core.py' in files and 'skills/advisor/SKILL.md' in files)
        self.assertFalse(any('camc_pkg' in name or 'cam-server' in name for name in files))
        for name, expected in files.items():
            self.assertEqual(expected, hashlib.sha256((self.component / name).read_bytes()).hexdigest())
        self.assertFalse((self.component / 'src/camc_pkg').exists())
        version = subprocess.check_output([sys.executable, '-I', str(self.entry), '--version'], env=self.env)
        self.assertIn(b'0.1.0-preview', version)

    def test_no_camc_adapter_can_start_wake_report_stop_and_stay_stopped(self):
        # Remove even the optional adapter from the installed copy. Any implicit
        # import in daemon/worker processes must fail, not use a repository copy.
        (self.component / 'src/advisor/adapters/camc.py').unlink()
        self.assertEqual('stopped', self.call('status')['status'])
        self.assertFalse((self.home / '.advisor').exists())
        receipt = self.call('start')
        self.assertIn(receipt['status'], ('starting', 'running'))
        end = time.monotonic() + 5
        while time.monotonic() < end:
            status = self.call('status')
            if status['status'] == 'running' and status.get('cron', {}).get('status') == 'disabled':
                break
            time.sleep(.04)
        else:
            self.fail('standalone service did not become responsive')
        first = status
        self.assertEqual(first['pid'], self.call('start')['pid'])
        checked = self.call('check', extra=('--timeout', '4'))
        self.assertEqual('completed', checked['status'])
        self.assertEqual({'status': 'no_targets'}, checked['coverage'])
        self.assertEqual('none', checked['adapter'])
        self.assertEqual('disabled', checked['model']['status'])
        self.assertEqual([], self.call('report')['report']['findings'])
        self.assertFalse((self.home / '.cam').exists())
        self.assertEqual('stopped', self.call('stop')['status'])
        self.assertEqual('stopped', self.call('status')['status'])
        self.assertEqual('not_running', self.call('check', expected=1)['status'])
        self.assertFalse((self.home / '.cam').exists())

    def test_sdk_review_of_generic_evidence_without_camc(self):
        node = os.environ.get('CAM_HEALTH_TEST_NODE', '/usr/bin/node')
        if not Path(node).is_file():
            self.skipTest('explicit compatible Node unavailable')
        (self.component / 'src/advisor/adapters/camc.py').unlink()
        owned = self.home / 'extensions'
        owned.mkdir(mode=0o700)
        entry = owned / 'review.mjs'
        entry.write_text("export async function review(input) {return {assessment: {summary: 'generic review', findings: []}, usage: {}, sdk_version: 'independent-fixture'};}")
        entry.chmod(0o600)
        prompt = self.home / 'prompt.md'
        prompt.write_text('Review only the supplied evidence.')
        prompt.chmod(0o600)
        self.cfg.update(prompt_file=str(prompt),
                        harness=dict(type='custom', node=node, entry=str(entry)),
                        extensions=dict(root=str(owned)),
                        model=dict(id='fixture', api='openai-completions',
                                   base_url='https://unused.invalid/v1',
                                   context_window=32768, keyless=True))
        self.write()
        script = BOOT[:BOOT.index('entry=sys.argv[1]')] + """
import json
sys.path.insert(0, sys.argv[1])
from advisor import core
cfg = core.config(sys.argv[2])
snapshot = dict(agents=[dict(id='service')], findings=[core.finding('service', 'stale')], complete=True)
result = core.run(cfg, collect=lambda: snapshot)
assert result['model'] == 'ok', result
report = core.inspect_advisor(cfg, 'report')['report']
assert report['model']['assessment']['summary'] == 'generic review', report
assert not any(n == 'camc_pkg' or n.startswith('camc_pkg.') for n in sys.modules)
print(json.dumps(result))
"""
        result = subprocess.run([sys.executable, '-I', '-c', script,
            str(self.component / 'src'), str(self.file)], cwd=str(self.home), env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=6)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual('ok', json.loads(result.stdout)['model'])
        self.assertFalse((self.home / '.cam').exists())

    def test_camc_mutual_liveness_requires_explicit_adapter(self):
        self.cfg['camc'] = dict(cron_watchdog=True, sdk_root='/not-installed')
        self.write()
        self.assertEqual('error', self.call('start', expected=1)['status'])
        self.assertFalse((self.home / '.cam').exists())
        self.cfg.pop('camc')
        self.write()


if __name__ == '__main__':
    unittest.main()
