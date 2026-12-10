"""Production native SDK over private Servers/Clients in the launcher namespace."""
import os
from pathlib import Path
import sys
import tempfile
import unittest


def run(root, mode, fixture):
    # Every child HOME lies below the namespace fixture's owned cleanup root.
    # Its private socket bind mounts and fake LSF/SSH executables stay active.
    fixture.site('self')
    tempfile.tempdir = str(root)
    os.environ['CAM_ROUTER_CAMC_BIN'] = fixture.BINARY
    tests = Path(fixture.SOURCE).parent / 'components/cam-router/tests'
    sys.path.insert(0, str(tests))
    import test_router_e2e as router
    methods = {
        'sdk-lifecycle': ['test_camc_native_lifecycle_and_reply_returns_over_other_client'],
        'sdk-mailbox': ['test_real_agent_to_agent_mailbox_replies_are_new_messages'],
        'sdk-faults': ['test_backend_keys_include_source_node_when_message_ids_collide',
                       'test_crash_during_execution_reports_unknown_without_replay'],
        'sdk-terminals': ['test_native_sdk_terminal_create_resolve_close_and_reconnect_idempotency'],
    }[mode]
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2).run(
        unittest.TestSuite(router.RouterTests(name) for name in methods))
    assert result.wasSuccessful(), 'native SDK end-to-end tests failed'
