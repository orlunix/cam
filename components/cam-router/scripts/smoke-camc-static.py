#!/usr/bin/env python3
"""Check a native candidate in an empty Linux rootfs, without host libraries.

The verification harness needs Python, unshare, chroot and readelf on the host;
the candidate's rootfs contains only camc-rs and an empty private home. This
checks runtime independence, not distribution/architecture/kernel coverage.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tarfile
import time


def check(binary, management=False, archives=False, registry=False, maintenance=False, messages=False, schedules=False, legacy_remote=False, sdk=False):
    binary = Path(binary).resolve(strict=True)
    programs = {}
    for name in ("unshare", "chroot", "readelf"):
        programs[name] = shutil.which(name)
        if not programs[name]:
            raise RuntimeError("Host verification tool missing: " + name)
    for option, forbidden in (("-lW", "INTERP"), ("-dW", "NEEDED")):
        result = subprocess.run([programs["readelf"], option, str(binary)],
                                capture_output=True, text=True, timeout=10,
                                check=True)
        if forbidden in result.stdout:
            raise RuntimeError("Candidate is not fully static: " + forbidden)
    cases = [
        (["version"], False, 0),
        (["--help"], False, 0),
        (["run", "--help"], False, 0),
        (["--json", "list"], True, 0),
        (["status", "missing-agent"], True, 1),
        (["api", "default", "show", "--json"], True, 0),
        (["api", "default", "set", "glm52", "--tool", "codex"], True, 0),
        (["api", "default", "clear", "--tool", "codex"], True, 0),
        (["--json", "api", "list", "--all"], True, 0),
        (["--json", "api", "check"], True, 1),
    ]
    if maintenance:
        cases.extend([
            (["--json", "skills", "list"], True, 0),
            (["init"], True, 1),
            (["env", "check", "--tool", "missing-tool", "--json"], True, 0),
            (["heal", "--tmux"], True, 0),
            (["heal", "--agents"], True, 0),
            (["upgrade"], True, 1),
        ])
    if messages:
        cases.extend([
            (["msg", "--help"], True, 0),
            (["msg", "list"], True, 0),
            (["msg", "read", "--for", "missing", "--json"], True, 0),
            (["msg", "show", "missing"], True, 1),
            (["msg", "wait", "missing"], True, 1),
            (["msg", "reply", "missing", "-t", "reply"], True, 1),
            (["run", "--node", "remote"], True, 2),
        ])
    if schedules:
        cases.extend([
            (["cron", "--help"], True, 0),
            (["cron", "list"], True, 0),
            (["cron", "list", "--json"], True, 0),
            (["cron", "list", "--loop", "--owner", "missing", "--json"], True, 1),
            (["cron", "run", "missing"], True, 1),
            (["cron", "tick"], True, 0),
            (["cron", "add", "--host", "foreign", "--name", "portable", "--every", "1h", "--shell", "true"], True, 0),
            (["cron", "list", "--json"], True, 0),
            (["cron", "rm", "portable"], True, 0),
            (["_cron_scheduler", "wrong-generation"], True, 0),
        ])
    if legacy_remote:
        cases.extend([
            (["tunnel", "--help"], True, 0),
            (["tunnel", "status", "--json"], True, 0),
            (["tunnel", "agents"], True, 0),
            (["tunnel", "inbox"], True, 0),
            (["tunnel", "flush", "missing"], True, 1),
            (["--hub-drain"], True, 0),
            (["--hub-drain", "--bridge-id", "fixture"], True, 0),
            (["--hub-drain", "--bridge-id", "../bad"], True, 1),
            (["tunnel", "up", "--all"], True, 1),
            (["tunnel", "down", "--all"], True, 1),
            (["tunnel", "serve", "--port", "-1"], True, 1),
            (["tunnel", "serve", "--port", "65536"], True, 1),
            (["_tunnel_keep", "missing"], True, 1),
            (["_tunnel_exec", "list", "--json"], True, 0),
        ])
    if management:
        cases.extend([
            (["update", "rootfs-agent", "--name", "Native rootfs", "--auto-confirm", "true", "--tag", "native"], True, 0),
            (["update", "rootfs-agent", "--untag", "native"], True, 0),
            (["update", "rootfs-agent"], True, 1),
        ])
    if registry:
        cases.extend([
            (["prune"], True, 0),
            (["prune", "--orphans", "--dry-run"], True, 0),
            (["migrate", "rootfs-agent", "--to", "unsupported"], True, 2),
        ])
    if archives:
        cases.extend([
            (["archive", "rootfs-agent"], True, 0),
            (["archive", "list", "--json"], True, 0),
            (["archive", "info", "rootfs-agent"], True, 0),
            (["archive", "summary", "rootfs-agent", "--json"], True, 1),
            (["archive", "show", "rootfs-agent"], True, 1),
            (["archive", "rootfs-agent"], True, 0),
            (["archive", "list", "--json"], True, 0),
        ])
    rows = []
    with tempfile.TemporaryDirectory(prefix="camc-empty-rootfs-") as temporary:
        root = Path(temporary)
        (root / "bin").mkdir()
        (root / "home/camc-test/.cam").mkdir(parents=True)
        shutil.copy2(str(binary), str(root / "bin/camc-rs"))
        os.chmod(str(root / "bin/camc-rs"), 0o755)
        seeded = False
        for arguments, needs_home, expected in cases:
            if (arguments[:1] in (["update"], ["migrate"]) or arguments == ["archive", "rootfs-agent"]) and not seeded:
                (root / "home/camc-test/.cam/agents.json").write_text(json.dumps([{
                    "id": "rootfs-agent", "status": "alive", "state": "idle", "phase": "started",
                    "task": {"name": "Original", "tool": "pi", "tags": []},
                    "runtime": {"extension": {"preserve": True}},
                }]))
                seeded = True
            env = {"PATH": "/bin", "LANG": "C"}
            if needs_home:
                env["HOME"] = "/home/user"
            command = [programs["unshare"], "-Urm", "--", programs["chroot"],
                       str(root), "/bin/camc-rs"] + arguments
            before = {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
            result = subprocess.run(command, env=env, cwd="/", text=True,
                                    capture_output=True, timeout=15)
            row = dict(arguments=arguments, expected=expected,
                       code=result.returncode, stdout=result.stdout,
                       stderr=result.stderr)
            rows.append(row)
            if result.returncode != expected:
                raise RuntimeError(json.dumps(row, ensure_ascii=False))
            if arguments == ["--json", "list"] and json.loads(result.stdout) != []:
                raise RuntimeError("Empty registry did not produce []")
            if arguments == ["--json", "api", "check"] and json.loads(result.stdout).get("reachable") is not False:
                raise RuntimeError("Credential-free API check did not fail closed")
            if arguments[:1] in (["env"], ["init"], ["upgrade"]) or arguments in (["--json", "skills", "list"], ["heal", "--agents"]):
                assert before == {str(p): p.read_bytes() for p in root.rglob('*') if p.is_file()}
            if arguments == ["--json", "skills", "list"]:
                assert json.loads(result.stdout) and all(row['in_manifest'] for row in json.loads(result.stdout))
            if arguments[:1] == ["env"]:
                diagnostic = json.loads(result.stdout)
                assert diagnostic['source'] == 'current_env_fallback'
                assert diagnostic['resolved']['tool'] == 'missing-tool'
                assert any(row['level'] == 'error' for row in diagnostic['issues'])
            if arguments == ["heal", "--tmux"]:
                config = root/'home/camc-test/.cam/configs/tmux.conf'
                assert config.stat().st_mode & 0o777 == 0o600
                assert 'camc-template-version: 3' in config.read_text()
        if sdk:
            env = {"PATH":"/bin", "LANG":"C", "HOME":"/home/user",
                   "CAM_SERVER_WORKER_NODE":"rootfs-node",
                   "CAM_SERVER_WORKER_STATE":"/home/user/.cam/sdk-operations.db"}
            message = {"type":"message","version":1,"message_id":"sdk-rootfs-request",
                       "source":{"node_id":"source"},
                       "target":{"node_id":"rootfs-node","agent_id":"missing-sdk-agent"},
                       "operation":"agent.status","payload":{"args":{"json":True}},
                       "expires_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(time.time()+120))}
            previous = None
            for unused in range(2):
                command = [programs["unshare"], "-Urm", "--", programs["chroot"], str(root),
                           "/bin/camc-rs", "_sdk_worker"]
                result = subprocess.run(command, env=env, cwd="/", text=True, capture_output=True,
                                        input=json.dumps(message)+"\n", timeout=15)
                assert result.returncode == 0, result.stderr
                frames = [json.loads(line) for line in result.stdout.splitlines()]
                assert frames[0] == {"type":"backend.ready","version":1,"node_id":"rootfs-node"}
                assert len(frames) == 2 and frames[1]["type"] == "backend.result", frames
                answer = frames[1]["message"]
                assert answer["payload"]["exit_code"] == 1 and "AGENT_NOT_FOUND" in answer["payload"]["stderr"]
                if previous is not None:
                    assert answer == previous, "SDK request was not replayed from its durable result"
                previous = answer
                rows.append(dict(arguments=["_sdk_worker"], expected=0, code=0,
                                 stdout=result.stdout, stderr=result.stderr))
        if management:
            record = json.loads((root / "home/camc-test/.cam/agents.json").read_text())[0]
            assert record["task"]["name"] == "Native rootfs"
            assert record["task"]["auto_confirm"] is True and record["task"]["tags"] == []
            assert record["runtime"]["extension"] == {"preserve": True}
            assert record["status"] == "alive" and record["state"] == "idle"
        if archives:
            paths = list((root / "home/camc-test/.cam/archives").glob("*.tar.gz"))
            archive_rows = [row for row in rows if row["arguments"] == ["archive", "list", "--json"]]
            assert len(paths) == 2 and len(json.loads(archive_rows[-1]["stdout"])) == 2
            for path in paths:
                assert path.stat().st_mode & 0o777 == 0o600
                # Only the host harness has Python/tar. The chroot has neither.
                with tarfile.open(path, "r:gz") as archive:
                    manifest = json.load(archive.extractfile("MANIFEST.json"))
                    assert manifest["schema"] == "camc-archive/1"
                    for member in manifest["files"]:
                        content = archive.extractfile(member["path"]).read()
                        assert len(content) == member["size"]
                        assert hashlib.sha256(content).hexdigest() == member["sha256"]
                    assert json.load(archive.extractfile("agent.json"))["id"] == "rootfs-agent"
    return dict(binary=str(binary), passed=len(rows),
                rootfs="empty; only candidate and private HOME", cases=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--management", action="store_true", help="Also verify native task updates without host tools")
    parser.add_argument("--archives", action="store_true", help="Also verify native gzip/tar archive creation and reads without host tools")
    parser.add_argument("--registry", action="store_true", help="Also verify prune and rejected migrate requests without host tools")
    parser.add_argument("--maintenance", action="store_true", help="Verify bundled inventory, environment diagnostics and maintenance without host tools")
    parser.add_argument("--messages", action="store_true", help="Verify local mailbox reads and routing failures without host tools")
    parser.add_argument("--schedules", action="store_true", help="Verify scheduler CLI storage and failures without Python, /proc or host tools")
    parser.add_argument("--legacy-remote", action="store_true", help="Verify legacy mailbox drain and tunnel reads without host tools")
    parser.add_argument("--sdk", action="store_true", help="Verify native SDK worker, operation child and cached results without Python or /proc")
    args = parser.parse_args()
    result = check(args.binary, args.management, args.archives, args.registry, args.maintenance, args.messages, args.schedules, args.legacy_remote, args.sdk)
    text = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        args.output.write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
