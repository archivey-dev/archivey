"""Run a pyppmd decoder in a child process, so a native crash cannot kill the caller.

pyppmd has a known issue that can crash it on damaged or crafted data
(``dev-docs/known-issues.md``), so every PPMd member decodes in a child process unless
``process_isolation`` is ``NONE``.

:func:`open_ppmd_child` returns a :class:`ChildPpmdDecoder`, which has the surface of
``pyppmd.Ppmd7Decoder`` / ``Ppmd8Decoder`` as ``PpmdDecoder`` uses it, so all the
decoding logic stays in ``PpmdDecoder``; the child only owns the native object. The
child runs the generic decoder worker (``decoder_worker.py``), which imports pyppmd and
nothing from ``archivey``. The child may serve a later member only after one that ended
cleanly: ``PpmdDecoder`` calls ``spoil`` otherwise.
"""

from __future__ import annotations

from archivey.exceptions import ResourceUnavailableError
from archivey.internal.overrides import override
from archivey.internal.streams.child_process import describe_exit
from archivey.internal.streams.codecs.decoder_child import (
    DecoderChild,
    decoder_child_unavailable_reason,
)
from archivey.internal.streams.codecs.isolated import (
    PPMD_ERRORS,
    ChildPpmdDecoder,
)


class PpmdChildAllocationError(RuntimeError):
    """The child started, then died or raised ``MemoryError`` constructing the decoder.

    The constructor allocates the member's declared ``mem_size``, and that allocation
    can be refused (a container memory limit, ``RLIMIT_AS``): pyppmd 1.3.3 raises
    ``MemoryError``, and older versions aborted the process. Decoding in-process would
    allocate the same amount and fail the same way, so ``PpmdDecoder`` refuses the
    member with this message and does not suggest it.
    """


def model_allocation_message(mem_size: int) -> str:
    """The error for a model that cannot be allocated in this process."""
    return (
        "The PPMd decoder could not allocate this member's model "
        f"(mem_size={mem_size} bytes). A memory limit on this process (a container "
        "limit, RLIMIT_AS) is the likely cause. Run with more memory, or lower "
        "DecoderLimits.max_decoder_memory to refuse such members up front."
    )


def _allocation_error(mem_size: int, detail: str) -> PpmdChildAllocationError:
    return PpmdChildAllocationError(
        f"The PPMd decoder process could not allocate this member's model "
        f"(mem_size={mem_size} bytes): {detail}. A memory limit on this process (a "
        "container limit, RLIMIT_AS) is the likely cause, and decoding in-process "
        "would fail the same way. Run with more "
        "memory, or lower DecoderLimits.max_decoder_memory to refuse such members up "
        "front."
    )


# PPMd decodes in a child under every ``process_isolation`` but ``NONE`` (ADR 0022), so
# ``NONE`` is the only setting that decodes it in this process: the advice when no
# child can start (``isolation_error``), at open and part-way through a member.
ISOLATED_UNLESS_NONE = True


class _PpmdChild(DecoderChild):
    describe = "PPMd decoder process"
    isolated_unless_none = ISOLATED_UNLESS_NONE

    def __init__(
        self, codec: str, args: tuple[object, ...], *, mem_size: int, setting: str
    ) -> None:
        self._mem_size = mem_size
        super().__init__(codec, args, known=PPMD_ERRORS, setting=setting)

    @override
    def _fresh_child_error(self, exc: Exception) -> Exception:
        if isinstance(exc, MemoryError):
            exc = _allocation_error(self._mem_size, str(exc) or "MemoryError")
        if isinstance(exc, PpmdChildAllocationError):
            # The words ``PpmdDecoder`` uses when the first child cannot allocate it.
            # No configured limit was reached, so not "Decoder limit reached".
            return ResourceUnavailableError(str(exc))
        return super()._fresh_child_error(exc)

    @override
    def _death_error(self, returncode: int | None) -> Exception:
        if self._building:
            return _allocation_error(self._mem_size, describe_exit(returncode))
        return super()._death_error(returncode)


def ppmd_child_unavailable_reason() -> str | None:
    """Why no child process can be started to run the worker, or ``None`` when one
    can."""
    return decoder_child_unavailable_reason("PPMd")


def open_ppmd_child(
    *,
    variant: int,
    order: int,
    mem_size: int,
    restore_method: int = 0,
    setting: str = "KNOWN_CRASHES",
) -> ChildPpmdDecoder:
    """A pyppmd decoder in a child process (taken from the pool). ``setting`` is the
    ``process_isolation`` value, named in the error when a fresh child is needed
    part-way through the member and none can start.

    Raises ``DecoderChildStartError`` when no child starts or it cannot import pyppmd,
    and :class:`PpmdChildAllocationError` when it dies or raises ``MemoryError``
    building the model.
    """
    if variant == 8:
        codec, args = "ppmd8", (order, mem_size, restore_method)
    else:
        codec, args = "ppmd7", (order, mem_size)
    try:
        child = _PpmdChild(codec, args, mem_size=mem_size, setting=setting)
    except MemoryError as exc:
        raise _allocation_error(mem_size, str(exc) or "MemoryError") from exc
    return ChildPpmdDecoder(child)
