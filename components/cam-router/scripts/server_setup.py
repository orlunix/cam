#!/usr/bin/env python3
"""Checkout compatibility entry; standalone source lives in camc_pkg."""
import os
import runpy
import sys

_source = os.path.abspath(os.path.join(os.path.dirname(__file__),
                                     '../../../src/camc_pkg/server_setup.py'))
_namespace = runpy.run_path(_source)
globals().update({key: value for key, value in _namespace.items() if not key.startswith('__')})
if __name__ == '__main__':
    sys.exit(main())
