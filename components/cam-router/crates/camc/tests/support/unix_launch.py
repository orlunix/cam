"""Real CLI/tmux/exec byte round trips in private, reclaimed fixtures."""
import ctypes,json,os,subprocess,sys,tempfile,time
from pathlib import Path
support=Path(__file__).resolve().parent
sys.path.insert(0,str(support));import manual_launcher as fixture
binary=os.fsencode(sys.argv[1]);out=Path(sys.argv[2]);rows=[]
mode=sys.argv[3] if len(sys.argv)>3 else 'local'
launcher=b'/bin/sh -c' if mode=='custom' else b'none'
assert ctypes.CDLL(None).prctl(36,1,0,0,0)==0
with tempfile.TemporaryDirectory(prefix='camc-byte-launch-') as temporary:
 root=Path(temporary)
 try:
  cases=sys.argv[4].split(',') if len(sys.argv)>4 else ['env','argv','path','tool-dir','combined','cwd-default','home','name','tag','prompt','prompt-long','launcher','tool','tool-path','tool-absolute']
  for label in cases:
   home=root/(label+('\udcff' if label=='home' else ''));home.mkdir();base=os.fsencode(home)
   tool_dir=base+b'/bin'+(b'-\xff' if label in ['tool-dir','combined'] else b'');os.mkdir(tool_dir)
   work=base+b'/workspace'+(b'-\xff' if label in ['path','combined','cwd-default'] else b'');os.mkdir(work)
   tool=tool_dir+b'/raw-tool'+(b'-\xff' if label in ['tool','tool-path','tool-absolute'] else b'')
   body='#!'+sys.executable+'\n'+'import json,os,sys,termios\nfrom pathlib import Path\nif "--version" in sys.argv:\n print("raw-tool 1.0");sys.exit(0)\nhome=Path(os.environ["HOME"])\nwith (home/"starts.jsonl").open("a") as log:\n log.write(json.dumps({"pid":os.getpid(),"argv":[os.fsencode(x).hex() for x in sys.argv[1:]],"value":os.fsencode(os.environ.get("BYTE_VALUE","")).hex(),"cwd":os.getcwdb().hex()})+"\\n")\nif sys.stdin.isatty():\n attrs=termios.tcgetattr(0);attrs[3]&=~(termios.ICANON|termios.ECHO);termios.tcsetattr(0,termios.TCSANOW,attrs)\nprint("READY",flush=True)\nfor line in sys.stdin.buffer:\n with (home/"input.bin").open("ab") as stream:stream.write(line)\n'
   with open(tool,'wb') as stream:stream.write(body.encode())
   os.chmod(tool,0o700)
   env={b'HOME':base,b'PATH':os.fsencode(str(Path(sys.executable).parent)+':/bin:/usr/bin'),b'SHELL':b'/bin/sh',b'LANG':b'C',b'TERM':b'xterm-256color'}
   if label=='tool-path':env[b'PATH']=tool_dir+b':'+env[b'PATH']
   value=b"literal'\xff\n$(touch "+base+b'/pwned)'
   flags=[]
   selected_launcher=launcher
   if label=='launcher':
    selected_launcher=tool_dir+b'/launch-\xff'
    with open(selected_launcher,'wb') as stream:stream.write(b'#!/bin/sh\nfor last do :; done\nexec /bin/sh -c "$last"\n')
    os.chmod(selected_launcher,0o700)
   if label=='tag':flags += [b'--tag',b'tag-\xff']
   if label in ['env','combined']:flags += [b'--tool-env',b'BYTE_VALUE='+value]
   marker=base+b'/pwned'
   expected_args=[b'with space \xff',b'literal\xff',b'$(touch '+marker+b')'] if label in ['argv','combined'] else []
   if expected_args: flags += [b'--tool-args',b'"with space \xff" \'literal\xff\' \'$(touch '+marker+b')\'']
   prompt=b'prompt-\xff' if label=='prompt' else ((b'x'*8191+'😀'.encode()+b'\xff'+b'y'*8190+'汉'.encode()+b'\xfe\n$(touch '+marker+b')') if label=='prompt-long' else b'')
   if prompt:flags += [prompt]
   name=b'name-\xff' if label=='name' else label.encode()
   requested_tool=tool if label=='tool-absolute' else os.path.basename(tool)
   command=[binary,b'run',b'--tool',requested_tool,b'--no-default-api',b'--tool-launcher',selected_launcher]
   if label!='tool-path':command += [b'--tool-dir',tool_dir]
   if label!='cwd-default':command += [b'--path',work,b'--name',name]
   if selected_launcher!=b'none':flags += [b'--tool-env',b'HOME='+base]
   command+=flags
   cwd=work if label=='cwd-default' else base
   def run(args):
    r=subprocess.run(args,env=env,cwd=cwd,capture_output=True,timeout=30)
    assert r.returncode==0,(label,args[:3],r.returncode,r.stdout[-1000:],r.stderr[-1000:]);return r
   launched=run(command)
   if label=='name':assert name in launched.stdout
   registry=home/'.cam/agents.json'
   def record():return json.loads(registry.read_bytes())[0]
   def ready(count):
    deadline=time.monotonic()+25;starts=home/'starts.jsonl'
    while time.monotonic()<deadline:
     rec=record();data=[json.loads(l) for l in starts.read_bytes().splitlines()] if starts.exists() else []
     if len(data)>=count and rec.get('phase')=='started':return rec,data[-1]
     if rec.get('status')=='dead':raise AssertionError((label,'tool exited',rec.get('exit_reason')))
     time.sleep(.05)
    logdir=home/'.cam/logs';logs=[p.read_bytes()[-2000:] for p in logdir.glob('*') if p.is_file()] if logdir.exists() else []
    raise AssertionError((label,'not started',record(),logs))
   first,seen=ready(1);agent=first['id'].encode()
   reference=name if label=='name' else agent
   if label=='name':
    assert b'READY' in run([binary,b'capture',reference,b'--lines',b'60']).stdout
    env[b'CAM_SERVER_SOCKET']=base+b'/absent-server.sock'
    try:assert b'READY' in run([binary,b'capture',reference,b'--lines',b'60']).stdout
    finally:del env[b'CAM_SERVER_SOCKET']
    assert b'READY' in run([binary,b'logs',reference,b'--tail',b'60']).stdout
    run([binary,b'send',reference,b'--text',b'RAW_ALIAS_INPUT'])
    run([binary,b'key',reference,b'--key',b'Enter'])
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
     received=(home/'input.bin').read_bytes() if (home/'input.bin').exists() else b''
     if received==b'RAW_ALIAS_INPUT\n\n':break
     time.sleep(.05)
    assert received==b'RAW_ALIAS_INPUT\n\n',(label,'alias input',received)
   expected=dict(argv=[a.hex() for a in expected_args],value=value.hex() if label in ['env','combined'] else '',cwd=work.hex())
   for k,v in expected.items():assert seen[k]==v,(label,k,seen,expected)
   assert os.fsencode(first['context_path'])==work
   if label!='tool-path':assert os.fsencode(first['runtime']['custom_launch']['tool_dir'])==tool_dir
   assert os.fsencode(first['task'].get('requested_tool',first['task']['tool']))==requested_tool
   expected_name=os.path.basename(work) if label=='cwd-default' else name
   expected_tags=[b'tag-\xff'] if label=='tag' else []
   assert os.fsencode(first['task']['name'])==expected_name
   assert [os.fsencode(t) for t in first['task']['tags']]==expected_tags
   assert os.fsencode(first['task']['prompt'])==prompt
   listed=json.loads(run([binary,b'--json',b'list']).stdout)[0]
   assert listed['task']['name']==first['task']['name'] and listed['task']['tags']==first['task']['tags']
   if prompt:
    # Both reference and native tmux literal input ignore invalid UTF-8.
    # Metadata above retains those bytes; valid Unicode must remain complete.
    delivered=prompt.decode('utf-8','ignore').encode()
    wanted=(b'\x1b[200~'+delivered+b'\x1b[201~' if b'\n' in prompt else delivered)+b'\n'
    deadline=time.monotonic()+10;received=b''
    while time.monotonic()<deadline:
     path=home/'input.bin';received=path.read_bytes() if path.exists() else b''
     if len(received)>=len(wanted):break
     time.sleep(.05)
    assert received==wanted,(label,'prompt bytes',received[:80].hex(),wanted[:80].hex(),len(received),len(wanted))
   reboot=[binary,b'reboot',reference]+([b'--tool-env',b'BYTE_VALUE='+value] if label in ['env','combined'] else [])
   if selected_launcher!=b'none':reboot += [b'--tool-launcher',selected_launcher,b'--tool-env',b'HOME='+base]
   run(reboot)
   second,seen=ready(2);assert second['id']==first['id'] and second['launch_id']!=first['launch_id']
   for k,v in expected.items():assert seen[k]==v,(label,'reboot',k,seen,expected)
   assert os.fsencode(second['task']['name'])==expected_name
   assert [os.fsencode(t) for t in second['task']['tags']]==expected_tags
   assert os.fsencode(second['task'].get('requested_tool',second['task']['tool']))==requested_tool
   if label=='name':
    run([binary,b'stop',reference]);assert record()['status']=='dead' and record()['state']=='stopped'
   run([binary,b'kill',reference]);assert record()['status']=='dead'
   assert not os.path.exists(marker)
   rows.append(dict(case=label,result='passed',reboot=True));out.write_text(json.dumps(rows,indent=2)+'\n');print('PASS '+label,flush=True)
 finally:
  fixture.reclaim(root);fixture.until(lambda:(fixture.reap() or not fixture.private_processes(root)),6)
print('PASS byte launch/reboot cases '+str(len(rows)),flush=True)
