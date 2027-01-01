"""The threads and the memory that all decoding ahead in this process shares.

``decode_threads`` runs two kinds of threads: ``decode_ahead`` decodes the next members
of a pass, and ``block_ahead`` the next blocks of one stream. Both can be at work in one
pass, and a program can have many archives open. So both ask :data:`POOL` before a
thread decodes, and before they hold more for a read to come.

Neither ever waits here. A reader that gets no thread, or no room, decodes on its own
thread, as it does with ``decode_threads=1``.
"""

from __future__ import annotations

import os
import threading
import weakref
from typing import Protocol

# The most bytes held for reads to come: decoded ones, and the input of blocks that
# threads decode. What a reader needs next may go past it, so a pool that others filled
# never stops one. Not in the config: it sets how far threads run ahead, and refuses no
# archive. An archive cannot raise it.
MAX_AHEAD_BYTES = 128 << 20


class DecodePool:
    """How many threads decode now, and how much is held for the reads to come."""

    def __init__(self, max_bytes: int = MAX_AHEAD_BYTES) -> None:
        self.max_bytes = max_bytes
        self.restart()

    def restart(self) -> None:
        """No thread is at work: a forked child has none of its parent's."""
        # Taken only to add a thread, and only by decoding threads, where no signal
        # handler runs. A garbage collection can run ``leave`` or ``Share.hold``
        # for a dropped reader at any point, under this lock too. So what they do is
        # one step of a set or a dict, and takes no lock.
        self._adding = threading.Lock()
        self._running: set[object] = set()
        self._held: dict[object, int] = {}

    def enter(self, turn: object, limit: int | None) -> bool:
        """Whether the thread that holds ``turn`` may decode now: only while fewer than
        ``limit`` do. ``limit`` is ``None`` for what a reader waits for, whose own
        thread is idle."""
        with self._adding:
            if limit is not None and len(self._running) >= limit:
                return False
            self._running.add(turn)
            return True

    def leave(self, turn: object) -> None:
        """The thread is done, or was never let in."""
        self._running.discard(turn)


class Share:
    """What one reader holds of the pool's bytes. Dropping it gives them back."""

    def __init__(self, pool: DecodePool) -> None:
        self._pool = pool
        self._key = object()

    def hold(self, size: int) -> None:
        """This reader holds ``size`` bytes now, whether or not they fit."""
        if size:
            self._pool._held[self._key] = size
        else:
            self._pool._held.pop(self._key, None)

    def fits(self, size: int) -> bool:
        """Whether this reader may hold ``size`` bytes beside the others."""
        held = self._pool._held.copy()
        held.pop(self._key, None)
        return sum(held.values()) + size <= self._pool.max_bytes

    def try_hold(self, size: int) -> bool:
        """:meth:`hold` ``size`` bytes, if they fit.

        Two readers that ask at once may both be refused, and never both let past the
        limit: each counts its bytes before it looks. With a lock instead, an interrupt
        (Ctrl-C) here could leave it held, and stop every decoding thread for good."""
        before = self._pool._held.get(self._key, 0)
        self.hold(size)
        if self.fits(size):
            return True
        self.hold(before)
        return False

    def __del__(self) -> None:
        self._pool._held.pop(self._key, None)


POOL = DecodePool()


class _Forks(Protocol):
    def after_fork(self) -> None: ...


_READERS: weakref.WeakSet[_Forks] = weakref.WeakSet()


def restart_after_fork(reader: _Forks) -> None:
    """Call ``reader.after_fork`` in a forked child, while the reader exists."""
    _READERS.add(reader)


def _after_fork() -> None:
    POOL.restart()
    for reader in list(_READERS):
        reader.after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)
