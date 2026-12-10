#!/usr/bin/env python3
"""Compare equivalent native/legacy read commands using one private tmux.

Runs no AI tool, allocates no queue, touches no real registry, and always kills
its own tmux server. Results describe these operations, not end-to-end tool/LSF
startup. Both artifacts should be on the same filesystem for a fair comparison.
"""
import argparse
import ctypes
import json
import math
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time


def run(command, env):
    start = time.perf_counter()
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    elapsed = (time.perf_counter() - start) * 1000
    if result.returncode:
        raise RuntimeError("benchmark command failed: {}: {}".format(command, result.stderr.decode(errors="replace")))
    return elapsed, result.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--include-run", action="store_true", help="also measure shell-first local run return using a disposable stand-in tool")
    args = parser.parse_args()
    if args.samples < 1 or args.warmups < 0:
        parser.error("samples must be positive and warmups nonnegative")
    binaries = {"legacy": str(args.legacy.resolve()), "native": str(args.native.resolve())}
    tmux = shutil.which("tmux")
    if not tmux:
        parser.error("tmux is required")
    cases = {
        "version": ["version"], "help": ["--help"], "run_help": ["run", "--help"],
        "history_json": ["--json", "history"],
        "list_json": ["--json", "list"],
        "status_json": ["--json", "status", "abcd1234"],
        "status_hash": ["status", "--hash", "missing"],
        "capture_plain": ["capture", "abcd1234", "--lines", "50"],
        "capture": ["--json", "capture", "abcd1234", "--lines", "50"],
        "capture_no_fast_path": ["--json", "capture", "abcd1234", "--lines", "50", "--no-fast-path"],
    }
    durations = {case: {name: [] for name in binaries} for case in cases}
    with tempfile.TemporaryDirectory(prefix="crb-") as root:
        root = Path(root)
        home = root / "home"
        home.mkdir()
        state = root / "state"
        state.mkdir()
        (home / ".cam").symlink_to(state, target_is_directory=True)
        sockets = home / ".local/share/cam/sockets"
        sockets.mkdir(parents=True)
        socket = sockets / "fixture.sock"
        (state / "agents.json").write_text(json.dumps([{
            "id": "abcd1234", "name": "benchmark", "status": "alive", "state": "idle",
            "tmux_session": "fixture", "tmux_bin": tmux}], indent=2))
        (state / "events.jsonl").write_text(json.dumps({
            "agent_id": "abcd1234", "ts": "2026-01-01T00:00:00Z", "type": "monitor_start", "detail": {}}) + "\n")
        env = dict(os.environ, HOME=str(home))
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        try:
            subprocess.run([tmux, "-u", "-S", str(socket), "-f", "/dev/null", "new-session", "-d",
                            "-s", "fixture", "-x", "120", "-y", "40",
                            "printf '%s\\n' NATIVE_BENCH_READY; exec /bin/sh"], env=env, check=True)
            for _ in range(100):
                capture = subprocess.check_output([tmux, "-S", str(socket), "capture-pane", "-p", "-t", "fixture:0.0"],env=env)
                if b"NATIVE_BENCH_READY" in capture:
                    break
                time.sleep(0.02)
            else:
                raise RuntimeError("benchmark shell did not become ready")
            for case, argv in cases.items():
                outputs = {}
                for name, binary in binaries.items():
                    for _ in range(args.warmups):
                        run([binary] + argv, env)
                    _, outputs[name] = run([binary] + argv, env)
                if case in ("history_json", "list_json", "status_json", "status_hash", "capture", "capture_no_fast_path"):
                    if json.loads(outputs["legacy"]) != json.loads(outputs["native"]):
                        raise RuntimeError("different semantic output for " + case)
                elif case == "capture_plain" and outputs["legacy"] != outputs["native"]:
                    raise RuntimeError("different terminal text for plain capture")
            randomizer = random.Random(20261029)
            schedule = [(case, name) for _ in range(args.samples) for case in cases for name in binaries]
            randomizer.shuffle(schedule)
            for case, name in schedule:
                elapsed, _ = run([binaries[name]] + cases[case], env)
                durations[case][name].append(elapsed)
            if args.include_run:
                durations["run_shell_return"] = {name: [] for name in binaries}
                launches = [name for _ in range(args.samples) for name in binaries]
                randomizer.shuffle(launches)
                for index, name in enumerate(launches):
                    launch_home = root / ("launch-%s-%d" % (name, index))
                    tool_dir = launch_home / "bin"
                    tool_dir.mkdir(parents=True)
                    tool = tool_dir / "camc-benchmark-tool"
                    tool.write_text("#!/bin/sh\nprintf 'CAMC_LAUNCH_BENCH_READY\\n'\nwhile IFS= read -r line; do :; done\n")
                    tool.chmod(0o700)
                    launch_env = dict(env, HOME=str(launch_home))
                    try:
                        elapsed, _ = run([binaries[name], "run", "--tool", tool.name,
                                          "--tool-dir", str(tool_dir), "--path", str(launch_home),
                                          "--tool-launcher", "none", "--no-default-api"], launch_env)
                        records = json.loads((launch_home / ".cam" / "agents.json").read_text())
                        if len(records) != 1 or records[0].get("status") != "alive":
                            raise RuntimeError("run did not create its disposable agent")
                        socket_path = records[0]["tmux_socket"]
                        if subprocess.run([tmux, "-S", socket_path, "has-session"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
                            raise RuntimeError("run returned without a live tmux session")
                        durations["run_shell_return"][name].append(elapsed)
                    finally:
                        registry = launch_home / ".cam" / "agents.json"
                        records = json.loads(registry.read_text()) if registry.exists() else []
                        for record in records:
                            # Only this isolated registry is eligible for cleanup.
                            cleanup = subprocess.run([binaries[name], "kill", record["id"]],env=launch_env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30)
                            if cleanup.returncode:
                                raise RuntimeError("disposable launch cleanup failed: " + cleanup.stderr.decode(errors="replace"))
        finally:
            subprocess.run([tmux, "-S", str(socket), "kill-server"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    report = {"samples": args.samples, "warmups": args.warmups, "units": "ms",
              "kernel": platform.release(), "architecture": platform.machine(),
              "python_runner": sys.version, "binaries": binaries, "results": {},
              "cleanup": "private tmux and optional launch sessions killed; temporary homes/registries removed",
              "run_measurement": "CLI return after shell creation; excludes tool readiness and LSF waiting" if args.include_run else None}
    for case, values in durations.items():
        row = {}
        for name, samples in values.items():
            row[name] = {"median": statistics.median(samples), "p95": sorted(samples)[math.ceil(len(samples)*0.95)-1],
                         "samples": samples}
        row["median_speedup"] = row["legacy"]["median"] / row["native"]["median"]
        report["results"][case] = row
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({case: {"legacy_ms": row["legacy"]["median"], "native_ms": row["native"]["median"],
                             "speedup": row["median_speedup"]} for case, row in report["results"].items()},indent=2))


def reap_children():
    """Reap detached fixture helpers, and fail if cleanup left a live child."""
    deadline = time.monotonic() + 6
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if not pid:
            if time.monotonic() >= deadline:
                raise RuntimeError("benchmark fixture child survived cleanup")
            time.sleep(.05)


if __name__ == "__main__":
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:
        raise RuntimeError("benchmark requires a Linux child subreaper")
    try:
        main()
    finally:
        reap_children()
