"""configured defaults on authenticated Nodes, with real routing and native tools."""
import json
import base64
import socket
import time
import unittest
import uuid

import test_router_e2e as routing
import test_tui_e2e as baseline


class NvPeeringTests(unittest.TestCase):
    setUp = baseline.TuiTests.setUp
    tearDown = baseline.TuiTests.tearDown
    spawn = baseline.TuiTests.spawn
    until = baseline.TuiTests.until
    node = baseline.TuiTests.node
    managed_node = baseline.TuiTests.managed_node
    rpc = baseline.TuiTests.rpc
    start_daemon = baseline.TuiTests.start_daemon
    operation = baseline.TuiTests.operation
    create_agent = baseline.TuiTests.create_agent
    answer = baseline.TuiTests.answer

    def test_default_nodes_join_without_explicit_peers_or_source_grants(self):
        if not socket.gethostname().lower().startswith(('sitea', 'siteb', 'shared', 'dc')):
            self.skipTest('real automatic default-peering path requires an configured host')
        a, b = self.managed_node('a', ''), self.managed_node('b', '')
        before = [n.config_path.read_bytes() for n in (a, b)]
        self.start_daemon([a, b])
        self.until(lambda: all(any(p['node_id'] == other.node_id for p in node.status()['routing_peers'])
                               for node, other in ((a, b), (b, a))))
        self.until(lambda: all(any(c['ready'] and other.node_id in c['reachable'] for c in node.status()['clients'])
                               for node, other in ((a, b), (b, a))))
        agent = self.create_agent(b, 'default-tool')
        message = dict(type='message', version=1, message_id=uuid.uuid4().hex,
            source=dict(node_id=a.node_id), target=dict(node_id=b.node_id, agent_id=agent),
            operation='agent.status', payload=dict(args={}),
            expires_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time()+60)))
        accepted = a.publish(message)
        self.assertEqual(accepted['type'], 'accepted', accepted)
        result = self.answer(a, message)
        self.assertEqual(result['payload']['exit_code'], 0, result)
        self.assertIn(agent, result['payload']['stdout'])
        self.assertEqual([n.config_path.read_bytes() for n in (a, b)], before)
        self.assertEqual(a.config['peers'], [])
        self.assertEqual(b.config['clients'][0]['source_nodes'], [])
        # Existing metadata/registry survives Server restart; no need to run
        # provisioning or replay an agent operation.
        b.stop()
        b.start()
        self.until(lambda: any(p['node_id'] == a.node_id for p in b.status()['routing_peers']))
        self.until(lambda: next(n for n in self.rpc('snapshot')['nodes'] if n['node_id'] == b.node_id)['ready'])
        self.assertEqual(b.cli('status', agent).returncode, 0)

    def test_peer_sync_requires_management_and_rejects_non_default_members(self):
        node = self.managed_node('a', '')
        members = [dict(node_id=node.node_id, hostname=socket.gethostname()),
                   dict(node_id='outside', hostname='storage')]
        for client in ('injector', 'c1'):
            with routing.IPC(node, client, self.tokens[client].read_text()) as ipc:
                ipc.send(dict(type='sdk.request', id=uuid.uuid4().hex, action='node.peers.sync', args=dict(nodes=members)))
                response = ipc.read()
                self.assertIn('error', response)
        self.assertFalse((node.path / 'default-peers.json').exists())

    def test_static_peer_operation_limits_are_preserved(self):
        if not socket.gethostname().lower().startswith(('sitea', 'siteb', 'shared', 'dc')):
            self.skipTest('configured host required')
        node = self.managed_node('a', 'b')
        node.stop()
        node.config['peers'][0]['operations'] = ['agent.status']
        routing.private_json(node.config_path, node.config)
        node.start()
        members = [dict(node_id=node.node_id, hostname=socket.gethostname()),
                   dict(node_id=self.ids['b'], hostname='example.com')]
        with routing.IPC(node, 'c1', self.tokens['c1'].read_text()) as ipc:
            ipc.send(dict(type='sdk.request', id=uuid.uuid4().hex, action='node.peers.sync', args=dict(nodes=members)))
            self.assertTrue(ipc.read()['data']['changed'])
        message = dict(type='message', version=1, message_id=uuid.uuid4().hex,
            source=dict(node_id=node.node_id), target=dict(node_id=self.ids['b'], agent_id='beefcafe'),
            operation='agent.kill', payload=dict(args={}),
            expires_at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time()+60)))
        self.assertIn('error', node.publish(message))
        message['operation'] = 'agent.status'
        self.assertEqual(node.publish(message)['type'], 'accepted')

    def test_adding_nv_node_refreshes_routes_without_detaching_terminal(self):
        if not socket.gethostname().lower().startswith(('sitea', 'siteb', 'shared', 'dc')):
            self.skipTest('configured host required')
        a, b = self.managed_node('a', ''), self.managed_node('b', '')
        self.start_daemon([a, b])
        self.until(lambda: self.rpc('health')['default_peers'].get('members') == 2)
        agent = self.create_agent(b, 'default-live-terminal')
        terminal = self.rpc('terminal.attach', dict(node_id=b.node_id, agent_id=agent))
        tid = terminal['terminal_id']
        self.until(lambda: self.rpc('terminal.read', dict(terminal_id=tid, initial=True)).get('snapshot'))
        session = next(c['session_id'] for c in b.status()['clients'] if c['client_id'] == 'c1')
        c = self.managed_node('c', '')
        self.rpc('node.upsert',dict(node_id=c.node_id, socket=str(c.socket), token_file=str(self.tokens['c1'])))
        self.until(lambda: any(n['node_id'] == c.node_id and n['ready'] for n in self.rpc('snapshot')['nodes']))
        self.until(lambda: self.rpc('node.sync').get('members') == 3)
        self.until(lambda: all(any(peer['node_id'] == c.node_id for peer in n.status()['routing_peers']) for n in (a, b)))
        self.assertEqual(next(x['session_id'] for x in b.status()['clients'] if x['client_id'] == 'c1'),session)
        self.assertFalse(self.rpc('terminal.read', dict(terminal_id=tid)).get('closed'))
        marker = 'NV_POLICY_HOT_UPDATE_OK'
        self.rpc('terminal.input',dict(terminal_id=tid,data=base64.b64encode((marker+'\r').encode()).decode()))
        self.until(lambda: marker in b.cli('capture',agent).stdout)
