"""Health checks against the existing disposable mutual-TLS Server fixture."""
import json
import os
from pathlib import Path
import subprocess

from advisor_test_support import ADVISOR_SOURCE, CAMC_SOURCE
from advisor import core as health
from advisor.adapters import camc as camc_adapter
from camc_pkg import server_tcp
from test_cam_server_protocol import ipc  # noqa: F401 - pytest fixture
from test_cam_server_tcp import tcp  # noqa: F401 - pytest fixture


def test_enabled_tcp_health_uses_real_mtls_and_detects_stopped_listener(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    collector = camc_adapter.Collector(dict(health.DEFAULTS, home=str(ipc.home)), proc={})
    collector.host = 'localhost'
    assert collector.tcp() == {'status': 'responsive'}
    assert not collector.findings
    # Exercise the same TLS collector with the system Python (3.6 on SITE-A),
    # while the fixture harness may require a newer pytest interpreter.
    probe = ('import json,sys; from advisor.adapters.camc import Collector,DEFAULTS; '
             'c=Collector(dict(DEFAULTS,home=sys.argv[1])); c.host="localhost"; '
             'print(json.dumps(c.tcp()))')
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ADVISOR_SOURCE), str(CAMC_SOURCE))))
    output = subprocess.check_output(['/bin/python3', '-c', probe, str(ipc.home)], env=env, timeout=5)
    assert json.loads(output) == {'status': 'responsive'}
    server_tcp.stop(str(root), 'localhost')
    assert collector.tcp() == {'status': 'unknown'}
    assert [f['id'] for f in collector.findings] == ['tcp/unreachable']
    assert not ipc.messages


def test_enabled_tcp_health_rejects_wrong_node_context(tcp):
    ipc, root, receipt, endpoint, cfg = tcp
    cfg = server_tcp.read(receipt['connection_file'])
    cfg['node_id'] = 'wrong-node'
    server_tcp.write(receipt['connection_file'], cfg)
    collector = camc_adapter.Collector(dict(health.DEFAULTS, home=str(ipc.home)), proc={})
    collector.host = 'localhost'
    assert collector.tcp() == {'status': 'unknown'}
    assert not ipc.messages
