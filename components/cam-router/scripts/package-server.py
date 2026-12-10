#!/usr/bin/env python3
"""Build-time packaging of credential-free native Server + camc SDK binaries."""
import hashlib
import io
import json
from pathlib import Path
import os
import platform
import re
import sys
import subprocess
import tarfile


def package(binary, destination, target, camc=None):
    root = Path(__file__).resolve().parents[3]
    binary = Path(binary)
    version = re.search(r'^version = "([^"]+)"',
                        (root / 'components/cam-router/crates/cam-server/Cargo.toml').read_text(), re.M).group(1)
    camc = Path(camc or os.environ.get('CAMC_NATIVE_BINARY') or binary.with_name('camc-rs'))
    if not camc.is_file() or camc.read_bytes()[:4] != b'\x7fELF':
        raise ValueError('package needs the matching native camc-rs binary; pass its path as argument 4')
    policy = json.loads((root / 'components/cam-router/crates/cam-core/assets/maintenance-policy.json').read_text())
    cli_version = policy['source_version']
    machines = {'x86_64': 62, 'aarch64': 183, 'riscv64gc': 243, 'riscv64': 243}
    arch = target.split('-')[0]
    payload = camc.read_bytes()
    byteorder = 'little' if payload[5] == 1 else 'big'
    if int.from_bytes(payload[18:20], byteorder) != machines.get(arch):
        raise ValueError('camc binary does not match target CPU')
    if arch == platform.machine():
        output = subprocess.check_output([str(camc), 'version'], universal_newlines=True, timeout=8)
        actual = re.search(r'^camc v(\d+\.\d+\.\d+)(?:\s|$)', output, re.M)
        if not actual or actual.group(1) != cli_version:
            raise ValueError('native camc and embedded SDK versions differ')
    entries = [('cam-server', Path(binary)), ('camc', camc)]
    destination = Path(destination)
    with tarfile.open(str(destination), 'w', format=tarfile.USTAR_FORMAT) as archive:
        for name, path in entries:
            data = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o700 if name in ('cam-server', 'camc') else 0o600
            archive.addfile(info, io.BytesIO(data))
    data = destination.read_bytes()
    manifest = dict(version=version, target=target, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                    camc_version=cli_version, sdk_version=cli_version, camc_engine='rust',
                    camc_sha256=hashlib.sha256(camc.read_bytes()).hexdigest(),
                    server_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    Path(str(destination) + '.json').write_text(json.dumps(manifest, indent=2) + '\n')


if __name__ == '__main__':
    package(*sys.argv[1:])
