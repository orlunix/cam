"""Inspect rollout capability without HOME, config creation or running services."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BINDIR = Path(os.environ.get('CAM_ROUTER_BIN_DIR', '/tmp/cam-router-target/debug'))


class ClientVersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='cam-client-version-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.env = dict(PATH='/no-runtime-tools', LANG='C', XDG_CONFIG_HOME=str(self.root / 'config'))
        self.version = re.search(r'^version = "([^"]+)"',
            (ROOT / 'crates/cam-tui/Cargo.toml').read_text(), re.M).group(1)

    def run_version(self, binary, *args, code=0):
        result = subprocess.run([str(BINDIR / binary)] + list(args), env=self.env,
            cwd=str(self.root), capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(list(self.root.iterdir()), [], 'inspection wrote user configuration')
        return result

    def test_plain_aliases_keep_the_existing_output_without_home(self):
        for binary in ('cam-tui', 'cam-clientd'):
            for verb in ('version', '--version'):
                with self.subTest(binary=binary, verb=verb):
                    self.assertEqual(self.run_version(binary, verb).stdout,
                                     binary + ' ' + self.version + '\n')

    def test_json_identifies_native_setup_and_the_bundled_server(self):
        server = re.search(r'^version = "([^"]+)"',
            (ROOT / 'crates/cam-server/Cargo.toml').read_text(), re.M).group(1)
        for binary in ('cam-tui', 'cam-clientd'):
            with self.subTest(binary=binary):
                info = json.loads(self.run_version(binary, 'version', '--json').stdout)
                self.assertEqual(info['version'], self.version)
                self.assertEqual(info['server_version'], server)
                self.assertEqual(info['protocol'], 1)
                self.assertEqual(info['native_setup'], 1)

    def test_tui_global_config_option_keeps_working_for_version(self):
        for args in [('--config', 'ignored.json', 'version'),
                     ('version', '--config', 'ignored.json'),
                     ('--config', 'ignored.json', 'version', '--json'),
                     ('version', '--json', '--config', 'ignored.json')]:
            with self.subTest(args=args):
                self.run_version('cam-tui', *args)

    def test_invalid_version_option_fails_without_side_effects(self):
        for binary in ('cam-tui', 'cam-clientd'):
            result = self.run_version(binary, 'version', '--unknown', code=1)
            self.assertIn('version accepts only --json', result.stderr)

    def test_tui_help_needs_no_home_or_config(self):
        for verb in ('help', '--help', '-h'):
            with self.subTest(verb=verb):
                self.assertIn('cam-tui ' + self.version, self.run_version('cam-tui', verb).stdout)


if __name__ == '__main__':
    unittest.main()
