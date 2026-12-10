"""Private native endpoints and real TCP forwarding through a controlled SSH
stand-in. No installed camc, actual remote nodes, user agents or LSF calls.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from manual_launcher import live, private_processes, reap, reclaim

BINARY = str(Path(sys.argv[1]).resolve())
MODE = sys.argv[2]

SSH = r'''
import json,os,select,socket,socketserver,subprocess,sys,time
from pathlib import Path
root=Path(__ROOT__);args=sys.argv[1:]
with (root/'trace').open('a') as out:out.write(json.dumps(args)+'\n')
mode=json.loads((root/'mode.json').read_text())
if '-N' in args:
 marker=root/'forward-failed'
 if mode.get('fail_forward') and not marker.exists():marker.touch();sys.exit(255)
 fields=args[args.index('-L')+1].split(':');local,remote=int(fields[1]),int(fields[3])
 class Handler(socketserver.BaseRequestHandler):
  def handle(self):
   try:
    with socket.create_connection(('127.0.0.1',remote),2) as other:
     peers=[self.request,other]
     while True:
      ready,_,_=select.select(peers,[],[],3)
      for source in ready:
       data=source.recv(65536)
       if not data:return
       (other if source is self.request else self.request).sendall(data)
   except (OSError,ConnectionError):pass
 class Server(socketserver.ThreadingTCPServer):allow_reuse_address=True;daemon_threads=True
 with Server(('127.0.0.1',local),Handler) as server:server.serve_forever(poll_interval=.1)
 sys.exit(0)
if args[-1]=='uname -m' and mode.get('arch'):
 print(mode['arch']);sys.exit(0)
env=dict(os.environ);env['HOME']=str(root/'remote');env['CAMC_TUNNEL_PORT']='0'
# A service must execute locally even if this machine has a current Server or
# legacy fleet mailbox configured. This socket intentionally does not exist.
env['CAM_SERVER_SOCKET']=str(root/'unavailable-server.sock')
if mode.get('truncate_upload') and 'cat >' in args[-1]:
 data=sys.stdin.buffer.read()
 result=subprocess.run(['/bin/sh','-c',args[-1]],env=env,input=data[:max(1,len(data)//2)])
 sys.exit(result.returncode)
os.execvpe('/bin/sh',['/bin/sh','-c',args[-1]],env)
'''


def until(fn, timeout=25):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        value=fn()
        if value:return value
        time.sleep(.05)
    raise AssertionError('fixture condition timed out')


class Fixture:
    def __init__(self, root):
        self.root=root;self.local=root/'local';self.remote=root/'remote'
        for home in (self.local,self.remote):
            (home/'.cam').mkdir(parents=True)
            (home/'bin').mkdir()
        (root/'mode.json').write_text('{}');(root/'trace').write_text('')
        script=self.local/'bin/ssh';script.write_text('#!'+sys.executable+'\n'+SSH.replace('__ROOT__',repr(str(root))));script.chmod(0o700)
        self.env={'HOME':str(self.local),'PATH':str(self.local/'bin')+':/usr/bin:/bin',
                  'CAMC_TUNNEL_PORT':'0','CAMC_TUNNEL_MAILBOX_MS':'0'}
        (self.remote/'.cam/camc').symlink_to(BINARY)
        self.machine={'name':'peer','type':'ssh','host':'controlled.invalid',
                      'user':'fixture','port':2222,'remote_home':str(self.remote),
                      'camc_path':str(self.remote/'.cam/camc'),'tunnel_port':self.free_port()}
        self.save_machine()

    def free_port(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));return listener.getsockname()[1]

    def save_machine(self):
        (self.local/'.cam/machines.json').write_text(json.dumps([self.machine]))

    def run(self,*args,home=None,extra=None):
        env=dict(self.env);env['HOME']=str(home or self.local)
        if extra:env.update(extra)
        result=subprocess.run([BINARY]+list(args),env=env,cwd=self.root,capture_output=True,text=True,timeout=35)
        reap();return result

    def checked(self,*args,**kw):
        result=self.run(*args,**kw)
        assert result.returncode==0,(args,result.stdout,result.stderr,self.logs())
        return result

    def logs(self):
        return {str(p):p.read_text()[-4000:] for h in (self.local,self.remote) for p in (h/'.cam/logs').glob('*.log')}

    def card(self):
        try:return json.loads((self.local/'.cam/tunnels/peer.json').read_text())
        except (OSError,ValueError):return {}

    def ready(self):
        row=self.card();return row if row.get('state')=='up' else None

    def request(self,port,token,argv,request_id='request'):
        value={'token':token,'request':{'id':request_id,'argv':argv,'proto':1}}
        with socket.create_connection(('127.0.0.1',port),3) as connection:
            connection.settimeout(5);connection.sendall(json.dumps(value).encode()+b'\n')
            data=b''
            while b'\n' not in data:
                chunk=connection.recv(65536)
                assert chunk,'unexpected EOF';data+=chunk
            return json.loads(data.split(b'\n')[0])

    def close(self):
        reclaim(self.root);reap()
        # Remove only cache directories hashed from this fixture's unique HOME.
        for home in (self.local,self.remote):
            digest=hashlib.sha256(str(home).encode()).hexdigest()[:16]
            node=Path('/tmp/camc-%d/tunnels'%os.getuid())/digest
            shutil.rmtree(str(node),ignore_errors=True)
        assert not private_processes(self.root)


def service(f):
    children=[subprocess.Popen([BINARY,'tunnel','serve','--ensure'],env=f.env,cwd=f.root,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(3)]
    outputs=[child.communicate(timeout=20) for child in children]
    assert all(child.returncode==0 for child in children),outputs
    ports=[int(out.split()[1]) for out,err in outputs]
    assert len(set(ports))==1,outputs
    port=ports[0]
    card=json.loads((f.local/'.cam/tunnel/serve.json').read_text());pid=card['pid']
    token=(f.local/'.cam/tunnel/token').read_text().strip()
    assert (f.local/'.cam/tunnel/token').stat().st_mode&0o777==0o600
    assert int(f.checked('tunnel','serve','--ensure').stdout.split()[1])==port
    assert json.loads((f.local/'.cam/tunnel/serve.json').read_text())['pid']==pid
    # A PID with the wrong recorded birth cannot authorize reuse or a second
    # daemon, even when it currently points at a real same-user tunnel server.
    forged=dict(card);forged['identity']=dict(card['identity']);forged['identity']['start_ticks']+=1
    digest=hashlib.sha256(str(f.local).encode()).hexdigest()[:16]
    node=Path('/tmp/camc-%d/tunnels'%os.getuid())/digest/'serve.json'
    for path in (node,f.local/'.cam/tunnel/serve.json'):path.write_text(json.dumps(forged))
    result=f.run('tunnel','serve','--ensure')
    assert result.returncode==1 and live(pid),result
    for path in (node,f.local/'.cam/tunnel/serve.json'):path.write_text(json.dumps(card))
    assert f.request(port,'wrong',['list'])['error']=='unauthorized'
    first=f.request(port,token,['list','--json'])
    assert first['ok'] and json.loads(first['text'])==[],first
    assert f.request(port,token,['list','--json'])==first
    assert 'reused' in f.request(port,token,['list'],'request')['error']
    assert 'unsupported verb' in f.request(port,token,['run'],'bad-verb')['error']
    assert 'prefix' in f.request(port,token,['capture','other:agent'],'bad-prefix')['error']
    # Both routing surfaces are configured, but the endpoint command is local.
    (f.local/'.cam/camb/outbox').mkdir(parents=True)
    response=f.request(port,token,['status','missing'],'local-only')
    assert not response['ok'] and 'bridge unavailable' not in response['error'] and 'CAM Server' not in response['error'],response
    audit=(f.local/'.cam/logs/tunnel-serve-audit.jsonl').read_text()
    assert token not in audit and 'wrong' not in audit
    os.kill(pid,signal.SIGTERM);until(lambda:not live(pid))
    assert not (f.local/'.cam/tunnel/serve.json').exists()


def forward(f):
    f.checked('tunnel','up','peer');card=until(f.ready)
    original=card['pid'];assert card['ssh_pid'] and card['identity']['start_ticks']
    f.checked('tunnel','up','--all');assert f.card()['pid']==original
    status=json.loads(f.checked('tunnel','status','--json').stdout)[0]
    assert status['state']=='up' and status['keeper']=='running',status
    agents=json.loads(f.checked('tunnel','agents','peer','--json').stdout)
    assert agents['ok'] and 'no agents' in agents['text'].lower(),agents
    result=f.run('status','peer:missing')
    assert result.returncode==1 and 'bridge unavailable' not in result.stderr,result
    trace=[json.loads(line) for line in (f.root/'trace').read_text().splitlines()]
    assert any('-N' in a and 'ControlPersist=no' in a and 'BatchMode=yes' in a for a in trace)
    assert all('python3 ' not in a[-1] for a in trace)
    f.checked('tunnel','down','peer');until(lambda:not live(card['pid']) and not live(card['ssh_pid']))
    assert f.card()['state']=='stopped'
    # Down removes only the local forward; the reusable remote endpoint stays.
    remote=json.loads((f.remote/'.cam/tunnel/serve.json').read_text());assert live(remote['pid'])


def renamed(f):
    destination=f.remote/'bin/renamed-agent-manager'
    os.link(BINARY,destination)
    f.machine['camc_path']=str(destination);f.save_machine()
    forward(f)
    card=json.loads((f.remote/'.cam/tunnel/serve.json').read_text())
    assert card['native_executable']==str(destination),card
    # A normal controller must reuse an endpoint booted from a renamed binary.
    assert int(f.checked('tunnel','serve','--ensure',home=f.remote).stdout.split()[1])==card['port']
    assert json.loads((f.remote/'.cam/tunnel/serve.json').read_text())['pid']==card['pid']


def sync(f):
    destination=f.remote/'.cam/camc';f.machine['camc_path']=str(destination);f.save_machine()
    destination.unlink()
    configs=f.local/'.cam/configs';configs.mkdir();(configs/'claude.toml').write_text('[adapter]\ncursor_flag_support = false\n')
    f.checked('tunnel','up','peer');until(f.ready,timeout=35)
    assert destination.exists() and destination.stat().st_mode&0o777==0o755
    assert hashlib.sha256(destination.read_bytes()).digest()==hashlib.sha256(Path(BINARY).read_bytes()).digest()
    assert (f.remote/'.cam/configs/claude.toml').read_bytes()==(configs/'claude.toml').read_bytes()
    assert (f.remote/'.cam/configs/claude.toml').stat().st_mode&0o777==0o600
    assert not list(f.remote.rglob('*.camc-*'))
    assert json.loads(f.checked('tunnel','agents','peer','--json').stdout)['ok']
    f.checked('tunnel','down','--all')


def reconnect(f):
    (f.root/'mode.json').write_text(json.dumps({'fail_forward':True}))
    f.checked('tunnel','up','peer');card=until(f.ready,timeout=30)
    assert card['reconnects']>=1 and (f.root/'forward-failed').exists(),card
    # Kill only the fixture keeper, simulating an uncatchable crash. Native down
    # must verify and reclaim its forwarding child without touching the service.
    os.kill(card['pid'],signal.SIGKILL);until(lambda:not live(card['pid']))
    assert live(card['ssh_pid'])
    f.checked('tunnel','down','peer');until(lambda:not live(card['ssh_pid']))
    f.checked('tunnel','up','peer');second=until(f.ready)
    assert second['pid']!=card['pid']
    # Removing configuration terminates the keeper and its forward.
    (f.local/'.cam/machines.json').write_text('[]')
    until(lambda:not live(second['pid']) and not live(second['ssh_pid']),timeout=10)


def truncated(f):
    destination=f.remote/'.cam/camc';destination.unlink()
    original=b'#!/bin/sh\nexit 1\n';destination.write_bytes(original);destination.chmod(0o700)
    (f.root/'mode.json').write_text(json.dumps({'truncate_upload':True}))
    f.checked('tunnel','up','peer')
    until(lambda:'file sync failed' in (f.card().get('last_error') or ''),timeout=25)
    assert destination.read_bytes()==original
    assert not list(f.remote.rglob('*.camc-*'))
    f.checked('tunnel','down','peer')


def ownership(f):
    innocent=subprocess.Popen(['/bin/sleep','60'],env=f.env)
    try:
        (f.local/'.cam/pids').mkdir()
        (f.local/'.cam/pids/tunnel-peer.pid').write_text(json.dumps({'pid':innocent.pid}))
        f.checked('tunnel','down','peer');assert innocent.poll() is None
        (f.local/'.cam/tunnel').mkdir()
        (f.local/'.cam/tunnel/serve.json').write_text(json.dumps({'pid':innocent.pid,'port':12345}))
        f.checked('tunnel','serve','--ensure');assert innocent.poll() is None
        # Wrong architecture stops bootstrap and leaves the remote file intact.
        destination=f.remote/'.cam/camc';destination.unlink();destination.write_text('preserve this file');destination.chmod(0o700)
        f.machine['camc_path']=str(destination);f.save_machine()
        (f.root/'mode.json').write_text(json.dumps({'arch':'different-architecture'}))
        f.checked('tunnel','up','peer')
        until(lambda:'matching native' in (f.card().get('last_error') or ''),timeout=15)
        assert destination.read_text()=='preserve this file'
        f.checked('tunnel','down','peer');assert innocent.poll() is None
    finally:
        innocent.terminate();innocent.wait()


assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
with tempfile.TemporaryDirectory(prefix='cam-tunnel-cli-') as root:
    fixture=Fixture(Path(root))
    try:
        globals()[MODE](fixture)
    except BaseException:
        print('LOGS: '+repr(fixture.logs()),file=sys.stderr)
        print('CARD: '+repr(fixture.card()),file=sys.stderr)
        print('SSH TRACE: '+(fixture.root/'trace').read_text()[-6000:],file=sys.stderr)
        raise
    finally:
        fixture.close()
print('PASS '+MODE)
