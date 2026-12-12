"""Workflow acceptance tests with real UI, SDK, tmux and private Nodes.

The optional clipboard case uses a real X11 display and xclip; no clipboard
helper is mocked. Set CAM_TUI_E2E_CLIPBOARD_BIN_DIR to its directory when the
desktop helper is not on PATH. Only test-owned clipboard text is read.
"""
import codecs
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import termios
import time
import unittest
import uuid

import pyte

import test_router_e2e as routing
import test_tui_e2e as baseline
from test_tui_e2e import DAEMON, TUI


class UI:
    def __init__(self, suite, rows=38, cols=150, controlling_tty=False, cwd=None):
        self.suite = suite
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        command = [str(TUI), "--config", str(suite.client_config)]
        if controlling_tty:
            command = ["/usr/bin/setsid", "--ctty"] + command
        self.process = subprocess.Popen(
            command, env=suite.env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=not controlling_tty, cwd=cwd)
        os.close(slave)
        suite.ui_fds.append((self.process, self.master))
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.Stream(self.screen)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.raw = bytearray()
        self.until(lambda: "Client ready" in self.pump())

    def pump(self, seconds=0.1):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = select.select([self.master], [], [], 0.025)
            if ready:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self.raw.extend(data)
                self.stream.feed(self.decoder.decode(data))
        return "\n".join(self.screen.display)

    def until(self, check, timeout=15):
        def poll():
            self.pump()
            return check()
        try:
            return self.suite.until(poll, timeout=timeout)
        except AssertionError as exc:
            raise AssertionError(str(exc) + '\nVisible UI:\n' + self.pump()) from exc

    def send(self, data):
        os.write(self.master, data)
        self.pump()

    def key(self, data):
        self.send(data)

    def resize(self, rows, cols):
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen.resize(rows, cols)
        os.kill(self.process.pid, signal.SIGWINCH)
        self.pump()

    def paste(self, text):
        self.send(b"\x1b[200~" + text.encode() + b"\x1b[201~")

    def position(self, label, exact=False, min_x=0):
        self.pump()
        for y, line in enumerate(self.screen.display):
            part = line[min_x:]
            if label in part and (not exact or re.search(r"(?<!\w)" + re.escape(label) + r"(?!\w)", part)):
                return part.index(label) + min_x, y
        raise AssertionError("UI label absent: %r\n%s" % (label, self.pump()))

    def mouse(self, x, y, button=0):
        self.send(("\x1b[<%d;%d;%dM\x1b[<%d;%d;%dm" %
                   (button, x + 1, y + 1, button, x + 1, y + 1)).encode())

    def click(self, label, button=0, exact=False, min_x=0):
        x, y = self.position(label, exact, min_x=min_x)
        self.mouse(x + min(2, len(label) - 1), y, button)

    def field(self, label, value):
        x, y = self.position(label, exact=True, min_x=max(0, (self.screen.columns - 100) // 2))
        self.mouse(x, y)
        old = self.screen.display[y + 1][x:].split("│", 1)[0].rstrip()
        # Command argv can extend past the form viewport.
        clear = max(len(old) + 2, 512 if label == "Prompt; or command argv JSON" else 0)
        self.send(b"\x7f" * clear)
        self.paste(value)

    def save(self):
        self.click("Save (Ctrl+Enter)")

    def filter(self, value):
        # The box is fixed; its title changes while focused.
        self.mouse(8, 4)
        old = self.screen.display[4][1:31].rstrip()
        self.send(b"\x7f" * (len(old) + 2))
        self.paste(value)
        self.key(b"\r")

    def menu(self, name, action):
        # Each menu action starts at the agent list; Back now preserves parents.
        for _ in range(5):
            if "Back (Esc)" not in self.pump():
                break
            self.key(b"\x1b")
        self.pump()
        row = next(y for y, line in enumerate(self.screen.display) if y >= 7 and name in line[:32])
        self.mouse(5, row, button=2)
        if action not in ("Settings · name / tags", "Stop tool", "Remove agent"):
            self.click("More actions")
        x, y = self.position(action, min_x=max(0, (self.screen.columns - 100) // 2))
        self.mouse(x + 1, y)

    def close(self):
        self.mouse(self.screen.columns - 5, self.screen.lines - 1)
        self.process.wait(timeout=5)
        self.suite.assertEqual(self.process.returncode, 0)


class FeatureTests(unittest.TestCase):
    setUp = baseline.TuiTests.setUp
    tearDown = baseline.TuiTests.tearDown
    spawn = baseline.TuiTests.spawn
    until = baseline.TuiTests.until
    node = baseline.TuiTests.node
    managed_node = baseline.TuiTests.managed_node
    start_daemon = baseline.TuiTests.start_daemon
    rpc = baseline.TuiTests.rpc
    operation = baseline.TuiTests.operation
    create_agent = baseline.TuiTests.create_agent

    def test_shortcuts_off_forwards_raw_keys_preserves_focus_preferences_and_agent(self):
        node = self.managed_node(); self.start_daemon([node])
        received = self.base / "received-keys"
        tool = self.base / "raw-key-tool"
        tool.write_text("#!" + sys.executable + "\nimport os,tty\n"
                        "tty.setraw(0)\nos.write(1,b'RAW_KEYS_READY\\r\\n')\n"
                        "while True:\n data=os.read(0,1024)\n if not data: break\n"
                        " with open(" + repr(str(received)) + ", 'ab') as f: f.write(data)\n"
                        " os.write(1,b'RAW_KEY_RECEIVED\\r\\n')\n")
        tool.chmod(0o700)
        agent = uuid.uuid4().hex[:8]
        self.operation(node, agent, "run", tool=str(tool), name="shortcut-raw", path=str(self.base),
                       tool_launcher="none", no_default_api=True)
        self.agents_created.append((node, agent))
        self.until(lambda: any(a["id"] == agent for a in self.rpc("snapshot")["agents"]))
        preferences = self.runtime / "ui-preferences.json"
        routing.private_json(preferences, {"theme":"light", "future_setting":42})
        before = self.client_config.read_bytes(); daemon_pid = self.daemon.pid
        ui = UI(self); ui.click("shortcut-raw"); ui.until(lambda: "RAW_KEYS_READY" in ui.pump())
        ui.click("Settings"); ui.click("CAM keyboard shortcuts: On")
        ui.until(lambda: json.loads(preferences.read_text())["keyboard_shortcuts"] is False)
        ui.click("Dark (D)")
        self.assertFalse(json.loads(preferences.read_text())["keyboard_shortcuts"])
        self.assertEqual(json.loads(preferences.read_text())["future_setting"], 42)
        ui.click("Tool mouse passthrough: Off"); ui.until(lambda: "Tool mouse passthrough: On" in ui.pump())
        ui.click("Tool mouse passthrough: On"); ui.key(b"\x1b")
        keys = [b"\x1bOP", b"\x1bOQ", b"\x1bOR", b"\x1bOS", b"\x1b[15~",
                b"\x1b[17~", b"\x1b[18~", b"\x1b[19~", b"\x11", b"\x16", b"\x03"]
        expected = b""
        for key in keys:
            ui.key(key); expected += key
            self.until(lambda: received.exists() and received.read_bytes() == expected)
            self.assertIsNone(ui.process.poll())
        ui.key(b"\x1b[200~PASTE_WITHOUT_ENTER\x1b[201~")
        expected += b"PASTE_WITHOUT_ENTER"
        self.until(lambda: received.read_bytes() == expected)
        ui.key(b"\x1b[5~"); ui.key(b"\x1b[6~")
        self.assertEqual(received.read_bytes(), expected)
        ui.click("New"); ui.field("Name", "LOCAL_FORM_DRAFT")
        ui.key(b"\x11"); ui.key(b"\x1bOR"); ui.key(b"\t"); ui.key(b"\x1b[A")
        self.assertIn("LOCAL_FORM_DRAFT", ui.pump())
        self.assertEqual(received.read_bytes(), expected)
        ui.key(b"\x1b"); ui.click("Help")
        ui.until(lambda: "CAM shortcuts are Off" in ui.pump())
        self.assertNotIn("Ctrl+Q", ui.pump())
        ui.key(b"\x1b"); ui.click("Exit", exact=True); ui.process.wait(timeout=5)
        self.assertEqual(ui.process.returncode, 0)
        ui = UI(self); self.assertIn("CAM shortcuts Off", ui.pump())
        self.assertEqual(ui.screen.buffer[0][149].bg, "1e1e1e")
        ui.click("shortcut-raw"); ui.key(b"\x11"); expected += b"\x11"
        self.until(lambda: received.read_bytes() == expected)
        self.assertIsNone(ui.process.poll())
        ui.click("Settings"); ui.click("CAM keyboard shortcuts: Off"); ui.click("Auto (A)")
        self.assertTrue(json.loads(preferences.read_text())["keyboard_shortcuts"])
        self.assertEqual(json.loads(preferences.read_text())["theme"], "auto")
        self.assertEqual(preferences.stat().st_mode & 0o777, 0o600)
        ui.key(b"\x1b"); ui.key(b"\x1b[17~"); ui.until(lambda: "Sidebar >" in ui.pump())
        ui.key(b"\x1b[17~"); ui.close()
        self.assertEqual(self.client_config.read_bytes(), before)
        self.assertIsNone(self.daemon.poll()); self.assertEqual(self.daemon.pid, daemon_pid)

    def test_mouse_exit_keeps_agent_and_daemon_alive_and_allows_reopen(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "mouse-exit")
        before = self.client_config.read_bytes()
        daemon_pid = self.daemon.pid
        for mode in ["terminal", "settings", "collapsed", "small"]:
            ui = UI(self)
            ui.click("mouse-exit")
            ui.until(lambda: "TUI_READY_mouse-exit" in ui.pump())
            if mode == "settings":
                ui.key(b"\x1bOR")
                ui.until(lambda: "Health details" in ui.pump())
            elif mode == "collapsed":
                ui.key(b"\x1b[17~")
                ui.until(lambda: "Sidebar >" in ui.pump())
            elif mode == "small":
                ui.resize(12, 48)
            ui.click("Exit", exact=True)
            ui.process.wait(timeout=5)
            self.assertEqual(ui.process.returncode, 0)
            self.assertIsNone(self.daemon.poll())
            self.assertEqual(self.daemon.pid, daemon_pid)
            self.assertEqual(self.client_config.read_bytes(), before)
            self.assertIn("TUI_READY_mouse-exit", self.operation(node, agent, "capture")["stdout"])
        ui = UI(self)
        ui.click("mouse-exit")
        ui.key(b"REOPEN_AFTER_MOUSE_EXIT_OK\r")
        ui.until(lambda: "REOPEN_AFTER_MOUSE_EXIT_OK" in ui.pump())
        self.assertIn("REOPEN_AFTER_MOUSE_EXIT_OK", self.operation(node, agent, "capture")["stdout"])
        ui.close()

    def test_nodes_export_ssh_config_roundtrip_cancel_replace_and_live_terminal(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "export-live")
        # A disconnected SSH Node is still portable. Loopback port 1 gives a
        # bounded refusal without contacting a real remote machine.
        key = self.base / "private key"
        key.write_text("DO_NOT_EXPORT_KEY_BYTES")
        entry = {"node_id": "export-remote", "name": "export-example",
                 "token_file": str(self.tokens["c1"]),
                 "command": ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=1",
                             "-p", "1", "-l", "tester", "-i", str(key), "-J", "tester@127.0.0.2:1", "--", "127.0.0.1",
                             "DO_NOT_EXPORT_REMOTE_COMMAND"]}
        self.rpc("node.upsert", entry)
        config_before = self.client_config.read_bytes()
        ui = UI(self, cwd=self.base)
        ui.click("export-live")
        ui.until(lambda: "TUI_READY_export-live" in ui.pump())
        ui.key(b"\x1bOQ")
        ui.click("Export SSH")
        ui.until(lambda: "Output file" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "Nodes · authenticated" in ui.pump())
        output = self.base / "cam-nodes.sshconfig"
        self.assertFalse(output.exists())
        ui.click("Export SSH"); ui.save()
        ui.until(lambda: "Exported 1 SSH nodes" in ui.pump())
        text = output.read_text()
        self.assertIn('Host export-example\n  HostName 127.0.0.1\n  User tester\n  Port 1\n', text)
        self.assertIn('  IdentityFile "%s"' % key, text)
        self.assertIn('  ProxyJump tester@127.0.0.2:1', text)
        self.assertNotIn("DO_NOT_EXPORT", text)
        self.assertNotIn(str(self.tokens["c1"]), text)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        ssh = subprocess.run(["ssh", "-G", "-F", str(output), "export-example"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(ssh.returncode, 0, ssh.stderr)
        for line in ["hostname 127.0.0.1", "user tester", "port 1", "identityfile " + str(key)]:
            self.assertIn(line, ssh.stdout)

        # Exercise Desktop's actual import parser, rather than a test copy.
        desktop = routing.ROOT / "apps/cam-desktop/electron/embedded-hub.cjs"
        script = '''const fs=require('fs'),path=require('path'),os=require('os'),vm=require('vm');
const s=fs.readFileSync(process.argv[1],'utf8');
const helpers=s.slice(s.indexOf('function expandHome('),s.indexOf('function sshConfigPaths('));
const parser=s.slice(s.indexOf('function parseSshConfig('),s.indexOf('function sshConfigHosts('));
const ctx={path,os};vm.createContext(ctx);vm.runInContext(helpers+parser,ctx);
console.log(JSON.stringify(ctx.parseSshConfig(fs.readFileSync(process.argv[2],'utf8'))));'''
        parsed = subprocess.run([os.environ.get('CAM_TUI_DESKTOP_TEST_NODE', 'node'), "-e", script,
                                 str(desktop), str(output)], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, timeout=5)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)
        imported = json.loads(parsed.stdout)
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]["alias"], "export-example")
        self.assertEqual(imported[0]["identityFile"], str(key))
        self.assertEqual(imported[0]["proxyjump"], "tester@127.0.0.2:1")

        output.write_text("KEEP_UNTIL_CONFIRMED")
        ui.key(b"\x1bOQ"); ui.click("Export SSH"); ui.save()
        ui.until(lambda: "Replace existing file?" in ui.pump())
        ui.click("Back (Esc)")
        self.assertEqual(output.read_text(), "KEEP_UNTIL_CONFIRMED")
        ui.save(); ui.until(lambda: "Replace existing file?" in ui.pump())
        ui.click("Replace (Enter)")
        ui.until(lambda: output.read_text() == text)
        ui.until(lambda: "Exported 1 SSH nodes" in ui.pump())

        ui.key(b"\x1bOQ"); ui.click("Export SSH")
        ui.field("Output file", str(self.base / 'missing' / 'nodes.sshconfig')); ui.save()
        ui.until(lambda: "SSH export failed:" in ui.pump())
        ui.click("export-live"); ui.key(b"EXPORT_TERMINAL_STILL_WORKS\r")
        ui.until(lambda: "EXPORT_TERMINAL_STILL_WORKS" in ui.pump())
        self.assertEqual(self.client_config.read_bytes(), config_before)
        self.assertIsNone(self.daemon.poll())
        ui.close()

    def test_auto_theme_inherits_terminal_defaults_and_preserves_manual_override(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "auto-theme")
        preferences = self.runtime / "ui-preferences.json"
        ui = UI(self)
        self.assertFalse(preferences.exists())
        self.assertEqual(ui.screen.buffer[0][149].bg, "default")
        ui.click("auto-theme")
        ui.until(lambda: "TUI_READY_auto-theme" in ui.pump())
        ui.key(b"AUTO_THEME_INPUT_OK\r")
        ui.until(lambda: "AUTO_THEME_INPUT_OK" in ui.pump())
        self.assertNotIn(b"\x1b]11;?", ui.raw)
        ui.key(b"\x1bOR")
        ui.until(lambda: "Auto (A)" in ui.pump())
        ui.click("Dark (D)")
        ui.until(lambda: json.loads(preferences.read_text())["theme"] == "dark")
        ui.close()
        ui = UI(self)
        self.assertEqual(ui.screen.buffer[0][149].bg, "1e1e1e")
        ui.key(b"\x1bOR")
        ui.until(lambda: "Auto (A)" in ui.pump())
        ui.key(b"a")
        ui.until(lambda: json.loads(preferences.read_text())["theme"] == "auto")
        self.assertEqual(ui.screen.buffer[0][149].bg, "default")
        ui.close()
        ui = UI(self)
        self.assertEqual(ui.screen.buffer[0][149].bg, "default")
        ui.close()
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.operation(node, agent, "status")["exit_code"], 0)

    def test_settings_light_dark_persist_without_restarting_live_terminal_or_daemon(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "theme-live")
        config_before = self.client_config.read_bytes()
        launch_before = self.agent_record(node, agent)["launch_id"]
        daemon_pid = self.daemon.pid
        preferences = self.runtime / "ui-preferences.json"
        ui = UI(self)
        ui.click("theme-live")
        ui.until(lambda: "TUI_READY_theme-live" in ui.pump())
        ui.key(b"\x1bOR")  # F3 Settings
        ui.until(lambda: "Appearance" in ui.pump())
        ui.click("Light (L)")
        ui.until(lambda: preferences.exists() and json.loads(preferences.read_text())["theme"] == "light")
        self.assertEqual(ui.screen.buffer[0][149].bg, "fff8e7")
        self.assertEqual(preferences.stat().st_mode & 0o777, 0o600)
        ui.key(b"\x1b")
        ui.key(b"THEME_LIGHT_INPUT_OK\r")
        ui.until(lambda: "THEME_LIGHT_INPUT_OK" in ui.pump())
        ui.close()

        ui = UI(self)
        self.assertEqual(ui.screen.buffer[0][149].bg, "fff8e7")
        ui.click("theme-live")
        ui.until(lambda: "TUI_READY_theme-live" in ui.pump())
        ui.key(b"\x1bOR")
        ui.until(lambda: "Appearance" in ui.pump())
        ui.key(b"d")
        ui.until(lambda: json.loads(preferences.read_text())["theme"] == "dark")
        self.assertEqual(ui.screen.buffer[0][149].bg, "1e1e1e")
        ui.key(b"\x1b")
        ui.key(b"THEME_DARK_INPUT_OK\r")
        ui.until(lambda: "THEME_DARK_INPUT_OK" in ui.pump())
        ui.close()
        self.assertEqual(self.client_config.read_bytes(), config_before)
        self.assertEqual(self.daemon.pid, daemon_pid)
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.agent_record(node, agent)["launch_id"], launch_before)

    def test_terminal_preserves_faint_text_in_all_themes_and_after_refresh(self):
        node = self.managed_node(); self.start_daemon([node])
        tool = self.base / "faint-tool"
        tool.write_text("#!" + sys.executable + "\nimport os\n"
                        "os.write(1,b'NORMAL_BEFORE \\x1b[2mLOWLIGHT_CHECK\\x1b[22m NORMAL_AFTER\\r\\n')\n"
                        "while os.read(0,4096): pass\n")
        tool.chmod(0o700)
        agent = uuid.uuid4().hex[:8]
        self.operation(node, agent, "run", tool=str(tool), name="faint-check", path=str(self.base),
                       tool_launcher="none", no_default_api=True)
        self.agents_created.append((node, agent))
        self.until(lambda: any(a["id"] == agent for a in self.rpc("snapshot")["agents"]))
        for theme in ["auto", "light", "dark"]:
            with self.subTest(theme=theme):
                routing.private_json(self.runtime / "ui-preferences.json", {"theme": theme})
                ui = UI(self)
                try:
                    ui.click("faint-check")
                    ui.until(lambda: "LOWLIGHT_CHECK" in ui.pump())
                    def check_lowlight():
                        if theme == "auto":
                            # The screen-text parser ignores faint; check emitted ANSI.
                            self.assertIn(b"\x1b[2m", ui.raw)
                            self.assertIn(b"\x1b[22m", ui.raw)
                        else:
                            x, y = ui.position("LOWLIGHT_CHECK")
                            normal_x, normal_y = ui.position("NORMAL_AFTER")
                            self.assertEqual(ui.screen.buffer[y][x].fg,
                                             {"light":"586373", "dark":"afafaf"}[theme])
                            self.assertNotEqual(ui.screen.buffer[y][x].fg,
                                                ui.screen.buffer[normal_y][normal_x].fg)
                    check_lowlight()
                    ui.resize(34, 132)
                    ui.until(lambda: "LOWLIGHT_CHECK" in ui.pump())
                    ui.raw.clear(); ui.click("↻")
                    ui.until(lambda: "LOWLIGHT_CHECK" in ui.pump() and b"LOWLIGHT_CHECK" in ui.raw)
                    check_lowlight()
                finally:
                    ui.close()
        self.assertIsNone(self.daemon.poll())
        self.assertEqual(self.operation(node, agent, "status")["exit_code"], 0)

    def test_primary_gently_repairs_low_contrast_without_recoloring_auxiliary_terminal(self):
        node = self.managed_node(); self.start_daemon([node])
        daemon_pid = self.daemon.pid
        config_before = self.client_config.read_bytes()
        def luminance(color):
            channels = [int(color[i:i+2], 16) / 255 for i in (0, 2, 4)]
            channels = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
            return sum(v * k for v, k in zip(channels, (.2126, .7152, .0722)))
        for theme, rgb, bg in [("light", (235,235,235), "fff8e7"), ("dark", (35,40,50), "1e1e1e")]:
            with self.subTest(theme=theme):
                data = ("\x1b[38;2;%d;%d;%dmLOW_COLOR\x1b[2m FAINT_COLOR\x1b[0m\r\n"
                        "\x1b[38;2;120;120;120mREADABLE_COLOR\x1b[0m\r\n" % rgb).encode()
                neutral = '37' if theme == 'light' else '30'
                bright = '97' if theme == 'light' else '30'
                data += ("\x1b[%smANSI_COLOR\x1b[2m ANSI_FAINT\x1b[0m\r\n"
                         "\x1b[%smANSI_BRIGHT\x1b[0m\r\n" % (neutral, bright)).encode()
                input_sgr, input_bg, rgb_bg = ('40', '000000', '30;30;30') if theme == 'light' else ('47', 'e5e5e5', '240;240;240')
                data += ("\x1b[%smINPUT_TEXT\x1b[2m INPUT_FAINT\x1b[0m\r\n"
                         "\x1b[48;2;%smINPUT_RGB\x1b[0m\r\n" % (input_sgr, rgb_bg)).encode()
                dump = self.base / ("dump-" + theme)
                dump.write_text("#!" + sys.executable + "\nimport os\nos.write(1," + repr(data) + ")\n")
                dump.chmod(0o700)
                tool = self.base / ("color-tool-" + theme)
                tool.write_text("#!/bin/sh\n" + shlex.quote(str(dump)) + "\nexec /bin/cat\n")
                tool.chmod(0o700)
                agent = uuid.uuid4().hex[:8]; name = "color-" + theme
                self.operation(node, agent, "run", tool=str(tool), name=name, path=str(self.base),
                               tool_launcher="none", no_default_api=True)
                self.agents_created.append((node, agent))
                self.until(lambda: self.agent_record(node, agent) and self.agent_record(node, agent).get("pid"))
                self.until(lambda: any(a["id"] == agent for a in self.rpc("snapshot")["agents"]))
                launch_before = self.agent_record(node, agent)["launch_id"]
                routing.private_json(self.runtime / "ui-preferences.json", {"theme": theme})
                ui = UI(self)
                try:
                    ui.click(name); ui.until(lambda: "FAINT_COLOR" in ui.pump())
                    def cell(label):
                        x, y = ui.position(label)
                        return ui.screen.buffer[y][x]
                    def check():
                        for label, minimum in [("LOW_COLOR", 3.5), ("FAINT_COLOR", 3.0),
                                               ("ANSI_COLOR", 3.5), ("ANSI_FAINT", 3.0),
                                               ("ANSI_BRIGHT", 3.5)]:
                            c = cell(label); a, b = luminance(c.fg), luminance(bg)
                            ratio = (max(a,b) + .05) / (min(a,b) + .05)
                            self.assertGreaterEqual(ratio, minimum)
                            self.assertLess(ratio, minimum + .15)
                            self.assertEqual(c.bg, bg)
                        self.assertNotEqual(cell("LOW_COLOR").fg, cell("FAINT_COLOR").fg)
                        self.assertNotEqual(cell("ANSI_COLOR").fg, cell("ANSI_FAINT").fg)
                        self.assertEqual(cell("READABLE_COLOR").fg, "787878")
                        for label, minimum, expected_bg in [
                                ('INPUT_TEXT', 3.5, input_bg), ('INPUT_FAINT', 3.0, input_bg),
                                ('INPUT_RGB', 3.5, '1e1e1e' if theme == 'light' else 'f0f0f0')]:
                            c = cell(label); a, b = luminance(c.fg), luminance(expected_bg)
                            ratio = (max(a,b) + .05) / (min(a,b) + .05)
                            self.assertGreaterEqual(ratio, minimum)
                            self.assertLess(ratio, minimum + .15)
                            self.assertEqual(c.bg, expected_bg)
                    check()
                    ui.resize(34, 132); ui.click("↻")
                    ui.until(lambda: "FAINT_COLOR" in ui.pump()); check()
                    ui.click("+", exact=True, min_x=33)
                    ui.until(lambda: "Terminal 1" in ui.pump().splitlines()[1])
                    ui.paste(shlex.quote(str(dump))); ui.key(b"\r")
                    ui.until(lambda: "FAINT_COLOR" in ui.pump())
                    original = "".join("%02x" % n for n in rgb)
                    self.assertEqual(cell("LOW_COLOR").fg, original)
                    self.assertEqual(cell("FAINT_COLOR").fg, original)
                    self.assertEqual(cell("ANSI_COLOR").fg, 'e5e5e5' if theme == 'light' else '000000')
                    ui.click("Terminal 0", exact=True, min_x=33)
                    ui.until(lambda: "FAINT_COLOR" in ui.pump()); check()
                finally:
                    ui.close()
                self.assertEqual(self.agent_record(node, agent)["launch_id"], launch_before)
        self.assertEqual(self.client_config.read_bytes(), config_before)
        self.assertEqual(self.daemon.pid, daemon_pid)
        self.assertIsNone(self.daemon.poll())

    def agent_record(self, node, agent):
        path = node.home / ".cam/agents.json"
        rows = json.loads(path.read_text()) if path.exists() else []
        return next((a for a in rows
                     if a["id"] == agent), None)

    def cached(self, agent):
        return next((a for a in self.rpc("snapshot")["agents"] if a["id"] == agent), None)

    def test_new_agent_optional_name_and_workspace_use_ui_pwd_and_avoid_duplicates(self):
        node = self.managed_node()
        self.start_daemon([node])
        workspace = self.base / "default-workspace"
        workspace.mkdir()
        override = self.base / "override-workspace"
        override.mkdir()
        tool = self.base / "default-options-tool"
        tool.write_text('#!/bin/sh\nprintf "NEW_AGENT_PWD=%s\\n" "$PWD"\nexec /bin/cat\n')
        tool.chmod(0o700)
        ui = UI(self, cwd=str(workspace))
        for index, name in enumerate(("default-workspace", "default-workspace-2", "chosen-name")):
            ui.key(b"\x1bOP")
            ui.until(lambda: "New agent" in ui.pump() and "Workspace (optional)" in ui.pump())
            self.assertIn("Name (optional)", ui.pump())
            self.assertIn(str(workspace), ui.pump())
            ui.field("Tool", str(tool))
            ui.field("Launcher (blank=default, none=local)", "none")
            if index == 0:
                ui.field("Workspace", "")  # Explicitly blank still uses the UI's pwd.
            if index == 2:
                ui.field("Name", name)
                ui.field("Workspace", str(override))
            ui.save()
            agent = self.until(lambda: next((a for a in self.rpc("snapshot")["agents"]
                if a["name"] == name and a["phase"] == "started"), None))
            self.agents_created.append((node, agent["id"]))
            expected = override if index == 2 else workspace
            marker = "NEW_AGENT_PWD=" + str(expected)
            ui.until(lambda: marker in ui.pump())
            self.assertIn(marker, self.operation(node, agent["id"], "capture")["stdout"])
        self.assertEqual(len(self.rpc("snapshot")["agents"]), 3)
        ui.close()

    def test_menu_back_and_blank_form_focus_in_real_terminal(self):
        node = self.managed_node()
        self.start_daemon([node])
        self.create_agent(node, "navigation")
        ui = UI(self)
        ui.until(lambda: "navigation" in ui.pump())
        ui.menu("navigation", "Send prompt")
        ui.until(lambda: "Send agent prompt" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "Capture output" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "Settings · name / tags" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "Back (Esc)" not in ui.pump())
        ui.key(b"\x1bOQ")  # Nodes
        ui.click("+ Add")
        ui.until(lambda: "SSH connection" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "Nodes · authenticated" in ui.pump())
        ui.key(b"\x1b")
        ui.key(b"\x1bOP")  # New
        ui.until(lambda: "New agent" in ui.pump() and "Prompt (optional)" in ui.pump())
        close = ui.position("×")
        back = ui.position("Back (Esc)")
        save = ui.position("Save (Ctrl+Enter)")
        self.assertLess(close[1], back[1])
        self.assertEqual(back[1], save[1])
        self.assertLess(back[0], save[0])
        ui.field("Name", "draft-name")
        ui.click("Node", exact=True, min_x=(ui.screen.columns - 100) // 2)
        ui.until(lambda: "Choose machine" in ui.pump())
        ui.click("Back (Esc)")
        ui.until(lambda: "draft-name" in ui.pump())
        ui.field("Workspace", "relative/path")
        ui.save()
        ui.until(lambda: "absolute workspace" in ui.pump())
        self.assertIn("draft-name", ui.pump())
        ui.resize(12, 48)
        # Focus stays on Workspace after validation; Tab reveals the next field.
        ui.key(b"\t\t")
        ui.until(lambda: "Prompt (optional)" in ui.pump())
        self.assertIn("Save (Ctrl+Enter)", ui.pump())
        ui.click("×")
        ui.until(lambda: "Back (Esc)" not in ui.pump())
        self.assertFalse(any(a["name"] == "draft-name" for a in self.rpc("snapshot")["agents"]))
        ui.close()

    def test_sidebar_node_tool_status_filters_and_colored_guide(self):
        a, b = self.managed_node("a", "b"), self.managed_node("b", "a")
        routing.private_json(a.home / ".cam/agents.json", [
            {"id":"11111111", "name":"filter-claude", "tool":"claude", "status":"alive", "state":"idle"},
            {"id":"22222222", "name":"filter-codex", "tool":"codex", "status":"alive", "state":"running"}])
        routing.private_json(b.home / ".cam/agents.json", [
            {"id":"33333333", "name":"filter-failed", "tool":"codex", "status":"dead", "state":"failed"}])
        self.start_daemon([a, b])
        for node, alias in ((a, "LOCAL"), (b, "FARM")):
            self.rpc("node.upsert", {"node_id":node.node_id, "name":alias,
                "socket":str(node.socket), "token_file":str(self.tokens["c1"])})
        ui = UI(self)
        ui.until(lambda: all(name in ui.pump() for name in ("filter-claude", "filter-codex", "filter-failed")))
        self.assertIn("COPY & PASTE", ui.pump())
        self.assertIn("Ctrl+Q", ui.pump())
        def left():
            return "\n".join(row[:32] for row in ui.pump().splitlines())
        self.assertRegex(left(), r"claude · idle\s+LOCAL")
        ui.click("All nodes")
        ui.click("LOCAL", exact=True)
        ui.until(lambda: "filter-claude" in left() and "filter-failed" not in left())
        ui.click("All tools")
        # The popup is modal; choose codex using its keyboard selection.
        ui.key(b"\x1b[B\x1b[B\r")
        ui.until(lambda: "filter-codex" in left() and "filter-claude" not in left())
        ui.click("All statuses")
        ui.key(b"\x1b[B\x1b[B\r")  # idle: no match for LOCAL + codex
        ui.until(lambda: "No matching agents" in left())
        ui.click("Clear filters")
        ui.until(lambda: all(name in left() for name in ("filter-claude", "filter-codex", "filter-failed")))
        ui.filter("filter-failed")
        ui.until(lambda: "filter-failed" in left() and "filter-codex" not in left())
        ui.click("Clear filters")
        ui.key(b"\x1bOS")  # F4
        ui.until(lambda: "Back (Esc)" in ui.pump() and "COPY & PASTE" in ui.pump())
        ui.key(b"\x1b")
        ui.until(lambda: "Agents  3/3" in ui.pump() and "COPY & PASTE" in ui.pump())
        ui.close()

    def test_sidebar_collapse_expand_keeps_terminal_and_resizes_real_pane(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "sidebar-resize")
        record = self.agent_record(node, agent)
        sock = record.get("tmux_socket") or record["runtime"]["tmux"]["socket"]
        query = [record["tmux_bin"], "-S", sock, "display-message", "-p", "-t",
                 record["tmux_session"] + ":0.0", "#{pane_pid};#{pane_width};#{pane_height}"]

        def pane():
            return subprocess.check_output(query, timeout=3).decode().strip().split(";")

        def geometry(cols, rows):
            return pane()[1:] == [str(cols), str(rows)]

        before_pid = pane()[0]
        ui = UI(self)
        ui.filter("resize")
        ui.click("sidebar-resize")
        ui.until(lambda: "TUI_READY_sidebar-resize" in ui.pump())
        ui.until(lambda: geometry(116, 32))
        # Collapse via the actual top-left button, not by changing app state.
        x = ui.screen.display[1][:32].index("<")
        ui.mouse(x, 1)
        ui.until(lambda: "Sidebar >" in ui.pump())
        ui.until(lambda: geometry(148, 32))
        self.assertNotIn("Filters", "\n".join(ui.screen.display[:12]))
        ui.paste("COLLAPSED_INPUT")
        ui.key(b"\r")
        ui.until(lambda: "COLLAPSED_INPUT" in self.operation(node, agent, "capture")["stdout"])
        ui.click("Sidebar >")
        ui.until(lambda: geometry(116, 32))
        ui.until(lambda: "Filters" in ui.pump())
        self.assertIn("resize", ui.screen.display[4][:32])
        # F6 must remain UI-owned even while the agent terminal has focus.
        ui.key(b"\x1b[17~")
        ui.until(lambda: geometry(148, 32))
        ui.resize(24, 80)
        ui.until(lambda: geometry(78, 18))
        ui.key(b"\x1b[17~")
        ui.until(lambda: geometry(46, 18))
        self.assertEqual(pane()[0], before_pid)
        after = self.agent_record(node, agent)
        self.assertEqual(after["launch_id"], record["launch_id"])
        ui.close()

    def test_agent_ellipsis_settings_rename_and_tags_preserve_tool(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "attributes")
        before = self.agent_record(node, agent)
        ui = UI(self)
        ui.click("attributes")
        ui.until(lambda: "TUI_READY_attributes" in ui.pump())
        row = next(y for y, line in enumerate(ui.screen.display) if y >= 7 and "attributes" in line[:32])
        ui.mouse(ui.screen.display[row].index("…"), row)
        x, y = ui.position("Settings · name / tags", min_x=25)
        ui.mouse(x + 1, y)
        ui.field("Name", "renamed-agent")
        ui.field("Tags (comma-separated)", "ui, regress, ui")
        ui.save()
        self.until(lambda: (self.cached(agent) or {}).get("name") == "renamed-agent")
        self.assertEqual(self.cached(agent)["tags"], ["ui", "regress"])
        self.assertFalse(self.cached(agent)["stale"])
        ui.until(lambda: "renamed-agent" in ui.pump().splitlines()[3][32:])
        after = self.agent_record(node, agent)
        self.assertEqual((after["pid"], after["launch_id"]), (before["pid"], before["launch_id"]))
        self.assertEqual(after["task"]["tags"], ["ui", "regress"])
        ui.filter("#regress")
        ui.until(lambda: "renamed-agent" in "\n".join(line[:32] for line in ui.pump().splitlines()))
        ui.filter("#missing-tag")
        ui.until(lambda: "No matching agents" in ui.pump())
        ui.click("Clear filters")
        ui.menu("renamed-agent", "Settings · name / tags")
        ui.field("Tags (comma-separated)", "bad tag")
        ui.save()
        ui.until(lambda: "Tags use letters" in ui.pump())
        self.assertEqual(self.cached(agent)["tags"], ["ui", "regress"])
        ui.field("Tags (comma-separated)", "")
        ui.save()
        self.until(lambda: (self.cached(agent) or {}).get("tags") == [])
        self.assertIn("TUI_READY_attributes", self.operation(node, agent, "capture")["stdout"])
        with routing.IPC(node, "injector", self.tokens["injector"].read_text()) as ipc:
            ipc.send({"type":"sdk.request", "id":"deny-update", "action":"agent.update",
                      "args":{"agent_id":agent, "name":"forbidden"}})
            self.assertIn("not granted", ipc.read()["error"])
        self.assertEqual(self.agent_record(node, agent)["task"]["name"], "renamed-agent")
        ui.close()

    def test_recent_visits_reorder_real_ui_and_survive_client_restart(self):
        node = self.managed_node()
        self.start_daemon([node])
        alpha, beta = self.create_agent(node, "visit-alpha"), self.create_agent(node, "visit-beta")
        before = {agent: self.agent_record(node, agent) for agent in (alpha, beta)}
        ui = UI(self)
        def order():
            ui.pump()
            return [name for line in ui.screen.display[13:] for name in ("visit-alpha", "visit-beta") if name in line[:32]]
        ui.until(lambda: order() == ["visit-alpha", "visit-beta"])
        ui.click("visit-beta")
        ui.until(lambda: "TUI_READY_visit-beta" in ui.pump())
        ui.until(lambda: order() == ["visit-beta", "visit-alpha"])
        ui.click("visit-alpha", min_x=0)
        ui.until(lambda: "TUI_READY_visit-alpha" in ui.pump())
        ui.until(lambda: order() == ["visit-alpha", "visit-beta"])
        # Rows retain their identities while visiting an already open agent.
        ui.click("visit-beta")
        ui.until(lambda: order() == ["visit-beta", "visit-alpha"])
        visits = self.rpc("snapshot")["recent_visits"]
        self.assertGreater(visits[node.node_id + ":" + beta], visits[node.node_id + ":" + alpha])
        self.operation(node, alpha, "send", text="BACKGROUND_ACTIVITY")
        ui.until(lambda: "BACKGROUND_ACTIVITY" in self.operation(node, alpha, "capture")["stdout"])
        self.assertEqual(self.rpc("snapshot")["recent_visits"], visits)
        self.assertEqual(order(), ["visit-beta", "visit-alpha"])
        ui.filter("visit-alpha")
        ui.until(lambda: order() == ["visit-alpha"])
        ui.click("Clear filters")
        ui.until(lambda: order() == ["visit-beta", "visit-alpha"])
        ui.close()
        self.rpc("shutdown")
        self.daemon.wait(timeout=8)
        self.start_daemon([node])
        self.assertEqual(self.rpc("snapshot")["recent_visits"], visits)
        reopened = UI(self)
        reopened.until(lambda: "visit-beta" in reopened.screen.display[13][:32])
        for agent, record in before.items():
            after = self.agent_record(node, agent)
            self.assertEqual((after["task"], after["pid"], after["launch_id"]),
                             (record["task"], record["pid"], record["launch_id"]))
        reopened.close()

    def test_recent_visits_are_local_bounded_and_keyed_by_node_and_agent(self):
        a, b = self.managed_node("a", "b"), self.managed_node("b", "a")
        records = [{"id":"shared","name":"same name","status":"alive"}] + [
            {"id":"agent-%d" % i,"name":"entry-%d" % i,"status":"alive"} for i in range(1001)]
        routing.private_json(a.home / ".cam/agents.json", records)
        routing.private_json(b.home / ".cam/agents.json", records[:1])
        self.start_daemon([a, b])
        self.until(lambda: len(self.rpc("snapshot")["agents"]) == len(records) + 1)
        for node in (a, b):
            self.rpc("agent.visit", {"node_id":node.node_id, "agent_id":"shared"})
        visits = self.rpc("snapshot")["recent_visits"]
        self.assertGreater(visits[b.node_id + ":shared"], visits[a.node_id + ":shared"])
        with self.assertRaisesRegex(ValueError, "not found"):
            self.rpc("agent.visit", {"node_id":a.node_id, "agent_id":"agent-"})
        for i in range(1001):
            self.rpc("agent.visit", {"node_id":a.node_id, "agent_id":"agent-%d" % i})
        visits = self.rpc("snapshot")["recent_visits"]
        self.assertEqual(len(visits), 1000)
        self.assertNotIn(a.node_id + ":shared", visits)
        self.assertNotIn(a.node_id + ":agent-0", visits)
        self.assertIn(a.node_id + ":agent-1000", visits)
        self.assertEqual(json.loads((a.home / ".cam/agents.json").read_text()), records)
        self.assertEqual(json.loads((b.home / ".cam/agents.json").read_text()), records[:1])

    def test_nodes_gui_add_edit_auth_disconnect_remove_preserves_agent(self):
        a, b = self.managed_node("a", "b"), self.managed_node("b", "a")
        self.start_daemon([a])
        ui = UI(self)
        ui.key(b"\x1bOQ")  # F2
        ui.click("Local / advanced")
        ui.field("Name (optional)", "Remote test")
        ui.field("Server ID (advanced)", b.node_id)
        ui.field("Unix socket (local)", str(b.socket))
        ui.field("Token file (absolute)", str(self.tokens["c2"]))
        ui.save()
        self.until(lambda: any(n["node_id"] == b.node_id and n.get("last_error")
                               for n in self.rpc("snapshot")["nodes"]))
        self.assertFalse(next(n for n in self.rpc("snapshot")["nodes"]
                              if n["node_id"] == b.node_id)["ready"])
        ui.key(b"\x1bOQ")
        ui.click("Remote test · tunnel")
        ui.click("Edit", exact=True)
        ui.field("Token file (absolute)", str(self.tokens["c1"]))
        ui.save()
        self.until(lambda: next(n for n in self.rpc("snapshot")["nodes"]
                                if n["node_id"] == b.node_id)["ready"])
        agent = self.create_agent(b, "node-kept")
        ui.key(b"\x1bOQ")
        ui.click("Remote test · tunnel")
        ui.until(lambda: "Disconnect" in ui.pump())
        slot = ui.position("Disconnect", exact=True)
        self.assertNotRegex(ui.pump(), r"(?<!\w)Connect(?!\w)")
        ui.click("Disconnect", exact=True)
        self.until(lambda: not next(n for n in self.rpc("snapshot")["nodes"]
                                    if n["node_id"] == b.node_id)["ready"])
        ui.until(lambda: re.search(r"(?<!\w)Connect(?!\w)", ui.pump()))
        self.assertEqual(ui.position("Connect", exact=True), slot)
        self.assertNotIn("Disconnect", ui.pump())
        ui.click("Connect", exact=True)
        self.until(lambda: next(n for n in self.rpc("snapshot")["nodes"]
                                if n["node_id"] == b.node_id)["ready"])
        ui.until(lambda: "Disconnect" in ui.pump())
        self.assertEqual(ui.position("Disconnect", exact=True), slot)
        self.assertIn("Sync Node", ui.pump())
        ui.click("Remove", exact=True)
        self.until(lambda: all(n["node_id"] != b.node_id for n in self.rpc("snapshot")["nodes"]))
        self.assertEqual(b.status()["node_id"], b.node_id)
        self.assertIn("TUI_READY_node-kept", b.cli("capture", agent).stdout)

    def test_option_like_input_is_literal_and_keeps_terminal_connected(self):
        import base64
        node = self.managed_node(); self.start_daemon([node])
        agent = self.create_agent(node, "literal-options")
        info = self.rpc("terminal.attach", {"node_id": node.node_id, "agent_id": agent})
        tid = info["terminal_id"]
        for text in ["-e", "--", "--qsub", "-n 16"]:
            self.rpc("terminal.input", {"terminal_id": tid,
                "data": base64.b64encode((text + "\r").encode()).decode()})
            self.until(lambda: text in self.operation(node, agent, "capture")["stdout"])
            self.assertFalse(self.rpc("terminal.read", {"terminal_id": tid, "initial": True})["closed"])
        self.rpc("terminal.detach", {"terminal_id": tid})

    def test_auxiliary_pane_forwards_keys_mouse_and_paste_but_keeps_cam_widgets_local(self):
        node = self.managed_node(); self.start_daemon([node])
        agent = self.create_agent(node, "app-input")
        received = self.base / "app-input-bytes"
        tool = self.base / "raw-app"
        tool.write_text("#!" + sys.executable + "\nimport os,tty\ntty.setraw(0)\n"
                        "os.write(1,b'\\x1b[?1h\\x1b[?1002h\\x1b[?1006h\\x1b[?2004hAPP_INPUT_READY\\r\\n')\n"
                        "while True:\n data=os.read(0,4096)\n if not data: break\n"
                        " with open(" + repr(str(received)) + ", 'ab') as f: f.write(data)\n")
        tool.chmod(0o700)
        ui = UI(self); ui.click("app-input")
        ui.until(lambda: "TUI_READY_app-input" in ui.pump())
        ui.click("+", exact=True, min_x=33)
        ui.until(lambda: "Terminal 1" in ui.pump().splitlines()[1])
        ui.key(shlex.quote(str(tool)).encode() + b"\r")
        ui.until(lambda: "APP_INPUT_READY" in ui.pump())
        expected = b""
        for key, encoded in [(b"\x1bOP", b"\x1bOP"), (b"\x1bOQ", b"\x1bOQ"),
                             (b"\x1bOR", b"\x1bOR"), (b"\x1bOS", b"\x1bOS"),
                             (b"\x1b[17~", b"\x1b[17~"), (b"\x1b[18~", b"\x1b[18~"),
                             (b"\x1b[19~", b"\x1b[19~"), (b"\x1b[5~", b"\x1b[5~"),
                             (b"\x1b[6~", b"\x1b[6~"), (b"\x1b[B", b"\x1bOB"),
                             (b"\x1b[1;5C", b"\x1b[1;5C"), (b"\x03", b"\x03"),
                             (b"\x16", b"\x16"), (b"\x11", b"\x11")]:
            ui.key(key); expected += encoded
            self.until(lambda: received.exists() and received.read_bytes() == expected)
            self.assertIsNone(ui.process.poll())
        ui.paste("paste\nwithout-enter")
        expected += b"\x1b[200~paste\nwithout-enter\x1b[201~"
        self.until(lambda: received.read_bytes() == expected)
        ui.mouse(40, 8, button=2)
        expected += b"\x1b[<2;8;5M\x1b[<2;8;5m"
        self.until(lambda: received.read_bytes() == expected)
        ui.send(b"\x1b[<64;41;9M")
        expected += b"\x1b[<64;8;5M"
        self.until(lambda: received.read_bytes() == expected)
        self.assertNotIn("History ·", ui.pump())
        ui.click("Settings"); ui.key(b"d"); ui.key(b"\x1b")
        ui.click("New"); ui.field("Name", "LOCAL_FORM_ONLY"); ui.key(b"\x1b")
        self.assertEqual(received.read_bytes(), expected)
        ui.click("Terminal 0", exact=True, min_x=33)
        ui.until(lambda: "TUI_READY_app-input" in ui.pump())
        ui.key(b"\r" * 40)
        ui.key(b"\x1b[5~"); ui.until(lambda: "History ·" in ui.pump())
        ui.key(b"\x1b[F"); ui.key(b"PRIMARY_INPUT_OK\r")
        self.until(lambda: "PRIMARY_INPUT_OK" in self.operation(node, agent, "capture")["stdout"])
        self.assertEqual(received.read_bytes(), expected)
        ui.close()

    def test_real_vim_in_auxiliary_pane_edits_navigates_pages_and_quits(self):
        vim = shutil.which("vim")
        if not vim:
            self.skipTest("real Vim is required")
        node = self.managed_node(); self.start_daemon([node])
        self.create_agent(node, "vim-app")
        text = self.base / "vim.txt"
        text.write_text("".join("vim-row-%03d\n" % n for n in range(1, 121)))
        finished = self.base / "vim-finished"
        tool = self.base / "vim-app"
        tool.write_text("#!/bin/sh\n" + shlex.quote(vim) + " -Nu NONE -n -i NONE "
                        "-c 'set ttimeoutlen=500 mouse=a ttymouse=sgr' " + shlex.quote(str(text)) +
                        "\nprintf done > " + shlex.quote(str(finished)) + "\n")
        tool.chmod(0o700)
        ui = UI(self); ui.click("vim-app")
        ui.until(lambda: "TUI_READY_vim-app" in ui.pump())
        ui.click("+", exact=True, min_x=33)
        ui.until(lambda: "Terminal 1" in ui.pump().splitlines()[1])
        ui.key(shlex.quote(str(tool)).encode() + b"\r")
        ui.until(lambda: "vim-row-001" in ui.pump() and "vim-row-020" in ui.pump())
        ui.key(b"gg"); ui.key(b"\x1b[B"); ui.key(b"0iARROW "); ui.key(b"\x1b"); ui.key(b":w\r")
        self.until(lambda: text.read_text().splitlines()[1] == "ARROW vim-row-002")
        def top_line():
            match = re.search(r"vim-row-(\d+)", ui.pump().splitlines()[4][33:])
            return int(match.group(1)) if match else 0
        ui.key(b"\x1b[6~")
        ui.until(lambda: top_line() > 2)
        lower = top_line()
        ui.key(b"\x1b[5~")
        ui.until(lambda: 0 < top_line() < lower)
        ui.key(b"gg")
        ui.until(lambda: top_line() == 1)
        x, y = ui.position("vim-row-010")
        ui.mouse(x + 2, y)
        ui.key(b"0"); ui.key(b"iEDIT "); ui.key(b"\x1b"); ui.key(b":w\r")
        self.until(lambda: text.read_text().splitlines()[9] == "EDIT vim-row-010")
        ui.resize(34, 132)
        ui.until(lambda: "vim-row-" in ui.pump())
        ui.key(b":q\r"); self.until(lambda: finished.exists())
        ui.key(b"printf 'SHELL_AFTER_VIM\\n'\r")
        ui.until(lambda: any(line[33:-1].strip() == "SHELL_AFTER_VIM" for line in ui.pump().splitlines()))
        ui.close()

    def test_per_agent_terminal_tabs_create_switch_close_and_protect_primary(self):
        node = self.managed_node()
        self.start_daemon([node])
        alpha, beta = self.create_agent(node, "pane-alpha"), self.create_agent(node, "pane-beta")
        ui = UI(self)
        ui.click("pane-alpha")
        ui.until(lambda: "TUI_READY_pane-alpha" in ui.pump())
        def panes():
            return self.rpc("terminal.list", {"node_id":node.node_id,"agent_id":alpha})["panes"]
        primary = panes()[0]["pane_id"]
        initial_size = (panes()[0]["cols"], panes()[0]["rows"])
        ui.click("+", exact=True, min_x=33)
        ui.until(lambda: "Terminal 1" in ui.pump().splitlines()[1])
        ui.send(b"printf 'SHELL_ONE_PROOF\\n'\r")
        ui.until(lambda: any(line[33:-1].strip() == "SHELL_ONE_PROOF" for line in ui.pump().splitlines()[4:-2]))
        self.assertNotIn("Creating terminal", ui.pump().splitlines()[-1])
        ui.click("+", exact=True, min_x=33)
        ui.until(lambda: "Terminal 2" in ui.pump().splitlines()[1])
        ui.send(b"printf 'SHELL_TWO_PROOF\\n'\r")
        ui.until(lambda: any(line[33:-1].strip() == "SHELL_TWO_PROOF" for line in ui.pump().splitlines()[4:-2]))
        self.assertEqual((panes()[0]["cols"], panes()[0]["rows"]), initial_size,
                         "new control clients must not shrink the agent pane to 80x24")
        ui.resize(42, 170)
        ui.until(lambda: all((p["cols"], p["rows"]) == (136, 36) for p in panes()))
        ui.click("Terminal 0", exact=True, min_x=33)
        ui.until(lambda: "TUI_READY_pane-alpha" in ui.pump())
        self.assertNotIn("SHELL_ONE_PROOF", self.operation(node, alpha, "capture")["stdout"])
        with self.assertRaisesRegex(ValueError, "cannot be closed"):
            self.rpc("terminal.close", {"node_id":node.node_id,"agent_id":alpha,"pane_id":primary})
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.rpc("terminal.attach", {"node_id":node.node_id,"agent_id":beta,"pane_id":panes()[1]["pane_id"]})
        with self.assertRaisesRegex(ValueError, "invalid pane"):
            self.rpc("terminal.attach", {"node_id":node.node_id,"agent_id":alpha,"pane_id":"primary"})
        ui.click("Terminal 1", min_x=33)
        ui.until(lambda: "SHELL_ONE_PROOF" in ui.pump())
        ui.click("pane-beta")
        ui.until(lambda: "TUI_READY_pane-beta" in ui.pump())
        self.assertNotIn("Terminal 1", ui.pump().splitlines()[1])
        self.assertNotIn("pane-alpha", ui.pump().splitlines()[1])
        ui.click("pane-alpha")
        ui.until(lambda: "SHELL_ONE_PROOF" in ui.pump())
        ui.click("×", min_x=33)
        ui.until(lambda: len(panes()) == 2 and "Terminal 1" not in ui.pump().splitlines()[1])
        self.assertEqual(panes()[0]["pane_id"], primary)
        ui.until(lambda: "TUI_READY_pane-alpha" in ui.pump())
        ui.close()
        self.assertEqual(len(panes()), 2, "closing the UI must leave the remaining shell alive")
        self.assertEqual(json.loads(self.client_config.read_text())["endpoints"][0]["node_id"], node.node_id)

    def test_new_agent_chooses_machine_name_and_routes_to_its_original_id(self):
        a, b = self.managed_node("a", "b"), self.managed_node("b", "a")
        self.start_daemon([a, b])
        for node, name in ((a, "SITE-A046"), (b, "HUB7")):
            self.rpc("node.upsert", {"node_id": node.node_id, "name": name,
                "socket": str(node.socket), "token_file": str(self.tokens["c1"])})
        self.until(lambda: all(n["ready"] for n in self.rpc("snapshot")["nodes"]))
        ui = UI(self)
        ui.key(b"\x1bOP")
        ui.click("Node", exact=True, min_x=(ui.screen.columns - 100) // 2)
        ui.until(lambda: "Choose machine" in ui.pump())
        ui.click("HUB7")
        ui.until(lambda: "New agent" in ui.pump() and "HUB7" in ui.pump())
        tool = self.base / "node-picker-tool"
        tool.write_text("#!/bin/sh\necho NODE_PICKER_READY\nexec /bin/cat\n")
        tool.chmod(0o700)
        ui.field("Name", "picked-target")
        ui.field("Tool", str(tool))
        ui.field("Workspace", str(self.base))
        ui.field("Launcher (blank=default, none=local)", "none")
        ui.save()
        agent = self.until(lambda: next((r for r in self.rpc("snapshot")["agents"]
            if r["name"] == "picked-target" and r["phase"] == "started"), None))
        self.agents_created.append((b, agent["id"]))
        self.assertEqual(agent["node_id"], b.node_id)
        self.assertIsNone(self.agent_record(a, agent["id"]))
        self.assertIsNotNone(self.agent_record(b, agent["id"]))
        ui.until(lambda: "NODE_PICKER_READY" in ui.pump())
        ui.filter("HUB7")
        ui.until(lambda: "picked-target" in ui.pump())
        ui.key(b"\x1bOQ")
        ui.click("HUB7 · tunnel")
        ui.click("Edit", exact=True)
        ui.field("Name (optional)", "HUB7 renamed")
        ui.save()
        ui.until(lambda: any(e.get("name") == "HUB7 renamed" for e in self.rpc("snapshot")["connections"]))
        saved = next(e for e in json.loads(self.client_config.read_text())["endpoints"] if e["node_id"] == b.node_id)
        self.assertEqual(saved["name"], "HUB7 renamed")

    def test_gui_agent_operations_and_invalid_new_agent(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "operations")
        ui = UI(self)
        ui.click("operations")
        ui.until(lambda: "TUI_READY_operations" in ui.pump())
        for label, expected in (("Status", agent), ("Capture output", "TUI_READY_operations")):
            ui.menu("operations", label)
            ui.until(lambda: "Operation:" in ui.pump())
            if label == "Capture output":
                for _ in range(5):
                    if expected in ui.pump():
                        break
                    ui.key(b"\x1b[6~")
            ui.until(lambda: "Operation:" in ui.pump() and expected in ui.pump())
            ui.key(b"\x1b")
        ui.menu("operations", "Send prompt")
        ui.field("Prompt", "PROMPT_FROM_GUI")
        ui.save()
        self.until(lambda: "PROMPT_FROM_GUI" in self.operation(node, agent, "capture")["stdout"])
        ui.until(lambda: "Operation:" in ui.pump())
        ui.key(b"\x1b")
        launch = self.agent_record(node, agent)["launch_id"]
        pid = self.agent_record(node, agent)["pid"]
        ui.menu("operations", "Reconnect terminal")
        ui.until(lambda: "TUI_READY_operations" in ui.pump())
        self.assertEqual(self.agent_record(node, agent)["pid"], pid)
        self.assertEqual(self.agent_record(node, agent)["launch_id"], launch)
        for label, terminal_state in (("Stop tool", "stopped"), ("Kill session", "killed")):
            ui.menu("operations", label)
            self.until(lambda: (self.cached(agent) or {}).get("state") == terminal_state)
            ui.until(lambda: "Operation:" in ui.pump())
            ui.key(b"\x1b")
            old_launch = self.agent_record(node, agent)["launch_id"]
            ui.menu("operations", "Reboot (fresh tool, same ID)")
            self.until(lambda: self.agent_record(node, agent)["launch_id"] != old_launch)
            self.until(lambda: (self.cached(agent) or {}).get("phase") == "started")
            ui.key(b"\x1b")
            ui.until(lambda: "TUI_READY_operations" in ui.pump())
        ui.menu("operations", "Remove agent")
        self.until(lambda: self.cached(agent) is None)
        self.agents_created.remove((node, agent))
        ui.until(lambda: "Removed agent" in ui.pump())
        ui.key(b"\x1b")
        ui.key(b"\x1bOP")
        ui.field("Name", "expected-start-failure")
        ui.field("Tool", str(self.base / "missing-tool"))
        ui.field("Workspace", "relative/path")
        ui.field("Launcher (blank=default, none=local)", "none")
        ui.save()
        ui.until(lambda: "absolute workspace" in ui.pump())
        self.assertFalse(any(a["name"] == "expected-start-failure" for a in self.rpc("snapshot")["agents"]))
        ui.field("Workspace", str(self.base))
        ui.save()
        failed = self.until(lambda: next((a for a in self.rpc("snapshot")["agents"]
                                         if a["name"] == "expected-start-failure" and a["status"] == "dead"), None))
        self.agents_created.append((node, failed["id"]))
        self.assertEqual(failed["state"], "failed")
        self.assertTrue(failed["exit_reason"])

    def test_copy_without_system_clipboard_never_emits_escape_payload(self):
        node = self.managed_node()
        self.start_daemon([node])
        self.create_agent(node, "clipboard-missing")
        for name in ("DISPLAY", "WAYLAND_DISPLAY", "CAM_TUI_CLIPBOARD"):
            self.env.pop(name, None)
        ui = UI(self)
        ui.until(lambda: "clipboard-missing" in ui.pump())
        ui.click("clipboard-missing")
        ui.until(lambda: "TUI_READY_clipboard-missing" in ui.pump())
        x, y = ui.position("TUI_READY_clipboard-missing")
        ui.send(("\x1b[<0;%d;%dM\x1b[<32;%d;%dM\x1b[<0;%d;%dm" %
                 (x + 1, y + 1, x + 10, y + 1, x + 10, y + 1)).encode())
        begin = len(ui.raw)
        for _ in range(2):
            ui.key(b"\x03")
            ui.until(lambda: "System clipboard unavailable" in ui.pump())
        self.assertNotIn(b"]52;c;", bytes(ui.raw[begin:]),
                         "unsupported clipboard control sequence leaked to terminal")
        self.assertIn("TUI_READY_clipboard-missing", ui.pump())
        ui.close()

    def test_real_clipboard_unicode_multiline_paste_and_interrupt(self):
        extra = os.environ.get("CAM_TUI_E2E_CLIPBOARD_BIN_DIR")
        if extra:
            self.env["PATH"] = extra + os.pathsep + self.env.get("PATH", "")
        xclip = shutil.which("xclip", path=self.env.get("PATH"))
        if not xclip or not self.env.get("DISPLAY"):
            self.skipTest("explicit real X11 display and xclip are required")
        node = self.managed_node()
        self.start_daemon([node])
        log, mode = self.base / "raw-input", self.base / "mode"
        tool = self.base / "clipboard-tool"
        tool.write_text("#!" + sys.executable + "\n" +
            "import os,sys,tty,select,pathlib\n"
            "tty.setraw(0)\n"
            "os.write(1,'\\x1b[2J\\x1b[H\\x1b[?2004hCOPY_你好\\r\\nSECOND_世界\\r\\n'.encode())\n"
            "previous=''\n"
            "while True:\n"
            " p=pathlib.Path(" + repr(str(mode)) + ")\n"
            " value=p.read_text() if p.exists() else ''\n"
            " if value!=previous:\n"
            "  os.write(1, {'off':b'\\x1b[?2004l','alt':b'\\x1b[?1049h\\x1b[2JALT_FRAME','normal':b'\\x1b[?1049l'}.get(value,b''));previous=value\n"
            " if select.select([0],[],[],.02)[0]:\n"
            "  data=os.read(0,65536)\n"
            "  with open(" + repr(str(log)) + ",'ab') as f:f.write(data)\n")
        tool.chmod(0o700)
        agent = uuid.uuid4().hex[:8]
        self.operation(node, agent, "run", tool=str(tool), name="clipboard", path=str(self.base),
                       tool_launcher="none", no_default_api=True)
        self.agents_created.append((node, agent))
        self.until(lambda: self.cached(agent))
        # Force initial-mode recovery rather than relying on a live 2004h
        # arriving after attach. This reproduces old tmux deterministically.
        self.until(lambda: "SECOND_世界" in self.operation(node, agent, "capture")["stdout"])
        if (TUI.parent / "xclip").is_file():
            # A colocated helper must work even when the invoking desktop
            # shell omitted its directory from PATH.
            self.env["PATH"] = str(self.base / "no-path-helpers")
        ui = UI(self)
        ui.click("clipboard")
        ui.until(lambda: "SECOND_世界" in ui.pump())
        self.assertTrue(ui.screen.display[4][33:].startswith("COPY_你好"),
                        "initial blank rows were lost and launch history entered the viewport")
        x, y = ui.position("COPY_你好")
        x2, y2 = ui.position("SECOND_世界")
        end = x2 + len("SECOND_") + 4 - 1
        ui.send(("\x1b[<0;%d;%dM\x1b[<32;%d;%dM\x1b[<0;%d;%dm" %
                 (x + 1, y + 1, end + 1, y2 + 1, end + 1, y2 + 1)).encode())
        ui.key(b"\x03")
        ui.until(lambda: "Copied to local clipboard" in ui.pump())
        # This reads the OS selection written by the real UI, not tmux buffers.
        value = subprocess.check_output([xclip, "-selection", "clipboard", "-o"], env=self.env, timeout=3).decode()
        def release_test_clipboard():
            subprocess.run([xclip, "-selection", "clipboard", "-loops", "1"], input=b"",
                           env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
            subprocess.run([xclip, "-selection", "clipboard", "-o"], env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        self.addCleanup(release_test_clipboard)
        self.assertEqual(value, "COPY_你好\nSECOND_世界")
        peer = self.create_agent(node, "clipboard-peer")
        ui.until(lambda: "clipboard-peer" in ui.pump())
        ui.click("clipboard-peer")
        ui.until(lambda: "TUI_READY_clipboard-peer" in ui.pump())
        # Agent selection belongs to the sidebar; the bar only holds this
        # agent's terminal panes. Restore its view with the selection intact.
        row = next(y for y, line in enumerate(ui.screen.display) if y >= 7
                   and re.search(r"(?<![\w-])clipboard(?![\w-])", line[:32]))
        ui.mouse(5, row)
        ui.key(b"\x03")
        ui.until(lambda: "Copied to local clipboard" in ui.pump())
        self.assertEqual(subprocess.check_output(
            [xclip, "-selection", "clipboard", "-o"], env=self.env, timeout=3).decode(), value)
        ui.key(b"\x16")
        expected = b"\x1b[200~" + value.encode() + b"\x1b[201~"
        ui.until(lambda: log.exists() and expected in log.read_bytes())
        self.assertFalse(log.read_bytes().endswith((b"\n", b"\r")), "paste added Enter")
        self.assertNotIn(b"\x03", log.read_bytes(), "copy leaked Ctrl+C to the tool")
        ui.key(b"\x1b[F")  # End clears the CAM selection.
        ui.key(b"\x03")
        self.until(lambda: b"\x03" in log.read_bytes())
        mode.write_text("off")
        time.sleep(.25)
        before = log.read_bytes()
        ui.key(b"\x16")
        ui.until(lambda: "multiline paste was withheld" in ui.pump())
        self.assertEqual(log.read_bytes(), before)
        mode.write_text("alt")
        ui.until(lambda: "ALT_FRAME" in ui.pump())
        mode.write_text("normal")
        ui.until(lambda: "SECOND_世界" in ui.pump() and "ALT_FRAME" not in ui.pump())
        fcntl.ioctl(ui.master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        ui.screen.resize(24, 100)
        os.kill(ui.process.pid, signal.SIGWINCH)
        record = self.agent_record(node, agent)
        sock = record.get("tmux_socket") or record["runtime"]["tmux"]["socket"]
        argv = [record["tmux_bin"], "-S", sock, "display-message", "-p", "-t",
                record["tmux_session"] + ":0.0", "#{pane_width};#{pane_height}"]
        geometry = []
        def resized():
            geometry[:] = [subprocess.check_output(argv).strip()]
            return geometry[0] == b"66;18"
        try:
            ui.until(resized)
        except AssertionError as exc:
            raise AssertionError("pane geometry: %r\n%s" % (geometry, exc)) from exc
        ui.until(lambda: "SECOND_世界" in ui.pump())

    def test_job_concurrency_pause_delete_timeout_and_history(self):
        self.start_daemon([])
        marker = self.base / "long-job"
        slow = self.rpc("job.save", {"kind": "command", "name": "slow", "every_seconds": 1,
            "next_due": int(time.time()), "argv": [sys.executable, "-c",
            "import pathlib,time;p=pathlib.Path(%r);p.write_text(p.read_text()+'s' if p.exists() else 's');time.sleep(3)" % str(marker)]})
        self.until(lambda: marker.exists())
        with self.assertRaisesRegex(ValueError, "active job"):
            self.rpc("job.save", dict(slow, name="must-not-edit-running"))
        fast_marker = self.base / "quick-job"
        started = time.monotonic()
        fast = self.rpc("job.save", {"kind": "command", "name": "fast", "next_due": int(time.time()),
            "argv": [sys.executable, "-c", "import pathlib;pathlib.Path(%r).touch()" % str(fast_marker)]})
        self.until(fast_marker.exists)
        self.assertLess(time.monotonic() - started, 2.5, "long job blocked another task")
        self.rpc("job.toggle", {"id": slow["id"]})
        self.until(lambda: next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == slow["id"])["last_status"] == "ok")
        self.assertEqual(marker.read_text(), "s", "same job overlapped or pause was lost")
        time.sleep(1.3)
        self.assertEqual(marker.read_text(), "s")
        self.assertTrue(self.rpc("job.history", {"id": slow["id"]}))
        failed = self.rpc("job.save", {"kind": "command", "name": "failure", "every_seconds": 1,
            "next_due": int(time.time()), "argv": [sys.executable, "-c", "raise SystemExit(7)"]})
        self.until(lambda: next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == failed["id"]).get("attempts") == 3)
        final = next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == failed["id"])
        self.assertFalse(final["enabled"])
        self.assertEqual(final["last_result"]["exit_code"], 7)
        self.assertEqual(len(self.rpc("job.history", {"id": failed["id"]})), 3)
        late = self.base / "must-not-complete"
        timed = self.rpc("job.save", {"kind": "command", "name": "timeout", "timeout": 1,
            "next_due": int(time.time()), "argv": [sys.executable, "-c",
            "import pathlib,time;time.sleep(3);pathlib.Path(%r).touch()" % str(late)]})
        self.until(lambda: next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == timed["id"])["last_status"] == "unknown")
        with self.assertRaisesRegex(ValueError, "explicit review"):
            self.rpc("job.toggle", {"id": timed["id"]})
        time.sleep(2.2)
        self.assertFalse(late.exists(), "timed out command kept running")
        finished = self.base / "deleted-in-flight"
        removed = self.rpc("job.save", {"kind": "command", "next_due": int(time.time()),
            "argv": [sys.executable, "-c", "import pathlib,time;time.sleep(1);pathlib.Path(%r).touch()" % str(finished)]})
        self.until(lambda: next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == removed["id"])["last_status"] == "running")
        self.rpc("job.remove", {"id": removed["id"]})
        self.until(finished.exists)
        self.assertFalse(any(j["id"] == removed["id"] for j in self.rpc("snapshot")["jobs"]),
                         "in-flight completion resurrected a removed job")
        for job in (slow, fast, failed, timed):
            self.rpc("job.remove", {"id": job["id"]})
        self.assertEqual(self.rpc("snapshot")["jobs"], [])

    def test_gui_tasks_edit_pause_resume_history_and_prompt_loop_registration(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "job-target")
        ui = UI(self)
        ui.click("job-target")
        ui.until(lambda: "TUI_READY_job-target" in ui.pump())
        ui.key(b"\x1bOR")
        ui.click("+ Task / loop")
        marker = self.base / "edited-command"
        argv = [sys.executable, "-c", "import pathlib;p=pathlib.Path(%r);p.write_text(p.read_text()+'v1' if p.exists() else 'v1')" % str(marker)]
        ui.field("Name", "editable-task")
        ui.field("Kind: loop / prompt / command", "command")
        ui.field("Every seconds; or at UNIX time", "2")
        ui.field("Prompt; or command argv JSON", json.dumps(argv))
        ui.save()
        ui.until(marker.exists)
        job = next(j for j in self.rpc("snapshot")["jobs"] if j["name"] == "editable-task")
        ui.key(b"\x1bOR")
        ui.click("editable-task")
        ui.click("Enable / pause")
        ui.until(lambda: not next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == job["id"])["enabled"])
        ui.until(lambda: next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == job["id"])["last_status"] != "running")
        saved = next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == job["id"])
        saved = self.rpc("job.save", dict(saved, name="metadata-added", timeout=5, cwd=str(self.base)))
        ui.until(lambda: "metadata-added" in ui.pump())
        ui.click("Edit", exact=True)
        ui.field("Name", "edited-task")
        argv[-1] = argv[-1].replace("v1", "v2")
        ui.field("Prompt; or command argv JSON", json.dumps(argv))
        ui.save()
        ui.until(lambda: any(j["name"] == "edited-task" for j in self.rpc("snapshot")["jobs"]))
        edited = next(j for j in self.rpc("snapshot")["jobs"] if j["id"] == job["id"])
        self.assertEqual(len(self.rpc("snapshot")["jobs"]), 1)
        self.assertEqual(edited["revision"], saved["revision"] + 1)
        self.assertEqual((edited["cwd"], edited["timeout"]), (str(self.base), 5))
        self.assertFalse(edited["enabled"], "editing silently resumed a paused job")
        ui.key(b"\x1bOR")
        ui.click("edited-task")
        ui.click("Enable / pause")
        ui.until(lambda: "v2" in marker.read_text())
        ui.click("History", exact=True)
        ui.until(lambda: "Task execution history" in ui.pump() and '"exit_code": 0' in ui.pump())
        ui.key(b"\x1b")
        ui.key(b"\x1bOR")
        ui.click("edited-task")
        ui.click("Remove", exact=True)
        ui.until(lambda: not self.rpc("snapshot")["jobs"])
        for kind in ("prompt", "loop"):
            ui.click("+ Task / loop")
            ui.field("Name", "gui-" + kind)
            ui.field("Kind: loop / prompt / command", kind)
            # Prompt executes once; loop registration remains safely in future.
            ui.field("Every seconds; or at UNIX time", "at " + str(int(time.time()) + (1 if kind == "prompt" else 3600)))
            ui.field("Prompt; or command argv JSON", "SCHEDULED_GUI_PROMPT")
            ui.save()
            job = ui.until(lambda: next((j for j in self.rpc("snapshot")["jobs"] if j["name"] == "gui-" + kind), None))
            self.assertEqual((job["node_id"], job["agent_id"]), (node.node_id, agent))
            if kind == "prompt":
                ui.until(lambda: "SCHEDULED_GUI_PROMPT" in self.operation(node, agent, "capture")["stdout"])
            ui.key(b"\x1bOR")
            ui.click("gui-" + kind)
            ui.click("Remove", exact=True)
            ui.until(lambda: not self.rpc("snapshot")["jobs"])
        ui.click("Health details")
        ui.until(lambda: "Component health" in ui.pump() and '"daemon": "healthy"' in ui.pump())

    def test_manual_tmux_detach_does_not_reconnect_but_network_drop_does(self):
        node = self.managed_node()
        self.start_daemon([node], stdio=True)
        agent = self.create_agent(node, "detachable")
        ui = UI(self)
        ui.click("detachable")
        ui.until(lambda: "TUI_READY_detachable" in ui.pump())
        before = self.agent_record(node, agent)
        launch = before["launch_id"]
        tmux = [before.get("tmux_bin") or "/bin/tmux", "-S",
                before.get("tmux_socket") or "/tmp/cam-sockets/cam-" + agent + ".sock"]
        subprocess.check_call(tmux + ["detach-client", "-s", "cam-" + agent])
        ui.until(lambda: "Terminal detached" in ui.pump())
        # Longer than the previous five-second auto-reattach interval.
        ui.pump(6)
        self.assertEqual(subprocess.check_output(tmux + ["list-clients"]).strip(), b"")
        self.assertEqual(self.agent_record(node, agent)["launch_id"], launch)
        self.assertEqual(self.agent_record(node, agent)["status"], "alive")
        unused, list_y = ui.position("Agents")
        ui.mouse(5, list_y + 1, button=2)
        ui.click("More actions")
        ui.click("Reconnect terminal (keep tool)")
        ui.until(lambda: "Terminal detached" not in ui.pump())
        ui.send(b"AFTER_MANUAL_RECONNECT\r")
        ui.until(lambda: "AFTER_MANUAL_RECONNECT" in self.operation(node, agent, "capture")["stdout"])
        # Terminate only this fixture's transport process, leaving the Node
        # and tool alive; reconnect must resume without a menu action.
        def transport_pid():
            for proc in Path("/proc").iterdir():
                try:
                    if not proc.name.isdigit() or proc.stat().st_uid != os.getuid():
                        continue
                    status = (proc / "status").read_text(errors="replace").splitlines()
                    parent = int(next(line.split(":", 1)[1] for line in status if line.startswith("PPid:")))
                    argv = (proc / "cmdline").read_bytes().split(b"\0")
                    if parent == self.daemon.pid and b"connect" in argv and str(node.socket).encode() in argv:
                        return int(proc.name)
                except (OSError, StopIteration):
                    continue
            return None
        previous = self.until(transport_pid)
        os.kill(previous, signal.SIGKILL)
        self.until(lambda: transport_pid() not in (None, previous))
        self.until(lambda: self.rpc("snapshot")["nodes"][0]["ready"])
        self.operation(node, agent, "send", text="NETWORK_RECONNECT_PROOF")
        ui.until(lambda: "NETWORK_RECONNECT_PROOF" in ui.pump())
        ui.send(b"AFTER_NETWORK_RECONNECT\r")
        ui.until(lambda: "AFTER_NETWORK_RECONNECT" in self.operation(node, agent, "capture")["stdout"])
        self.assertEqual(self.agent_record(node, agent)["launch_id"], launch)
        # Explicit Reboot is also a user-requested reconnect, not a takeover
        # by a background timer. Preserve the existing workflow.
        unused, list_y = ui.position("Agents")
        ui.mouse(5, list_y + 1, button=2)
        ui.click("More actions")
        ui.click("Reboot (fresh tool, same ID)")
        self.until(lambda: self.agent_record(node, agent)["launch_id"] != launch, timeout=20)
        ui.until(lambda: "Operation: ok" in ui.pump())
        ui.key(b"\x1b")
        ui.until(lambda: "TUI_READY_detachable" in ui.pump() and "Terminal detached" not in ui.pump(), timeout=20)
        ui.send(b"AFTER_EXPLICIT_REBOOT\r")
        ui.until(lambda: "AFTER_EXPLICIT_REBOOT" in self.operation(node, agent, "capture")["stdout"])

    def test_two_ui_owner_handoff_server_and_daemon_recovery(self):
        node = self.managed_node()
        self.start_daemon([node])
        agent = self.create_agent(node, "recoverable")
        first, second = UI(self), UI(self)
        first.click("recoverable")
        first.until(lambda: "TUI_READY_recoverable" in first.pump())
        second.click("recoverable")
        second.until(lambda: "Read-only:" in second.pump())
        second.send(b"MUST_NOT_WRITE\r")
        second.until(lambda: "read-only" in second.pump().lower())
        self.assertNotIn("MUST_NOT_WRITE", self.operation(node, agent, "capture")["stdout"])
        first.close()
        second.until(lambda: "Read-only:" not in second.pump())
        second.send(b"AFTER_HANDOFF\r")
        second.until(lambda: "AFTER_HANDOFF" in self.operation(node, agent, "capture")["stdout"])
        before = self.agent_record(node, agent)["launch_id"]
        node.stop()
        second.until(lambda: any(not n["ready"] for n in self.rpc("snapshot")["nodes"]))
        self.assertEqual(self.cached(agent)["status"], "alive")
        self.until(lambda: self.cached(agent)["stale"])
        node.start()
        self.until(lambda: self.rpc("snapshot")["nodes"][0]["ready"])
        self.operation(node, agent, "send", text="SERVER_RECONNECT_PROOF")
        second.until(lambda: "SERVER_RECONNECT_PROOF" in second.pump())
        second.send(b"AFTER_SERVER_RESTART\r")
        second.until(lambda: "AFTER_SERVER_RESTART" in self.operation(node, agent, "capture")["stdout"])
        old_epoch = self.rpc("snapshot")["epoch"]
        self.rpc("shutdown")
        self.daemon.wait(timeout=8)
        self.start_daemon([node])
        self.assertNotEqual(self.rpc("snapshot")["epoch"], old_epoch)
        self.operation(node, agent, "send", text="DAEMON_RECONNECT_PROOF")
        second.until(lambda: "DAEMON_RECONNECT_PROOF" in second.pump())
        second.send(b"AFTER_DAEMON_RESTART\r")
        second.until(lambda: "AFTER_DAEMON_RESTART" in self.operation(node, agent, "capture")["stdout"])
        self.assertEqual(self.agent_record(node, agent)["launch_id"], before)
        # Closing the last UI leaves the daemon and a future job operational.
        marker = self.base / "ran-without-ui"
        job = self.rpc("job.save", {"kind": "command", "next_due": int(time.time()) + 2,
            "argv": [sys.executable, "-c", "import pathlib;pathlib.Path(%r).touch()" % str(marker)]})
        second.close()
        self.until(marker.exists)
        self.assertIsNone(self.daemon.poll())
        self.assertTrue(self.rpc("job.history", {"id": job["id"]}))
        self.assertEqual(self.cached(agent)["status"], "alive")

    def test_live_transport_process_stalled_channel_is_unhealthy_and_recovers(self):
        a, b = self.managed_node("a", "b"), self.managed_node("b", "a")
        self.start_daemon([a, b])
        agent = self.create_agent(a, "health-kept")
        pause, process_id = self.base / "pause-transport", self.base / "transport.pid"
        proxy = self.base / "transport.py"
        proxy.write_text(
            "import os,sys,socket,select,time,pathlib\n"
            "pathlib.Path(sys.argv[3]).write_text(str(os.getpid()))\n"
            "s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1])\n"
            "while True:\n"
            " if pathlib.Path(sys.argv[2]).exists():time.sleep(.02);continue\n"
            " for fd in select.select([0,s],[],[],.05)[0]:\n"
            "  data=os.read(0,65536) if fd==0 else s.recv(65536)\n"
            "  if not data:sys.exit(0)\n"
            "  if fd==0:s.sendall(data)\n"
            "  else:os.write(1,data)\n")
        self.rpc("node.upsert", {"node_id": a.node_id, "token_file": str(self.tokens["c1"]),
            "command": [sys.executable, str(proxy), str(a.socket), str(pause), str(process_id)]})
        self.until(lambda: next(n for n in self.rpc("health")["nodes"] if n["node_id"] == a.node_id)["tunnel_health"] == "healthy")
        pause.touch()
        self.until(lambda: next(n for n in self.rpc("health")["nodes"] if n["node_id"] == a.node_id)["tunnel_health"] == "unhealthy", timeout=30)
        self.assertTrue(Path("/proc", process_id.read_text()).exists(), "transport was dead, not stalled")
        other = next(n for n in self.rpc("health")["nodes"] if n["node_id"] == b.node_id)
        self.assertEqual(other["tunnel_health"], "healthy")
        self.assertEqual(other["status_health"], "healthy")
        self.assertEqual(self.cached(agent)["status"], "alive")
        self.until(lambda: self.cached(agent)["stale"])
        pause.unlink()
        self.until(lambda: next(n for n in self.rpc("health")["nodes"] if n["node_id"] == a.node_id)["tunnel_health"] == "healthy", timeout=25)
        self.until(lambda: not self.cached(agent)["stale"])
        self.assertEqual(self.agent_record(a, agent)["status"], "alive")


if __name__ == "__main__":
    unittest.main()
