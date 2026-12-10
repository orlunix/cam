"""The skill's setup stage must be private, bounded, idempotent and independent."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / 'src/camc_pkg/skills/managing-cam-tui/scripts/configure_ov.py'


class OVSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cam-ov-skill-test-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.settings = self.home / 'preview'
        self.key_file = self.home / '.openviking/ovcli.conf'
        self.key_file.parent.mkdir(mode=0o700)
        self.key_file.write_text(json.dumps({'url': 'http://test', 'api_key': 'NEVER_PRINT_THIS_KEY'}))
        self.key_file.chmod(0o600)
        self.provider = self.home / 'provider.py'
        self.provider.write_text('''import json,sys,time
for line in sys.stdin:
 q=json.loads(line)
 if '--hang' in sys.argv:time.sleep(30)
 result={'protocol':'ov-provider/1'} if q['method']=='hello' else {'ok':True} if q['method']=='health.get' else {'user':'test-owner'}
 print(json.dumps({'v':1,'id':q['id'],'result':result}),flush=True)
''')
        spec = importlib.util.spec_from_file_location('configure_ov', SCRIPT)
        self.helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.helper)
        self.helper.DEFAULT_ARGV = [sys.executable, '-u', str(self.provider)]
        self.env = patch.dict(os.environ, HOME=str(self.home))
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_setup(self, *args):
        return self.helper.main(['--settings-dir', str(self.settings)] + list(args))

    def test_setup_checks_identity_and_is_idempotent_without_rewriting_key(self):
        before = self.key_file.read_bytes()
        result, code = self.run_setup()
        self.assertEqual(code, 0)
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['account'], 'test-owner')
        self.assertNotIn('NEVER_PRINT_THIS_KEY', json.dumps(result))
        path = self.settings / 'teams-provider.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        config = path.read_bytes()
        result, code = self.run_setup()
        self.assertEqual(code, 0)
        self.assertFalse(result['changed'])
        self.assertEqual(path.read_bytes(), config)
        self.assertEqual(self.key_file.read_bytes(), before)

    def test_missing_key_reports_blocked_but_retains_prepared_settings(self):
        self.key_file.unlink()
        result, code = self.run_setup()
        self.assertEqual(code, 2)
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue((self.settings / 'teams-provider.json').exists())
        self.assertFalse(self.key_file.exists())

    def test_check_only_and_explicit_opt_out_preserve_configuration(self):
        result, code = self.run_setup('--check-only')
        self.assertEqual(code, 0)
        self.assertFalse(self.settings.exists())
        self.settings.mkdir(mode=0o700)
        path = self.settings / 'teams-provider.json'
        path.write_text(json.dumps({'enabled': False, 'argv': ['preserve-disabled-provider']}))
        path.chmod(0o600)
        before = path.read_bytes()
        result, code = self.run_setup()
        self.assertEqual((code, result['status']), (0, 'disabled'))
        self.assertEqual(path.read_bytes(), before)

    def test_hung_provider_is_bounded_and_errors_do_not_echo_credentials(self):
        started = time.monotonic()
        result, code = self.run_setup('--provider-argv-json', json.dumps(self.helper.DEFAULT_ARGV + ['--hang']))
        self.assertEqual((code, result['status']), (2, 'unavailable'))
        self.assertLess(time.monotonic() - started, 7)
        self.assertNotIn('NEVER_PRINT_THIS_KEY', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
