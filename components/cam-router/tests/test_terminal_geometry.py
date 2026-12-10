"""Real Server/control stream + tmux + mobile/desktop-shaped PTYs, private agents only."""
import base64
import fcntl
import json
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import threading
import unittest

import test_router_e2e as routing
import test_tui_e2e as baseline


class TerminalGeometryTests(unittest.TestCase):
    setUp = baseline.TuiTests.setUp
    tearDown = baseline.TuiTests.tearDown
    spawn = baseline.TuiTests.spawn
    until = baseline.TuiTests.until
    node = baseline.TuiTests.node
    start_daemon = baseline.TuiTests.start_daemon
    rpc = baseline.TuiTests.rpc
    operation = baseline.TuiTests.operation
    create_agent = baseline.TuiTests.create_agent

    def test_external_terminals_are_not_limited_by_background_proxy(self):
        node = self.node("a", "b", native=True)
        # Exercise the shipped Python backend policy, not the native camc candidate.
        node.config["backend"] = {"python": sys.executable,
                                  "module_path": str(routing.ROOT / "src")}
        for grant in node.config["clients"]:
            grant["management"] = grant["client_id"] != "injector"
        routing.private_json(node.config_path, node.config)
        node.start()  # test harness bypasses only the production singleton lock
        self.start_daemon([node])
        agent = self.create_agent(node, "geometry")
        record = next(a for a in json.loads((node.home / ".cam/agents.json").read_text())
                      if a["id"] == agent)
        session = record["tmux_session"]
        tmux = [record.get("tmux_bin") or record["runtime"]["tmux"]["bin"],
                "-S", record.get("tmux_socket") or record["runtime"]["tmux"]["socket"]]
        target = session + ":0.0"

        def geometry():
            value = subprocess.check_output(tmux + ["display-message", "-p", "-t", target,
                                                     "#{pane_width};#{pane_height};#{pane_pid}"],
                                            env=node.env).decode().strip().split(";")
            return tuple(map(int, value))

        tool_pid = geometry()[2]
        attached = self.rpc("terminal.attach", {"node_id": node.node_id,
                                                "agent_id": agent, "view_id": "test-view"})
        args = {"terminal_id": attached["terminal_id"], "view_id": "test-view"}
        original = self.until(lambda: self.rpc("terminal.read", dict(args, initial=True))["snapshot"])
        cursor = [0]

        def resize_proxy(cols, rows):
            self.rpc("terminal.read", args)  # active UI writer heartbeat
            self.rpc("terminal.resize", dict(args, cols=cols, rows=rows))

        def expect(cols, rows):
            try:
                self.until(lambda: geometry() == (cols, rows, tool_pid), timeout=5)
                def stream_size():
                    out = self.rpc("terminal.read", dict(args, cursor=cursor[0]))
                    cursor[0] = out["cursor"]
                    return (out["cols"], out["rows"]) == (cols, rows)
                self.until(stream_size, timeout=5)
                snapshot = self.rpc("terminal.read", dict(args, initial=True))["snapshot"]
                self.assertEqual((snapshot["cols"], snapshot["rows"]),
                                 (original["cols"], original["rows"]),
                                 "resize must not relabel an old snapshot with requested dimensions")
            except AssertionError as exc:
                clients = subprocess.check_output(tmux + ["list-clients", "-F",
                    "#{client_name}|#{client_session}|#{client_tty}|#{client_width}x#{client_height}"],
                    env=node.env).decode()
                state = self.rpc("terminal.read", dict(args, initial=True))
                state = {key: state.get(key) for key in ("closed", "error", "rows", "cols")}
                raise AssertionError("geometry=%r, clients=%s, terminal=%r\n%s" %
                                     (geometry(), clients, state, exc)) from exc

        def attach_pty(cols, rows):
            master, slave = pty.openpty()
            tty = os.ttyname(slave)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            process = subprocess.Popen(["/usr/bin/setsid", "--ctty"] + tmux +
                                       ["attach-session", "-t", session],
                                       env=dict(node.env, TERM="xterm-256color"),
                                       stdin=slave, stdout=slave, stderr=slave)
            os.close(slave)
            self.ui_fds.append((process, master))
            def drain():
                try:
                    while os.read(master, 8192):
                        pass
                except OSError:
                    pass
            threading.Thread(target=drain, daemon=True).start()
            return process, master, tty

        def resize_pty(terminal, cols, rows):
            process, master, _ = terminal
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.kill(process.pid, signal.SIGWINCH)

        def detach_pty(terminal):
            process, _, tty = terminal
            subprocess.check_call(tmux + ["detach-client", "-t", tty], env=node.env)
            process.wait(timeout=5)
            self.assertEqual(process.returncode, 0)

        # TUI-only operation is unchanged. Control clients have no status row.
        resize_proxy(66, 18)
        expect(66, 18)
        desktop = attach_pty(140, 60)
        expect(140, 59)
        mobile = attach_pty(80, 30)
        expect(80, 29)
        resize_pty(mobile, 120, 50)
        expect(120, 49)
        resize_proxy(43, 39)  # stale/cached TUI viewport must not reclaim geometry
        expect(120, 49)
        self.rpc("terminal.input", dict(args, data=base64.b64encode(
            b"CAM_SERVER_CLIENT_GEOMETRY;fake;/dev/pts/0;3;3\r").decode()))
        self.until(lambda: "CAM_SERVER_CLIENT_GEOMETRY;fake" in
                   self.operation(node, agent, "capture")["stdout"])
        expect(120, 49)
        # Releasing mobile immediately allows the desktop to grow; no sticky limit.
        detach_pty(mobile)
        expect(140, 59)
        resize_pty(desktop, 160, 70)
        expect(160, 69)
        detach_pty(desktop)
        expect(43, 39)
        resize_proxy(90, 24)
        expect(90, 24)
        # Input and streaming survived all resizes, without restarting the tool.
        self.rpc("terminal.input", dict(args, data=base64.b64encode(b"RESIZE_INPUT_OK\r").decode()))
        self.until(lambda: "RESIZE_INPUT_OK" in self.operation(node, agent, "capture")["stdout"])
        received = bytearray()
        def input_received():
            out = self.rpc("terminal.read", dict(args, cursor=cursor[0]))
            cursor[0] = out["cursor"]
            received.extend(base64.b64decode(out["data"]))
            return b"RESIZE_INPUT_OK" in received
        self.until(input_received)
        self.rpc("terminal.detach", args)
        self.assertEqual(geometry()[2], tool_pid)


if __name__ == "__main__":
    unittest.main()
