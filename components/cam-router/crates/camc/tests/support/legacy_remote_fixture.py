"""Real native CLI against disposable TCP peers/mailboxes. No user agents,
provider credentials, installed camc, SSH, queues or daemons are touched.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

BINARY = str(Path(sys.argv[1]).resolve())
MODE = sys.argv[2]


class Peer:
    def __init__(self, response=None):
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.response = response
        self.requests = []
        self.error = None
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        self.listener.settimeout(.1)
        try:
            while not self.stopped.is_set():
                try:
                    connection, _ = self.listener.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(3)
                    frame = b''
                    while b'\n' not in frame:
                        chunk = connection.recv(65536)
                        if not chunk:
                            break
                        frame += chunk
                    if not frame:
                        continue
                    value = json.loads(frame.split(b'\n')[0])
                    assert value['token'] == 'private-test-token'
                    self.requests.append(value['request'])
                    if self.response is not None:
                        response = dict(self.response)
                        response.setdefault('id', value['request']['id'])
                        connection.sendall(json.dumps(response).encode() + b'\n')
        except Exception as error:
            self.error = error

    def close(self):
        self.stopped.set()
        self.thread.join(4)
        self.listener.close()
        assert not self.thread.is_alive()
        if self.error:
            raise self.error


class Fixture:
    def __init__(self, root):
        self.root = root
        self.cam = root / '.cam'
        self.cam.mkdir()
        # Deliberately no inherited tool, node or Server routing environment.
        self.env = {'HOME': str(root), 'PATH': '/usr/bin:/bin',
                    'CAMB_TIMEOUT_MS': '350', 'CAMC_TUNNEL_MAILBOX_MS': '0',
                    'CAMC_TUNNEL_TIMEOUT_MS': '500',
                    'TMUX': '/tmp/disposable/cam-from-agent.sock,1,0'}
        self.peers = []

    def put(self, name, value):
        path = self.cam / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def run(self, *args, **kw):
        return subprocess.run([BINARY] + list(args), env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=10, **kw)

    def machine(self, peer=None):
        self.put('machines.json', [{'name': 'test-node', 'type': 'ssh',
                                   'host': 'remote.invalid', 'user': 'test', 'port': 2222}])
        if peer:
            self.put('tunnels/test-node.json', {'state': 'up', 'ts': time.time(),
                                               'local_port': peer.port})
            (self.cam / 'tunnels/test-node.token').write_text('private-test-token\n')

    def peer(self, response):
        p = Peer(response)
        self.peers.append(p)
        return p

    def hub(self, name, peer, priority=0, covers=None, age=0):
        (self.cam / 'camb/outbox').mkdir(parents=True, exist_ok=True)
        self.put('camb/hubs/' + name + '.json',
                 {'hub_id': name, 'ts': time.time()-age, 'covers': covers or ['fleet'],
                  'tunnel': {'port': peer.port, 'priority': priority}})
        (self.cam / ('camb/hubs/' + name + '.token')).write_text('private-test-token')

    def close(self):
        for p in self.peers:
            p.close()


def machine(f):
    p = f.peer({'ok': True, 'text': 'tool output\nnext'})
    f.machine(p)
    # Machine routing wins over a fleet card and does not locally parse the
    # remote-only option. JSON is folded; verbose remains local.
    result = f.run('-v', '--json', 'capture', 'test@remote.invalid:2222:abc', '--remote-only')
    assert (result.returncode, result.stdout) == (0, 'tool output\nnext\n'), result
    assert p.requests[0]['argv'] == ['capture', 'abc', '--remote-only', '--json']
    assert p.requests[0]['proto'] == 1
    assert p.requests[0]['from']['agent'] == 'from-agent'
    assert p.requests[0]['machine'] == 'test-node'
    path = f.root / 'input file'
    path.write_text('Unicode 你好\nline two\n')
    result = f.run('send', 'test-node:abc', '-f', str(path))
    assert result.returncode == 0, result
    assert p.requests[1]['argv'] == ['send', 'abc', '--text', path.read_text()]
    result = f.run('send', 'test-node:abc', '--stdin', input='stdin text')
    assert result.returncode == 0, result
    assert p.requests[2]['argv'] == ['send', 'abc', '--text', 'stdin text']
    result = f.run('send', 'test-node:abc', '-f', str(f.root/'missing'))
    assert result.returncode == 1 and len(p.requests) == 3, result


def fleet(f):
    reject = f.peer({'ok': False, 'error': 'not_my_fleet: moved'})
    winner = f.peer({'ok': True, 'text': 'FLEET'})
    irrelevant = f.peer({'ok': True, 'text': 'WRONG'})
    f.hub('reject', reject, 20)
    f.hub('winner', winner, 10)
    f.hub('irrelevant', irrelevant, 30, ['elsewhere'])
    result = f.run('status', 'fleet:abc')
    assert (result.returncode, result.stdout) == (0, 'FLEET\n'), result
    assert len(reject.requests) == len(winner.requests) == 1 and not irrelevant.requests
    winner.response = {'ok': False, 'error': 'ambiguous', 'candidates': ['fleet:a', 'fleet:b']}
    result = f.run('status', 'fleet:abc')
    assert result.returncode == 1 and result.stderr == 'camc: ambiguous\nfleet:a\nfleet:b\n', result
    assert not list((f.cam/'camb/outbox').glob('*.json'))
    # Bare missing refs ferry; list --all strips only that flag.
    reject.response = {'ok': True, 'text': 'all'}
    result = f.run('--json', 'list', '--all')
    # The higher priority irrelevant card is eligible for an unscoped list.
    assert result.returncode == 0 and irrelevant.requests[-1]['argv'] == ['list', '--json'], result


def uncertain(f):
    disconnected = f.peer(None)
    fallback = f.peer({'ok': True, 'text': 'MUST NOT RUN'})
    f.hub('first', disconnected, 10)
    f.hub('fallback', fallback, 0)
    result = f.run('send', 'fleet:abc', '-t', 'one prompt')
    assert result.returncode == 2 and 'not queued or retried' in result.stderr, result
    assert len(disconnected.requests) == 1 and not fallback.requests
    assert not list((f.cam/'camb/outbox').glob('*.json'))
    assert len(list((f.cam/'camb/uncertain').glob('*.json'))) == 1
    # A configured modern Server remains authoritative even if it is down.
    f.env['CAM_SERVER_SOCKET'] = str(f.root/'missing.sock')
    result = f.run('send', 'fleet:abc', '-t', 'other prompt')
    assert result.returncode == 2 and 'no legacy retry' in result.stderr, result
    assert len(disconnected.requests) == 1 and not fallback.requests


def mailbox(f):
    f.machine()
    result = f.run('capture', 'test-node:abc')
    assert result.returncode == 2 and 'queued to mailbox' in result.stderr, result
    queue = f.cam/'tunnels/test-node/outbox'
    requests = list(queue.glob('*.json'))
    assert len(requests) == 1
    assert requests[0].stat().st_mode & 0o777 == 0o600
    assert json.loads(requests[0].read_text())['argv'] == ['capture', 'test-node:abc']
    p = f.peer({'ok': True, 'text': 'queued result'})
    f.machine(p)
    result = f.run('tunnel', 'flush', 'test-node')
    assert result.returncode == 0 and result.stdout == 'flushed 1 request(s), 0 remaining\n', result
    assert not list(queue.glob('*.json')) and p.requests[0]['argv'] == ['capture', 'abc']
    result = f.run('tunnel', 'inbox', 'test-node', '--json')
    assert result.returncode == 0 and json.loads(result.stdout)['text'] == 'queued result', result
    assert f.run('tunnel', 'inbox', 'test-node').stdout == 'No queued replies.\n'
    result = f.run('tunnel', 'agents', 'test-node', '--json')
    assert result.returncode == 0 and p.requests[-1]['argv'] == ['list'], result
    result = f.run('tunnel', 'status', '--json')
    assert result.returncode == 0 and json.loads(result.stdout)[0]['state'] == 'down', result
    # A stale card never connects; request remains queued.
    f.put('tunnels/test-node.json', {'state':'up','ts':time.time()-90,'local_port':p.port})
    result = f.run('capture', 'test-node:abc')
    assert result.returncode == 2 and len(p.requests) == 2, result


def drain(f):
    assert json.loads(f.run('--hub-drain').stdout) == []
    f.put('camb/outbox/a.json', {'id': 'a', 'argv': ['list']})
    f.put('camb/outbox/b.json.claimed-dead', {'id': 'b', 'argv': ['list']})
    result = f.run('--hub-drain', '--bridge-id=mine')
    assert result.returncode == 0 and {r['id'] for r in json.loads(result.stdout)} == {'a','b'}, result
    assert not list((f.cam/'camb/outbox').iterdir())
    result = f.run('--hub-drain', '--bridge-id', '../bad')
    assert result.returncode == 1, result
    # Real asynchronous mailbox response, consumed once.
    stopped = threading.Event()
    def respond():
        while not stopped.is_set():
            for path in (f.cam/'camb/outbox').glob('*.json'):
                value = json.loads(path.read_text())
                f.put('camb/inbox/'+value['id']+'.json', {'ok':True,'text':'MAILBOX'})
                return
            time.sleep(.01)
    thread = threading.Thread(target=respond)
    thread.start()
    try:
        result = f.run('status', 'fleet:abc')
        assert (result.returncode,result.stdout) == (0,'MAILBOX\n'), result
    finally:
        stopped.set()
        thread.join(3)
    assert not list((f.cam/'camb/inbox').glob('*.json'))


with tempfile.TemporaryDirectory(prefix='cam-legacy-cli-') as root:
    f = Fixture(Path(root))
    try:
        globals()[MODE](f)
    finally:
        f.close()
print('PASS ' + MODE)
