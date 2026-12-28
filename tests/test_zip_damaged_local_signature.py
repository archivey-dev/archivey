"""A ZIP with a local header whose signature is damaged.

With its central directory, every member is listed from there, and the read of the one
whose local signature is damaged fails (``Bad magic number for file header``), as
``unzip`` ("bad zipfile offset (local header sig)") and 7-Zip ("Headers Error") fail it.
Without the directory (the file is cut), the walk over the local headers takes the
damaged header's sizes, confirmed by the ZIP signature where its data ends, and goes on,
so it lists the members after it too.
"""

from __future__ import annotations

import io
import os
import zipfile

import pytest

from archivey import open_archive
from archivey.exceptions import ArchiveyError, CorruptionError, TruncatedError
from archivey.internal.backends.zip.local_walk import (
    _AFTER_MEMBER,
    _DAMAGED_HEADER_HOLD,
)
from tests.zip_descriptors import NonSeekableSink


def _build(
    contents: list[bytes], method: int = zipfile.ZIP_DEFLATED
) -> tuple[bytes, list[int]]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as archive:
        for index, content in enumerate(contents):
            archive.writestr(f"dir/file{index}.txt", content)
    data = buf.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        offsets = [info.header_offset for info in archive.infolist()]
    return data, offsets


_CONTENTS = [bytes([65 + i]) * n for i, n in enumerate((100, 2000, 3000, 50, 0))]


def _flip(data: bytes, offset: int) -> bytes:
    out = bytearray(data)
    out[offset] ^= 0x41
    return bytes(out)


def _without_directory(data: bytes) -> bytes:
    # Where the end record says the directory starts: a member's data can hold the
    # directory's signature too.
    end = data.rindex(b"PK\x05\x06")
    return data[: int.from_bytes(data[end + 16 : end + 20], "little")]


def _pass(
    data: bytes, *, streaming: bool = False
) -> tuple[list[tuple[str, object]], BaseException | None]:
    """Each member's name with its content or its error, and what ended the pass."""
    seen: list[tuple[str, object]] = []
    error: BaseException | None = None
    with open_archive(io.BytesIO(data), streaming=streaming) as reader:
        try:
            for member, stream in reader.stream_members():
                assert stream is not None
                try:
                    content: object = stream.read()
                except CorruptionError as exc:
                    content = str(exc)
                seen.append((member.name, content))
        except ArchiveyError as exc:
            error = exc
    return seen, error


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("cut", [False, True], ids=["directory", "no-directory"])
def test_a_damaged_local_signature_fails_that_member_only(
    method: int, streaming: bool, cut: bool
) -> None:
    data, offsets = _build(_CONTENTS, method)
    damaged = _flip(data, offsets[2] + 1)
    seen, error = _pass(
        _without_directory(damaged) if cut else damaged, streaming=streaming
    )
    if cut:
        assert isinstance(error, TruncatedError)
        assert "after 5 members, before the central directory" in str(error)
    else:
        assert error is None
    assert [name for name, _ in seen] == [f"dir/file{i}.txt" for i in range(5)]
    for index, (_, content) in enumerate(seen):
        if index == 2:
            assert isinstance(content, str)
            assert "Bad magic number for file header" in content
        else:
            assert content == _CONTENTS[index]


def test_a_damaged_signature_on_a_member_with_a_data_descriptor_is_not_followed() -> (
    None
):
    """Bit 3 leaves the sizes to the descriptor, so the header names no size to follow.
    The member before it already fails to end (its descriptor must have a ZIP signature
    after it), and the walk stops there. The directory still lists every member."""
    raw = NonSeekableSink()
    # A non-seekable writer sets bit 3 on every member.
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
        for index, content in enumerate(_CONTENTS):
            archive.writestr(f"dir/file{index}.txt", content)
    data = raw.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        assert all(info.flag_bits & 0x08 for info in infos)
        offsets = [info.header_offset for info in infos]
    damaged = _flip(data, offsets[2] + 1)
    listed, _ = _pass(damaged)
    assert [name for name, _ in listed] == [f"dir/file{i}.txt" for i in range(5)]
    walked, error = _pass(_without_directory(damaged))
    assert [name for name, _ in walked] == ["dir/file0.txt", "dir/file1.txt"]
    assert isinstance(error, CorruptionError)
    assert "member #1's data, before its data descriptor" in str(error)


def test_a_damaged_header_with_a_size_no_zip64_field_holds_is_not_followed() -> None:
    """The uncompressed size deferred to a ZIP64 field the header lacks: the header
    is not followed, and the walk ends there."""
    data, offsets = _build(_CONTENTS, zipfile.ZIP_STORED)
    out = bytearray(_flip(data, offsets[2] + 1))
    out[offsets[2] + 22 : offsets[2] + 26] = b"\xff\xff\xff\xff"
    seen, error = _pass(_without_directory(bytes(out)))
    assert seen == [(f"dir/file{i}.txt", _CONTENTS[i]) for i in (0, 1)]
    assert isinstance(error, CorruptionError)
    assert "after member #1 are not a ZIP header" in str(error)


@pytest.mark.parametrize(
    ("size", "followed"),
    [(_DAMAGED_HEADER_HOLD - 200, True), (_DAMAGED_HEADER_HOLD, False)],
)
def test_the_walk_follows_a_damaged_header_only_within_its_hold(
    size: int, followed: bool
) -> None:
    # Four million random bytes hold any given ZIP signature once in about 1,000 runs, so
    # these always start with every one the walk knows: none may end the walk early.
    signatures = b"".join(sorted(_AFTER_MEMBER))
    body = signatures + os.urandom(size - len(signatures))
    contents = [b"a" * 10, body, b"c" * 10]
    data, offsets = _build(contents, zipfile.ZIP_STORED)
    seen, error = _pass(_without_directory(_flip(data, offsets[1] + 1)))
    names = [name for name, _ in seen]
    if followed:
        assert isinstance(error, TruncatedError)
        assert names == ["dir/file0.txt", "dir/file1.txt", "dir/file2.txt"]
        assert "Bad magic number" in str(seen[1][1])
        assert seen[2][1] == contents[2]
    else:
        assert names == ["dir/file0.txt"]
        assert isinstance(error, CorruptionError)
        assert "after member #0 are not a ZIP header" in str(error)
