"""Real local SSH installation protocol, with private HOME and fake LSF paths."""
import os
from pathlib import Path
import sys
import tempfile
import unittest


def run(root, mode, fixture):
    fixture.site('self')
    tempfile.tempdir=str(root)
    driver=root/'driver';driver.mkdir()
    os.environ.update(HOME=str(driver),XDG_CONFIG_HOME=str(driver/'.config'),
                      CAM_ROUTER_CAMC_BIN=fixture.BINARY)
    # Parallel fixtures must never acquire the production per-user Client lock.
    bindir = Path(os.environ.get('CAM_ROUTER_BIN_DIR', '/tmp/cam-router-target/debug'))
    daemon = bindir / 'examples/router_test_client'
    assert daemon.is_file(), 'build cam-tui --features test-harness --example router_test_client first'
    os.environ['CAM_CLIENT_TEST_DAEMON_BIN'] = str(daemon)
    sys.path.insert(0,str(Path(fixture.SOURCE).parent/'components/cam-router/tests'))
    import test_server_setup as setup
    groups={
        'setup-basic':['test_missing_server_deploys_sdk_sets_up_and_connects_under_csh',
                       'test_current_server_fast_path_does_not_need_bundle_or_restart',
                       'test_newer_server_is_not_downgraded_or_restarted'],
        'setup-upgrade':['test_old_server_upgrade_preserves_identity_grants_queues_and_agents',
                         'test_add_upgrades_old_sdk_independently_of_server_version',
                         'test_current_server_add_installs_missing_camc_without_server_restart',
                         'test_same_version_python_cli_migrates_without_restarting_server'],
        'setup-rollback':['test_cli_publish_failure_restores_old_cli_and_keeps_server_running',
                          'test_failed_upgrade_restores_original_config_and_old_service',
                          'test_corrupt_bundle_and_wrong_identity_leave_old_server_untouched',
                          'test_wrong_cpu_and_unsafe_archive_do_not_replace_running_server'],
        'setup-sync':['test_sync_node_upgrades_old_cli_and_immediately_refreshes_status',
                      'test_newer_server_and_sdk_are_kept_when_only_cli_is_old',
                      'test_sync_preserves_newer_cli_sdk_and_connection_name_and_key',
                      'test_sync_local_node_uses_same_setup_and_status_flow',
                      'test_legacy_ssh_sync_keeps_options_stable_across_repeated_syncs',
                      'test_stopped_current_server_starts_without_copying_bundle',
                      'test_manual_setup_update_and_status_share_the_same_flow'],
    }
    tests=unittest.TestSuite(setup.ServerSetupTests(name) for name in groups[mode])
    result=unittest.TextTestRunner(stream=sys.stderr,verbosity=2).run(tests)
    assert result.wasSuccessful(),'native setup end-to-end tests failed'
