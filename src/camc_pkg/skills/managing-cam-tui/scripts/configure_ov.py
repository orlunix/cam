#!/usr/bin/env python3
"""Prepare this user's TUI provider and verify OV without exposing credentials.

Python 3.6+, stdlib only. Enrollment/plugins belong to ov-join. This helper
only writes the selected provider settings and makes read-only provider calls.
"""
import argparse
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import sys
import tempfile
import time

DEFAULT_ARGV = ["/opt/cam/shared/tools/node/latest/bin/node",
                "/opt/cam/shared/tools/openviking/marketplace/ov-mem/bin/ov.mjs",
                "provider", "--stdio"]


def load(path):
    if not path.exists():
        return {}
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("configuration must be a private regular file owned by this user")
    if info.st_size > 65536:
        raise ValueError("configuration is too large")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError("configuration must be a JSON object")
    return value


def atomic_json(path, value):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise ValueError("provider settings must not be a symbolic link")
    fd, temporary = tempfile.mkstemp(prefix=".ov-provider-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def provider_environment(argv):
    env = {key: os.environ[key] for key in
           ["HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "TMPDIR", "XDG_CONFIG_HOME"]
           if key in os.environ}
    # Match the explicit env wrapper used by the TUI settings page. Never
    # inspect/print another user's files or infer credentials from CAM tokens.
    if argv and Path(argv[0]).name == "env":
        for arg in argv[1:]:
            if "=" not in arg:
                break
            key, value = arg.split("=", 1)
            if key in ["HOME", "OPENVIKING_CLI_CONFIG_FILE", "OV_V1_URL", "TEAM_MEM_HOME"]:
                env[key] = value
    return env


def check(argv, env):
    process = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    buffer = bytearray()
    def request(method, timeout):
        identity = method
        process.stdin.write((json.dumps({"v": 1, "id": identity,
                                        "method": method, "params": {}}) + "\n").encode())
        process.stdin.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b"\n" in buffer:
                line, rest = buffer.split(b"\n", 1)
                buffer[:] = rest
                response = json.loads(line)
                if response.get("id") == identity:
                    if response.get("error"):
                        raise ValueError("OV provider refused the connection; check key and Server")
                    return response.get("result", {})
            elif select.select([process.stdout], [], [], min(.2, max(0, deadline-time.monotonic())))[0]:
                data = os.read(process.stdout.fileno(), 65536)
                if not data:
                    raise ValueError("OV provider exited")
                buffer.extend(data)
                if len(buffer) > 256 * 1024:
                    raise ValueError("OV provider response is too large")
        raise ValueError("OV connection check timed out")
    try:
        hello = request("hello", 3)
        if hello.get("protocol") != "ov-provider/1":
            raise ValueError("unsupported OV provider protocol")
        health = request("health.get", 5)
        if not health.get("ok"):
            raise ValueError("OV service is not healthy")
        identity = request("identity.get", 5)
        account = identity.get("user")
        if not isinstance(account, str) or not account:
            raise ValueError("OV did not return an account")
        return account
    finally:
        process.stdin.close()
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-dir", type=Path,
                        default=Path.home()/".config/cam-teams-preview"/socket.gethostname())
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--enable", action="store_true", help="explicitly re-enable a saved disabled provider")
    parser.add_argument("--provider-argv-json", help="optional executable argv, never credentials")
    args = parser.parse_args(argv)
    path = args.settings_dir / "teams-provider.json"
    result = {"settings_file": str(path), "changed": False, "key_present": False}
    try:
        config = load(path)
        if config.get("enabled") is False and config.get("argv") and not args.enable:
            result.update(status="disabled", reason="saved OV opt-out retained")
            return result, 0
        command = json.loads(args.provider_argv_json) if args.provider_argv_json else config.get("argv") or DEFAULT_ARGV
        if (not isinstance(command, list) or not command or
                not all(isinstance(v, str) and v and "\0" not in v for v in command)):
            raise ValueError("invalid provider argv")
        prepared = dict(config, enabled=True, argv=command)
        if not args.check_only and prepared != config:
            atomic_json(path, prepared)
            result["changed"] = True
        env = provider_environment(command)
        key_file = Path(env.get("OPENVIKING_CLI_CONFIG_FILE") or str(Path(env.get("HOME", str(Path.home())))/".openviking/ovcli.conf"))
        credentials = load(key_file)
        result["key_present"] = bool(credentials.get("api_key"))
        if not result["key_present"]:
            result.update(status="blocked", reason="OV key missing; run the current user's ov-join setup")
            return result, 2
        result.update(status="ready", account=check(command, env))
        return result, 0
    except Exception:
        # Never echo exception text, provider output, argv or credential JSON.
        result.update(status="unavailable", reason="OV setup/check failed; inspect configuration permissions, provider installation, Server and key status")
        return result, 2


if __name__ == "__main__":
    result, code = main()
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(code)
