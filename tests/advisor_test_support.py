"""Locations for an independent Advisor and optional CAMC integration tests."""
import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
ADVISOR_ROOT = Path(os.environ.get('ADVISOR_TEST_ROOT', str(ROOT / 'components/advisor/legacy-python')))
ADVISOR_SOURCE = ADVISOR_ROOT / 'src'
CAMC_SOURCE = Path(os.environ.get('CAM_HEALTH_TEST_SOURCE', str(ROOT / 'src')))
sys.path.insert(0, str(ADVISOR_SOURCE))
ENTRY = ADVISOR_ROOT / 'adv'
HELPER = ADVISOR_ROOT / 'skills/advisor/scripts/advisor.py'
