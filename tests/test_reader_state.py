"""Reader lifecycle bookkeeping (``internal/reader_state.py``) and link-chain walks.

Covers the same-thread re-entry diagnosis (S21-K4), close() from a callback of the
reader's own call (it cancels the call), a close interrupted after its transition
(S21-K5), and long symlink chains: listing must be linear
in the chain length (S17-K10), and opening a dangling or cyclic chain must raise the
library's own errors rather than ``RecursionError`` (S17-K11).
"""

from __future__ import annotations

import contextlib
import gzip
import io
import lzma
import random
import tarfile
import threading
import unicodedata
import warnings
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

import pytest

from archivey import ArchiveMember, open_archive
from archivey.config import AcceleratorMode, ArchiveyConfig
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    LinkTargetNotFoundError,
    ReadError,
)
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.caller_stop import CallerStop, SourceFailure
from archivey.internal.reader_state import (
    LifecycleState,
    ReaderState,
)
from archivey.reader import ArchiveReader
from archivey.types import MemberStreams
from tests.conftest import requires
from tests.memory_util import assert_linear
from tests.test_concurrent_cooperative import (
    _assert_wound_down_once_in_order,
    _interrupt_close_at,
    _open_under_suspended_pass,
    _zip_with_files,
)

REENTRY = "re-entered from inside its own"
CLOSED = "after the archive reader has been closed"


def _state(*, concurrent: bool = False) -> ReaderState:
    streams = MemberStreams.CONCURRENT if concurrent else MemberStreams(0)
    return ReaderState(member_streams=streams, open_site=None)


def _in_thread(fn: Callable[[], object]) -> None:
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join()


# ---------------------------------------------------------------------------
# S21-K4: same-thread re-entry is diagnosed before the generic overlap messages
# ---------------------------------------------------------------------------


def _counting_hook(state: ReaderState) -> list[int]:
    calls: list[int] = []

    def hook(_entry_exc: BaseException | None) -> None:
        calls.append(1)

    state.teardown_hook = lambda: hook  # what a weak reference gives while alive
    return calls


@pytest.mark.parametrize("concurrent", [False, True])
def test_close_inside_own_pass_cancels_the_pass(concurrent: bool) -> None:
    """close() from a callback of the reader's own pass returns at once; the pass
    stops at its next checkpoint, and the last call out tears down."""
    state = _state(concurrent=concurrent)
    teardowns = _counting_hook(state)
    token = state.acquire_pass("members")
    assert state.mark_reader_closed() is False
    assert state.lifecycle is LifecycleState.READER_CLOSED
    with pytest.raises(ArchiveyUsageError, match=CLOSED):
        state.check_open("members()")
    assert not teardowns
    state.release_pass(token)
    assert teardowns == [1]
    assert state.claim_teardown()


@pytest.mark.parametrize("concurrent", [False, True])
def test_close_inside_own_worker_cancels_the_worker(concurrent: bool) -> None:
    state = _state(concurrent=concurrent)
    teardowns = _counting_hook(state)
    token = state.acquire_worker("open")
    assert state.mark_reader_closed() is False
    with pytest.raises(ArchiveyUsageError, match=CLOSED):
        state.check_open("read()")
    assert not teardowns
    state.release_worker(token)
    assert teardowns == [1]


@pytest.mark.parametrize("concurrent", [False, True])
def test_pass_inside_own_pass_names_the_callback(concurrent: bool) -> None:
    state = _state(concurrent=concurrent)
    state.acquire_pass("members")
    with pytest.raises(ArchiveyUsageError, match=REENTRY):
        state.acquire_pass("members")
    with pytest.raises(ArchiveyUsageError, match=REENTRY):
        state.acquire_worker("open")


def test_worker_inside_own_worker_names_the_callback() -> None:
    state = _state(concurrent=True)
    state.acquire_worker("members")
    with pytest.raises(ArchiveyUsageError, match=REENTRY):
        state.acquire_worker("get")


def test_another_threads_pass_keeps_the_generic_message() -> None:
    state = _state()
    _in_thread(lambda: state.acquire_pass("members"))
    with pytest.raises(ArchiveyUsageError, match="another reader operation") as ei:
        state.acquire_pass("members")
    assert REENTRY not in str(ei.value)


def test_suspended_pass_is_not_diagnosed_as_a_callback() -> None:
    """A generator suspended at a yield: its thread is running the caller's loop body."""
    state = _state()
    token = state.acquire_pass("stream_members")
    state.set_suspended(token, True)
    with pytest.raises(ArchiveyUsageError, match="another reader operation"):
        state.acquire_worker("open")
    # Running again (a diagnostic fired inside a step): that is re-entry.
    state.set_suspended(token, False)
    with pytest.raises(ArchiveyUsageError, match=REENTRY):
        state.acquire_worker("open")


def test_close_while_the_pass_runs_stops_it_at_the_next_yield() -> None:
    """A close from inside a step: the pass may not hand out another member."""
    state = _state()
    teardowns = _counting_hook(state)
    token = state.acquire_pass("stream_members")
    state.set_pass_closer(token, lambda: None)
    assert state.mark_reader_closed() is False
    with pytest.raises(ArchiveyUsageError, match=CLOSED):
        state.set_suspended(token, True)
    # The running pass keeps its own closer: close() did not take it.
    assert state.take_pass_wind_down() is None
    assert state.keep_own_closer(token)
    state.release_pass(token)
    assert teardowns == [1]


def test_close_while_the_pass_is_suspended_takes_its_closer() -> None:
    """A close from the caller's loop body: a suspended pass does not block it, and
    close() winds the pass down before teardown."""
    state = _state()
    teardowns = _counting_hook(state)
    wound: list[int] = []
    token = state.acquire_pass("stream_members")
    state.set_pass_closer(token, lambda: wound.append(1))
    state.set_suspended(token, True)
    assert state.mark_reader_closed() is False  # the wind-down lease holds it
    assert not state.keep_own_closer(token)
    wind_down = state.take_pass_wind_down()
    assert wind_down is not None
    wind_down()
    assert wound == [1]
    ticket = object()
    assert state.claim_stream_shutdown(ticket)
    state.finish_stream_shutdown(ticket)
    assert state.claim_teardown()
    assert not teardowns  # nobody released: close() claims teardown itself


def test_internal_open_window_admits_no_pass_and_no_worker() -> None:
    """The window exempts only the live-stream gate: a pass or a worker call from
    inside it is refused as re-entry, like any call beside the running pass."""
    state = _state()
    root = state.acquire_pass("extract_all")
    state.begin_internal_opens()
    try:
        with pytest.raises(ArchiveyUsageError, match="re-entered"):
            state.acquire_pass("stream_members")
        with pytest.raises(ArchiveyUsageError, match="re-entered"):
            state.acquire_worker("open")
    finally:
        state.end_internal_opens()
        state.release_pass(root)


def _zip_with_bidi_name() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("evil\u202etxt.exe", b"x")
        zf.writestr("plain.txt", b"y")
    return buf.getvalue()


def test_default_reader_callback_close_during_members_cancels_the_listing() -> None:
    """End to end: close() from a callback of members() returns, members() raises the
    closed error after the callback, and the reader tears down once, on the way out."""
    assert unicodedata.bidirectional("\u202e") == "RLO"
    holder: list[ArchiveReader] = []
    closed_in_callback: list[bool] = []

    def on_diagnostic(_diag: object) -> None:
        if not closed_in_callback:
            holder[0].close()
            closed_in_callback.append(True)

    reader = open_archive(
        io.BytesIO(_zip_with_bidi_name()), on_diagnostic=on_diagnostic
    )
    assert isinstance(reader, BaseArchiveReader)
    holder.append(reader)
    with pytest.raises(ArchiveyUsageError, match=CLOSED):
        reader.members()
    assert closed_in_callback, "fixture must emit a diagnostic during listing"
    assert reader._state.lifecycle is LifecycleState.TEARDOWN_COMPLETE


def _zip_with_a_duplicate_name() -> bytes:
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns on the duplicate name
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("a", b"1")
            zf.writestr("a", b"2")
            zf.writestr("b", b"3")
    return buf.getvalue()


def test_default_reader_callback_close_during_index_peek_cancels_the_drain() -> None:
    """members_report_if_available() drains the walk on an upfront index: a close()
    from a callback there stops the drain at its next batch, and teardown waits for
    the drain to leave (no AssertionError from a walk torn down under it)."""
    holder: list[ArchiveReader] = []
    closed_in_callback: list[bool] = []

    def on_diagnostic(_diag: object) -> None:
        if not closed_in_callback:
            holder[0].close()
            closed_in_callback.append(True)

    reader = open_archive(
        io.BytesIO(_zip_with_a_duplicate_name()), on_diagnostic=on_diagnostic
    )
    assert isinstance(reader, BaseArchiveReader)
    holder.append(reader)
    with pytest.raises(ArchiveyUsageError, match=CLOSED):
        reader.members_report_if_available()
    assert closed_in_callback, "fixture must emit a diagnostic during the drain"
    assert reader._state.lifecycle is LifecycleState.TEARDOWN_COMPLETE


def test_callback_inside_stream_members_step_names_the_callback() -> None:
    """The streaming path: a diagnostic fires while the generator runs a step."""
    errors: list[BaseException] = []
    holder: list[ArchiveReader] = []

    def on_diagnostic(_diag: object) -> None:
        try:
            holder[0].get("plain.txt")
        except ArchiveyUsageError as exc:
            errors.append(exc)

    with open_archive(
        io.BytesIO(_zip_with_bidi_name()), on_diagnostic=on_diagnostic
    ) as reader:
        holder.append(reader)
        for _member, _stream in reader.stream_members():
            pass
    assert errors, "fixture must emit a diagnostic during the pass"
    assert REENTRY in str(errors[0])


def test_loop_body_of_stream_members_keeps_the_generic_message() -> None:
    """The caller's own loop body is not a callback, so the message stays generic."""
    with open_archive(io.BytesIO(_zip_with_bidi_name())) as reader:
        for _member, _stream in reader.stream_members():
            with pytest.raises(ArchiveyUsageError) as ei:
                reader.get("plain.txt")
            assert "another reader operation ('stream_members')" in str(ei.value)
            # Not a callback either: the close is the caller's, and a pass suspended
            # at a yield does not block it.
            reader.close()
            with pytest.raises(ArchiveyUsageError, match="closed"):
                reader.get("plain.txt")
            break


# ---------------------------------------------------------------------------
# S21-K5: a close interrupted after its transition is finished by the next close
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target", "method"),
    [
        # Between the transition and the reader's lease drop.
        ("state", "_drop_reader_lease_locked"),
        # Just after the reader's lease flag is cleared.
        ("state", "_teardown_due_locked"),
        # Past the transition, in close()'s own stream-shutdown step.
        ("state", "claim_stream_shutdown"),
        ("reader", "_close_public_streams"),
    ],
)
def test_interrupted_close_is_finished_by_the_next_close(
    monkeypatch: pytest.MonkeyPatch, target: str, method: str
) -> None:
    reader = open_archive(io.BytesIO(_zip_with_bidi_name()))
    assert isinstance(reader, BaseArchiveReader)
    state = reader._state
    obj: object = state if target == "state" else reader
    real = getattr(obj, method)
    calls: list[int] = []

    def interrupt_once(*args: object, **kwargs: object) -> object:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(obj, method, interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        reader.close()
    assert state.lifecycle is LifecycleState.READER_CLOSED
    reader.close()
    assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE


@pytest.mark.parametrize(
    "point",
    [
        # Just after close() took the stream-shutdown claim, before it took the closer:
        # the retry runs the closer.
        "claim",
        # Inside the closer, after its real work: the closer is gone, so the retry
        # skips the wind-down and only closes the streams and drops the lease.
        "closer",
    ],
)
def test_close_interrupted_in_the_stream_shutdown_step_is_finished_by_the_next_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    """Ctrl-C inside close()'s stream-shutdown step, with a pass suspended.

    The close transition took the pass wind-down lease. The interrupted close() must
    hand the claim back, so the next close() can finish the step, drop that lease and
    tear the archive down. A spent claim would strand the lease for good. The pass is
    wound down exactly once, before teardown, at either point.
    """
    p = _open_under_suspended_pass(_zip_with_files(tmp_path), False, monkeypatch)
    state = p.reader._state
    _interrupt_close_at(state, point, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        p.reader.close()
    assert state.lifecycle is LifecycleState.READER_CLOSED
    p.reader.close()
    assert state.lifecycle is LifecycleState.TEARDOWN_COMPLETE
    _assert_wound_down_once_in_order(p.events)
    assert p.source is None or p.source.closed
    assert p.stream.closed
    with pytest.raises(ArchiveyUsageError, match="closed"):
        next(p.it)


# ---------------------------------------------------------------------------
# S17-K10 / S17-K11: long symlink chains
# ---------------------------------------------------------------------------


def _symlink_chain_tar(
    path: Path, n: int, *, last_target: str, file_at_end: bool = False
) -> Path:
    with tarfile.open(path, "w") as tf:
        for i in range(n):
            info = tarfile.TarInfo(f"l{i}")
            info.type = tarfile.SYMTYPE
            info.linkname = f"l{i + 1}" if i + 1 < n else last_target
            tf.addfile(info)
        if file_at_end:
            data = b"payload"
            info = tarfile.TarInfo(last_target)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def test_listing_a_long_symlink_chain_is_linear(tmp_path: Path) -> None:
    """5000 chained links took ~27s when every link walked the chain from scratch."""
    n = 5000
    path = _symlink_chain_tar(
        tmp_path / "chain.tar", n, last_target="end.txt", file_at_end=True
    )
    with open_archive(path) as reader:
        members = {m.name: m for m in reader.members()}
        for i in (0, n // 2, n - 1):
            target = members[f"l{i}"].link_target_member
            assert target is not None and target.name == "end.txt"
        assert reader.read("l0") == b"payload"

    def chain(links: int) -> Path:
        path = tmp_path / f"{links}.tar"
        return _symlink_chain_tar(path, links, last_target="end.txt", file_at_end=True)

    def listed(path: Path) -> None:
        with open_archive(path) as reader:
            reader.members()

    assert_linear(chain, listed, small=400)


def test_open_long_dangling_chain_raises_link_target_not_found(
    tmp_path: Path,
) -> None:
    n = 2000
    path = _symlink_chain_tar(tmp_path / "dangling.tar", n, last_target=f"l{n}")
    with open_archive(path) as reader:
        start = reader.get("l0")
        assert start is not None and start.link_target_member is None
        with pytest.raises(LinkTargetNotFoundError):
            reader.open("l0")


def test_open_long_cycle_raises_read_error(tmp_path: Path) -> None:
    n = 2000
    path = _symlink_chain_tar(tmp_path / "cycle.tar", n, last_target="l0")
    with open_archive(path) as reader:
        start = reader.get("l0")
        assert start is not None and start.link_target_member is None
        with pytest.raises(ReadError, match="Link cycle detected") as info:
            reader.open("l0")
    # The member name is an attribute, rendered once by __str__, not repeated in
    # the message text.
    assert info.value.member_name is not None
    assert str(info.value).count(info.value.member_name) == 1


# The terminal memo is sound only because every lookup is node-local. These shapes
# reuse the memo from a second starting member, which the straight chains above never do.


def _tar(path: Path, entries: list[tuple[str, str, str | None]]) -> Path:
    """``entries`` are ``(name, kind, target)``; kind is "file", "dir", "sym" or "hard"."""
    with tarfile.open(path, "w") as tf:
        for name, kind, target in entries:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
                continue
            if kind == "file":
                data = f"payload:{name}".encode()
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
                continue
            info.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
            assert target is not None
            info.linkname = target
            tf.addfile(info)
    return path


def _terminal_names(reader: ArchiveReader) -> dict[str, str | None]:
    return {
        m.name: (m.link_target_member.name if m.link_target_member else None)
        for m in reader.members()
        if m.is_link
    }


def test_tail_into_cycle_leaves_every_prefix_unresolved(tmp_path: Path) -> None:
    entries: list[tuple[str, str, str | None]] = [
        ("t0", "sym", "t1"),
        ("t1", "sym", "t2"),
        ("t2", "sym", "c0"),
        ("c0", "sym", "c1"),
        ("c1", "sym", "c0"),
    ]
    with open_archive(_tar(tmp_path / "rho.tar", entries)) as reader:
        assert set(_terminal_names(reader).values()) == {None}
        with pytest.raises(ReadError, match="Link cycle detected"):
            reader.open("t0")


def test_hardlink_chain_resolves_every_hop(tmp_path: Path) -> None:
    entries: list[tuple[str, str, str | None]] = [
        ("f", "file", None),
        ("h1", "hard", "f"),
        ("h2", "hard", "h1"),
        ("h3", "hard", "h2"),
    ]
    with open_archive(_tar(tmp_path / "hard.tar", entries)) as reader:
        assert _terminal_names(reader) == {"h1": "f", "h2": "f", "h3": "f"}
        assert reader.read("h3") == b"payload:f"


def test_converging_chains_share_the_memo(tmp_path: Path) -> None:
    entries: list[tuple[str, str, str | None]] = [
        ("a", "sym", "m"),
        ("b", "sym", "m"),
        ("m", "sym", "end"),
        ("end", "file", None),
    ]
    with open_archive(_tar(tmp_path / "branch.tar", entries)) as reader:
        assert _terminal_names(reader) == {"a": "end", "b": "end", "m": "end"}
        assert reader.read("b") == b"payload:end"


@pytest.mark.parametrize(
    ("order", "finalized", "streamed"),
    [
        pytest.param("x x/ s h", {"s": "x", "h": "x/"}, None, id="file-first"),
        pytest.param("x/ x s h", {"s": "x", "h": "x"}, None, id="dir-first"),
        pytest.param(
            "x/ s h x", {"s": "x", "h": "x/"}, {"s": "x/", "h": "x/"}, id="file-last"
        ),
    ],
)
def test_link_target_tie_break_between_file_and_directory(
    tmp_path: Path,
    order: str,
    finalized: dict[str, str],
    streamed: dict[str, str] | None,
) -> None:
    """A target ``x`` names both a file ``x`` and a directory ``x/``.

    A symlink prefers the bare name whatever the order; a hard link takes the later
    of the two listed before it. A link yielded by a streaming pass sees only the
    members before it (``streamed`` defaults to ``finalized``).

    Mutant: give hard links the symlink rule (bare spelling first) and the hard link
    in the file-first case resolves to ``x`` instead of ``x/``.
    """
    kinds: dict[str, tuple[str, str | None]] = {
        "x": ("file", None),
        "x/": ("dir", None),
        "s": ("sym", "x"),
        "h": ("hard", "x"),
    }
    entries = [(name, *kinds[name]) for name in order.split()]
    path = _tar(tmp_path / "tie.tar", entries)
    with open_archive(path) as reader:
        assert _terminal_names(reader) == finalized
    with open_archive(path, streaming=True) as reader:
        yielded = {
            m.name: (m.link_target_member.name if m.link_target_member else None)
            for m, _stream in reader.stream_members()
            if m.is_link
        }
        assert yielded == (streamed or finalized)


@pytest.mark.parametrize("seed", range(20))
def test_memoized_terminals_match_a_fresh_walk_per_member(
    tmp_path: Path, seed: int
) -> None:
    """Random link graphs: the memo must agree with an independent walk per member."""
    rng = random.Random(seed)
    names = [f"n{i}" for i in range(40)]
    entries: list[tuple[str, str, str | None]] = []
    for i, name in enumerate(names):
        roll = rng.random()
        if roll < 0.2:
            entries.append((name, "file", None))
        elif roll < 0.35 and i > 0:
            entries.append((name, "hard", rng.choice(names[:i])))
        else:
            # Includes names that do not exist (dead ends) and forward references.
            entries.append((name, "sym", rng.choice([*names, "missing"])))
    with open_archive(_tar(tmp_path / f"g{seed}.tar", entries)) as reader:
        assert isinstance(reader, BaseArchiveReader)
        members = reader.members()
        # Published, so _resolve_link below reads the complete name index.
        assert reader._materialized is not None
        for member in members:
            if not (member.is_link and member.link_target):
                continue
            fresh = ArchiveMember(
                name=member.name, type=member.type, link_target=member.link_target
            )
            fresh._member_id = member._member_id
            fresh._archive_id = member._archive_id
            reader._resolve_link(fresh, {})
            assert member.link_target_member is fresh.link_target_member, member.name


def _unreachable_but_alive(obj: object) -> None:
    """Leave ``obj`` reachable only through a reference cycle, so reference counting
    never frees it and only a collection does: a dropped object caught in a cycle on
    CPython, and every dropped object on PyPy."""
    cycle: list[object] = [obj]
    cycle.append(cycle)


@pytest.fixture
def collector_paused() -> Iterator[None]:
    """Pause the cycle collector, so that only the refusal path collects.

    The two "dropped ... is collected" tests that use it fail on CPython if the retry
    is limited to interpreters without reference counting."""
    import gc

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.usefixtures("collector_paused")
def test_a_dropped_pass_is_collected_before_a_new_one_is_refused(
    tmp_path: Path,
) -> None:
    with open_archive(_zip_with_files(tmp_path), streaming=True) as reader:
        passing = iter(reader)
        next(passing)
        _unreachable_but_alive(passing)
        del passing
        assert len(reader.members_report().members) == 2


@pytest.mark.usefixtures("collector_paused")
def test_a_dropped_member_stream_is_collected_before_a_new_open_is_refused(
    tmp_path: Path,
) -> None:
    with open_archive(_zip_with_files(tmp_path)) as reader:
        first, second = reader.members()
        stream = reader.open(first)
        _unreachable_but_alive(stream)
        del stream
        with reader.open(second) as again:
            assert again.read()


@pytest.mark.usefixtures("collector_paused")
def test_a_pass_still_held_is_refused_after_the_collection(tmp_path: Path) -> None:
    with open_archive(_zip_with_files(tmp_path), streaming=True) as reader:
        passing = iter(reader)
        next(passing)
        with pytest.raises(ArchiveyUsageError, match="already active"):
            next(iter(reader))
        passing.close()


def test_an_overlap_refusal_is_a_plain_usage_error(tmp_path: Path) -> None:
    # The docs and topics/errors.md promise ArchiveyUsageError itself for an
    # overlap; the mark that lets a collection retry it stays off the type.
    with open_archive(_zip_with_files(tmp_path)) as reader:
        first, second = reader.members()
        with reader.open(first), pytest.raises(ArchiveyUsageError) as excinfo:
            reader.open(second)
    assert type(excinfo.value) is ArchiveyUsageError


def test_a_closed_reader_is_refused_without_a_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only an overlap can be a dropped pass or stream; a closed reader cannot, so
    # its refusal must not pay for a collection first.
    import gc

    collections: list[int] = []
    monkeypatch.setattr(gc, "collect", lambda *a: collections.append(1) or 0)
    state = _state()
    assert state.mark_reader_closed()
    for attempt in (
        lambda: state.acquire_pass("stream_members"),
        lambda: state.acquire_worker("open"),
        state.reserve_live_stream,
    ):
        with pytest.raises(ArchiveyUsageError, match="has been closed"):
            attempt()
    assert collections == []


def test_closing_a_stream_members_pass_closes_the_backend_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The backend's pass can hold a process (unrar for a solid RAR). Closing the
    # caller's pass closes it at once, even while something else still refers to it,
    # which is every dropped object until a collection on PyPy.
    with open_archive(_zip_with_files(tmp_path)) as reader:
        backend_passes = []
        real = reader._iter_with_data

        def kept(*args: object, **kwargs: object) -> Iterator[object]:
            source = real(*args, **kwargs)
            backend_passes.append(source)
            return source

        monkeypatch.setattr(reader, "_iter_with_data", kept)
        with contextlib.closing(reader.stream_members()) as passing:
            next(iter(passing))
        (source,) = backend_passes
        assert source.gi_frame is None


def _filter_raising_on(name: str) -> Callable[[ArchiveMember], ArchiveMember]:
    def refuse(member: ArchiveMember) -> ArchiveMember:
        if member.name == name:
            raise RuntimeError(f"filter refused {name}")
        return member

    return refuse


def test_an_error_out_of_extraction_closes_its_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Keeping the pass in a list stands in for PyPy, where a dropped pass stays alive
    # until a collection, and for a caller holding the traceback.
    with open_archive(_zip_with_files(tmp_path)) as reader:
        first = reader.members()[0]
        passes = []
        real = reader._stream_members

        def kept(*args: object, **kwargs: object) -> Iterator[object]:
            source = real(*args, **kwargs)  # type: ignore[arg-type]
            passes.append(source)
            return source

        monkeypatch.setattr(reader, "_stream_members", kept)
        with pytest.raises(RuntimeError, match="filter refused") as excinfo:
            reader.extract_all(tmp_path / "out", filter=_filter_raising_on(first.name))
        assert excinfo.value is not None  # the traceback is still held here
        (source,) = passes
        assert source.gi_frame is None


def _tar_with_orphaned_hardlink(tmp_path: Path) -> Path:
    path = tmp_path / "links.tar"
    with tarfile.open(path, "w") as tf:
        data = b"source data"
        info = tarfile.TarInfo("source.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
        link = tarfile.TarInfo("link.txt")
        link.type = tarfile.LNKTYPE
        link.linkname = "source.txt"
        tf.addfile(link)
    return path


def test_an_error_out_of_the_orphan_pass_closes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Extracting only the link leaves its source for a second pass over the archive.
    from archivey.internal.extraction import ExtractionCoordinator

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("linking failed")

    monkeypatch.setattr(ExtractionCoordinator, "_fill_held_source", fail)
    with open_archive(_tar_with_orphaned_hardlink(tmp_path)) as reader:
        passes = []
        real = reader._stream_members

        def kept(*args: object, **kwargs: object) -> Iterator[object]:
            source = real(*args, **kwargs)  # type: ignore[arg-type]
            passes.append(source)
            return source

        monkeypatch.setattr(reader, "_stream_members", kept)
        with pytest.raises(RuntimeError, match="linking failed") as excinfo:
            reader.extract_all(tmp_path / "out", members=["link.txt"], policy="trusted")
        assert excinfo.value is not None  # the traceback is still held here
        # The main pass, then the orphan pass for the link's source: both closed.
        assert len(passes) == 2
        assert all(source.gi_frame is None for source in passes)


def test_a_failed_pass_close_does_not_hide_the_extraction_error() -> None:
    from archivey.internal.extraction import _closing_pass

    class FailingClose:
        def close(self) -> None:
            raise OSError("close failed")

    with (
        pytest.raises(RuntimeError, match="body failed") as excinfo,
        _closing_pass(FailingClose()),
    ):
        raise RuntimeError("body failed")
    assert any("close failed" in note for note in excinfo.value.__notes__)
    with pytest.raises(OSError, match="close failed"), _closing_pass(FailingClose()):
        pass

    # The note is on what the caller will see, not on what carries it.
    for carrier in (SourceFailure, CallerStop):
        error = CorruptionError("the caller's")
        with pytest.raises(carrier), _closing_pass(FailingClose()):
            raise carrier(error)
        assert any("close failed" in note for note in error.__notes__)


@pytest.mark.parametrize("last", ["dangling", "cycle"])
@pytest.mark.parametrize("link", ["symlink", "hardlink-to-symlink"])
def test_a_pass_leaves_no_superseded_target_on_a_link_that_resolves_to_none(
    tmp_path: Path, last: str, link: str
) -> None:
    """The pass points ``L`` at the ``a`` before it. The end of the listing replaces
    that ``a`` with a link that reaches no data, so ``L`` reaches none either, as on a
    reader that ran no pass."""
    entries: list[tuple[str, str, str | None]] = [
        ("a", "file", None),
        ("L", "sym", "a"),
    ]
    if link == "hardlink-to-symlink":
        entries.append(("H", "hard", "L"))
    entries.append(("a", "sym", "nope" if last == "dangling" else "L"))
    name = entries[-2][0]
    path = _tar(tmp_path / "twice.tar", entries)
    with (
        open_archive(path) as fresh,
        pytest.raises(LinkTargetNotFoundError),
    ):
        fresh.read(name)
    with open_archive(path) as reader:
        for _ in reader.stream_members():
            pass
        with pytest.raises(LinkTargetNotFoundError):
            reader.read(name)
        assert reader.get(name).link_target_member is None  # type: ignore[union-attr]


# -- a callback inside a read of a member stream ---------------------------------------

_FILES = {f"f{i}": random.Random(i).randbytes(200_000 + i) for i in range(2)}
_FILES["small"] = b"s" * 100


def _archive_of_files(kind: str) -> bytes:
    out = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(out, "w") as zf:
            for name, data in _FILES.items():
                zf.writestr(name, data)
    elif kind == "7z":
        py7zr = pytest.importorskip("py7zr")
        with py7zr.SevenZipFile(out, "w") as sz:
            for name, data in _FILES.items():
                sz.writef(io.BytesIO(data), name)
    else:
        with tarfile.open(fileobj=out, mode="w:gz" if kind == "tar.gz" else "w") as tar:
            for name, data in _FILES.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _call_inside_a_stream_read(
    kind: str,
    call: Callable[[ArchiveReader, BinaryIO], object],
    already_read: int = 0,
) -> object:
    """What ``call`` gave or raised, run by the first ``on_source_read`` inside a read
    of ``f1``, with the reader and an open stream of ``f0``, of which the first
    ``already_read`` bytes were read. The read runs on a daemon thread, so that a
    deadlock fails the test."""
    armed = False
    inner: list[object] = []
    outer: list[object] = []

    def on_source_read(progress: object) -> None:
        nonlocal armed
        if armed:
            armed = False
            try:
                inner.append(call(reader, other))
            except Exception as exc:  # noqa: BLE001 - the caller checks it
                inner.append(exc)

    with open_archive(
        io.BytesIO(_archive_of_files(kind)),
        concurrent_operations=True,
        on_source_read=on_source_read,
        source_read_step=1,
    ) as reader:
        stream, other = reader.open("f1"), reader.open("f0")
        head = other.read(already_read)

        def read() -> None:
            nonlocal armed
            armed = True
            outer.append(stream.read())

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        thread.join(20)
        assert not thread.is_alive(), "the read waits for its own lock"
        assert outer == [_FILES["f1"]]  # The callback's call changed nothing in it,
        assert head + other.read() == _FILES["f0"]  # nor in the other stream.
    return inner[0]


@pytest.mark.parametrize("kind", ["tar", "zip", "7z"])
@pytest.mark.parametrize(
    "call",
    [
        lambda reader, _: reader.read("small"),
        lambda reader, _: reader.read("f0"),
        lambda reader, _: reader.open("small"),
        lambda reader, _: reader.open_nested("small"),
        lambda reader, _: next(iter(reader.stream_members())),
        lambda reader, _: reader.verify_all(),
    ],
    ids=["read-small", "read", "open", "open_nested", "stream_members", "verify_all"],
)
def test_a_callback_inside_a_stream_read_cannot_read_the_archive(
    kind: str, call: Callable[[ArchiveReader, BinaryIO], object]
) -> None:
    result = _call_inside_a_stream_read(kind, call)
    assert isinstance(result, ArchiveyUsageError), result


@pytest.mark.parametrize("kind", ["tar", "zip", "7z"])
def test_a_callback_inside_a_stream_read_can_look_members_up(kind: str) -> None:
    def look_up(reader: ArchiveReader, _: BinaryIO) -> object:
        member = reader.get("small")
        return member is not None and [m.name for m in reader.members()]

    assert _call_inside_a_stream_read(kind, look_up) == list(_FILES)


@pytest.mark.parametrize("kind", ["tar", "tar.gz", "zip", "7z"])
@pytest.mark.parametrize(
    "call",
    [
        lambda _, other: other.read(10),
        lambda _, other: other.read(150_000),
        lambda _, other: other.seek(100),
    ],
    ids=["read", "read-past-the-buffer", "seek"],
)
def test_a_callback_inside_a_stream_read_cannot_read_another_stream(
    kind: str, call: Callable[[ArchiveReader, BinaryIO], object]
) -> None:
    """The refusal reaches the callback itself, also where the other stream has bytes
    buffered, and that stream reads on after it."""
    refused = _call_inside_a_stream_read(kind, call, already_read=5000)
    assert isinstance(refused, ArchiveyUsageError), refused


@pytest.mark.usefixtures("tar_keeps_nothing")  # The read must reach the source.
@pytest.mark.parametrize("kind", ["tar", "tar.gz", "zip", "7z"])
def test_a_callback_inside_open_cannot_read_another_stream(kind: str) -> None:
    refused: list[Exception] = []
    armed = False

    def on_source_read(progress: object) -> None:
        nonlocal armed
        if armed:
            armed = False
            with pytest.raises(ArchiveyUsageError) as caught:
                other.read(150_000)
            refused.append(caught.value)

    with open_archive(
        io.BytesIO(_archive_of_files(kind)),
        concurrent_operations=True,
        on_source_read=on_source_read,
        source_read_step=1,
    ) as reader:
        other = reader.open("f0")
        head = other.read(5000)
        armed = True
        assert reader.read("f1") == _FILES["f1"]
        assert len(refused) == 1
        assert head + other.read() == _FILES["f0"]


@pytest.mark.parametrize("kind", ["tar", "tar.gz", "zip", "7z"])
def test_a_callback_can_read_an_archive_that_did_not_call_it(kind: str) -> None:
    """Also one whose pass was started outside the callback."""
    data = _archive_of_files(kind)
    done: list[dict[str, bytes]] = []
    moved_on: list[bytes] = []

    def on_source_read(progress: object) -> None:
        if done:
            return
        done.append({})
        with open_archive(io.BytesIO(data), concurrent_operations=True) as inner:
            for member, stream in inner.stream_members():
                assert stream is not None
                done[0][member.name] = stream.read()
            assert inner.read("small") == _FILES["small"]
            assert inner.open("f1").read() == _FILES["f1"]
        for _, stream in outside:
            assert stream is not None
            moved_on.append(stream.read())

    with open_archive(io.BytesIO(data)) as other:
        outside = iter(other.stream_members())
        next(outside)
        with open_archive(io.BytesIO(data), on_source_read=on_source_read) as reader:
            assert reader.read("f0") == _FILES["f0"]
    assert done == [_FILES]
    assert moved_on == list(_FILES.values())[1:]


@pytest.mark.parametrize(
    ("compress", "accelerator"),
    [
        (gzip.compress, AcceleratorMode.OFF),
        pytest.param(gzip.compress, AcceleratorMode.ON, marks=requires("rapidgzip")),
        (lzma.compress, AcceleratorMode.OFF),
    ],
    ids=["gzip", "rapidgzip", "xz"],
)
def test_a_callback_that_reads_a_second_stream_of_the_same_member(
    compress: Callable[[bytes], bytes], accelerator: AcceleratorMode
) -> None:
    data = random.Random(3).randbytes(300_000)
    armed = False
    inner: list[object] = []
    outer: list[bytes] = []

    def on_source_read(progress: object) -> None:
        nonlocal armed
        if armed:
            armed = False
            with pytest.raises(ArchiveyUsageError) as refused:
                second.read(10)
            inner.append(refused.value)

    with open_archive(
        io.BytesIO(compress(data)),
        config=ArchiveyConfig(use_rapidgzip=accelerator),
        concurrent_operations=True,
        on_source_read=on_source_read,
        source_read_step=1,
    ) as reader:
        (member,) = reader.members()
        first, second = reader.open(member), reader.open(member)

        def read() -> None:
            nonlocal armed
            armed = True
            outer.append(first.read())

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        thread.join(20)
        assert not thread.is_alive(), "the read waits for its own lock"
        assert len(inner) == 1
        assert outer == [data]
        assert second.read() == data
