#!/bin/sh
# Test the archivey-speedups that is installed in a Python environment.
#
# Usage, from the repository root: sh scripts/ci/speedups_test_installed.sh PYTHON
#
# Runs the package's own tests (packages/archivey-speedups/tests) with that interpreter.
# SPEEDUPS_REQUIRED=1 makes a package that does not import fail the run instead of
# skipping its tests. On free-threaded CPython it also checks that importing the native
# module leaves the GIL off: -W error turns CPython's re-enable warning into a failure.
#
# speedups-publish.yml calls it for every wheel it builds, for the sdist, and after an
# upload for every wheel installed from the index, so all of them run the same tests.
set -eu
py="$1"
# -c /dev/null: the repository's pytest settings ask for plugins (cov, xdist, timeout)
# that this environment does not install.
SPEEDUPS_REQUIRED=1 "$py" -m pytest -q -c /dev/null --rootdir=. -p no:cacheprovider \
  packages/archivey-speedups/tests
if "$py" -c 'import sys, sysconfig; sys.exit(0 if sysconfig.get_config_var("Py_GIL_DISABLED") else 1)'; then
  "$py" -W error -c 'import sys, archivey_speedups._speedups; assert not sys._is_gil_enabled()'
  echo "free-threaded: the GIL stays off after import"
fi
# trial, never merge
