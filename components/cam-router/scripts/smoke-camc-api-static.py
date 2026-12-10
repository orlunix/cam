#!/usr/bin/env python3
"""Run actual API transport fixtures inside a minimal Linux rootfs.

Host tools drive the tests. The native process sees its static binary, a bound
private fixture HOME (including synthetic CA files), and /etc/hosts. No Python,
shell, OpenSSL or shared libraries are present after chroot. Only loopback
fixtures are contacted; this is not a distribution or real-provider test.
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile


def check(binary):
    binary = Path(binary).resolve(strict=True)
    programs = {name: shutil.which(name) for name in ("unshare", "chroot", "mount", "mkdir", "sh", "readelf")}
    if not all(programs.values()):
        raise RuntimeError("Required host verification tools: " + repr(programs))
    for flag, forbidden in (("-lW", "INTERP"), ("-dW", "NEEDED")):
        if forbidden in subprocess.check_output([programs["readelf"], flag, str(binary)], text=True):
            raise RuntimeError("API candidate is not static: " + forbidden)
    fixture = Path(__file__).resolve().parents[1] / "crates/camc/tests/support/api_transport.py"
    source = Path(__file__).resolve().parents[3] / "src"
    rows = []
    with tempfile.TemporaryDirectory(prefix="camc-api-rootfs-") as temporary:
        temporary = Path(temporary)
        root = temporary / "root"
        (root / "bin").mkdir(parents=True)
        (root / "etc").mkdir()
        (root / "etc/hosts").write_text("127.0.0.1 localhost\n::1 localhost\n")
        shutil.copy2(binary, root / "bin/camc-rs")
        (root / "bin/camc-rs").chmod(0o755)
        wrapper = temporary / "native-in-rootfs"
        inner = ('set -eu\nroot=$1\nshift\n' + shlex.quote(programs["mount"]) +
                 ' --bind "$HOME" "$root$HOME"\nexec ' + shlex.quote(programs["chroot"]) +
                 ' "$root" /bin/camc-rs "$@"\n')
        wrapper.write_text("#!" + programs["sh"] + "\nset -eu\nroot=" + shlex.quote(str(root)) + "\n" +
                           'case "$HOME" in /tmp/camc-api-net-*) ;; *) exit 2 ;; esac\n' +
                           shlex.quote(programs["mkdir"]) + ' -p "$root$HOME"\nexec ' +
                           shlex.quote(programs["unshare"]) + ' -Urm -- ' + shlex.quote(programs["sh"]) +
                           ' -c ' + shlex.quote(inner) + ' _ "$root" "$@"\n')
        wrapper.chmod(0o700)
        for mode in ("proxy", "catalog", "tls"):
            result = subprocess.run([sys.executable, "-B", str(fixture), str(wrapper), mode, str(source)],
                                    capture_output=True, text=True, timeout=100)
            row = dict(mode=mode, code=result.returncode, stdout=result.stdout, stderr=result.stderr)
            rows.append(row)
            if result.returncode or result.stdout.strip() != "PASS " + mode:
                raise RuntimeError(json.dumps(row))
    return dict(binary=str(binary), passed=len(rows),
                rootfs="static candidate, private fixture HOME/CA files, and /etc/hosts; no interpreter, OpenSSL or shared libraries",
                network="host loopback fixtures only", cases=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(check(args.binary), indent=2) + "\n"
    if args.output:
        args.output.write_text(report)
    print(report, end="")


if __name__ == "__main__":
    main()
