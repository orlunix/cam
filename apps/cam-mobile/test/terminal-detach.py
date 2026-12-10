"""Real JSch + MobileTerminalManager close events over disposable SSH/tmux.

Requires paramiko, javac/java, tmux and --json-jar (org.json, JVM test only).
No installed app, real SSH configuration or existing tmux session is changed.
"""
import argparse
import json
import os
from pathlib import Path
import pty
import re
import socket
import subprocess
import tempfile
import threading
import time
import uuid

import paramiko


ROOT = Path(__file__).resolve().parents[3]
STUBS = {
    'com/cam/app/MobileWebSocket.java': '''package com.cam.app;
public class MobileWebSocket {
 public static class Connection {
  public final java.util.List<String> events=new java.util.ArrayList<>();
  public void sendText(String s){System.out.println("CAM_STATUS " + s);}
  public void sendBinary(byte[] b,int offset,int count){events.add(new String(b,offset,count,java.nio.charset.StandardCharsets.UTF_8));}
  public void close(){}
 }
}''',
    'com/cam/app/MobileEmbeddedHub.java': '''package com.cam.app;
import org.json.JSONObject;
class MobileEmbeddedHub {
 static class AttachPlan { String command, error, detail; Object auth; boolean ok(){return false;} }
 AttachPlan resolveAttachPlan(String id,JSONObject hints){throw new UnsupportedOperationException();}
 org.json.JSONObject terminalCopyMode(String a,JSONObject hints,String action){return new JSONObject();}
 org.json.JSONObject terminalCopyModeOnSession(com.jcraft.jsch.Session s,String a,String action){return new JSONObject();}
}''',
    'com/cam/app/MobileSshPool.java': '''package com.cam.app;
class MobileSshPool { static final int CONNECT_MS=5000;
 static String poolKey(Object x){return "";} static Object lockFor(String x){return new Object();} }''',
    'com/cam/app/MobileSshExec.java': '''package com.cam.app;
class MobileSshExec { static com.jcraft.jsch.Session openSession(Object x,boolean y){throw new UnsupportedOperationException();} }''',
    'com/cam/app/MobileSshAuth.java': '''package com.cam.app;
class MobileSshAuth { static void disconnectFully(com.jcraft.jsch.Session s){s.disconnect();} }''',
    'com/cam/app/MobileHubLog.java': '''package com.cam.app;
class MobileHubLog { static void ssh(String s){} static String endpoint(Object x){return "fixture";} }''',
    'TestTerminalDetach.java': '''import com.cam.app.MobileTerminalManager;
import com.jcraft.jsch.*;
import java.lang.reflect.*;
import java.util.Map;
public class TestTerminalDetach {
 public static void main(String[] args) throws Exception {
  Session session=new JSch().getSession("fixture","127.0.0.1",Integer.parseInt(args[0]));
  session.setPassword(args[1]); session.setConfig("StrictHostKeyChecking","no"); session.connect(5000);
  ChannelExec channel=(ChannelExec)session.openChannel("exec");
  channel.setCommand(args[2]); channel.setPty(true);
  java.io.InputStream output=channel.getInputStream();channel.connect(5000);
  MobileTerminalManager manager=new MobileTerminalManager(null);
  Class<?> entryClass=Class.forName("com.cam.app.MobileTerminalManager$Entry");
  Constructor<?> ctor=entryClass.getDeclaredConstructor();ctor.setAccessible(true);Object entry=ctor.newInstance();
  for(String name:new String[]{"session","channel","sessionId","streamReady","stdout"}) {
   Field field=entryClass.getDeclaredField(name);field.setAccessible(true);
   field.set(entry,name.equals("session")?session:name.equals("channel")?channel:name.equals("sessionId")?"fixture":name.equals("stdout")?output:Boolean.TRUE);
  }
  Field client=entryClass.getDeclaredField("client");client.setAccessible(true);client.set(entry,new com.cam.app.MobileWebSocket.Connection());
  Field sessions=MobileTerminalManager.class.getDeclaredField("sessions");sessions.setAccessible(true);
  ((Map)sessions.get(manager)).put("fixture",entry);
  Method pump=MobileTerminalManager.class.getDeclaredMethod("pump",String.class,entryClass);pump.setAccessible(true);
  pump.invoke(manager,"fixture",entry);
  session.disconnect();
 }
}''',
}


OUTPUT_GATE_TEST = '''import com.cam.app.MobileTerminalManager;
import com.cam.app.MobileWebSocket;
import java.lang.reflect.*;
import java.util.*;
public class TestTerminalOutput {
 public static void main(String[] args) throws Exception {
  MobileTerminalManager manager=new MobileTerminalManager(null);
  Class<?> type=Class.forName("com.cam.app.MobileTerminalManager$Entry");
  Constructor<?> ctor=type.getDeclaredConstructor();ctor.setAccessible(true);
  Object entry=ctor.newInstance();
  MobileWebSocket.Connection client=new MobileWebSocket.Connection();
  List<String> events=client.events;
  Field conn=type.getDeclaredField("client");conn.setAccessible(true);conn.set(entry,client);
  Field sid=type.getDeclaredField("sessionId");sid.setAccessible(true);sid.set(entry,"fixture");
  Field sessions=MobileTerminalManager.class.getDeclaredField("sessions");sessions.setAccessible(true);
  ((Map)sessions.get(manager)).put("fixture",entry);
  Method emit=MobileTerminalManager.class.getDeclaredMethod("emitData",type,byte[].class,int.class);emit.setAccessible(true);
  Method ready=MobileTerminalManager.class.getDeclaredMethod("markStreamReady",type);ready.setAccessible(true);
  emit.invoke(manager,entry,"STATIC_SCREEN".getBytes("UTF-8"),13);emit.invoke(manager,entry,"_TAIL".getBytes("UTF-8"),5);
  if(!events.isEmpty())throw new AssertionError("output escaped before layout ready");
  ready.invoke(manager,entry);
  if(events.size()!=1||!events.get(0).contains("STATIC_SCREEN_TAIL"))
   throw new AssertionError("quiet initial screen discarded: "+events);
  emit.invoke(manager,entry,"LIVE_UPDATE".getBytes("UTF-8"),11);
  if(events.size()!=2||!events.get(1).contains("LIVE_UPDATE"))throw new AssertionError("live order");
  ready.invoke(manager,entry);
  if(events.size()!=2)throw new AssertionError("initial output replayed twice");
  for(int[] size:new int[][]{{30,3},{18,2},{108,13},{26,6}}) {
   manager.resize("fixture",size[0],size[1]);
   Field cols=type.getDeclaredField("cols"),rows=type.getDeclaredField("rows");
   cols.setAccessible(true);rows.setAccessible(true);
   if(cols.getInt(entry)!=size[0]||rows.getInt(entry)!=size[1])throw new AssertionError("grid clamped");
  }
  if(!manager.resize("fixture",0,0).optBoolean("ignored"))throw new AssertionError("invalid grid accepted");
  System.out.println("PASS: initial output held, complete static screen flushed, live ordering, no duplicate replay");
  System.out.println("PASS: narrow/short native grids match JS; invalid hidden grid ignored");
 }
}'''


class FixtureSSH(paramiko.ServerInterface):
    def __init__(self, password):
        self.password = password
        self.ready = threading.Event()
        self.command = None

    def check_auth_password(self, user, password):
        return paramiko.AUTH_SUCCESSFUL if user == 'fixture' and password == self.password else paramiko.AUTH_FAILED

    def get_allowed_auths(self, user):
        return 'password'

    def check_channel_request(self, kind, channel):
        return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_pty_request(self, *args):
        return True

    def check_channel_exec_request(self, channel, command):
        self.command = command.decode()
        self.ready.set()
        return True


def run_case(classes, classpath, hostkey, mode, work):
    sock = work / (mode + '.sock')
    tmux = ['/bin/tmux', '-S', str(sock)]
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(15)
    password = uuid.uuid4().hex
    failure = []

    def serve():
        transport = None
        client = None
        master = slave = None
        try:
            connection, unused = listener.accept()
            transport = paramiko.Transport(connection)
            transport.add_server_key(hostkey)
            server = FixtureSSH(password)
            transport.start_server(server=server)
            channel = transport.accept(10)
            assert channel is not None and server.ready.wait(5)
            assert server.command == mode
            master, slave = pty.openpty()
            client = subprocess.Popen(tmux + ['attach-session', '-t', 'fixture'],
                                      stdin=slave, stdout=slave, stderr=slave,
                                      env=dict(os.environ, TERM='xterm-256color'))
            deadline = time.monotonic() + 5
            while not subprocess.check_output(tmux + ['list-clients']).strip():
                assert client.poll() is None, 'fixture attach failed'
                assert time.monotonic() < deadline
                time.sleep(.025)
            channel.send(b'FIXTURE_ATTACHED\r\n')
            if mode == 'network-drop':
                # No remote exit status is sent: close the transport itself.
                transport.close()
            else:
                subprocess.check_call(tmux + ['detach-client', '-s', 'fixture'])
                assert client.wait(timeout=5) == 0
                if mode == 'delayed-detach':
                    channel.shutdown_write()
                    time.sleep(.1)
                channel.send_exit_status(17 if mode == 'remote-error' else 0)
                channel.close()
            # Detaching or dropping a viewer never kills the tool session.
            subprocess.check_call(tmux + ['has-session', '-t', 'fixture'])
        except BaseException as exc:
            failure.append(exc)
        finally:
            if transport:
                transport.close()
            if client and client.poll() is None:
                client.terminate()
                client.wait(timeout=5)
            for fd in (master, slave):
                if fd is not None:
                    os.close(fd)

    subprocess.check_call(tmux + ['-f', '/dev/null', 'new-session', '-d', '-s', 'fixture', '/bin/cat'],
                          env=dict(os.environ, TERM='xterm-256color'))
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        result = subprocess.run(['java', '-cp', classpath, 'TestTerminalDetach',
                                 str(listener.getsockname()[1]), password, mode],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True, timeout=25)
        thread.join(timeout=10)
        assert not thread.is_alive() and not failure, failure
        assert result.returncode == 0, result.stdout + result.stderr
        events = []
        for line in result.stdout.splitlines():
            if line.startswith('CAM_STATUS '):
                events.append(json.loads(line[len("CAM_STATUS "):]))
        assert len(events) == 1, result.stdout
        event = events[0]
        if mode in ('detach', 'delayed-detach'):
            assert event['code'] == 0 and not event.get('error'), event
        elif mode == 'remote-error':
            assert event['code'] == 17, event
        else:
            assert event['code'] is None and event.get('error'), event
        return dict(mode=mode, event=event, agent_session_survived=True)
    finally:
        listener.close()
        subprocess.run(tmux + ['kill-server'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json-jar', type=Path, required=True)
    parser.add_argument('--output-gate-only', action='store_true',
                        help='Test the real native first-screen buffer without SSH')
    args = parser.parse_args()
    jsch = ROOT / 'apps/cam-mobile/libs/jsch.jar'
    with tempfile.TemporaryDirectory(prefix='cam-mobile-terminal-test-') as temporary:
        work = Path(temporary)
        source = work / 'src'
        files = []
        sources = dict(STUBS)
        if args.output_gate_only:
            sources['TestTerminalOutput.java'] = OUTPUT_GATE_TEST
        for name, text in sources.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            files.append(str(path))
        files.append(str(ROOT / 'apps/cam-mobile/app/src/main/java/com/cam/app/MobileTerminalManager.java'))
        classes = work / 'classes'
        classes.mkdir()
        classpath = os.pathsep.join(map(str, (classes, jsch, args.json_jar.resolve())))
        subprocess.check_call(['javac', '-encoding', 'UTF-8', '-cp', classpath, '-d', str(classes)] + files)
        if args.output_gate_only:
            subprocess.check_call(['java', '-cp', classpath, 'TestTerminalOutput'])
            return
        key = paramiko.RSAKey.generate(2048)
        results = [run_case(classes, classpath, key, mode, work) for mode in
                   ('detach', 'delayed-detach', 'network-drop', 'remote-error')]
        print(json.dumps(dict(passed=len(results), results=results), indent=2))


if __name__ == '__main__':
    main()
