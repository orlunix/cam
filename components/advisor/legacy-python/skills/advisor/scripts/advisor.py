#!/usr/bin/env python3
"""Run the co-installed independent Advisor CLI; never discover CAMC SDKs."""
import os
import sys

root = os.path.abspath(os.path.join(os.path.dirname(os.path.realpath(__file__)), '../../..'))
sys.path.insert(0, os.path.join(root, 'src'))
from advisor.cli import main

if __name__ == '__main__':
    sys.exit(main())
