"""How many CPUs this process may use."""

from __future__ import annotations

import os
from typing import Literal


def usable_cpus() -> int:
    """The CPUs this process may run on: ``os.process_cpu_count()`` (Python 3.13), else
    its affinity where the platform says, else every CPU.

    None of these sees a cgroup CPU quota: a container limited to one CPU's time but
    allowed on every core counts every core.
    """
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:
        return process_cpu_count() or 1
    affinity = getattr(os, "sched_getaffinity", None)
    if affinity is not None:
        try:
            return len(affinity(0))
        except OSError:
            pass
    return os.cpu_count() or 1


def decode_thread_count(setting: int | Literal["auto"]) -> int:
    """``ArchiveyConfig.decode_threads`` as a number."""
    return usable_cpus() if setting == "auto" else setting
