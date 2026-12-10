#!/usr/bin/env python3
"""Check tracked publication inputs for private material and generated assets."""
import argparse
from pathlib import Path
import re
import subprocess
import sys

RULES = (
    ("private key", re.compile(br"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("credential URL", re.compile(br"https?://[^\s/:]+:[^\s/@]+@")),
    ("service credential", re.compile(br"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|AKIA[A-Z0-9]{16}|sk-(?:proj-)?[A-Za-z0-9_-]{40,})\b")),
    ("private home", re.compile(br"/home/(?!user(?:/|\b)|testuser(?:/|\b)|exampleuser(?:/|\b))[A-Za-z0-9_.-]+")),
    ("merge conflict", re.compile(br"^(?:<<<<<<< |>>>>>>> )", re.M)),
)
FORBIDDEN_PARTS = {"node_modules", "__pycache__", ".cam-images", ".codex", ".aws"}
FORBIDDEN_SUFFIXES = {".keystore", ".p12", ".p8", ".pem", ".key", ".db", ".sqlite", ".jsonl", ".apk", ".msi", ".dmg", ".bundle"}


def inspect(root, names):
    findings = []
    for name in names:
        relative = Path(name)
        path = root / relative
        if not path.is_file() or path.is_symlink():
            continue
        if any(part in FORBIDDEN_PARTS for part in relative.parts) or relative.suffix in FORBIDDEN_SUFFIXES:
            findings.append((name, "private/generated file"))
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue  # Binary dependencies/icons require their own provenance review.
        for label, expression in RULES:
            if expression.search(data):
                findings.append((name, label))
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args()
    root = Path(args.root).resolve()
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=str(root)).decode().split("\0")
    findings = inspect(root, filter(None, names))
    for name, label in findings:
        print("%s: %s" % (name, label))  # Never print matched contents.
    print("Publication check: %d findings" % len(findings))
    return int(bool(findings))


if __name__ == "__main__":
    sys.exit(main())
