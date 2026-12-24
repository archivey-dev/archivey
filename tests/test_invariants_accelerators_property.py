"""Hypothesis tests of INV-1a (``dev-docs/invariants.md``): an accelerator changes
speed, not results.

One archive, intact or damaged, is read with an accelerator on and with it off. Both
readers must give the same members, the same bytes, the same error types and the same
positions:

- ``test_rapidgzip_on_and_off_agree`` and ``test_speedups_on_and_off_agree`` read every
  member three ways: a pass, a streaming pass, and random access.
- ``test_rapidgzip_on_and_off_agree_across_seeks`` and
  ``test_speedups_on_and_off_agree_across_seeks`` make the same reads and seeks on one
  member of each reader, and compare each call.

rapidgzip decodes gzip, zlib, raw DEFLATE and bzip2, so those archives come from the
standard library. archivey-speedups decodes formats no Python library writes, so those
tests damage the real files under ``tests/fixtures``.

Differences that are ruled or documented are left out, each where the test makes room
for it:

- a header flag of a second gzip member (``dev-docs/formats/gzip.md`` §5): ``_damaged``;
- the seek that decodes at once and the one that decodes at the next read
  (``compressed-streams`` "A decoder seek decodes at the next read"): ``_same_calls``;
- the ratio limit or the end of the data, whichever a decoder meets first, in a member
  that declares gigabytes it does not hold (``dev-docs/invariants.md``):
  ``_zip_false_size``;
- the checksum given up by a seek that jumps over data (DR-1): ``_same_calls``;
- truncated or corrupt away from Linux, where rapidgzip is built on another decoder
  (DR-4: the split is best effort): ``_kind``.

CI budget: the shared ``archivey`` profile (100 derandomized examples), but 25 for
``test_rapidgzip_on_and_off_agree``, which opens a rapidgzip child process for every
member it reads. About ten seconds in all. Deepen with ``ARCHIVEY_FUZZ_EXAMPLES=2000``.
"""

from __future__ import annotations

import bz2
import gzip
import io
import itertools
import sys
import tarfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

try:
    from hypothesis import (
        HealthCheck,
        event,
        example,
        given,
        settings,
        strategies as st,
    )
except ImportError:  # pragma: no cover - [core-only] leg
    pytest.skip("hypothesis not installed (dev group)", allow_module_level=True)

from archivey import ArchiveFormat, ArchiveStream, ArchiveyConfig, open_archive
from archivey.config import AcceleratorMode
from archivey.exceptions import ArchiveyError, CorruptionError, StreamChecksumError
from archivey.format_policy import FormatPolicy
from archivey.internal.streams.codecs import deps
from archivey.types import MemberType, OptionalLibrary
from tests.conftest import requires
from tests.test_audit2_zip import _build_zip, _Entry, _raw_deflate

_DEEP = settings.default.max_examples > 100
_budget = settings(suppress_health_check=[HealthCheck.too_slow])
_small_budget = settings(
    _budget, max_examples=settings.default.max_examples if _DEEP else 25
)
_timeout = pytest.mark.timeout(0 if _DEEP else 60)
_needs_speedups = pytest.mark.skipif(
    not deps.archivey_speedups.available(), reason="needs archivey-speedups"
)

_RAPIDGZIP = (
    ArchiveyConfig(use_rapidgzip=AcceleratorMode.ON),
    ArchiveyConfig(use_rapidgzip=AcceleratorMode.OFF),
)
_SPEEDUPS = (
    ArchiveyConfig(),
    ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={OptionalLibrary.ARCHIVEY_SPEEDUPS})
    ),
)
_FIXTURES = Path(__file__).parent / "fixtures"

# ---------------------------------------------------------------------------
# Archives
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Built:
    """An archive as read, and how it was made."""

    label: str
    format: ArchiveFormat | None
    data: bytes = field(repr=False)
    damage: str

    def _repr_pretty_(self, printer: Any, cycle: bool) -> None:
        """Keep Hypothesis's failure report short: no archive bytes."""
        printer.text(repr(self))


def _numbers(count: int) -> bytes:
    return b"".join(b"%d " % i for i in range(count))


# Up to about 340 kB: several of rapidgzip's chunks and several 100 kB bzip2 blocks, and
# under the size where the decompression ratio is judged, whose message counts the bytes
# decoded so far.
_payload = st.one_of(
    st.binary(max_size=64),
    st.builds(_numbers, st.sampled_from([10, 5_000, 60_000])),
    st.builds(
        lambda piece, count: piece * count,
        st.binary(min_size=1, max_size=8),
        st.integers(1, 40_000),
    ),
)
_payloads = st.lists(_payload, min_size=1, max_size=3)


def _tar(payloads: list[bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for number, payload in enumerate(payloads):
            info = tarfile.TarInfo(f"m{number}")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return out.getvalue()


def _zip(payloads: list[bytes], method: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as z:
        for number, payload in enumerate(payloads):
            z.writestr(zipfile.ZipInfo(f"m{number}"), payload, method)
    return out.getvalue()


def _zip_false_size(payloads: list[bytes]) -> bytes:
    """A DEFLATE archive whose members declare sizes far from their data's, all under
    the size where the decompression ratio is judged."""
    sizes = itertools.cycle([1_000_000, 5])
    return _build_zip(
        [
            _Entry(b"m%d" % number, _raw_deflate(p), 8, plain=p, usize=size)
            for number, (p, size) in enumerate(zip(payloads, sizes, strict=False))
        ]
    )


def _gzip(payload: bytes) -> bytes:
    return gzip.compress(payload, mtime=0)


def _write(label: str, payloads: list[bytes]) -> tuple[ArchiveFormat, list[bytes]]:
    """The archive's format, and its bytes as the streams they are made of."""
    if label == "gz":
        return ArchiveFormat.GZ, [_gzip(p) for p in payloads]
    if label == "bz2":
        return ArchiveFormat.BZ2, [bz2.compress(p, 1) for p in payloads]
    if label == "zz":
        return ArchiveFormat.ZLIB, [zlib.compress(payloads[0])]
    if label == "tar.gz":
        return ArchiveFormat.TAR_GZ, [_gzip(_tar(payloads))]
    if label == "tar.bz2":
        return ArchiveFormat.TAR_BZ2, [bz2.compress(_tar(payloads), 1)]
    if label == "zip-false-size":
        return ArchiveFormat.ZIP, [_zip_false_size(payloads)]
    method = zipfile.ZIP_BZIP2 if label == "zip-bzip2" else zipfile.ZIP_DEFLATED
    return ArchiveFormat.ZIP, [_zip(payloads, method)]


_LABELS = [
    "gz",
    "bz2",
    "zz",
    "tar.gz",
    "tar.bz2",
    "zip-deflate",
    "zip-bzip2",
    "zip-false-size",
]
_DAMAGES = ["none", "flip", "flip", "zero", "cut", "junk", "insert", "delete"]


def _damaged(
    draw: st.DrawFn, clean: bytes, keep: frozenset[int] = frozenset()
) -> tuple[bytes, str]:
    """``clean`` with one drawn damage, which never lands on an offset in ``keep``.

    Half the time it lands in the last 40 bytes, where the checksums and the end of the
    data are."""
    kind = draw(st.sampled_from(_DAMAGES))
    if kind == "none" or not clean:
        return clean, "none"
    if kind == "junk":
        return clean + draw(st.binary(min_size=1, max_size=40)), kind
    last = len(clean) - 1
    at = draw(st.one_of(st.integers(0, last), st.integers(max(0, last - 40), last)))
    if at in keep:
        at -= 1
    out = bytearray(clean)
    if kind == "flip":
        out[at] ^= draw(st.integers(1, 255))
    elif kind == "zero":
        end = min(
            [at + draw(st.sampled_from([8, 64, 4096])), *(k for k in keep if k > at)]
        )
        out[at:end] = bytes(len(out[at:end]))
    elif kind == "cut":
        del out[at:]
    elif keep:
        # Moved bytes would put others at the kept offsets.
        out[at] ^= 1
    elif kind == "insert":
        out[at:at] = draw(st.binary(min_size=1, max_size=8))
    else:
        del out[at : at + draw(st.integers(1, 8))]
    return bytes(out), f"{kind}@{at}"


@st.composite
def _compressed(draw: st.DrawFn) -> Built:
    label = draw(st.sampled_from(_LABELS))
    fmt, streams = _write(label, draw(_payloads))
    # rapidgzip reads a later gzip member whose header has a reserved flag, and on macOS
    # one with a wrong header checksum; the standard library refuses both. Ruled and in
    # gzip.md §5, so the flag byte of each later member stays as it is.
    keep = set()
    if label == "gz":
        at = 0
        for stream in streams[:-1]:
            at += len(stream)
            keep.add(at + 3)
    data, damage = _damaged(draw, b"".join(streams), frozenset(keep))
    return Built(label, fmt, data, damage)


def _late_damage() -> Built:
    """Damage in the last member of a ``.tar.bz2`` of over 20 blocks. Drawn sizes this
    large would make every example slow, and the first reader to fail on it lost the
    members before the damage."""
    clean = bytearray(bz2.compress(_tar([_numbers(150_000)] * 2), 1))
    clean[-3000] ^= 1
    return Built("tar.bz2", ArchiveFormat.TAR_BZ2, bytes(clean), "flip@-3000")


def _speedup_files() -> list[Path]:
    """The real files small enough to decode many times with the Python decoders."""
    found = [
        *_FIXTURES.glob("external/lha_lhasa/*"),
        *_FIXTURES.glob("external/arj_310/*.arj"),
        *_FIXTURES.glob("external/cab_libarchive/*.cab"),
        *_FIXTURES.glob("external/lzop/*.lzo"),
        *_FIXTURES.glob("sevenzip/riscv*.7z"),
        *_FIXTURES.glob("zipcrypto/*.zip"),
    ]
    return sorted(path for path in found if path.stat().st_size < 60_000)


_SPEEDUP_FILES = _speedup_files()


@st.composite
def _fixture_files(draw: st.DrawFn) -> Built:
    path = draw(st.sampled_from(_SPEEDUP_FILES))
    data, damage = _damaged(draw, path.read_bytes())
    # The format of the intact file: damage at the start must not end the comparison.
    return Built(path.name, _format_of(path), data, damage)


def _format_of(path: Path) -> ArchiveFormat:
    with open_archive(path, password=_PASSWORDS) as reader:
        return reader.format


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

# Of the encrypted fixtures; unused by an archive that is not encrypted.
_PASSWORDS = ["secret", "garbled"]


def _kind(error: ArchiveyError) -> str:
    """The error's type; away from Linux, any damage is one type."""
    if sys.platform != "linux" and isinstance(error, CorruptionError):
        return "damage"
    return type(error).__name__


def _open(built: Built, config: ArchiveyConfig, **kwargs: Any) -> Any:
    return open_archive(
        io.BytesIO(built.data),
        format=built.format,
        config=config,
        password=_PASSWORDS,
        **kwargs,
    )


def _pass(built: Built, config: ArchiveyConfig, *, streaming: bool) -> list[object]:
    """What one pass gives: each member with its bytes or its error, then the error the
    pass ended with."""
    out: list[object] = []
    try:
        with _open(built, config, streaming=streaming) as reader:
            for member, stream in reader.stream_members():
                content: object = None
                if stream is not None:
                    try:
                        content = stream.read()
                    except ArchiveyError as error:
                        content = _kind(error)
                out.append((member.name, member.type, member.size, content))
    except ArchiveyError as error:
        out.append(_kind(error))
    return out


def _random_access(built: Built, config: ArchiveyConfig) -> list[object]:
    out: list[object] = []
    try:
        with _open(built, config) as reader:
            report = reader.members_report()
            for member in report.members:
                content: object = None
                if member.type is MemberType.FILE:
                    try:
                        content = reader.read(member)
                    except ArchiveyError as error:
                        content = _kind(error)
                out.append((member.name, member.type, member.size, content))
            if report.error is not None:
                out.append(_kind(report.error))
    except ArchiveyError as error:
        out.append(_kind(error))
    return out


def _short(outcome: list[object]) -> list[object]:
    """``outcome`` for a failure message: lengths in place of long bytes."""
    return [
        tuple(f"<{len(p)} bytes>" if isinstance(p, bytes) else p for p in part)
        if isinstance(part, tuple)
        else part
        for part in outcome
    ]


def _same_reads(built: Built, on: ArchiveyConfig, off: ArchiveyConfig) -> None:
    event(f"{built.damage.split('@')[0]}")
    for name, read in {
        "pass": lambda config: _pass(built, config, streaming=False),
        "streaming": lambda config: _pass(built, config, streaming=True),
        "random access": lambda config: _random_access(built, config),
    }.items():
        with_it, without = read(on), read(off)
        assert with_it == without, (name, _short(with_it), _short(without))


# ---------------------------------------------------------------------------
# Reads and seeks
# ---------------------------------------------------------------------------

_calls = st.lists(
    st.one_of(
        st.tuples(st.just("read"), st.sampled_from([-1, 1, 100, 4096, 65536, 1 << 20])),
        st.tuples(st.just("seek"), st.sampled_from([0, 1, 1000, 150_000, 400_000])),
        st.tuples(st.just("seek"), st.integers(0, 300_000)),
        st.tuples(st.just("back from end"), st.integers(0, 50)),
        st.tuples(st.just("back from end"), st.integers(0, 300_000)),
        st.tuples(st.just("back"), st.integers(0, 5000)),
    ),
    min_size=1,
    max_size=8,
)


@dataclass(frozen=True)
class Raised:
    kind: str
    checksum: bool


def _call(stream: ArchiveStream, name: str, number: int) -> bytes | int | Raised:
    try:
        if name == "read":
            return stream.read(number)
        if name == "seek":
            return stream.seek(number)
        whence = io.SEEK_CUR if name == "back" else io.SEEK_END
        return stream.seek(-number, whence)
    except ArchiveyError as error:
        checksum = type(error).__name__ == "StreamChecksumError" or "igest" in str(
            error
        )
        return Raised(_kind(error), checksum)


def _same_calls(
    on: ArchiveStream, off: ArchiveStream, calls: list[tuple[str, int]]
) -> None:
    """Make each call on both streams and compare what it gives and where it leaves
    each stream.

    ``checked`` is how far the caller has read the data from the start without a gap (a
    seek to 0 starts the checksum again, so it forgets what was read), and ``jumped`` is
    set while the last seek went past it. The accelerator may have jumped over that gap
    without checking it, so the checksum verdict the other decoder gives, having read
    all of it, is no difference (DR-1: a caller who skips data gives the checksum up). A
    seek that skips nothing keeps the verdict on both sides."""
    checked = 0
    jumped = False
    done: list[object] = []
    for name, number in calls:
        got, wanted = _call(on, name, number), _call(off, name, number)
        done.append((name, number))
        if name != "read":
            landed = wanted if isinstance(got, Raised) else got
            if landed == 0:
                checked = 0
            jumped = isinstance(landed, Raised) or landed > checked
            if isinstance(got, Raised) != isinstance(wanted, Raised):
                # One decoder reached the damage in the seek, the other reaches it in
                # the next read. Both start again after that.
                early, late = (on, off) if isinstance(got, Raised) else (off, on)
                error = got if isinstance(got, Raised) else wanted
                assert isinstance(error, Raised)
                again = _call(early, "read", 1)
                assert isinstance(again, Raised), (done, error, again)
                assert again.kind == error.kind, (done, error, again)
                if not (jumped and late is on and error.checksum):
                    after = _call(late, "read", 1)
                    assert isinstance(after, Raised), (done, error, after)
                    assert after.kind == error.kind, (done, error, after)
                assert on.seek(0) == off.seek(0) == 0
                checked, jumped = 0, False
                continue
        if (
            jumped
            and isinstance(wanted, Raised)
            and wanted.checksum
            and not isinstance(got, Raised)
        ):
            assert on.seek(0) == off.seek(0) == 0
            checked, jumped = 0, False
            continue
        same = (
            got.kind == wanted.kind
            if isinstance(got, Raised) and isinstance(wanted, Raised)
            else got == wanted
        )
        assert same, (done, *_short([(got, wanted)]))
        assert on.tell() == off.tell(), done
        if not jumped:
            checked = max(checked, on.tell())


class _Checksummed(io.BytesIO):
    """A stand-in for a member with a wrong checksum: the read that reaches the end
    raises, if this decoder gives the verdict."""

    def __init__(self, data: bytes, *, tells: bool) -> None:
        super().__init__(data)
        self._tells = tells

    def read(self, size: int | None = -1, /) -> bytes:
        data = super().read(size)
        if self._tells and self.tell() == len(self.getbuffer()):
            raise StreamChecksumError("Wrong checksum")
        return data


@pytest.mark.parametrize(
    ("calls", "waived"),
    [
        pytest.param([("read", 1), ("back", 0), ("read", -1)], False, id="no-op-seek"),
        pytest.param([("read", 9), ("seek", 4), ("read", -1)], False, id="seek-back"),
        pytest.param([("read", 1), ("seek", 4), ("read", -1)], True, id="data-skipped"),
        pytest.param(
            [("read", 9), ("seek", 0), ("seek", 4), ("read", -1)],
            True,
            id="data-skipped-after-a-restart",
        ),
        pytest.param(
            [("seek", 4), ("read", -1), ("read", -1)], False, id="read-again-from-start"
        ),
    ],
)
def test_only_skipped_data_waives_the_checksum(
    calls: list[tuple[str, int]], waived: bool
) -> None:
    """The comparison must not hide a lost checksum verdict: only a seek past data
    that nobody read gives it up, and only until the streams start again."""
    on: Any = _Checksummed(b"0123456789", tells=False)
    off: Any = _Checksummed(b"0123456789", tells=True)
    if waived:
        _same_calls(on, off, calls)
        return
    with pytest.raises(AssertionError):
        _same_calls(on, off, calls)


def _same_across_seeks(
    built: Built,
    on: ArchiveyConfig,
    off: ArchiveyConfig,
    member: int,
    calls: list[tuple[str, int]],
) -> None:
    readers: list[Any] = []
    streams: list[Any] = []
    try:
        for config in (on, off):
            try:
                reader = _open(built, config, seekable_members=True)
                readers.append(reader)
                files = [
                    m
                    for m in reader.members_report().members
                    if m.type is MemberType.FILE
                ]
                streams.append(
                    reader.open(files[member % len(files)]) if files else "no files"
                )
            except ArchiveyError as error:
                streams.append(_kind(error))
        with_it, without = streams
        if isinstance(with_it, str) or isinstance(without, str):
            assert with_it == without
            event("nothing to read")
            return
        _same_calls(with_it, without, calls)
    finally:
        for opened in (*streams, *readers):
            if not isinstance(opened, str):
                opened.close()


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


@requires("rapidgzip")
@_timeout
@_small_budget
@given(built=_compressed())
@example(built=_late_damage())
def test_rapidgzip_on_and_off_agree(built: Built) -> None:
    event(built.label)
    _same_reads(built, *_RAPIDGZIP)


@requires("rapidgzip")
@_timeout
@_budget
@given(built=_compressed(), member=st.integers(0, 2), calls=_calls)
def test_rapidgzip_on_and_off_agree_across_seeks(
    built: Built, member: int, calls: list[tuple[str, int]]
) -> None:
    event(built.label)
    _same_across_seeks(built, *_RAPIDGZIP, member, calls)


@_needs_speedups
@_timeout
@_budget
@given(built=_fixture_files())
def test_speedups_on_and_off_agree(built: Built) -> None:
    _same_reads(built, *_SPEEDUPS)


@_needs_speedups
@_timeout
@_budget
@given(built=_fixture_files(), member=st.integers(0, 2), calls=_calls)
def test_speedups_on_and_off_agree_across_seeks(
    built: Built, member: int, calls: list[tuple[str, int]]
) -> None:
    _same_across_seeks(built, *_SPEEDUPS, member, calls)
