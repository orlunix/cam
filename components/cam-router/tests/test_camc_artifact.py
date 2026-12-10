"""Release metadata validation against an actual static native CLI.

Set CAMC_NATIVE_BINARY to a built static candidate. All output is temporary;
the build-time producer never installs a binary or changes user state.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/package-camc.py'


class CamcArtifactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.environ.get('CAMC_NATIVE_BINARY')
        if not path:
            raise unittest.SkipTest('set CAMC_NATIVE_BINARY to an actual static CLI')
        cls.binary = Path(path)
        cls.target = platform.machine() + '-unknown-linux-musl'
        spec = importlib.util.spec_from_file_location('package_camc_test', SCRIPT)
        cls.producer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.producer)

    def test_native_metadata_matches_actual_bytes_and_executed_version(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'camc.json'
            self.producer.package(self.binary, output, self.target)
            meta = json.loads(output.read_text())
            self.assertEqual(meta['engine'], 'rust')
            self.assertEqual(meta['format'], 1)
            self.assertEqual(meta['target'], self.target)
            self.assertEqual(meta['size'], self.binary.stat().st_size)
            self.assertEqual(meta['sha256'], hashlib.sha256(self.binary.read_bytes()).hexdigest())
            actual = subprocess.check_output([str(self.binary), 'version'], text=True,
                env={'HOME': directory, 'PATH': ''})
            self.assertTrue(actual.startswith('camc v' + meta['version'] + ' '))

    def test_wrong_architecture_keeps_existing_metadata_untouched(self):
        wrong = 'aarch64' if platform.machine() == 'x86_64' else 'x86_64'
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'camc.json'
            output.write_text('preserve existing release')
            with self.assertRaisesRegex(ValueError, 'CPU'):
                self.producer.package(self.binary, output, wrong + '-unknown-linux-musl')
            self.assertEqual(output.read_text(), 'preserve existing release')

    def test_dynamic_binary_is_refused_before_version_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'camc.json'
            with self.assertRaisesRegex(ValueError, 'dynamically'):
                self.producer.package('/bin/true', output, self.target)
            self.assertFalse(output.exists())

    def test_version_mismatch_keeps_existing_metadata_untouched(self):
        original = self.producer.subprocess.check_output
        def old_version(argv, **kwargs):
            if argv[-1:] == ['version']:
                return 'camc v0.0.1 (old candidate)\n'
            return original(argv, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'camc.json'
            output.write_text('preserve existing release')
            with patch.object(self.producer.subprocess, 'check_output', side_effect=old_version):
                with self.assertRaisesRegex(ValueError, 'versions differ'):
                    self.producer.package(self.binary, output, self.target)
            self.assertEqual(output.read_text(), 'preserve existing release')


if __name__ == '__main__':
    unittest.main()
