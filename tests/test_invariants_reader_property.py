"""Hypothesis tests of reader invariants (``dev-docs/invariants.md``), run on real readers.

Three tests, over small ZIP and TAR archives that Hypothesis builds with the standard
library and then damages (one flipped byte, or a cut):

- ``test_access_modes_agree`` (INV-1, INV-2, INV-3): one archive read five ways gives
  the same members, the same bytes and the same errors; a member whose bytes come back
  without an error has its original bytes (ZIP, which has a CRC per member); and every
  error is an ``ArchiveyError``.
- ``test_verdict_sequence`` (INV-5, INV-6): on a ZIP member with a flipped data byte,
  the fixed sequence read to the end, read again, seek to 0, read a prefix, read to
  the end, close. It runs on every example, so CI does not depend on the state machine
  happening to build it.
- ``ReaderLifecycle`` (INV-4 to INV-9): a ``RuleBasedStateMachine`` that drives one
  random-access reader through random sequences of opens, reads, seeks, closes and
  listings, and checks each call against a model: what a stream must return, which
  calls must refuse, and what a call after an error or after ``close()`` must do.

The archives come from ``zipfile`` and ``tarfile``, not from archivey, so the expected
bytes are independent of the code under test.

CI budget: the shared ``archivey`` profile (``max_examples=100``, derandomized). Deepen
with ``ARCHIVEY_FUZZ_EXAMPLES=2000``; a long run goes to GitHub CI from a pushed branch.
A shrunk counterexample is pinned as an ``@example`` or a unit test before the fix.
"""

from __future__ import annotations

import io
import tarfile
import tempfile
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

try:
    from hypothesis import HealthCheck, assume, event, given, settings, strategies as st
    from hypothesis.stateful import (
        RuleBasedStateMachine,
        initialize,
        invariant,
        precondition,
        rule,
    )
except ImportError:  # pragma: no cover - [core-only] leg
    pytest.skip("hypothesis not installed (dev group)", allow_module_level=True)

from archivey import ArchiveMember, open_archive, open_pipe
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    EncryptionError,
)
from tests.memory_util import heap_frozen
from tests.streams_util import NonSeekableBytesIO, open_archive_or_pipe

# ---------------------------------------------------------------------------
# Archives: a spec, the bytes the standard library writes for it, and a damage
# ---------------------------------------------------------------------------

# A deeper run (ARCHIVEY_FUZZ_EXAMPLES above the default 100) outlasts the suite's
# 60-second per-test timeout, so it turns that timeout off for these tests.
_DEEP = (
    pytest.mark.timeout(0)
    if settings.default.max_examples > 100
    else pytest.mark.timeout(60)
)

_NAMES = ["a.txt", "b.bin", "d/c.txt", "d/e/f", "g"]
_ZIP_METHODS = [
    zipfile.ZIP_STORED,
    zipfile.ZIP_DEFLATED,
    zipfile.ZIP_BZIP2,
    zipfile.ZIP_LZMA,
]


@dataclass(frozen=True)
class Member:
    name: str
    data: bytes | None  # None: a directory
    method: int = zipfile.ZIP_STORED


@dataclass(frozen=True)
class Built:
    """An archive as written, its damage, and where each member's data lies."""

    fmt: str  # "zip" | "tar"
    members: tuple[Member, ...]
    clean: bytes = field(repr=False)
    data: bytes = field(repr=False)  # after the damage
    damage: str  # "none" | "flip-data" | "flip-any" | "cut"
    # Member name -> (start, end) of its stored data in ``clean``.
    spans: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Names of the members whose stored data the damage touches (or cuts).
    hit: frozenset[str] = frozenset()
    #: Whether a ZIP's sizes and CRC-32s come after the data.
    late: bool = False

    def __repr__(self) -> str:
        members = ", ".join(
            f"{m.name}:{'dir' if m.data is None else f'{len(m.data)}B/m{m.method}'}"
            for m in self.members
        )
        late = ", late" if self.late else ""
        return f"Built({self.fmt}{late}, [{members}], damage={self.damage}, hit={sorted(self.hit)})"

    @property
    def checked(self) -> bool:
        """Whether every member's data carries a checksum (ZIP's CRC; TAR has none)."""
        return self.fmt == "zip"

    def _repr_pretty_(self, printer: Any, cycle: bool) -> None:
        """Keep Hypothesis's failure report short: no archive bytes."""
        printer.text(repr(self))

    def known(self, name: str) -> bool:
        return any(m.name == name.rstrip("/") for m in self.members)

    def expected(self, name: str) -> bytes | None:
        for m in self.members:
            if m.name == name or (m.data is None and m.name == name.rstrip("/")):
                return m.data
        raise KeyError(name)


_payload = st.one_of(
    st.binary(max_size=64),
    # Compressible, multi-block for bzip2/DEFLATE at small sizes.
    st.builds(
        lambda b, n: b * n, st.binary(min_size=1, max_size=8), st.integers(1, 600)
    ),
)


@st.composite
def _specs(draw: st.DrawFn, fmt: str) -> tuple[Member, ...]:
    names = draw(st.lists(st.sampled_from(_NAMES), min_size=1, max_size=5, unique=True))
    out = []
    for name in names:
        if name == "g" and draw(st.booleans()):
            out.append(Member("g", None))
            continue
        method = (
            draw(st.sampled_from(_ZIP_METHODS)) if fmt == "zip" else zipfile.ZIP_STORED
        )
        out.append(Member(name, draw(_payload), method))
    return tuple(out)


class _PipeOut(io.RawIOBase):
    """Cannot seek, so ``zipfile`` writes each member's sizes after its data."""

    def __init__(self, out: io.BytesIO) -> None:
        super().__init__()
        self._out = out

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        return self._out.write(data)


def _write_zip(
    members: tuple[Member, ...], *, late: bool = False
) -> tuple[bytes, dict[str, tuple[int, int]]]:
    buf = io.BytesIO()
    with zipfile.ZipFile(_PipeOut(buf) if late else buf, "w") as z:
        for m in members:
            if m.data is None:
                z.writestr(m.name + "/", b"")
            else:
                z.writestr(
                    zipfile.ZipInfo(m.name, (2020, 1, 1, 0, 0, 0)), m.data, m.method
                )
    raw = buf.getvalue()
    spans = {}
    for info in zipfile.ZipFile(io.BytesIO(raw)).infolist():
        off = info.header_offset
        name_len = int.from_bytes(raw[off + 26 : off + 28], "little")
        extra_len = int.from_bytes(raw[off + 28 : off + 30], "little")
        start = off + 30 + name_len + extra_len
        spans[info.filename.rstrip("/")] = (start, start + info.compress_size)
    return raw, spans


def _write_tar(members: tuple[Member, ...]) -> tuple[bytes, dict[str, tuple[int, int]]]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
        for m in members:
            info = tarfile.TarInfo(m.name)
            info.mtime = 1_600_000_000
            if m.data is None:
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                t.addfile(info)
            else:
                info.size = len(m.data)
                info.mode = 0o644
                t.addfile(info, io.BytesIO(m.data))
    raw = buf.getvalue()
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        spans = {
            i.name: (i.offset_data, i.offset_data + i.size) for i in t.getmembers()
        }
    return raw, spans


@st.composite
def _archives(
    draw: st.DrawFn,
    damages: tuple[str, ...] = ("none", "flip-data", "flip-any", "cut"),
    fmts: tuple[str, ...] = ("zip", "tar"),
    late: st.SearchStrategy[bool] | None = None,
) -> Built:
    """A repeated entry in ``damages`` or ``fmts`` weights the draw toward it. ``late``
    draws whether a ZIP has its sizes after the data (never, by default)."""
    fmt = draw(st.sampled_from(fmts))
    members = draw(_specs(fmt))
    sizes_late = fmt == "zip" and late is not None and draw(late)
    clean, spans = (
        _write_zip(members, late=sizes_late) if fmt == "zip" else _write_tar(members)
    )
    damage = draw(st.sampled_from(damages))
    data = bytearray(clean)
    hit: set[str] = set()
    if damage == "flip-data":
        with_data = [(n, s) for n, s in spans.items() if s[1] > s[0]]
        if not with_data:
            damage = "none"
        else:
            name, (start, end) = draw(st.sampled_from(sorted(with_data)))
            pos = draw(st.integers(start, end - 1))
            data[pos] ^= draw(st.integers(1, 255))
            hit.add(name)
    elif damage == "flip-any":
        pos = draw(st.integers(0, len(data) - 1))
        data[pos] ^= draw(st.integers(1, 255))
        hit = {n for n, (s, e) in spans.items() if s <= pos < e}
    elif damage == "cut":
        cut = draw(st.integers(0, len(data) - 1))
        del data[cut:]
        hit = {n for n, (s, e) in spans.items() if e > cut}
    return Built(
        fmt, members, clean, bytes(data), damage, spans, frozenset(hit), sizes_late
    )


# ---------------------------------------------------------------------------
# INV-1..3: the same archive read five ways
# ---------------------------------------------------------------------------

Event = tuple[str, str, Any]  # (name, type, bytes | error type name)


@pytest.fixture(scope="module")
def scratch() -> Iterator[Path]:
    """Module-scoped so it composes with ``@given``; each example writes its own file."""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def _drain(stream: Any) -> bytes | str:
    try:
        return stream.read()
    except ArchiveyError as exc:
        return type(exc).__name__


def _by_pass(source: Any, fmt: str, **kwargs: Any) -> list[Event]:
    """``stream_members()``: one forward pass, member bytes read as they come."""
    events: list[Event] = []
    try:
        with open_archive_or_pipe(source, format=fmt, **kwargs) as reader:
            for member, stream in reader.stream_members():
                body = None if stream is None else _drain(stream)
                events.append((member.name, member.type.name, body))
    except ArchiveyError as exc:
        events.append(("<end>", "", type(exc).__name__))
    return events


def _by_random_access(source: Any, fmt: str) -> list[Event]:
    """``members_report()`` then ``read()`` per member: the random-access path."""
    events: list[Event] = []
    try:
        with open_archive(source, format=fmt) as reader:
            report = reader.members_report()
            for member in report.members:
                body: bytes | str | None = None
                if member.type.name == "FILE":
                    try:
                        body = reader.read(member)
                    except ArchiveyError as exc:
                        body = type(exc).__name__
                events.append((member.name, member.type.name, body))
            if report.error is not None:
                events.append(("<end>", "", type(report.error).__name__))
    except ArchiveyError as exc:
        events.append(("<end>", "", type(exc).__name__))
    return events


def _by_zip_pipe(data: bytes) -> list[Event]:
    """``open_pipe()`` on a ZIP: one pass, whose members get their types at its end."""
    seen: list[tuple[ArchiveMember, bytes | str | None]] = []
    end: list[Event] = []
    try:
        with open_pipe(NonSeekableBytesIO(data), format="zip") as reader:
            for member, stream in reader.stream_members():
                seen.append((member, None if stream is None else _drain(stream)))
    except ArchiveyError as exc:
        end.append(("<end>", "", type(exc).__name__))
        return [(member.name, "", body) for member, body in seen] + end
    return [(member.name, member.type.name, body) for member, body in seen]


def _modes(built: Built, path: Path) -> dict[str, list[Event]]:
    # format= is given: a path has a name to detect by and a stream has none, which
    # may rightly change the outcome for a damaged archive.
    path.write_bytes(built.data)
    fmt = built.fmt
    modes = {
        "path, stream_members": _by_pass(path, fmt),
        "path, random access": _by_random_access(path, fmt),
        "path, streaming=True": _by_pass(path, fmt, streaming=True),
        "BytesIO, random access": _by_random_access(io.BytesIO(built.data), fmt),
    }
    if fmt != "zip":  # a ZIP from a pipe has its own rules (``_by_zip_pipe``)
        modes["pipe"] = _by_pass(NonSeekableBytesIO(built.data), fmt, pipe=True)
    return modes


@_DEEP
@settings(
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture]
)
@given(built=_archives())
def test_access_modes_agree(built: Built, scratch: Path) -> None:
    """INV-1 (DR-5): the same members, bytes and errors in every access mode, for an
    archive whose damage, if any, lies inside one member's data or cuts the archive
    short. INV-2 (DR-1): bytes delivered without an error are the original bytes,
    wherever the damage is, for ZIP. INV-3 (DR-15a): every error is an ArchiveyError
    (``_by_pass`` and ``_by_random_access`` catch only those)."""
    outcomes = _modes(built, scratch / f"archive.{built.fmt}")

    # INV-2: in every mode, a member read without an error has its original bytes.
    # TAR has no member checksum, so only ZIP promises this under damage.
    if built.fmt == "zip" or built.damage == "none":
        for mode, events in outcomes.items():
            for name, _type, body in events:
                # A flipped byte in a ZIP local header can rename a member (no checksum
                # covers names); such a name has no original bytes to compare with.
                if isinstance(body, bytes) and built.known(name):
                    assert body == built.expected(name), (mode, name, built)

    if built.damage == "none":
        expected = [m.name.rstrip("/") for m in built.members]
        for mode, events in outcomes.items():
            assert [e[0].rstrip("/") for e in events] == expected, (mode, events)

    # INV-1: all modes agree. A flipped byte outside member data (headers, central
    # directory) may change what each mode sees (DR-5a), so those only get INV-2/3.
    if built.damage != "flip-any":
        reference = outcomes["path, stream_members"]
        for mode, events in outcomes.items():
            assert events == reference, (mode, built, outcomes)


@_DEEP
@settings(
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture]
)
@given(
    built=_archives(damages=("none", "flip-data"), fmts=("zip",), late=st.booleans())
)
def test_a_zip_reads_from_a_pipe_as_from_a_file(built: Built, scratch: Path) -> None:
    """INV-1 for a ZIP from a pipe, with the sizes before or after the data.

    With the sizes after the data, two things differ for a damaged member. A file read
    stops at the first byte past the size (``CorruptionError``), where a pipe decodes on
    and can meet a cut stream first (``TruncatedError``). And the pass may end at the
    member, since where the next one starts is then not known."""
    path = scratch / "archive.zip"
    path.write_bytes(built.data)
    from_file = _by_pass(path, "zip")
    from_pipe = _by_zip_pipe(built.data)
    if not (built.late and built.hit):
        assert from_pipe == from_file, built
        return
    (hit,) = built.hit
    at = [name.rstrip("/") for name, _type, _body in from_file].index(hit)
    ended = from_pipe[-1][0] == "<end>"
    if ended:
        from_pipe.pop()
        assert len(from_pipe) <= at + 1, (built, from_file, from_pipe)
    # An ended pass leaves the types unknown.
    seen = [(name, "" if ended else kind, body) for name, kind, body in from_pipe]
    want = [(name, "" if ended else kind, body) for name, kind, body in from_file]
    if len(seen) > at and want[at][2] == "CorruptionError" != seen[at][2]:
        assert seen[at][2] == "TruncatedError", (built, from_file, from_pipe)
        seen[at] = want[at]
    assert seen == (want[: len(seen)] if ended else want), built


# ---------------------------------------------------------------------------
# INV-5, INV-6: the call sequence after a verdict, on every damaged ZIP member
# ---------------------------------------------------------------------------


def _recoverable_prefix(reader: Any, name: str) -> int:
    """How many bytes one-byte reads deliver from a fresh stream before the verdict."""
    count = 0
    with reader.open(name) as fresh:
        try:
            while fresh.read(1):
                count += 1
        except _VERDICTS:
            pass
    return count


@_DEEP
@settings(suppress_health_check=[HealthCheck.too_slow])
@given(
    built=_archives(damages=("flip-data",), fmts=("zip",)),
    first=st.sampled_from([-1, 4096]),
    again=st.sampled_from([-1, 1, 4096]),
    prefix=st.integers(1, 3),
)
def test_verdict_sequence(built: Built, first: int, again: int, prefix: int) -> None:
    """The sequence the state machine reaches only by chance, run on every example:
    read a damaged ZIP member to its end (a verdict), read again (the same verdict, no
    bytes), seek to 0, read a prefix inside the member, then read to the end (the
    verdict again, no bytes), then close (quiet). A flip that changes nothing the
    decoder sees gives the original bytes instead (INV-5)."""
    assume(len(built.hit) == 1)  # an archive of directories only has no data to flip
    name = next(iter(built.hit))
    expected = built.expected(name)
    assert expected is not None
    with open_archive(
        io.BytesIO(built.data), format="zip", seekable_members=True
    ) as reader:
        try:
            # Inside the member, the recoverable prefix reads again after a seek. How
            # long it is depends on where the damage stops the decoder: count it first.
            recoverable = _recoverable_prefix(reader, name)
            stream = reader.open(name)
        except ArchiveyError:
            return  # refused at open: nothing for a stream to get wrong
        got = bytearray()
        try:
            while chunk := stream.read(first):
                got += chunk
                if first < 0:
                    break
        except _VERDICTS as exc:
            verdict = exc
        else:
            assert bytes(got) == expected  # INV-5: no error means the original bytes
            stream.close()
            return
        event("verdict")
        with pytest.raises(type(verdict)) as info:
            stream.read(again)
        assert info.value.args == verdict.args
        assert stream.seekable()
        assert stream.seek(0) == 0
        n = min(prefix, recoverable, max(len(expected) - 1, 0))
        if n:
            assert len(stream.read(n)) == n
            event("prefix after a seek")
        with pytest.raises(type(verdict)):
            stream.read(-1)  # reaches the end: the verdict again, no bytes
        stream.close()
        stream.close()


# ---------------------------------------------------------------------------
# INV-4..9: one random-access reader driven through random call sequences
# ---------------------------------------------------------------------------

_VERDICTS = (CorruptionError, EncryptionError)  # TruncatedError is a CorruptionError


@dataclass
class _StreamModel:
    name: str
    size: int
    expected: bytes
    pos: int = 0
    # Bytes delivered so far, while every read since position 0 was contiguous.
    from_start: bytearray | None = field(default_factory=bytearray)
    verdict: BaseException | None = None
    seeked_since_verdict: bool = False
    closed: bool = False


def _plain_usage_error(exc: BaseException) -> bool:
    """A closed-reader refusal: ``ArchiveyUsageError``, neither TypeError nor ValueError."""
    return (
        isinstance(exc, ArchiveyUsageError)
        and not isinstance(exc, TypeError)
        and not isinstance(exc, ValueError)
    )


# Rule preconditions are named functions, not lambdas: Hypothesis describes each
# precondition on every rule draw, and 6.100.0 (our minimum, CI's all-lowest leg)
# re-reads the source file for each lambda it describes. That made the state machine
# run past pytest's timeout there.


def _can_open_member(self: ReaderLifecycle) -> bool:
    return self._usable() and bool(self.names) and not self._has_stream()


def _has_usable_stream(self: ReaderLifecycle) -> bool:
    return self._usable() and self._has_stream()


def _has_stream_on_open_reader(self: ReaderLifecycle) -> bool:
    return self._has_stream() and not self.reader_closed


def _holds_stream(self: ReaderLifecycle) -> bool:
    return self.stream is not None


def _usable_without_stream(self: ReaderLifecycle) -> bool:
    return self._usable() and not self._has_stream()


def _reader_after_six_steps(self: ReaderLifecycle) -> bool:
    return self.reader is not None and self.steps >= 6


class ReaderLifecycle(RuleBasedStateMachine):
    """Drive one random-access reader (no ``concurrent_operations``) and check:

    - INV-4: a stream returns the member's bytes at its position; ``tell()`` follows.
    - INV-5 (DR-1): a member read start to end without an error is the original bytes.
    - INV-6: after a content verdict, ``read`` raises it again (same type and args, no
      bytes) until a seek; after a seek the read that reaches the end raises it again.
    - INV-7: a second open while a stream is open raises ``ArchiveyUsageError`` and the
      first stream stays readable at the same position.
    - INV-8: a closed stream raises ``ValueError`` on read; ``close()`` never raises a
      verdict and can repeat.
    - INV-9: after ``reader.close()``, reader calls raise a plain
      ``ArchiveyUsageError``; an open stream reports ``closed`` and its read raises
      ``ValueError``; a second ``reader.close()`` is quiet.
    """

    def __init__(self) -> None:
        super().__init__()
        self.built: Built | None = None
        self.reader: Any = None
        self.reader_closed = False
        self.names: list[str] = []
        self.stream: Any = None
        self.model: _StreamModel | None = None
        self.steps = 0

    # -- setup --------------------------------------------------------------

    # Weighted toward ZIP with damage in member data: the archives whose members
    # raise a verdict, which the INV-5/INV-6 rules need to run at the CI budget.
    @initialize(
        built=_archives(
            damages=("none", "flip-data", "flip-data", "flip-data", "cut"),
            fmts=("zip", "zip", "zip", "tar"),
        ),
        seekable=st.booleans(),
    )
    def open_reader(self, built: Built, seekable: bool) -> None:
        event(f"archive: {built.fmt}, {built.damage}")
        self.built = built
        try:
            self.reader = open_archive(
                io.BytesIO(built.data), format=built.fmt, seekable_members=seekable
            )
            report = self.reader.members_report()
        except ArchiveyError:
            assert built.damage != "none"
            if self.reader is not None:
                self.reader.close()
                self.reader = None
            return
        self.names = [m.name for m in report.members if m.type.name == "FILE"]
        if built.damage == "none":
            assert report.error is None
            assert self.names == [m.name for m in built.members if m.data is not None]

    def teardown(self) -> None:
        if self.reader is not None:
            self.reader.close()

    # -- helpers ------------------------------------------------------------

    def _usable(self) -> bool:
        return self.reader is not None and not self.reader_closed

    def _has_stream(self) -> bool:
        return (
            self.stream is not None and self.model is not None and not self.model.closed
        )

    def _damaged(self, name: str) -> bool:
        assert self.built is not None
        return name in self.built.hit

    def _unchecked_damage(self, name: str) -> bool:
        """Damage no checksum can see: the bytes may be wrong without an error."""
        assert self.built is not None
        return self._damaged(name) and not self.built.checked

    # -- rules: streams -----------------------------------------------------

    @precondition(_can_open_member)
    @rule(data=st.data())
    def open_member(self, data: st.DataObject) -> None:
        assert self.built is not None
        # Open a damaged member most of the time, so the rules behind a verdict
        # (INV-5's seek back, INV-6) run at the CI budget rather than by chance.
        damaged = [n for n in self.names if self._damaged(n)]
        pool = damaged if damaged and data.draw(st.integers(0, 3)) else self.names
        name = data.draw(st.sampled_from(pool))
        try:
            stream = self.reader.open(name)
        except ArchiveyError:
            assert self._damaged(name), name
            return
        expected = self.built.expected(name)
        assert expected is not None
        if self._damaged(name):
            event("opened a damaged member")
        self.stream = stream
        self.model = _StreamModel(name, len(expected), expected)

    @precondition(_has_usable_stream)
    @rule(data=st.data())
    def second_open_refused(self, data: st.DataObject) -> None:
        """INV-7."""
        assert self.model is not None
        name = data.draw(st.sampled_from(self.names))
        with pytest.raises(ArchiveyUsageError):
            self.reader.open(name)
        assert self.stream.tell() == self.model.pos

    @precondition(_has_stream_on_open_reader)
    @rule(n=st.sampled_from([-1, 0, 1, 7, 100, 4096]))
    def read(self, n: int) -> None:
        """INV-4, INV-5, INV-6."""
        m = self.model
        assert m is not None
        if m.verdict is not None and not m.seeked_since_verdict:
            if n == 0:
                # Q2 (dev-docs/invariants.md): read(0) is a no-op, as on any io
                # stream; the verdict waits for the next read that asks for bytes.
                assert self.stream.read(0) == b""
                return
            with pytest.raises(type(m.verdict)) as info:
                self.stream.read(n)
            assert info.value.args == m.verdict.args
            event("read after a verdict re-raised")
            return
        reaches_end = n < 0 or (n > 0 and m.pos + n >= m.size)
        try:
            got = self.stream.read(n)
        except _VERDICTS as exc:
            assert self._damaged(m.name), (m.name, exc)
            if m.verdict is not None:
                assert type(exc) is type(m.verdict)
            event("verdict raised again" if m.verdict is not None else "verdict")
            m.verdict, m.seeked_since_verdict, m.from_start = exc, False, None
            # A read that raised returned nothing: tell() stays at the bytes received.
            return
        if m.verdict is not None and not reaches_end:
            event("prefix read after a seek past a verdict")
        if m.verdict is not None and reaches_end:
            # INV-6: a read reaching the end after a verdict raises it again.
            pytest.fail(
                f"read({n}) at {m.pos} after a verdict returned {len(got)} bytes"
            )
        if not self._damaged(m.name):
            assert got == m.expected[m.pos : m.pos + len(got)], (m.name, m.pos, n)
        if n >= 0:
            assert len(got) <= n
            if not self._damaged(m.name):
                assert len(got) == min(n, max(m.size - m.pos, 0))
        if m.from_start is not None and not self._unchecked_damage(m.name):
            m.from_start += got
            if len(m.from_start) >= m.size or (n != 0 and not got) or n < 0:
                # INV-5: reached the end with no error.
                assert bytes(m.from_start) == m.expected, m.name
        m.pos += len(got)
        assert self.stream.tell() == m.pos

    @precondition(_has_stream_on_open_reader)
    @rule(where=st.sampled_from(["start", "middle", "end", "past"]))
    def seek(self, where: str) -> None:
        m = self.model
        assert m is not None
        target = {"start": 0, "middle": m.size // 2, "end": m.size, "past": m.size + 5}[
            where
        ]
        if not self.stream.seekable():
            return
        assert self.stream.seek(target) == target
        assert self.stream.tell() == target
        m.pos = target
        m.from_start = bytearray() if target == 0 else None
        if m.verdict is not None:
            event("seek after a verdict")
            m.seeked_since_verdict = True

    @precondition(_holds_stream)
    @rule()
    def close_stream(self) -> None:
        """INV-8."""
        assert self.model is not None
        self.stream.close()  # never raises a verdict
        self.stream.close()  # a repeat is quiet
        assert self.stream.closed
        with pytest.raises(ValueError):
            self.stream.read(1)
        self.model.closed = True
        self.stream = None

    # -- rules: reader ------------------------------------------------------

    @precondition(_usable_without_stream)
    @rule()
    def read_whole(self) -> None:
        """``reader.read()`` of each member: undamaged ones give their bytes."""
        assert self.built is not None
        for name in self.names:
            try:
                got = self.reader.read(name)
            except ArchiveyError:
                assert self._damaged(name), name
                continue
            if not self._unchecked_damage(name):
                assert got == self.built.expected(name), name

    @rule()
    def list_again(self) -> None:
        """A second listing matches the first; on a closed reader it refuses (INV-9)."""
        if self.reader is None:
            return  # open_archive() refused the archive
        if self.reader_closed:
            with pytest.raises(ArchiveyUsageError) as info:
                self.reader.members_report()
            assert _plain_usage_error(info.value), info.value
            return
        report = self.reader.members_report()
        assert [m.name for m in report.members if m.type.name == "FILE"] == self.names

    # Not in the first steps: closing ends every other rule, and short runs are common.
    @precondition(_reader_after_six_steps)
    @rule()
    def close_reader(self) -> None:
        """INV-9."""
        self.reader.close()
        self.reader.close()
        self.reader_closed = True
        if self.stream is not None:
            assert self.stream.closed
            with pytest.raises(ValueError):
                self.stream.read(1)
            assert self.model is not None
            self.model.closed = True
            self.stream = None
        for call in (
            lambda r: r.members(),
            lambda r: r.members_report(),
            lambda r: r.open(self.names[0] if self.names else "x"),
            lambda r: list(r),
        ):
            with pytest.raises(ArchiveyUsageError) as info:
                call(self.reader)
            assert _plain_usage_error(info.value), info.value

    @invariant()
    def stream_position(self) -> None:
        self.steps += 1
        if self._has_stream() and not self.reader_closed:
            assert self.model is not None
            assert self.stream.tell() == self.model.pos


# The machine's CI budget. It is the most expensive test in this file: at 100 examples
# of 25 steps it took about 4 s alone and 31-35 s on a loaded runner (the rapidgzip
# stress gate's main_step scenario, whose stall threshold is 30 s). 40 examples of 15
# steps take about 1.3 s alone and, with this derandomized seed, reach a verdict in
# more examples than the old budget did. A deeper run (ARCHIVEY_FUZZ_EXAMPLES above
# 100) keeps every example and the longer runs.
_LIFECYCLE_CI_EXAMPLES = 40
_LIFECYCLE_CI_STEPS = 15
# test_lifecycle_ci_budget keeps examples x steps at or under this.
_LIFECYCLE_CI_MAX_STEPS = 600
_LIFECYCLE_DEEP = settings.default.max_examples > 100

ReaderLifecycle.TestCase.settings = settings(
    stateful_step_count=25 if _LIFECYCLE_DEEP else _LIFECYCLE_CI_STEPS,
    suppress_health_check=[HealthCheck.too_slow],
    max_examples=(
        settings.default.max_examples
        if _LIFECYCLE_DEEP
        else min(settings.default.max_examples, _LIFECYCLE_CI_EXAMPLES)
    ),
)


@_DEEP
class TestReaderLifecycle(ReaderLifecycle.TestCase):
    @pytest.fixture(autouse=True)
    def _cheap_collections(self) -> Iterator[None]:
        """Every refused open or pass collects, and a run has dozens of them."""
        with heap_frozen():
            yield


def test_lifecycle_ci_budget() -> None:
    """The state machine's CI budget stays small enough to finish well under the
    30 s stall threshold of a loaded runner. Raise it only with a timing under load
    (scripts/investigations/rapidgzip_resume_stress.py, scenario main_step)."""
    if _LIFECYCLE_DEEP:
        pytest.skip("a deep run sets its own budget")
    s = ReaderLifecycle.TestCase.settings
    assert s.max_examples * s.stateful_step_count <= _LIFECYCLE_CI_MAX_STEPS
