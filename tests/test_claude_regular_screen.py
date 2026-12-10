"""Readiness for the actual Claude 2.1.314 regular-screen input/menu frames."""
from pathlib import Path

import pytest

from camc_pkg.adapters import AdapterConfig, _parse_toml
from camc_pkg.detection import is_ready_for_boot


def configs():
    root = Path(__file__).resolve().parents[1] / 'src/cam/adapters/configs'
    return tuple(AdapterConfig(_parse_toml((root / name).read_text()))
                 for name in ('claude.toml', 'claude.boot.toml'))


def test_regular_screen_input_is_ready_with_hidden_terminal_cursor():
    adapter, boot = configs()
    screen = '● CAMC_NATIVE_CLAUDE_FIRST_OK\n────\n❯\u00a0\n────\n bypass permissions on'
    assert is_ready_for_boot(screen, boot, adapter, stable_for=20, cursor_flag=0)


@pytest.mark.parametrize('flag', [None, 0, 1])
@pytest.mark.parametrize('choice', [
    'No, exit', 'Yes, I trust this folder', 'Yes, I accept', '1. Yes, allow',
])
def test_startup_choice_is_not_input_ready(choice, flag):
    adapter, boot = configs()
    menu = '❯ ' + choice + '\nEnter to confirm · Esc to cancel'
    assert not is_ready_for_boot(menu, boot, adapter, stable_for=20, cursor_flag=flag)
