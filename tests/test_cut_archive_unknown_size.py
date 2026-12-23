"""A cut CAB, XAR or SquashFS image reads the same whether or not the source's size is known.

Each reader checks a cut against the source's size. A seekable stream archivey does
not recognize (a socket wrapper, a user-written file object) has no size it can learn
cheaply, so the check was skipped. A CAB folder whose data blocks start past the end
then raised ``TruncatedError`` from a member read where a known-size source read the
member as empty. An XAR member cut inside its data reached the codec, which reported
``CorruptionError`` where a known-size source said ``TruncatedError``. A SquashFS
superblock whose ``bytes_used`` ran past the end was refused from a file and listed
clean from a stream of unknown size. And an offset
past what any file can hold, which a known size clamps to an empty read, was sought
and raised ``ValueError``. Found by the fuzz oracle that reads one input from a
``BytesIO`` and from a short-read source.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Callable

import pytest

from archivey import ArchiveyError, open_archive
from archivey.internal.streams.streamtools.shared import SharedSource
from tests.atheris_fuzz import seeds
from tests.conftest import requires
from tests.streams_util import ShortReadBytesIO
from tests.xar_util import XarFile, write_xar


def _outcomes(source: io.RawIOBase | io.BytesIO) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        with open_archive(source) as reader:
            for member in reader:
                if not member.is_file:
                    continue
                try:
                    with reader.open(member) as stream:
                        result = hashlib.sha1(stream.read()).hexdigest()[:12]
                except ArchiveyError as exc:
                    result = type(exc).__name__
                out.append((member.name, result))
    except ArchiveyError as exc:
        out.append(("<open>", type(exc).__name__))
    return out


def _cuts(data: bytes) -> list[int]:
    # Every 7th length for a small seed, spread to about 80 cuts for a big one
    # (each cut opens the archive four times, so every 7th of a 16 KiB seed ran for a
    # minute under coverage), plus the last 64: inside headers, data and the end.
    step = max(7, len(data) // 80)
    return sorted(
        {*range(64, len(data), step), *range(max(64, len(data) - 64), len(data))}
    )


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(seeds.cab_seeds, marks=requires("archivey_package_formats")),
        pytest.param(seeds.xar_seeds, marks=requires("archivey_package_formats")),
        seeds.squashfs_seeds,
    ],
    ids=["cab", "xar", "squashfs"],
)
def test_cut_archive_reads_the_same_with_and_without_a_known_size(
    make: Callable[[], list[bytes]],
) -> None:
    checked = 0
    for seed in make():
        if len(seed) > 16 * 1024:
            continue
        for cut in _cuts(seed):
            # Cut, and cut with a damaged byte before the cut: the size check must
            # come before the codec sees either.
            flip = cut * 7 // 8
            damaged = seed[:flip] + bytes([seed[flip] ^ 0xFF]) + seed[flip + 1 : cut]
            for data in (seed[:cut], damaged):
                known = _outcomes(io.BytesIO(data))
                unknown = _outcomes(ShortReadBytesIO(data, max_chunk=1 << 16))
                assert known == unknown, f"cut at {cut} of {len(seed)}"
                checked += 1
    assert checked > 50


@requires("archivey_disk_images")
@pytest.mark.parametrize("extra", [1, 256, 2**63 - 1])
def test_a_squashfs_image_claiming_more_bytes_reads_the_same(extra: int) -> None:
    # The superblock's bytes_used names more bytes than the file holds, while every
    # table and block sits inside it. A known size refused the image when it opened;
    # an unknown one skipped the check and listed it clean. Found by the fuzz oracle.
    checked = 0
    for seed in seeds.squashfs_seeds():
        if len(seed) < 96 or _outcomes(io.BytesIO(seed))[:1] == [
            ("<open>", "UnsupportedFeatureError")
        ]:
            continue  # a tiny blob, or a compressor this install lacks
        claimed = (len(seed) + extra).to_bytes(8, "little")
        data = seed[:40] + claimed + seed[48:]
        known = _outcomes(io.BytesIO(data))
        assert known == [("<open>", "TruncatedError")]
        assert _outcomes(ShortReadBytesIO(data, max_chunk=1 << 16)) == known
        checked += 1
    assert checked > 5


@requires("archivey_package_formats")
@pytest.mark.parametrize("encoding", ["none", "gzip"])
def test_an_empty_xar_member_after_the_cut_reads_the_same(encoding: str) -> None:
    data = write_xar(
        [
            XarFile("a", b"A" * 200, encoding="none"),
            XarFile("e", b"", encoding=encoding),
        ]
    )[:-100]
    known = _outcomes(io.BytesIO(data))
    assert known == [("a", "TruncatedError"), ("e", "TruncatedError")]
    assert _outcomes(ShortReadBytesIO(data, max_chunk=1 << 16)) == known


def test_a_read_past_any_file_offset_is_empty_on_a_source_of_unknown_size() -> None:
    # A squashfs image named a fragment table at 2**64 - 31. With a known size the
    # read was clamped to nothing; with none, seeking there raised ValueError
    # ("cannot fit 'int' into an offset-sized integer"), outside archivey's errors.
    source = SharedSource(ShortReadBytesIO(b"abc"))
    assert source.size is None
    assert source.read_at(2**64 - 31, 4) == b""
    with source.view(2**64 - 31, 4) as view:
        assert view.read() == b""
    with source.view(2**63) as view:
        assert view.read() == b""
    # An open-ended view seeked there reads nothing either.
    with source.view(0) as view:
        view.seek(2**64)
        assert view.read(4) == b""
