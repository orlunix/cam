"""Entry point for `python -m camc_pkg`."""

from camc_pkg.fast_version import early_version_main

_fast_version_exit = early_version_main()
if _fast_version_exit is not None:
    raise SystemExit(_fast_version_exit)

from camc_pkg.ov_host import early_ov_host_main

_ov_host_exit = early_ov_host_main()
if _ov_host_exit is not None:
    raise SystemExit(_ov_host_exit)

from camc_pkg.fast_capture import early_capture_main

_fast_capture_exit = early_capture_main()
if _fast_capture_exit is not None:
    raise SystemExit(_fast_capture_exit)

from camc_pkg.cli import main

if __name__ == "__main__":
    main()
