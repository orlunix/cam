#!/usr/bin/env python3
"""Fail a release whose CLI, SDK, or required fix sources disagree (Python 3.6)."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import sys
import tarfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check(cli, bundle, source_root, required, version):
    cli, bundle, source_root = map(Path, (cli, bundle, source_root))
    payload = cli.read_bytes()
    tree = ast.parse(payload.decode("utf-8"), filename=str(cli))
    fingerprints = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "_CAMC_SOURCE_SHA256"
                for t in node.targets):
            fingerprints = ast.literal_eval(node.value)
    if not isinstance(fingerprints, dict) or not fingerprints:
        raise ValueError("CLI lacks build-source fingerprints; refusing unverified release")
    manifest = json.loads(Path(str(bundle) + ".json").read_text())
    if (manifest.get("sha256") != digest(bundle.read_bytes()) or
            manifest.get("size") != bundle.stat().st_size or
            manifest.get("camc_sha256") != digest(payload)):
        raise ValueError("release manifest/checksum mismatch")
    for key in ("camc_version", "sdk_version"):
        if manifest.get(key) != version:
            raise ValueError("release %s differs from requested version" % key)
    with tarfile.open(str(bundle)) as archive:
        def read(name):
            member = archive.getmember(name)
            if not member.isfile():
                raise ValueError("non-file release member: " + name)
            return archive.extractfile(member).read()

        if read("camc") != payload:
            raise ValueError("bundle CLI differs from tested CLI")
        sdk_init = read("sdk/camc_pkg/__init__.py").decode("utf-8")
        match = re.search(r'^__version__ = "([^"]+)"$', sdk_init, re.M)
        if not match or match.group(1) != version:
            raise ValueError("SDK source version mismatch")
        cli_match = re.search(r'^__version__ = "([^"]+)"$',
                              payload.decode("utf-8"), re.M)
        if not cli_match or cli_match.group(1) != version:
            raise ValueError("CLI source version mismatch")
        for name, expected in fingerprints.items():
            if not isinstance(name, str) or not name.startswith("camc_pkg/") or ".." in name.split("/"):
                raise ValueError("invalid build-source name")
            if digest(read("sdk/" + name)) != expected:
                raise ValueError("CLI/SDK source mismatch: " + name)
        for name in required:
            expected = fingerprints.get(name)
            if not expected or digest((source_root / name).read_bytes()) != expected:
                raise ValueError("required fix omitted or stale: " + name)
    return {"ok": True, "version": version, "cli_sha256": digest(payload),
            "sdk_modules_checked": len(fingerprints), "required_sources": required,
            "behavior_tests": "separate gate; fingerprints alone do not verify behavior"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--require", action="append", required=True,
                        help="required source relative to --source-root; repeatable")
    parser.add_argument("--version", required=True)
    args = parser.parse_args()
    try:
        result = check(args.cli, args.bundle, args.source_root, args.require, args.version)
    except (OSError, ValueError, KeyError, SyntaxError, tarfile.TarError) as exc:
        print("RELEASE CHECK FAILED: " + str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
