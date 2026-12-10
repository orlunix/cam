#!/usr/bin/env python3
"""Validate and stage one matching CLI/Server resource set for client builds."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil


def stage(directory, root=None):
    directory = Path(directory)
    root = Path(root) if root else Path(__file__).resolve().parents[1]
    entries = []
    for name in ("camc", "cam-server.bundle"):
        payload = (directory / name).read_bytes()
        manifest = json.loads((directory / (name + ".json")).read_text())
        if manifest.get("size") != len(payload) or manifest.get("sha256") != hashlib.sha256(payload).hexdigest():
            raise ValueError("resource checksum mismatch: " + name)
        entries.append((name, manifest))
    if entries[0][1].get("version") != entries[1][1].get("camc_version"):
        raise ValueError("CLI and Server SDK versions differ")
    if entries[1][1].get("camc_sha256") != entries[0][1].get("sha256"):
        raise ValueError("Server bundle contains another CLI")
    for name, _manifest in entries:
        target = root / ("dist" if name == "camc" else "apps/cam-desktop/resources/cam-server")
        target.mkdir(parents=True, exist_ok=True)
        target.chmod(0o755)
        for suffix in ("", ".json"):
            shutil.copyfile(str(directory / (name + suffix)), str(target / (name + suffix)))
            (target / (name + suffix)).chmod(0o644)
    (root / "dist/camc").chmod(0o755)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    stage(parser.parse_args().directory)
