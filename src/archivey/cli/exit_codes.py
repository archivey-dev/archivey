"""CLI exit codes (argparse-aligned)."""

from __future__ import annotations

EXIT_OK = 0
EXIT_FAIL = 1  # operational failure / aborted extract (STOP-path failure / always-stop)
EXIT_USAGE = 2  # CLI usage error (argparse default)
# A completed extract with at least one member BLOCKED by policy and none FAILED (the
# safe members are on disk). Not used when --stop-on-error stops the run early: that
# stop, a policy block included, exits EXIT_FAIL.
EXIT_POLICY = 3
# 4 to 127 reserved
# Interrupted by Ctrl-C: 128 + SIGINT (2), the shell's convention for a signal.
EXIT_INTERRUPTED = 130
# Output pipe closed by its reader (``archivey list x | head``): 128 + SIGPIPE (13).
# Used on Windows too, which has no SIGPIPE, so one code means the same everywhere.
EXIT_BROKEN_PIPE = 141
