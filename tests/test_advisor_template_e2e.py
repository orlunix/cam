"""Real tmux/run/scheduling transports with a deterministic tool, no model claims."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

import pytest

from test_cam_server_protocol import standalone_camc
from test_advisor_template import TEMPLATE


@pytest.mark.skipif(not shutil.which("tmux"), reason="requires tmux")
@pytest.mark.parametrize("mode", ["loop", "cron"])
def test_template_uses_normal_run_schedule_delivery_and_cleanup(standalone_camc, tmp_path, mode):
    home, runtime = tmp_path / "home", tmp_path / "runtime"
    cam = home / ".cam"
    for relative in ("logs", "archives", "cron/logs", "cron/archive", "configs"):
        (cam / relative).mkdir(parents=True, mode=0o700)
    runtime.mkdir(mode=0o700)
    artifact = cam / "camc"
    shutil.copyfile(str(standalone_camc), str(artifact)); artifact.chmod(0o700)
    (cam / "configs/codex.toml").write_text(
        '[monitor]\nidle_stable_seconds = 1\nhealth_check_interval = 1\n')
    env = dict(os.environ, HOME=str(home), SHELL="/bin/sh", TMPDIR=str(runtime),
               CAMC_DATA_DIR=str(tmp_path / "data"), CAMC_PRELUDE_DISABLE="all")
    for key in list(env):
        if key.startswith(("CAMC_AGENT", "CAMC_MESSAGE", "CAM_SERVER", "CAM_CLIENT")) or key in (
                "TMUX", "TMUX_PANE", "CLAUDECODE", "CODEX_HOME"):
            env.pop(key, None)
    def cli(*args):
        result = subprocess.run([sys.executable, str(artifact)] + list(args), cwd=str(home), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=40)
        assert result.returncode == 0, (args, result.stdout[-2000:], result.stderr[-2000:])
        return result.stdout
    def records():
        path = cam / "agents.json"
        return json.loads(path.read_text()) if path.exists() else []
    def until(check, timeout=45):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.2)
        raise AssertionError("template transport timed out: %s" % records())
    bin_dir = tmp_path / "bin"; bin_dir.mkdir()
    fixture = bin_dir / "codex"
    fixture.write_text("#!/bin/sh\nif [ \"${1:-}\" = --version ]; then echo codex-fixture-1; exit 0; fi\nexec " +
        " ".join(shlex.quote(value) for value in [sys.executable, "-u", "-c",
          "import sys; print('> TEMPLATE_READY',flush=True); "
          "[print('RECEIVED '+line.strip()+'\\n> ',flush=True) for line in sys.stdin]"]) + "\n")
    fixture.chmod(0o700)
    work = tmp_path / "advisor"
    shutil.copytree(str(TEMPLATE), str(work)); work.chmod(0o700)
    settings = json.loads((work / "template.json").read_text())
    settings["targets"] = [{"address": "fixture-node:1234abcd"}]
    settings["loop"]["enabled"] = mode == "loop"
    settings["cron"]["enabled"] = mode == "cron"
    (work / "template.json").write_text(json.dumps(settings))
    identity = None
    try:
        cli("run", "--tool", "codex", "--tool-dir", str(bin_dir), "--name", "template-advisor",
            "--path", str(work), "--tool-launcher", "none", "--no-default-api",
            "--system-file", str(work / settings["prompt_file"]), "Initialize the editable template.")
        identity = until(lambda: next(iter(records()), {}).get("id"))
        until(lambda: any(row["id"] == identity and row.get("phase") == "started" and
                         row.get("state") == "idle" for row in records()))
        assert (work / "AGENTS.md").read_text().count("# Advisor") == 1
        assert (work / "prompt.md").read_text().strip() in (work / "AGENTS.md").read_text()
        config = settings[mode]
        prompt = (work / config["prompt_file"]).read_text() + "\nTEMPLATE_WAKE_" + mode
        (work / config["prompt_file"]).write_text(prompt)
        common = ["--name", config["name"], "--every", config["every"], "--no-expire",
                  "--max-attempts", str(config["max_attempts"])]
        if mode == "loop":
            cli("cron", "add", "--loop", "--owner", identity, *common,
                "--prompt-file", str(work / config["prompt_file"]))
            schedule_file = cam / "loops" / identity / "agent.loop.json"
            state = json.loads(schedule_file.read_text())
            assert state["loops"][0]["action"]["text"] == prompt
            schedule = state["loops"][0]["schedule"]
        else:
            cli("cron", "add", *common, "--timeout", str(config["timeout"]), "--",
                sys.executable, str(artifact), "msg", "send", identity, "--no-wait", "--text", prompt)
            schedule_file = next((cam / "cron/jobs.d").glob("*.json"))
            state = json.loads(schedule_file.read_text())
            schedule = state["schedule"]
        # This is a transport smoke test, not an elapsed-timer claim.
        schedule["next_due_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        schedule_file.write_text(json.dumps(state))
        cli("cron", "tick")
        until(lambda: "TEMPLATE_WAKE_" + mode in cli("capture", identity, "--lines", "200"))
        if mode == "loop":
            cli("cron", "rm", "--loop", "--owner", identity, config["name"])
            assert json.loads(schedule_file.read_text())["loops"] == []
        else:
            until(lambda: json.loads(schedule_file.read_text())["state"].get("last_status") == "exit_0")
            cli("cron", "rm", config["name"])
            assert not schedule_file.exists()
        assert json.loads((work / "progress.json").read_text()) == {"targets": {}}
        # A received prompt alone is not a reviewed target or completed repair.
        cli("stop", identity)
        assert next(row for row in records() if row["id"] == identity)["status"] == "dead"
    finally:
        if identity:
            try:
                cli("cron", "rm", "--loop", "--owner", identity, "advisor-review") if mode == "loop" else cli("cron", "rm", "advisor-review")
            except AssertionError:
                pass  # It may already have been removed by the successful path.
        for row in records():
            cli("rm", row["id"])
        scheduler = runtime / ("camc-%d" % os.getuid()) / "cron/state.json"
        if scheduler.exists():
            state = json.loads(scheduler.read_text())
            pid = state.get("pid")
            cmdline = Path("/proc/%s/cmdline" % pid)
            if pid and cmdline.exists() and state["generation"].encode() in cmdline.read_bytes():
                os.kill(pid, signal.SIGTERM)
        assert records() == []
