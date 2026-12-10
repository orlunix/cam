"""Actual skills-install -> camc run -> pane tool, with private Homes.

Run with Python 3.6+ and CAMC_SKILLS_TEST_BIN set to the built candidate.
Tool executables are disposable stdin loops: no inference/auth service is used.
The camc CLI, startup worker, tmux and monitor are real, without monkeypatching.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


class SkillsRunE2E(unittest.TestCase):
    def setUp(self):
        artifact = os.environ.get('CAMC_SKILLS_TEST_BIN')
        if not artifact or not Path(artifact).is_file():
            self.skipTest('set CAMC_SKILLS_TEST_BIN to the built candidate')
        if not shutil.which('tmux'):
            self.skipTest('real tmux is required')
        self.temporary = tempfile.TemporaryDirectory(prefix='cam-skills-run-')
        self.base = Path(self.temporary.name)
        self.home = self.base / 'home'
        self.project = self.base / 'project'
        self.project.mkdir()
        (self.home / '.cam').mkdir(parents=True)
        (self.home / 'logs').mkdir()
        (self.home / '.cam/logs').symlink_to(self.home / 'logs')
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), TERM='xterm-256color',
                        XDG_CONFIG_HOME=str(self.home / '.config'),
                        PATH=str(self.bin) + ':/usr/bin:/bin', PYTHONIOENCODING='utf-8')
        for name in list(self.env):
            if (name.startswith(('CAMC_', 'CAM_SERVER_', 'ANTHROPIC_', 'OPENAI_', 'CLAUDE_')) or
                    name in ('TMUX', 'TMUX_PANE', 'CLAUDECODE', 'CODEX_HOME', 'CODEX_SQLITE_HOME', 'PI_CODING_AGENT_DIR')):
                self.env.pop(name, None)
        interpreter = os.environ.get('CAMC_SKILLS_TEST_PYTHON', '/bin/python3')
        self.entry = [interpreter, artifact]
        script = '''#!%s
import json,os,sys
if '--version' in sys.argv:
    print('1.0.0')
    sys.exit(0)
with open(os.environ['CAMC_SKILLS_E2E_READY'], 'w') as stream:
    json.dump({'argv':sys.argv, 'home':os.environ['HOME'],
               'codex_home':os.environ.get('CODEX_HOME'),
               'pi_home':os.environ.get('PI_CODING_AGENT_DIR')}, stream)
print('CAMC_SKILLS_TOOL_STARTED\\n> ', flush=True)
for line in sys.stdin:
    pass
''' % interpreter
        for name in ('claude', 'codex', 'cursor-agent', 'pi'):
            tool = self.bin / name
            tool.write_text(script)
            tool.chmod(0o700)
        (self.home / '.claude.json').write_text('{}')
        for relative in ('.codex/auth.json', '.pi/agent/auth.json'):
            auth = self.home / relative
            auth.parent.mkdir(parents=True, exist_ok=True)
            auth.write_text('{}')

    def invoke(self, *args):
        return subprocess.run(self.entry + list(args), env=self.env, cwd=str(self.project),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=30)

    def snapshot(self, directory):
        return {str(path.relative_to(directory)): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in directory.rglob('*') if path.is_file()}

    def tearDown(self):
        registry = self.home / '.cam/agents.json'
        records = json.loads(registry.read_text()) if registry.exists() else []
        for agent in records:
            result = self.invoke('rm', agent['id'])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        if registry.exists():
            self.assertEqual(json.loads(registry.read_text()), [])
        self.temporary.cleanup()

    def check_flow(self, tool, home_root, project_root, stale=False):
        installed = self.invoke('skills', 'install', '--tool', tool, '--json')
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        names = set(json.loads(installed.stdout)[tool])
        self.assertTrue(names)
        self.assertNotIn('managing-camc-connections', names)
        home_skills = self.home / home_root / 'skills'
        if stale:
            (home_skills / 'managing-camc/SKILL.md').write_text('old skill content')
        before = self.snapshot(home_skills)
        ready = self.base / 'tool-ready.json'
        result = self.invoke('run', '--tool', tool, '--path', str(self.project),
                             '--name', 'skills-real-run', '--tool-launcher', 'none',
                             '--no-default-api', '--use-env-tool', '--tool-dir', str(self.bin),
                             '--tool-env', 'CAMC_SKILLS_E2E_READY=' + str(ready))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        if not ready.exists():
            registry = json.loads((self.home / '.cam/agents.json').read_text())
            session = registry[0].get('tmux_session') or 'cam-' + registry[0]['id']
            pane = subprocess.run(['tmux', '-S', '/tmp/cam-sockets/' + session + '.sock',
                'capture-pane', '-p', '-t', session], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                universal_newlines=True)
            self.fail('tool never started: ' + result.stdout + result.stderr + pane.stdout + pane.stderr)
        self.assertEqual(json.loads(ready.read_text())['home'], str(self.home))
        self.assertEqual(self.snapshot(home_skills), before, 'run rewrote HOME skills')
        local = self.project / project_root / 'skills'
        if stale:
            self.assertEqual({p.name for p in local.iterdir()}, {'managing-camc'})
            self.assertNotEqual((local / 'managing-camc/SKILL.md').read_text(), 'old skill content')
        else:
            self.assertFalse(local.exists(), 'run installed duplicate project skills')

    def test_claude_home_install_then_real_run(self):
        self.check_flow('claude', '.claude', '.claude')

    def test_codex_home_install_then_real_run(self):
        self.check_flow('codex', '.codex', '.codex')

    def test_cursor_home_install_then_real_run(self):
        self.check_flow('cursor', '.cursor', '.cursor')

    def test_pi_home_install_then_real_run(self):
        self.check_flow('pi', '.pi/agent', '.agents')

    def test_stale_home_real_run_installs_only_missing_current_skill(self):
        self.check_flow('claude', '.claude', '.claude', stale=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
