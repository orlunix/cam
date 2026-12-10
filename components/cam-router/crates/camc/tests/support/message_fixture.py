"""Private CLI/tmux/Unix-server fixtures. No live tool, LSF, or remote node."""
import json
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import uuid

import management


def invoke(s, fixture, *args, sender=None, server=None, input=None):
    env=s.env()
    if sender:
        record=s.record(sender)
        pane=s.tmux(sender,'display-message','-p','-t',record['tmux_session']+':0.0','#{pane_id}').stdout.decode().strip()
        env.update(TMUX=record['tmux_socket']+',0,0',TMUX_PANE=pane)
    if server:env.update(CAM_SERVER_SOCKET=str(server.path),CAM_SERVER_TIMEOUT='1')
    result=subprocess.run([fixture.BINARY,*args],env=env,input=input,capture_output=True,timeout=35)
    fixture.reap()
    return result


def checked(s,fixture,*args,**kwargs):
    result=invoke(s,fixture,*args,**kwargs)
    assert result.returncode==0,(args,result.returncode,result.stdout,result.stderr)
    return result


def records(s):
    path=s.home/'.cam/messages.jsonl'
    return [json.loads(row) for row in path.read_text().splitlines() if row.startswith('{')] if path.exists() else []


def ledger(root,fixture):
    Session=management.session_type(fixture)
    with Session(root/'ledger') as s:
        path=s.home/'.cam/messages.jsonl'
        rows=[
            {'msg_id':'first','status':'sent','to':'target','text':'question','ts':'2026-01-01T00:00:00Z'},
            {'msg_id':'second','status':'sent','to':'other','text':'second','ts':'2026-01-02T00:00:00Z'},
            {'msg_id':'first','record':'turn','seq':1,'from_id':'sender','from_name':'Sender','to_id':'target','to_name':'Target','text':'问题 🦀\nsecond line','ts':'2026-01-01T00:00:00Z'},
            {'msg_id':'first','record':'delivery','seq':1,'mailbox_id':'agent:target','ts':'2026-01-01T00:00:00Z'},
            {'msg_id':'first','record':'turn','seq':2,'from_id':'target','from_name':'Target','to_id':'sender','to_name':'Sender','text':'reply','ts':'2026-01-03T00:00:00Z'},
            {'msg_id':'first','record':'delivery','seq':2,'mailbox_id':'agent:sender','ts':'2026-01-03T00:00:00Z'},
            {'msg_id':'first','status':'replied','reply':'reply','to':'sender','ts':'2026-01-03T00:00:00Z'},
        ]
        original=''.join(json.dumps(row,ensure_ascii=False)+'\n' for row in rows).encode()
        source='import sys;sys.path.insert(0,sys.argv.pop(1));from camc_pkg.cli import main;main()'
        for args,structured in [
            (('msg','show','first'),True),
            (('msg','list'),False),
            (('msg','list','--to','target'),False),
            (('msg','read','first','--json'),True),
            (('msg','read','--for','target','--json'),True),
            (('msg','read','--for','sender','--next','--json'),True),
            (('msg','read','--for','target'),False),
            (('msg','wait','first'),False),
        ]:
            path.write_bytes(original)
            expected=subprocess.run([sys.executable,'-B','-c',source,fixture.SOURCE,*args],env=s.env(),capture_output=True,timeout=20)
            actual=invoke(s,fixture,*args)
            assert actual.returncode==expected.returncode==0,(args,actual.stdout,actual.stderr,expected.stdout,expected.stderr)
            if structured:
                parse=lambda output:[json.loads(row) for row in output.splitlines()]
                assert parse(actual.stdout)==parse(expected.stdout),(args,actual.stdout,expected.stdout)
            else:assert actual.stdout==expected.stdout,(args,actual.stdout,expected.stdout)
            assert path.read_bytes()==original
        checked(s,fixture,'msg','read','--for','target','--next','--mark','--json')
        assert json.loads(checked(s,fixture,'msg','read','--for','target','--json').stdout)==[]
        assert json.loads(checked(s,fixture,'msg','read','--for','target','--all','--json').stdout)[0]['read'] is True
        checked(s,fixture,'msg','read','first','--for','sender','--mark')
        assert json.loads(checked(s,fixture,'msg','read','--for','sender','--json').stdout)==[]
        # Text abbreviations are usable, collision-aware references. JSON
        # retains full IDs and an ambiguous mutation must not touch the ledger.
        ids=['a1b2c3d4111122223333444455556666','a1b2c3d4222233334444555566667777']
        with path.open('a') as stream:
            for mid in ids:
                for row in [
                    {'msg_id':mid,'status':'sent','to':'target'},
                    {'msg_id':mid,'record':'turn','seq':1,'text':'short ref'},
                    {'msg_id':mid,'status':'replied','reply':'saved reply'},
                ]:stream.write(json.dumps(row)+'\n')
        before=path.read_bytes()
        for operation in ['show','read','wait','reply']:
            args=['msg',operation,ids[0][:8]]+(['-t','must not run'] if operation=='reply' else [])
            failed=invoke(s,fixture,*args)
            assert failed.returncode!=0 and b'ambiguous message ID' in failed.stderr
            assert path.read_bytes()==before
        assert ids[0][:12].encode() in checked(s,fixture,'msg','list').stdout
        assert json.loads(checked(s,fixture,'msg','read',ids[0][:12],'--json').stdout)[0]['msg_id']==ids[0]
        assert checked(s,fixture,'msg','wait',ids[0][:12]).stdout==b'saved reply\n'
        assert json.loads(checked(s,fixture,'msg','show',ids[1][:12]).stdout.splitlines()[0])['msg_id']==ids[1]


def delivery(root,fixture):
    fixture.site('self');Session=management.session_type(fixture)
    with Session(root/'delivery') as s:
        sender=management.start(s);management.ready(s,sender,fixture)
        target=management.start(s);management.ready(s,target,fixture)
        body='MESSAGE_LITERAL_你好 🦀\n$(touch SHOULD_NOT_EXIST)'
        result=checked(s,fixture,'msg','send',target,'-t',body,'--no-wait','--expect-reply',sender=sender)
        mid=next(row.split('=',1)[1] for row in result.stdout.decode().splitlines() if row.startswith('MSG_ID='))
        assert len(mid)==8 and b'EXPECT_REPLY=yes' in result.stdout
        thread=[r for r in records(s) if r.get('msg_id','').startswith(mid)]
        full=thread[0]['msg_id']
        assert len(full)==32
        assert [r.get('status') or r.get('record') for r in thread]==['sent','turn','delivery','delivered']
        assert thread[1]['from_id']==sender and thread[1]['to_id']==target and thread[1]['text']==body
        fixture.until(lambda:'MESSAGE_LITERAL_' in (s.home/'commands').read_text())
        commands=(s.home/'commands').read_text()
        assert commands.count('MESSAGE_LITERAL_')==1
        assert '[camc msg#'+mid+']' in commands
        assert 'camc msg reply '+mid+' -t' in commands
        assert full not in commands
        assert not (s.home/'SHOULD_NOT_EXIST').exists()
        assert json.loads(checked(s,fixture,'msg','read','--for',target,'--json').stdout)[0]['msg_id']==full
        checked(s,fixture,'msg','reply',mid,'-t','reply literal',sender=target)
        assert checked(s,fixture,'msg','wait',mid).stdout==b'reply literal\n'
        checked(s,fixture,'msg','reply',mid,'-t','follow up',sender=sender)
        turns=json.loads(checked(s,fixture,'msg','read',mid,'--json').stdout)
        assert [r['seq'] for r in turns]==[1,2,3]
        assert [r['to_id'] for r in turns]==[target,sender,target]
        assert checked(s,fixture,'msg','wait',mid).stdout==b'reply literal\n'
        assert (s.home/'.cam/messages.jsonl').stat().st_mode&0o777==0o600
        # An explicit Enter error is reported and recorded. Manual recovery
        # submits only a key; re-running the send would duplicate the body.
        (s.home/'fail-dispatch').write_text('enter')
        failed=invoke(s,fixture,'msg','send',target,'-t','ENTER_RECOVERY_UNIQUE','--no-wait',sender=sender)
        assert failed.returncode!=0
        assert records(s)[-1]['status']=='deliver_failed'
        checked(s,fixture,'key',target,'-k','Enter')
        fixture.until(lambda:'ENTER_RECOVERY_UNIQUE' in (s.home/'commands').read_text())
        assert (s.home/'commands').read_text().count('ENTER_RECOVERY_UNIQUE')==1


class Server:
    def __init__(self,root,mode='ok'):
        self.path=root/'ipc.sock';self.mode=mode;self.requests=[];self.frames=[];self.messages={};self.errors=[];self.stopped=False
        self.socket=socket.socket(socket.AF_UNIX);self.socket.bind(str(self.path));self.socket.listen();self.socket.settimeout(.1)
        self.thread=threading.Thread(target=self.serve,daemon=True);self.thread.start()
    def serve(self):
        while not self.stopped:
            try:connection,_=self.socket.accept()
            except socket.timeout:continue
            except OSError:break
            try:
                with connection:
                    connection.settimeout(3)
                    stream=connection.makefile('rwb',buffering=0)
                    def read():
                        row=stream.readline()
                        return json.loads(row) if row else None
                    def write(value):stream.write(json.dumps(value).encode()+b'\n')
                    assert read()=={'type':'hello','role':'camc','version':1}
                    write({'type':'hello','version':1,'node_id':'local'})
                    query=read()
                    if query is None:
                        stream.close()
                        continue
                    self.frames.append(query)
                    if query['type']=='resolve':
                        write({'type':'resolved','node_id':'remote','agent_id':'abc12345'})
                        query=read();self.frames.append(query)
                    if query['type']=='publish':
                        message=query['message'];self.requests.append(message)
                        self.messages[message['message_id']]=message
                        self.messages[message.get('thread_id',message['message_id'])]=message
                        write({'type':'accepted','message_id':message['message_id']})
                        assert read() is None
                        stream.close()
                        continue
                    if query['type']=='wait':
                        saved=self.messages[query['message_id']]
                        query={'message_id':query['message_id'],'target':saved['target']}
                    else:
                        self.requests.append(query)
                        self.messages[query['message_id']]=query
                        self.messages[query.get('thread_id',query['message_id'])]=query
                    if self.mode=='disconnect':
                        stream.close()
                        continue
                    result={'version':1,'type':'message','message_id':uuid.uuid4().hex,'reply_to':query['message_id'],'source':query['target'],'target':{'node_id':'local','receiver_id':'operation.results'},'operation':'operation.result','expires_at':'2099-01-01T00:00:00Z','payload':{'status':'ok','stdout':'REMOTE_STDOUT\n','stderr':'REMOTE_STDERR\n','exit_code':0}}
                    if self.mode=='correlation':result['reply_to']='unrelated'
                    if self.mode=='metadata':result['payload']['stdout']='MSG_ID='+query['message_id']+'\nSTATUS=sent\n'
                    if self.mode=='unknown':result['payload'].update(status='unknown',exit_code=75)
                    if self.mode=='exit':result['payload']['exit_code']=23
                    write(result)
                    assert read() is None,'unexpected retry frame'
                    stream.close()
            except Exception as error:self.errors.append(error)
    def close(self):
        self.stopped=True;self.socket.close();self.thread.join(timeout=4)
        assert not self.thread.is_alive() and not self.errors,self.errors
        self.path.unlink(missing_ok=True)
    def __enter__(self):return self
    def __exit__(self,*_):self.close()


def routing(root,fixture):
    Session=management.session_type(fixture)
    with Session(root/'routing') as s,Server(s.home) as server:
        registry=s.home/'.cam/agents.json'
        registry.write_text(json.dumps([
            {'id':'foreign01','name':'same','hostname':'foreign'},
            {'id':'local001','name':'same','hostname':socket.gethostname()},
            {'id':'local002','name':'second','hostname':socket.gethostname()},
        ]))
        original=registry.read_bytes()
        checked(s,fixture,'status','same',server=server)
        assert not server.requests and registry.read_bytes()==original
        ambiguous=invoke(s,fixture,'status','local00',server=server)
        assert ambiguous.returncode==2 and b'ambiguous local' in ambiguous.stderr and not server.requests
        for args,operation in [
            (('capture','remote:same'),'agent.capture'),
            (('status','remote:local001'),'agent.status'),
            (('send','remote:same','--text','literal $HOME'),'agent.send'),
            (('key','remote:same','-k','Enter'),'agent.key'),
            (('stop','remote:same'),'agent.stop'),
            (('kill','remote:same'),'agent.kill'),
            (('rm','remote:same'),'agent.remove'),
            (('reboot','remote:same'),'agent.reboot'),
            (('msg','send','remote:same','-t','message literal','--no-wait'),'message.send'),
        ]:
            result=checked(s,fixture,*args,server=server)
            assert result.stdout==b'REMOTE_STDOUT\n' and result.stderr==b'REMOTE_STDERR\n'
            assert server.requests[-1]['operation']==operation and server.requests[-1]['target']=={'node_id':'remote','agent_id':'abc12345'}
        for extra,launcher in [((),None),(('--tool-launcher','auto'),'auto'),(('--tool-launcher','qsub -Is'),'qsub -Is')]:
            checked(s,fixture,'run','--node','remote','--tool','claude','--path',str(s.home/'relative'),*extra,server=server)
            args=server.requests[-1]['payload']['args']
            assert args['tool_launcher']==launcher and args['path']==str(s.home/'relative')
            assert len(server.requests[-1]['target']['agent_id'])==8
        text='FROM_FILE\n你好 🦀';path=s.home/'body.txt';path.write_text(text)
        raw_path=os.fsencode(s.home)+b'/body-\xff.txt'
        with open(raw_path,'wb') as out:out.write(text.encode())
        for extra,stdin in [(('--file',str(path)),None),(('--file',raw_path),None),(('--stdin',),text.encode())]:
            checked(s,fixture,'send','remote:same',*extra,server=server,input=stdin)
            args=server.requests[-1]['payload']['args']
            assert args['text']==text and args['file'] is None and args['stdin'] is False
        checked(s,fixture,'send','remote:same','--stdin',server=server,input=b'CR\r\nLF\r')
        assert server.requests[-1]['payload']['args']['text']=='CR\r\nLF\r'
        before_requests=len(server.requests)
        rejected=invoke(s,fixture,'send','remote:same','--text',b'unsupported-\xff',server=server)
        assert rejected.returncode==2 and len(server.requests)==before_requests
        unsupported=invoke(s,fixture,'list','--all',server=server)
        assert unsupported.returncode==2 and b'remote list is not supported' in unsupported.stderr
        assert registry.read_bytes()==original
        server.mode='metadata'
        result=checked(s,fixture,'msg','send','remote:same','-t','short metadata','--no-wait',server=server)
        full=server.requests[-1]['message_id']
        assert len(full)==32 and result.stdout==('MSG_ID='+full[:8]+'\nSTATUS=sent\n').encode()


def errors(root,fixture):
    Session=management.session_type(fixture)
    with Session(root/'errors') as s:
        for mode,code in [('disconnect',2),('correlation',2),('unknown',75),('exit',23)]:
            with Server(s.home,mode) as server:
                result=invoke(s,fixture,'capture','remote:same',server=server)
                assert result.returncode==code,(mode,result.returncode,result.stdout,result.stderr)
                assert len(server.requests)==1 and len(server.frames)==2
                if code==2:assert b'no legacy retry' in result.stderr and b'message_id=' in result.stderr
        result=invoke(s,fixture,'run','--node','remote','--tool','claude')
        assert result.returncode==2 and b'local CAM Server endpoint' in result.stderr


def server_thread(root,fixture):
    Session=management.session_type(fixture)
    with Session(root/'thread') as s,Server(s.home) as server:
        checked(s,fixture,'msg','send','remote:same','-t','first question','--no-wait',server=server)
        original=server.requests[-1];mid=original['message_id']
        path=s.home/'.cam/server/messages'/hashlib.sha256(b'local').hexdigest()/(mid+'.json')
        assert path.stat().st_mode&0o777==0o600
        assert checked(s,fixture,'msg','wait',mid[:8],'--timeout','5',server=server).stdout==b'REMOTE_STDOUT\n'
        assert len(server.requests)==1 and server.frames[-1]['type']=='wait'
        for number in (2,3):
            previous=server.requests[-1]['message_id']
            result=checked(s,fixture,'msg','reply',mid[:8],'-t','follow-up '+str(number),server=server)
            values=dict(row.split('=',1) for row in result.stdout.decode().splitlines())
            assert values['THREAD_ID']==mid[:8] and values['REPLIED_TO']==previous[:8]
            message=server.requests[-1]
            assert message['operation']=='message.send' and message['thread_id']==mid
            assert message['payload']['args']['no_wait'] is True
        turns=json.loads(checked(s,fixture,'msg','read',mid,'--json').stdout)
        assert [row['seq'] for row in turns]==[1,2,3]
        before=len(server.requests)
        for broken in ({},{'direction':'outgoing','message':{**original,'thread_id':None}}):
            path.write_text(json.dumps(broken));path.chmod(0o600)
            invalid=invoke(s,fixture,'msg','reply',mid,'-t','must reject',server=server)
            assert invalid.returncode==2 and b'panicked' not in invalid.stderr
            assert len(server.requests)==before


def run(root,mode,fixture):
    {'message-ledger':ledger,'message-delivery':delivery,'message-routing':routing,'message-errors':errors,'message-server-thread':server_thread}[mode](root,fixture)
