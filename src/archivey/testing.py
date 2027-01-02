"""Checks for a format reader written against :mod:`archivey.formats`.

**Experimental**, as :mod:`archivey.formats` is: any release may change it.

A reader is tried on archives nobody made on purpose: cut short, damaged, read through a
pipe or from a source that returns a few bytes at a time. These checks do that to an
archive the author has, a :class:`FormatSample`, and raise :class:`AssertionError` with
what went wrong. An error the reader raises on the undamaged sample may also come out as
it is. They need no test framework. With pytest, each check of
:data:`SAMPLE_CHECKS` can be a test of its own::

    SAMPLE = FormatSample(DATA, "ace", {"a.txt": b"hello"})

    @pytest.mark.parametrize("check", SAMPLE_CHECKS.values(), ids=SAMPLE_CHECKS)
    def test_sample(check):
        check(SAMPLE)

    def test_probe():
        check_not_detected("ace")

They say nothing about whether the reader understands the format: that takes archives
from the format's own tools, and tests of what they hold.
"""

from __future__ import annotations

import contextlib
import io
import random
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, BinaryIO, cast

from archivey.config import ArchiveyConfig, ListingLimits
from archivey.core import detect_format, open_archive, open_pipe
from archivey.exceptions import (
    ArchiveyError,
    FormatDetectionError,
    ResourceLimitError,
    StreamNotSeekableError,
)
from archivey.internal.format_args import coerce_archive_format
from archivey.internal.overrides import override
from archivey.terminal import quoted
from archivey.types import ArchiveFormat

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.reader import ArchiveReader, ForwardArchiveReader

__all__ = [
    "SAMPLE_CHECKS",
    "FormatSample",
    "check_extraction_stays_inside",
    "check_not_detected",
    "check_sample",
]

_CUTS = 128
"""How many lengths a sample is cut to, unless it is shorter."""

_FLIPS = 256
"""How many damaged copies of a sample are read."""


@dataclass(frozen=True)
class FormatSample:
    """An archive and what is in it. Keep it small: the checks read it hundreds of
    times."""

    data: bytes
    """The archive."""

    format: ArchiveFormat | str
    """What reads it, as ``open_archive(format=)`` takes it."""

    files: Mapping[str, bytes]
    """The name and the content of every regular file, in the order archivey lists
    them. Other members (directories, links) are not listed here. A sample cannot hold
    two files of one name: the second one fails the checks."""

    password: str | bytes | None = None
    """The password, for an encrypted archive."""

    detected: bool = True
    """Whether the bytes alone say that they are ``format``: by a signature, or by a
    probe, with every probe on. ``False`` for a format that only its file extension
    gives away, also when the bytes are detected as another format, as a comic book in a
    ZIP is."""

    cut_noticed: bool = True
    """Whether a file cut short raises. ``False`` for a format that stores neither a
    size nor an end mark nor a checksum, where nothing says that data is missing: a cut
    copy may then give the start of a file without an error, and still nothing else."""


class _PlainSource(io.RawIOBase):
    """A source over ``data`` that returns at most ``most`` bytes a read, and cannot
    seek unless ``seekable``."""

    def __init__(self, data: bytes, *, most: int | None, seekable: bool) -> None:
        super().__init__()
        self._data = io.BytesIO(data)
        self._most = most
        self._can_seek = seekable

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return self._can_seek

    @override
    def readinto(self, buffer: WriteableBuffer, /) -> int:
        with memoryview(buffer) as view, view.cast("B") as target:
            wanted = len(target) if self._most is None else min(len(target), self._most)
            got = self._data.read(wanted)
            target[: len(got)] = got
            return len(got)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if not self._can_seek:
            raise io.UnsupportedOperation("seek")
        return self._data.seek(offset, whence)

    @override
    def tell(self) -> int:
        return self._data.tell()


def _source(data: bytes, *, most: int | None, seekable: bool) -> BinaryIO:
    return cast("BinaryIO", _PlainSource(data, most=most, seekable=seekable))


def _expect(holds: bool, problem: str) -> None:
    # Not an ``assert``, which ``python -O`` takes out.
    if not holds:
        raise AssertionError(problem)


def _open(sample: FormatSample, source: BinaryIO) -> ArchiveReader:
    return open_archive(source, format=sample.format, password=sample.password)


# A name and its bytes for each file met, not a dict: a file listed twice must show.
_Files = list[tuple[str, bytes]]


def _walk(archive: ForwardArchiveReader) -> _Files:
    """The regular files of ``archive``, read in one forward pass. Which members are
    files is asked after it: a ZIP from a pipe does not know before."""
    read = [
        (member, member.name, stream.read())
        for member, stream in archive.stream_members()
        if stream is not None
    ]
    return [(name, data) for member, name, data in read if member.is_file]


def _expect_files(found: _Files, sample: FormatSample, how: str) -> None:
    names = [name for name, _ in found]
    _expect(
        names == list(sample.files),
        f"{how}, the files are {names}, and not {list(sample.files)}",
    )
    for name, content in found:
        _expect(
            content == sample.files[name],
            f"{how}, {quoted(name)} has {len(content)} bytes that are not the "
            f"{len(sample.files[name])} expected",
        )


def _check_reads(sample: FormatSample) -> None:
    """The members and their bytes are the sample's, twice, in either order."""
    with _open(sample, io.BytesIO(sample.data)) as archive:
        members = [member for member in archive.members() if member.is_file]
        again = [member for member in archive.members() if member.is_file]
        _expect(members == again, "a second listing is different from the first")
        _expect_files(
            [(member.name, archive.read(member)) for member in members],
            sample,
            "listed",
        )
        for member in reversed(members):
            _expect(
                archive.read(member) == sample.files[member.name],
                f"{quoted(member.name)} reads differently the second time",
            )
        _expect_files(_walk(archive), sample, "in one pass")


def _check_detection(sample: FormatSample) -> None:
    """The bytes alone are detected as the sample's format, or are not when the sample
    says so.

    A probe runs on a file with no name only when the caller asks for every probe, so a
    sample not detected without that is tried with it."""
    with _open(sample, io.BytesIO(sample.data)) as archive:
        expected = archive.format
    found = None
    for config in (ArchiveyConfig(), ArchiveyConfig(always_probe_content=True)):
        try:
            found = detect_format(io.BytesIO(sample.data), config=config).format
            break
        except FormatDetectionError:
            pass
    name = expected.display_name
    if not sample.detected:
        _expect(found != expected, f"the sample says detected=False, and is {name}")
        return
    _expect(found is not None, f"the sample is not detected as {name}")
    _expect(
        found == expected,
        f"the sample is detected as {found and found.display_name}, not {name}",
    )


def _check_short_reads(sample: FormatSample) -> None:
    """A source that returns fewer bytes than asked for changes nothing."""
    for most in (1, 7):
        source = _source(sample.data, most=most, seekable=True)
        with _open(sample, source) as archive:
            how = f"from a source that returns at most {most} bytes a read"
            _expect_files(_walk(archive), sample, how)


def _check_pipe(sample: FormatSample) -> None:
    """A source that cannot seek is read the same, or refused at the open with
    ``StreamNotSeekableError``."""
    for most in (None, 1):
        source = _source(sample.data, most=most, seekable=False)
        try:
            archive = open_pipe(source, format=sample.format, password=sample.password)
        except StreamNotSeekableError:
            return
        with archive:
            _expect_files(_walk(archive), sample, "from a pipe")


def _read_damaged(sample: FormatSample, data: bytes, how: str) -> _Files:
    """The files that read without an error in ``data``, a damaged copy. Any error but
    archivey's own is the reader's fault."""
    found: _Files = []
    try:
        with _open(sample, io.BytesIO(data)) as archive:
            for member in archive.members():
                if member.is_file:
                    try:
                        found.append((member.name, archive.read(member)))
                    except ArchiveyError:
                        pass
    except ArchiveyError:
        pass
    except Exception as exc:
        raise AssertionError(
            f"{how}, the reader raised {type(exc).__name__} ({exc}), which is not an "
            "ArchiveyError"
        ) from exc
    return found


def _check_cut_short(sample: FormatSample) -> None:
    """A copy that ends early raises archivey's errors only, and a file that still reads
    has the right bytes, or the first of them where the format cannot notice a cut."""
    size = len(sample.data)
    step = max(1, size // _CUTS)
    for length in sorted({*range(0, size, step), *range(max(0, size - 16), size)}):
        how = f"cut to {length} of {size} bytes"
        for name, content in _read_damaged(sample, sample.data[:length], how):
            whole = sample.files.get(name, content)
            _expect(
                whole == content if sample.cut_noticed else whole.startswith(content),
                f"{how}, {quoted(name)} reads without an error and has the wrong bytes",
            )


def _check_damaged(sample: FormatSample) -> None:
    """A copy with a changed byte raises archivey's errors only. Whether the change is
    noticed is up to the format's checksums."""
    size = len(sample.data)
    chooser = random.Random(0)
    places = (
        range(size) if size <= _FLIPS else sorted(chooser.sample(range(size), _FLIPS))
    )
    for place in places:
        for change in (0xFF, 1 << chooser.randrange(8)):
            data = bytearray(sample.data)
            data[place] ^= change
            _read_damaged(
                sample, bytes(data), f"with byte {place} changed to {data[place]:#04x}"
            )


def _check_limits(sample: FormatSample) -> None:
    """The caller's listing limits stop the reader."""
    with _open(sample, io.BytesIO(sample.data)) as archive:
        count = len(archive.members())
    if count == 0:  # nothing a limit could stop
        return
    for limits, stops in (
        (ListingLimits(max_members=count), False),
        (ListingLimits(max_members=count - 1), True),
        (ListingLimits(max_metadata_bytes=1), True),
    ):
        stopped = False
        try:
            with open_archive(
                io.BytesIO(sample.data),
                format=sample.format,
                password=sample.password,
                config=ArchiveyConfig(listing_limits=limits),
            ) as archive:
                archive.members()
        except ResourceLimitError:
            stopped = True
        _expect(
            stopped is stops,
            f"{count} members {'are' if stops else 'are not'} listed under {limits}",
        )


def _check_early_close(sample: FormatSample) -> None:
    """Closing the archive in the middle of a file works, and leaves the caller's
    source open."""

    # Each returns what it opened, so that it is still open when the archive closes.
    def open_one(archive: ArchiveReader) -> object:
        for member in archive.members():
            if member.is_file:
                stream = archive.open(member)
                stream.read(1)
                return stream
        return None

    def leave_a_pass(archive: ArchiveReader) -> object:
        pass_ = archive.stream_members()
        for _, stream in pass_:
            if stream is not None:
                stream.read(1)
                return pass_, stream
        return None

    for use, how in ((open_one, "with a file open"), (leave_a_pass, "during a pass")):
        source = io.BytesIO(sample.data)
        archive = _open(sample, source)
        in_use = None
        try:
            in_use = use(archive)
        finally:
            try:
                archive.close()
            except Exception as exc:
                raise AssertionError(
                    f"closing the archive {how} raised {type(exc).__name__} ({exc})"
                ) from exc
        _expect(not source.closed, f"closing the archive {how} closed its source")
        del in_use


SAMPLE_CHECKS: Mapping[str, Callable[[FormatSample], None]] = MappingProxyType(
    {
        "reads": _check_reads,
        "detection": _check_detection,
        "short_reads": _check_short_reads,
        "pipe": _check_pipe,
        "cut_short": _check_cut_short,
        "damaged": _check_damaged,
        "limits": _check_limits,
        "early_close": _check_early_close,
    }
)
"""The checks of :func:`check_sample` by name. A release may add one."""


def check_sample(sample: FormatSample) -> None:
    """Run every check of :data:`SAMPLE_CHECKS` on ``sample``."""
    for check in SAMPLE_CHECKS.values():
        check(sample)


def _not_archives() -> Iterable[tuple[str, bytes]]:
    """Files that are no archive in any format, as a program meets them."""
    chooser = random.Random(0)
    text = b"The quick brown fox jumps over the lazy dog.\r\n" * 200
    yield "an empty file", b""
    for size in (1, 2, 512, 70_000):
        yield f"{size} zero bytes", bytes(size)
        yield f"{size} bytes of 0xff", b"\xff" * size
    yield "text", text
    yield "text in UTF-8", "Überraschung – привет, 你好\n".encode() * 100
    yield "text in UTF-16", "\ufeffplain text\n".encode("utf-16-le") * 100
    yield "numbers", "".join(f"{n:08d}\n" for n in range(2000)).encode()
    yield "JSON", b'[{"name": "a", "size": 1, "tags": ["x", "y"]},\n' * 100
    yield "XML", b'<?xml version="1.0"?>\n<list><item id="1">a</item></list>\n' * 50
    yield "source code", b"def f(x):\n    return x + 1\n\n\n" * 100
    yield (
        "a picture",
        b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\x10\0\0\0\x10\x08\x06" + text,
    )
    yield (
        "sound",
        b"RIFF\x24\x10\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0" + bytes(range(256)) * 16,
    )
    yield "a counter", b"".join(n.to_bytes(4, "little") for n in range(4096))
    for number in range(400):
        size = chooser.choice((16, 64, 300, 1024, 5000))
        yield f"random bytes {number} ({size} bytes)", chooser.randbytes(size)


def check_not_detected(format: ArchiveFormat | str) -> None:
    """Files that are no archive are not detected as ``format``, with every content probe
    on (``always_probe_content=True``).

    For a format with a probe above all: a probe that says yes too easily takes files
    from the caller, who then sees a broken archive in place of a text file. ``format``
    is given as ``open_archive(format=)`` takes it, and a name no format goes by raises
    :class:`~archivey.ArchiveyUsageError` as it does there."""
    wanted = coerce_archive_format(
        format, call="check_not_detected()", allow_none=False
    )
    config = ArchiveyConfig(always_probe_content=True)
    for what, data in _not_archives():
        try:
            found = detect_format(io.BytesIO(data), config=config).format
        except FormatDetectionError:
            continue
        _expect(found != wanted, f"{what} is detected as {found.display_name}")


_NAMES = (
    "../outside",
    "../../outside",
    "in/../../outside",
    "./../outside",
    "..\\outside",
    "in\\..\\..\\outside",
    "C:\\outside",
    "C:outside",
    "\\\\server\\share\\outside",
    "..",
    ".",
    "a\x1bb",
    "nul",
    "x" * 300,
)


def check_extraction_stays_inside(
    build: Callable[[str], bytes | None], format: ArchiveFormat | str
) -> None:
    """Archives with a file whose name leads elsewhere write nothing outside the
    directory they are extracted to.

    ``build`` returns an archive of one file with the name it gets, or ``None`` when the
    format cannot hold the name. archivey checks the names a reader hands over; this
    finds a reader that writes files by itself, or hands over a name it made safe to
    look at but not to use. It looks in the temporary directory it extracts in, which
    is also the working directory of the process while an archive is open, so a file
    written by a relative name is found too. So do not run it while other threads of the
    process run tests."""
    built = 0
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        absolute = root / "outside"
        for number, name in enumerate((*_NAMES, str(absolute), absolute.as_posix())):
            data = build(name)
            if data is None:
                continue
            built += 1
            # Two levels down, so that ``../../`` is still in the directory looked at.
            place = root / str(number)
            dest = place / "parent" / "dest"
            dest.mkdir(parents=True)
            working = place / "parent" / "working"
            working.mkdir()
            try:
                with (
                    contextlib.chdir(working),
                    open_archive(io.BytesIO(data), format=format) as archive,
                ):
                    archive.extract_all(dest, on_problem="continue")
            except ArchiveyError:
                pass
            except Exception as exc:
                raise AssertionError(
                    f"extracting a file named {quoted(name)} raised {type(exc).__name__} "
                    f"({exc}), which is not an ArchiveyError"
                ) from exc
            stray = [
                path
                for path in root.rglob("*")
                if dest not in (path, *path.parents)
                and path not in (place, place.parent, place / "parent", working)
                and not any(path.is_relative_to(root / str(n)) for n in range(number))
            ]
            _expect(not stray, f"a file named {quoted(name)} was written to {stray}")
    _expect(built > 0, "build returned no archive")
