#!/usr/bin/env python3
"""Describe a static Linux camc for clients that cannot execute Linux binaries.

The sidecar travels beside the binary as <binary>.json. It is build metadata,
not a runtime dependency of camc. Clients validate it against the complete ELF.
"""
import hashlib
import json
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile


def package(binary, destination, target):
    binary, destination = Path(binary).resolve(), Path(destination)
    data = binary.read_bytes()
    machines = {'x86_64': 62, 'aarch64': 183, 'riscv64gc': 243}
    arch = target.split('-')[0]
    if target != arch + '-unknown-linux-musl' or arch not in machines:
        raise ValueError('unsupported static Linux target')
    if len(data) < 20 or data[:6] != b'\x7fELF\x02\x01' or int.from_bytes(data[18:20], 'little') != machines[arch]:
        raise ValueError('binary does not match target CPU')
    headers = subprocess.check_output(['readelf', '-lW', str(binary)], text=True)
    dynamic = subprocess.check_output(['readelf', '-dW', str(binary)], text=True)
    if 'INTERP' in headers or '(NEEDED)' in dynamic:
        raise ValueError('refusing dynamically linked camc')
    root = Path(__file__).resolve().parents[1]
    version = json.loads((root / 'crates/cam-core/assets/maintenance-policy.json').read_text())['source_version']
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('invalid source version')
    if arch == platform.machine():
        with tempfile.TemporaryDirectory(prefix='camc-version-metadata-') as home:
            output = subprocess.check_output([str(binary), 'version'], text=True, timeout=8,
                                             env={'HOME': home, 'PATH': '', 'LANG': 'C'})
        actual = re.search(r'^camc v(\d+\.\d+\.\d+)(?:\s|$)', output, re.M)
        if not actual or actual.group(1) != version:
            raise ValueError('camc and checkout versions differ')
    metadata = dict(format=1, engine='rust', version=version, target=target,
                    size=len(data), sha256=hashlib.sha256(data).hexdigest())
    destination.write_text(json.dumps(metadata, indent=2) + '\n')


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit('usage: package-camc.py BINARY SIDECAR TARGET')
    package(*sys.argv[1:])
