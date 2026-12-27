"""Measure what a piece of test code costs, without the garbage collector's share.

Use :func:`assert_linear` or :func:`assert_costs_at_most` for a test that bounds how
long something takes, :func:`collector_paused` around any count of lines or calls, and
:func:`traced_peak` for any ``tracemalloc`` peak a test bounds. Starting and
stopping ``tracemalloc`` by hand leaves the garbage collector free to run inside the
window, and on free-threaded CPython 3.13 a collection allocates working memory in
proportion to every live object in the process, which tracemalloc counts. With
300 000 live objects, as a long serial test run can leave, one collection added
0.8 MB (an explicit ``gc.collect()``) to 1.2 MB (an automatic one, with more pending
garbage) on CPython 3.13.16t. Whether the automatic collection fires inside a given
window depends on what earlier tests allocated, so a peak test can fail in the full
suite and never alone. The ISO shared-continuation-area test in
``test_audit2_iso_dir_detect.py`` did, on the free-threaded CI job, peaking at 5.3x
to 6.5x the image against a 4x bound (6.9x to 9.3x locally). On free-threaded 3.14.8
an automatic collection over the same 300 000 objects added about 110 KB (a bare
``gc.collect()`` over 600 000 containers, 28 KB), and on a GIL build almost nothing.
"""

from __future__ import annotations

import gc
import sys
import time
import tracemalloc
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

T = TypeVar("T")

# The process's own CPU time, which leaves out the time other processes took. Under a
# load of three processes per core, a wall-clock ratio of a long run to a short one
# failed: only the long run was interrupted. On Windows that clock ticks every 16 ms.
_clock = time.perf_counter if sys.platform == "win32" else time.process_time


@contextmanager
def collector_paused() -> Iterator[None]:
    """Keep the garbage collector, and the finalizers it runs, out of a measured block.

    For a test that counts lines or calls with ``sys.settrace`` or ``sys.setprofile``:
    those also see the finalizers of objects that other tests left behind, which run on
    whichever thread is busy when a collection comes due. On PyPy, where every dropped
    object waits for a collection, that once added about 100 000 lines to a parse
    that runs 23 000. This collects first, so that the block starts with none waiting.
    """
    for _ in range(3):  # PyPy can need more than one
        gc.collect()
    was_enabled = gc.isenabled()
    gc.disable()  # on PyPy this holds back finalizers too
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@contextmanager
def heap_frozen() -> Iterator[None]:
    """Make each full collection in the block look only at objects made in it.

    For a test that makes archivey collect many times: refusing an overlapping open
    or pass collects first (``ReaderState._collect_dropped``), and one collection walks
    everything the test process holds. In a worker of the whole suite, that is every
    collected test, about 0.4 s each time. PyPy has no ``gc.freeze``.
    """
    freeze = getattr(gc, "freeze", None)
    if freeze is None:
        yield
        return
    gc.collect()  # what is garbage now would otherwise be kept for the whole block
    freeze()
    try:
        yield
    finally:
        gc.unfreeze()


def assert_costs_at_most(
    times: float, action: Callable[[], object], reference: Callable[[], object]
) -> None:
    """Assert that ``action`` takes at most ``times`` as long as ``reference``.

    Both run on the same machine at about the same time, so a slow or busy one does not
    fail the test, as it does a bound in seconds: a loaded macOS runner took 10.3 s for
    a listing that takes 0.8 s elsewhere. The garbage collector is off meanwhile, since
    its passes cost more the more objects the whole test process holds. The fastest of
    up to five runs of each counts, since noise only ever adds time. ``reference``
    runs once untimed first, since one-time costs in its first run would loosen the
    bound. Time in a child process is not counted.
    """
    fastest = {action: float("inf"), reference: float("inf")}
    reference()  # imports, the first open of a format, caches: not in a timed run
    with collector_paused():
        for _ in range(5):
            for run in (reference, action):
                start = _clock()
                run()
                fastest[run] = min(fastest[run], _clock() - start)
            # Under a millisecond, the reference is mostly noise.
            if fastest[action] <= times * max(fastest[reference], 0.001):
                return
    raise AssertionError(
        f"took {fastest[action]:.4f} s, over {times} times the reference's "
        f"{fastest[reference]:.4f} s"
    )


def assert_linear(
    build: Callable[[int], T], run: Callable[[T], object], small: int
) -> None:
    """Assert that the time ``run(build(n))`` takes grows with ``n``, not with its
    square: from ``small`` to eight times that, linear work takes 8 times as long and
    quadratic work 64 times. The bound is 24. ``build`` is not timed.

    Choose ``small`` so that its run takes a millisecond or more, and so that the work
    that must stay linear is most of it.
    """
    few, many = build(small), build(8 * small)
    assert_costs_at_most(24, lambda: run(many), lambda: run(few))


def wait_for_finalizer(done: Callable[[], bool], timeout: float = 10.0) -> None:
    """Wait until ``done()`` holds, or for ``timeout`` seconds, after a ``gc.collect()``
    whose finalizers a test is about to check. The test still asserts the result.

    PyPy runs the finalizers that a collection found on whichever thread runs Python
    code next. When that is not the thread that collected, ``gc.collect()`` returns
    before they have finished.
    """
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        time.sleep(0.001)


def traced_peak(action: Callable[[], object]) -> int:
    """The tracemalloc peak while ``action`` runs, in bytes.

    ``gc.collect()`` first, so garbage earlier tests left, and its finalizers, stay out
    of the window. The collector is then disabled until ``action`` returns, so no
    collection runs inside the window. Cyclic garbage ``action`` itself creates stays
    counted in the peak, so a bound measured this way is no looser.

    Callers that must not count first-use costs (lazy imports, caches) run ``action``
    once before calling this.
    """
    # Before the collector is touched: where tracemalloc is missing (PyPy), the
    # conftest stand-in skips the test here, with the collector still enabled.
    tracemalloc.is_tracing()
    gc.collect()
    was_enabled = gc.isenabled()
    gc.disable()
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        if was_enabled:
            gc.enable()
