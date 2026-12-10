#!/usr/bin/env python3
"""Opt-in real Claude/Codex smoke test; private HOME, registry and workspace.

Uses real auto launchers and existing login credentials. It may submit an LSF
job when reuse fails. Never installs a binary or touches existing agent records.
Only fixture-owned processes/jobs are eligible for cleanup; credentials/captures
are temporary and are never included in the report.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

SUPPORT = Path(__file__).resolve().parents[1] / 'crates/camc/tests/support'
sys.path.insert(0, str(SUPPORT))
import manual_launcher as fixture


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(path, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as out:
        json.dump(value, out)


def copy_credentials(donor, home, tool):
    if tool == 'codex':
        source = donor / '.codex/auth.json'
        destination = home / '.codex/auth.json'
        destination.parent.mkdir(mode=0o700)
        shutil.copyfile(source, destination)
        destination.chmod(0o600)
    else:
        # Keep login identity, without copying user hooks/MCP servers/projects.
        source = donor / '.claude.json'
        saved = json.loads(source.read_text()) if source.exists() else {}
        config = {key: saved[key] for key in ('oauthAccount', 'primaryApiKey') if key in saved}
        config.update(hasCompletedOnboarding=True, theme='dark')
        private_json(home / '.claude.json', config)
        source = donor / '.claude/.credentials.json'
        if source.exists():
            destination = home / '.claude/.credentials.json'
            destination.parent.mkdir(mode=0o700)
            shutil.copyfile(source, destination)
            destination.chmod(0o600)


def environment(home):
    prefixes = ('CAM_', 'CAMC_', 'CODEX_', 'CLAUDE_', 'ANTHROPIC_', 'OPENAI_', 'PI_')
    env = {k: v for k, v in os.environ.items() if not k.startswith(prefixes)}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
               XDG_CACHE_HOME=str(home / '.cache'), DISABLE_AUTOUPDATER='1')
    return env


class Live:
    def __init__(self, args, root, tool):
        self.args, self.home, self.tool = args, root / tool, tool
        self.home.mkdir(mode=0o700)
        self.workspace = self.home / 'workspace'
        self.workspace.mkdir(mode=0o700)
        copy_credentials(args.donor_home, self.home, tool)
        self.env = environment(self.home)
        self.agent = None
        self.jobs = set()
        self.observed = {}

    def run(self, *args):
        return subprocess.run([str(self.args.binary)] + list(args), env=self.env,
                              cwd=self.workspace, capture_output=True, timeout=30)

    def checked(self, *args):
        result = self.run(*args)
        if result.returncode:
            raise RuntimeError('camc %s returned %s' % (args[0], result.returncode))
        return result

    def record(self):
        path = self.home / '.cam/agents.json'
        rows = json.loads(path.read_bytes()) if path.exists() else []
        if self.agent is None and rows:
            assert len(rows) == 1
            self.agent = rows[0]['id']
        return next((r for r in rows if r['id'] == self.agent), {})

    def capture(self):
        result = self.run('capture', self.agent, '--lines', '160')
        screen = result.stdout.decode('utf-8', errors='replace')
        self.jobs.update(re.findall(r'Job <(\d+)> is submitted', screen))
        return screen

    def ready(self, marker=None):
        deadline = time.monotonic() + self.args.timeout
        last_state = None
        confirmed = set()
        while time.monotonic() < deadline:
            record = self.record()
            screen = self.capture()
            self.observed = {key: record.get(key) for key in
                             ('id', 'status', 'state', 'phase', 'launch_id', 'exit_reason', 'monitor_error')}
            self.observed['launcher'] = record.get('runtime', {}).get('launcher', {}).get('transport')
            state = tuple(self.observed.get(key) for key in ('status', 'state', 'phase'))
            if state != last_state:
                print(json.dumps(dict(event='state', tool=self.tool, **self.observed)), flush=True)
                last_state = state
            if record.get('status') == 'dead':
                self.failure_screen(screen)
                raise RuntimeError('tool exited before readiness')
            # As the startup supervisor, accept only these visible choices in
            # the test's own workspace. Never blindly loop Enter or infer a
            # choice from arbitrary scrollback mentioning trust/permissions.
            for heading, choice in (
                ('Accessing workspace:', 'Yes, I trust this folder'),
                ('WARNING: Claude Code running in Bypass Permissions mode', 'Yes, I accept'),
            ):
                if heading in confirmed or heading not in screen or choice not in screen:
                    continue
                if re.search(r'^\s*❯\s+No, exit\s*$', screen, re.M):
                    self.checked('key', self.agent, '--key', 'Down')
                    time.sleep(.2)
                    screen = self.capture()
                if re.search(r'^\s*❯\s+' + re.escape(choice) + r'\s*$', screen, re.M):
                    self.checked('key', self.agent, '--key', 'Enter')
                    confirmed.add(heading)
                    print(json.dumps(dict(event='confirmed-startup-choice',
                                          tool=self.tool, choice=choice)), flush=True)
            if record.get('phase') == 'started' and (marker is None or marker in screen):
                return record
            # Keep failure diagnostics secret-free. Do not save login URLs or
            # raw terminal output in a persistent report.
            for text in ('Not logged in', 'Please run /login', 'Sign in to Codex'):
                if text in screen:
                    raise RuntimeError('test login credentials are not usable')
            time.sleep(1)
        self.failure_screen(screen)
        raise RuntimeError('startup/response deadline exceeded')

    def failure_screen(self, screen):
        if self.args.failure_screens:
            directory = self.args.failure_screens
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / (self.tool + '-' + self.agent + '.txt')
            with open(path, 'w', opener=lambda p, f: os.open(p, f, 0o600)) as out:
                out.write(screen)

    def tmux_exists(self, record):
        runtime = record.get('runtime', {})
        sock = record.get('tmux_socket') or runtime.get('tmux', {}).get('socket')
        return subprocess.run([record.get('tmux_bin') or '/bin/tmux', '-S', sock,
            'has-session', '-t', record['tmux_session']], env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0

    def check(self):
        prompt = ('Reply with the concatenation of CAMC_NATIVE_, %s_ and FIRST_OK. '
                  'Do not use tools or change files.' % self.tool.upper())
        started = time.monotonic()
        tool_dir = self.args.claude_dir if self.tool == 'claude' else self.args.codex_dir
        self.checked('run', '--tool', self.tool, '--name', 'native-live-' + self.tool,
            '--path', str(self.workspace), '--tool-dir', str(tool_dir),
            '--tool-env', 'HOME=' + str(self.home),
            '--tool-env', 'DISABLE_AUTOUPDATER=1', '--no-default-api',
            '--tool-launcher', 'auto', prompt)
        returned = time.monotonic()
        self.record()
        first = self.ready('CAMC_NATIVE_' + self.tool.upper() + '_FIRST_OK')
        response = time.monotonic()
        self.checked('stop', self.agent)
        stopped = self.record()
        assert stopped['status'] == 'dead' and self.tmux_exists(stopped)
        self.checked('reboot', self.agent)
        second = self.ready()
        assert second['id'] == first['id'] and second['launch_id'] != first['launch_id']
        self.checked('send', self.agent, '--text',
            'Reply with the concatenation of CAMC_NATIVE_, %s_ and SECOND_OK. '
            'Do not use tools or change files.' % self.tool.upper())
        self.ready('CAMC_NATIVE_' + self.tool.upper() + '_SECOND_OK')
        self.checked('kill', self.agent)
        assert self.record()['status'] == 'dead' and not self.tmux_exists(second)
        return dict(tool=self.tool, id=self.agent, result='passed',
            run_return_ms=round((returned - started) * 1000, 2),
            first_response_ms=round((response - started) * 1000, 2),
            launcher=self.observed.get('launcher'))

    def close(self):
        if self.record():
            self.capture()
            self.run('kill', self.agent)
        # Closing an interactive qsub normally cancels its job. Explicitly
        # cancel only IDs printed by this test's own private pane if needed.
        for job in self.jobs:
            result = subprocess.run(['/opt/lsf/bin/bjobs', '-noheader',
                '-o', 'stat', job], env=self.env, capture_output=True, timeout=20)
            if result.returncode == 0 and result.stdout.strip() in (b'RUN', b'PEND'):
                subprocess.run(['/opt/lsf/bin/bkill', job], env=self.env,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=True, timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--workspace-root', type=Path, required=True,
                        help='shared filesystem visible on LSF/SSH target')
    parser.add_argument('--donor-home', type=Path, default=Path.home())
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tool', action='append', choices=('claude', 'codex'))
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--failure-screens', type=Path,
                        help='optional private debug directory; captures may contain login URLs')
    parser.add_argument('--claude-dir', type=Path,
                        default=Path('/opt/ai-tools/anthropic-ai/claude/latest'))
    parser.add_argument('--codex-dir', type=Path,
                        default=Path('/opt/ai-tools/openai/codex/latest/bin'))
    args = parser.parse_args()
    args.binary = args.binary.resolve(strict=True)
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0
    report = dict(binary=str(args.binary), cases=[], cleanup=False)
    try:
        with tempfile.TemporaryDirectory(prefix='.camc-native-live-',
                dir=args.workspace_root) as temporary:
            root = Path(temporary)
            try:
                for tool in args.tool or ('claude', 'codex'):
                    live = None
                    try:
                        live = Live(args, root, tool)
                        row = live.check()
                    except Exception as error:
                        row = dict(tool=tool, result='failed', error=str(error),
                                   observed=live.observed if live else {})
                    finally:
                        if live:
                            live.close()
                    report['cases'].append(row)
                    print(json.dumps(row), flush=True)
            finally:
                fixture.reclaim(root)
                fixture.until(lambda: (fixture.reap() or not fixture.private_processes(root)), 6)
                report['cleanup'] = True
    finally:
        args.output.write_text(json.dumps(report, indent=2) + '\n')
    if not all(row['result'] == 'passed' for row in report['cases']):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
