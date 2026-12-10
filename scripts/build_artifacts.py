#!/usr/bin/env python3
"""Build the canonical standalone CLI without modifying its source version."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re


def build(destination):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("camc_builder", str(root / "build_camc.py"))
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o755)
    payload = builder.build().encode("utf-8")
    path = destination / "camc"
    path.write_bytes(payload)
    path.chmod(0o755)
    version = re.search(br'__version__ = "([0-9.]+)"', payload).group(1).decode("ascii")
    manifest = {"format": 1, "engine": "python", "version": version,
                "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
    (destination / "camc.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (destination / "camc.json").chmod(0o644)
    print(json.dumps(manifest, sort_keys=True))
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(Path(__file__).resolve().parents[1] / "dist"))
    build(parser.parse_args().output)
