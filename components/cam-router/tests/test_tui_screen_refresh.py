"""Real mouse refresh and Desktop-sized pane rendering in isolated TUI PTYs."""
import os
import fcntl
import pty
import struct
import subprocess
import sys
import termios
import threading
import unittest

import test_tui_e2e as baseline
import test_router_e2e as routing
from test_tui_features import UI


class TerminalScreenTests(unittest.TestCase):
    setUp = baseline.TuiTests.setUp
    tearDown = baseline.TuiTests.tearDown
    spawn = baseline.TuiTests.spawn
    until = baseline.TuiTests.until
    node = baseline.TuiTests.node
    start_daemon = baseline.TuiTests.start_daemon
    rpc = baseline.TuiTests.rpc
    operation = baseline.TuiTests.operation
    create_agent = baseline.TuiTests.create_agent

    def managed_node(self):
        node = self.node('a','b',native=True)
        node.config['backend'] = {'python':sys.executable,'module_path':str(routing.ROOT/'src')}
        for grant in node.config['clients']:
            grant['management'] = grant['client_id'] != 'injector'
        routing.private_json(node.config_path,node.config)
        return node.start()

    def test_flush_detaches_larger_desktop_and_fits_this_view(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, 'flush-fit')
        before = self.record(node, agent)
        tmux = [before.get('tmux_bin') or before['runtime']['tmux']['bin'], '-S',
                before.get('tmux_socket') or before['runtime']['tmux']['socket']]
        target = before['tmux_session'] + ':0.0'
        def geometry():
            return subprocess.check_output(tmux + ['display-message', '-p', '-t', target,
                '#{pane_width};#{pane_height};#{pane_pid}']).decode().strip().split(';')
        pid = geometry()[2]
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH',55,220,0,0))
        desktop = subprocess.Popen(['/usr/bin/setsid','--ctty'] + tmux + ['attach-session','-t',before['tmux_session']],
            stdin=slave,stdout=slave,stderr=slave,env=dict(node.env,TERM='xterm-256color'))
        os.close(slave)
        self.ui_fds.append((desktop,master))
        def drain():
            try:
                while os.read(master,8192): pass
            except OSError: pass
        threading.Thread(target=drain,daemon=True).start()
        self.until(lambda: geometry()[:2] == ['220','54'])
        ui = UI(self)
        ui.click('flush-fit')
        ui.until(lambda: 'larger than this view' in ui.pump())
        ui.click('↻')
        self.until(lambda: geometry() == ['116','32',pid])
        desktop.wait(timeout=8)
        self.assertEqual(desktop.returncode,0,'flush must detach, not kill, the other client')
        ui.until(lambda: 'larger than this view' not in ui.pump())
        self.assertEqual(self.record(node,agent)['launch_id'],before['launch_id'])
        ui.send(b'AFTER_FLUSH_FIT\r')
        ui.until(lambda: 'AFTER_FLUSH_FIT' in ui.pump())
        self.assertEqual(geometry()[2],pid)

    def record(self, node, agent):
        import json
        return next(a for a in json.loads((node.home / '.cam/agents.json').read_text())
                    if a['id'] == agent)

    def test_flush_preserves_other_sessions_on_a_shared_socket(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, 'flush-scoped')
        record = self.record(node,agent)
        tmux = [record.get('tmux_bin') or record['runtime']['tmux']['bin'], '-S',
                record.get('tmux_socket') or record['runtime']['tmux']['socket']]
        answer = self.rpc('terminal.attach',{'node_id':node.node_id,'agent_id':agent,'view_id':'flush-test'})
        args = {'terminal_id':answer['terminal_id'],'view_id':'flush-test'}
        self.until(lambda:self.rpc('terminal.read',dict(args,initial=True))['snapshot'])
        other = 'unrelated-flush-session'
        subprocess.check_call(tmux+['new-session','-d','-s',other,'/bin/sh'])
        try:
            master,slave = pty.openpty()
            fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',24,80,0,0))
            client = subprocess.Popen(['/usr/bin/setsid','--ctty']+tmux+['attach-session','-t',other],
                stdin=slave,stdout=slave,stderr=slave,env=dict(node.env,TERM='xterm-256color'))
            os.close(slave)
            self.ui_fds.append((client,master))
            self.until(lambda:other in subprocess.check_output(tmux+['list-clients','-F','#{client_session}']).decode())
            self.assertTrue(self.rpc('terminal.refresh',dict(args,cols=66,rows=18))['ok'])
            self.assertIsNone(client.poll(),'flush detached a client belonging to another session')
            self.assertIn(other,subprocess.check_output(tmux+['list-clients','-F','#{client_session}']).decode())
            self.assertEqual(self.record(node,agent)['launch_id'],record['launch_id'])
        finally:
            subprocess.run(tmux+['kill-session','-t',other],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def test_mouse_refresh_rebuilds_the_screen_without_restarting_tool(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, 'screen-refresh')
        ui = UI(self)
        ui.click('screen-refresh')
        ui.until(lambda: 'TUI_READY_screen-refresh' in ui.pump())
        before = self.record(node, agent)
        tmux = [before.get('tmux_bin') or before['runtime']['tmux']['bin'], '-S',
                before.get('tmux_socket') or before['runtime']['tmux']['socket']]
        target = before['tmux_session'] + ':0.0'
        pid = subprocess.check_output(tmux + ['display-message', '-p', '-t', target, '#{pane_pid}'])
        x, y = ui.position('↻')
        # Corrupt only this disposable UI's outer terminal, beyond ratatui's
        # cached screen. A pane-list refresh or unchanged diff cannot repair it.
        tty = os.readlink('/proc/%d/fd/1' % ui.process.pid)
        with open(tty, 'wb', buffering=0) as stream:
            stream.write(b'\x1b[2J\x1b[HOUTER_SCREEN_CORRUPTED')
        ui.until(lambda: 'OUTER_SCREEN_CORRUPTED' in ui.pump())
        ui.mouse(x, y)
        ui.until(lambda: 'TUI_READY_screen-refresh' in ui.pump()
                 and 'OUTER_SCREEN_CORRUPTED' not in ui.pump())
        self.assertEqual(self.record(node, agent)['launch_id'], before['launch_id'])
        self.assertEqual(subprocess.check_output(tmux + ['display-message', '-p', '-t', target, '#{pane_pid}']), pid)
        ui.send(b'AFTER_SCREEN_REFRESH\r')
        ui.until(lambda: 'AFTER_SCREEN_REFRESH' in self.operation(node, agent, 'capture')['stdout'])
