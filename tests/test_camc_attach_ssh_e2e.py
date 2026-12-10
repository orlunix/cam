"""Real OpenSSH/PTY/tmux tests with private keys, Homes and old remote camc."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid

import pytest

paramiko = pytest.importorskip('paramiko')
ROOT = Path(__file__).resolve().parents[1]


def tty_size(fd, cols, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack('HHHH', rows, cols, 0, 0))


def session_tty():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def eventually(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(.05)
    assert check(), 'terminal condition timed out'


class PrivateSSH:
    def __init__(self, home, env):
        self.home, self.env = home, env
        self.stop = threading.Event()
        self.commands, self.transports, self.errors = [], [], []
        self.key = paramiko.RSAKey.generate(2048)
        self.host_key = paramiko.RSAKey.generate(2048)
        self.key_file = home.parent / 'client-key'
        self.key.write_private_key_file(str(self.key_file))
        self.key_file.chmod(0o600)
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(8)
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.known_hosts = home.parent / 'known-hosts'
        self.known_hosts.write_text('[127.0.0.1]:%d %s %s\n' %
                                    (self.port, self.host_key.get_name(), self.host_key.get_base64()))
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        fixture = self

        class Server(paramiko.ServerInterface):
            def __init__(self):
                self.exec = threading.Event()
                self.command, self.pty, self.master, self.child = '', False, None, None
                self.cols, self.rows = 80, 24

            def check_auth_publickey(self, username, key):
                return paramiko.AUTH_SUCCESSFUL if key == fixture.key else paramiko.AUTH_FAILED

            def get_allowed_auths(self, username):
                return 'publickey'

            def check_channel_request(self, kind, channel_id):
                return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

            def check_channel_pty_request(self, channel, terminal, width, height, *rest):
                self.pty, self.cols, self.rows = True, width, height
                return True

            def check_channel_window_change_request(self, channel, width, height, *rest):
                self.cols, self.rows = width, height
                if self.master is not None:
                    tty_size(self.master, width, height)
                return True

            def check_channel_exec_request(self, channel, command):
                self.command = command.decode()
                self.exec.set()
                return True

        while not self.stop.is_set():
            try:
                conn, unused = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            transport = paramiko.Transport(conn)
            self.transports.append(transport)
            master = child = None
            try:
                transport.add_server_key(self.host_key)
                server = Server()
                transport.start_server(server=server)
                channel = transport.accept(8)
                if channel is None or not server.exec.wait(8):
                    continue
                self.commands.append(server.command)
                if not server.pty:
                    result = subprocess.run(['/bin/sh', '-c', server.command], env=self.env,
                                            cwd=str(self.home), stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, timeout=15)
                    channel.sendall(result.stdout)
                    channel.sendall_stderr(result.stderr)
                    channel.send_exit_status(result.returncode)
                else:
                    master, slave = pty.openpty()
                    tty_size(slave, server.cols, server.rows)
                    server.master = master
                    child = subprocess.Popen(['/bin/sh', '-c', server.command], env=self.env,
                                             cwd=str(self.home), stdin=slave, stdout=slave,
                                             stderr=slave, preexec_fn=session_tty)
                    os.close(slave)
                    while transport.is_active() and child.poll() is None and not self.stop.is_set():
                        if channel.recv_ready():
                            data = channel.recv(65536)
                            if data:
                                os.write(master, data)
                        if select.select([master], [], [], .02)[0]:
                            try:
                                data = os.read(master, 65536)
                            except OSError:
                                break
                            if data:
                                channel.sendall(data)
                    if child.poll() is None:
                        child.terminate()
                    channel.send_exit_status(child.wait(timeout=5))
            except (OSError, EOFError, paramiko.SSHException) as exc:
                if not self.stop.is_set() and transport.is_active():
                    self.errors.append(str(exc))
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                if master is not None:
                    os.close(master)
                transport.close()

    def close(self):
        self.stop.set()
        self.listener.close()
        for transport in self.transports:
            transport.close()
        self.thread.join(10)


@pytest.fixture(scope='module')
def candidate(tmp_path_factory):
    if os.environ.get('CAMC_ATTACH_CANDIDATE_BIN'):
        path = Path(os.environ['CAMC_ATTACH_CANDIDATE_BIN'])
        assert path.is_file(), 'configured attach candidate is missing'
        return path
    spec = importlib.util.spec_from_file_location('attach_builder', str(ROOT / 'build_camc.py'))
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    path = tmp_path_factory.mktemp('attach-build') / 'camc'
    path.write_text(builder.build())
    path.chmod(0o700)
    return path


@pytest.fixture
def terminals(candidate):
    if not shutil.which('ssh') or not shutil.which('tmux'):
        pytest.skip('OpenSSH and tmux are required')
    with tempfile.TemporaryDirectory(prefix='cam-at-') as directory:
        base = Path(directory)
        homes, tmuxes = {}, []
        for name in ('local', 'remote'):
            home = base / name
            (home / '.cam').mkdir(parents=True)
            (home / 'logs').mkdir()
            (home / '.cam/logs').symlink_to(home / 'logs')
            (home / '.local/share/cam/sockets').mkdir(parents=True)
            homes[name] = home
        remote_cli = homes['remote'] / '.cam/camc'
        baseline = Path(os.environ.get('CAMC_ATTACH_REMOTE_BIN', str(ROOT / 'dist/camc')))
        assert baseline.is_file(), 'supply an existing remote camc artifact'
        shutil.copyfile(str(baseline), str(remote_cli))
        remote_cli.chmod(0o700)
        envs = {}
        for name, home in homes.items():
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                       TERM='xterm-256color', PYTHONPATH=str(ROOT / 'src'))
            for key in ('TMUX', 'CAM_SERVER_SOCKET', 'CAMC_AGENT_ID', 'CAMC_AGENT_ADDRESS'):
                env.pop(key, None)
            envs[name] = env
        # The old remote standalone CLI runs under system Python, independently
        # of the developer interpreter and source tree.
        envs['remote']['PATH'] = '/usr/bin:/bin'
        envs['remote'].pop('PYTHONPATH', None)
        records = []
        for unused in range(2):
            identity = uuid.uuid4().hex[:8]
            session = 'cam-' + identity
            sock = homes['remote'] / '.local/share/cam/sockets' / (session + '.sock')
            command = [shutil.which('tmux'), '-S', str(sock)]
            subprocess.check_call(command + ['-f', '/dev/null', 'new-session', '-d', '-s', session, '/bin/sh'],
                                  env=envs['remote'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=8)
            tmuxes.append(command)
            records.append({'id': identity, 'hostname': socket.gethostname(), 'status': 'alive',
                            'state': 'idle', 'phase': 'started', 'tmux_session': session,
                            'task': {'name': 'worker'}})
        (homes['remote'] / '.cam/agents.json').write_text(json.dumps(records))
        ssh = PrivateSSH(homes['remote'], envs['remote'])
        config = homes['local'] / '.config/cam-client' / (socket.gethostname() + '.json')
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({'endpoints': [{'node_id': 'node-b', 'name': 'Remote', 'command': [
            shutil.which('ssh'), '-F', '/dev/null', '-T', '-p', str(ssh.port), '-l', 'fixture',
            '-i', str(ssh.key_file), '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(ssh.known_hosts),
            '-o', 'ConnectTimeout=5', '--', '127.0.0.1', 'cam-server connect --socket /unused']}]}))
        config.chmod(0o600)
        try:
            yield homes, envs, records, tmuxes, ssh
        finally:
            ssh.close()
            for command in tmuxes:
                subprocess.run(command + ['kill-server'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


def start_view(entry, reference, home, env):
    master, slave = pty.openpty()
    tty_size(slave, 90, 28)
    process = subprocess.Popen(entry + ['attach', reference], env=env, cwd=str(home),
                               stdin=slave, stdout=slave, stderr=slave, preexec_fn=session_tty)
    os.close(slave)
    return process, master


def read_until(master, token, timeout=10):
    data = b''
    deadline = time.monotonic() + timeout
    while token not in data and time.monotonic() < deadline:
        if select.select([master], [], [], .1)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            data += chunk
    assert token in data, data[-4000:]
    return data


@pytest.fixture
def real_router(terminals):
    """Use the existing real Server/forwarder harness, not a fake resolver."""
    variables = ('CAM_ATTACH_SERVER_BIN', 'CAM_ATTACH_FORWARDER_BIN', 'CAM_ATTACH_TEST_NODE_BIN')
    if not all(os.environ.get(name) for name in variables):
        pytest.skip('set CAM_ATTACH_{SERVER,FORWARDER,TEST_NODE}_BIN for real Server attach tests')
    spec = importlib.util.spec_from_file_location(
        'attach_router_e2e', str(ROOT / 'components/cam-router/tests/test_router_e2e.py'))
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    harness.SERVER, harness.FORWARDER, harness.TEST_NODE = [Path(os.environ[name]) for name in variables]
    suite = harness.RouterTests()
    suite.setUp()
    try:
        source = suite.node('a', 'b', discover_camc=False).start()
        owner = suite.node('b', 'a', discover_camc=False).start()
        homes, envs, agents, unused, ssh = terminals
        config = homes['local'] / '.config/cam-client' / (socket.gethostname() + '.json')
        value = json.loads(config.read_text())
        value['endpoints'][0]['node_id'] = owner.node_id
        config.write_text(json.dumps(value))
        envs['local']['CAM_SERVER_SOCKET'] = str(source.socket)

        def publish():
            return suite.relay('c1', [source, owner], agents=[
                {'node_id': owner.node_id, 'id': agent['id'],
                 'name': agent['task']['name'], 'status': 'alive'} for agent in agents])

        yield source, owner, publish
    finally:
        suite.tearDown()


@pytest.mark.parametrize('built', [False, True])
@pytest.mark.parametrize('mode', ['id', 'name', 'choose', 'cancel'])
def test_bare_remote_attach_through_real_server(candidate, terminals, real_router, built, mode):
    homes, envs, agents, tmuxes, ssh = terminals
    source, owner, publish = real_router
    if mode == 'name':
        agents[1]['task']['name'] = 'second-worker'
        (homes['remote'] / '.cam/agents.json').write_text(json.dumps(agents))
    publish()
    target = 1
    reference = agents[target]['id'] if mode == 'id' else (
        'second-worker' if mode == 'name' else 'worker')
    entry = [os.environ.get('CAMC_ATTACH_TEST_PYTHON', sys.executable), str(candidate)] if built else [sys.executable, '-m', 'camc_pkg']
    process, master = start_view(entry, reference, homes['local'], envs['local'])
    try:
        if mode in ('choose', 'cancel'):
            text = read_until(master, b'Attach to number')
            assert b'worker' in text and agents[0]['id'].encode() in text and agents[1]['id'].encode() in text
            # The Server orders candidates by identity, not fixture insertion.
            row = next(line for line in text.splitlines() if agents[target]['id'].encode() in line)
            selection = row.lstrip().split(b'.', 1)[0]
            assert selection in (b'1', b'2'), row
            os.write(master, b'\n' if mode == 'cancel' else selection + b'\n')
        if mode == 'cancel':
            assert process.wait(timeout=10) == 2
            assert not ssh.commands
            return
        command = tmuxes[target]
        eventually(lambda: bool(subprocess.check_output(command + ['list-clients', '-F', '#{client_pid}']).strip()))
        os.write(master, b"printf 'CAM_BARE_%s\\n' READY\n")
        read_until(master, b'CAM_BARE_READY')
        os.write(master, b'\x02d')
        assert process.wait(timeout=10) == 0
        assert ssh.commands == ['exec ~/.cam/camc attach -- ' + agents[target]['id']]
        subprocess.check_call(command + ['has-session'], stdout=subprocess.DEVNULL)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)


@pytest.mark.parametrize('built', [False, True])
@pytest.mark.parametrize('mode', ['id', 'choose', 'drop'])
def test_remote_real_input_resize_detach_and_loss(candidate, terminals, built, mode):
    homes, envs, agents, tmuxes, ssh = terminals
    entry = [os.environ.get('CAMC_ATTACH_TEST_PYTHON', sys.executable), str(candidate)] if built else [sys.executable, '-m', 'camc_pkg']
    target = 1 if mode == 'choose' else 0
    reference = 'Remote:worker' if mode == 'choose' else 'Remote:' + agents[target]['id']
    command = tmuxes[target]
    pane_pid = subprocess.check_output(command + ['display-message', '-p', '#{pane_pid}']).strip()
    process, master = start_view(entry, reference, homes['local'], envs['local'])
    try:
        if mode == 'choose':
            read_until(master, b'Attach to number')
            os.write(master, b'2\n')
        eventually(lambda: bool(subprocess.check_output(command + ['list-clients', '-F', '#{client_pid}']).strip()))
        os.write(master, b"printf 'CAM_ATTACH_%s\\n' READY\n")
        read_until(master, b'CAM_ATTACH_READY')
        tty_size(master, 110, 35)
        os.kill(process.pid, signal.SIGWINCH)
        eventually(lambda: subprocess.check_output(command + ['display-message', '-p', '#{window_width}x#{window_height}']).strip() == b'110x34')
        if mode == 'drop':
            for transport in ssh.transports:
                transport.close()
            assert process.wait(timeout=10) == 255
        else:
            os.write(master, b'\x02d')
            assert process.wait(timeout=10) == 0
        assert subprocess.check_output(command + ['display-message', '-p', '#{pane_pid}']).strip() == pane_pid
        subprocess.check_call(command + ['has-session'], stdout=subprocess.DEVNULL)
        count = len(ssh.commands)
        time.sleep(.3)
        assert len(ssh.commands) == count  # No automatic reconnect.
        assert not ssh.errors, ssh.errors
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)


@pytest.mark.parametrize('built', [False, True])
@pytest.mark.parametrize('choose', [False, True])
def test_local_real_attach_ignores_remote_profiles(candidate, terminals, built, choose):
    homes, envs, agents, tmuxes, ssh = terminals
    # Reuse the private existing tmux as a local agent; no SSH should be opened.
    shutil.copyfile(str(homes['remote'] / '.cam/agents.json'), str(homes['local'] / '.cam/agents.json'))
    for agent in agents:
        (homes['local'] / '.local/share/cam/sockets' / (agent['tmux_session'] + '.sock')).symlink_to(
            homes['remote'] / '.local/share/cam/sockets' / (agent['tmux_session'] + '.sock'))
    config = homes['local'] / '.config/cam-client' / (socket.gethostname() + '.json')
    config.write_text('invalid configuration must not be read')
    entry = [os.environ.get('CAMC_ATTACH_TEST_PYTHON', sys.executable), str(candidate)] if built else [sys.executable, '-m', 'camc_pkg']
    target = 1 if choose else 0
    process, master = start_view(entry, 'worker' if choose else agents[target]['id'], homes['local'], envs['local'])
    try:
        if choose:
            read_until(master, b'Attach to number')
            os.write(master, b'2\n')
        eventually(lambda: bool(subprocess.check_output(tmuxes[target] + ['list-clients', '-F', '#{client_pid}']).strip()))
        os.write(master, b'\x02d')
        assert process.wait(timeout=10) == 0
        assert not ssh.commands
        subprocess.check_call(tmuxes[target] + ['has-session'], stdout=subprocess.DEVNULL)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)
