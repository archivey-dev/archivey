"""The rapidgzip accelerator's end-of-data checks for gzip and zlib give the verdict the
standard library gives with the accelerator off.

rapidgzip 0.17 checks each gzip member's CRC-32 and ISIZE and raises on a cut stream,
but reads two zlib streams as one and ends a stream cut before any output with no
error. archivey's zlib check (``_ZlibAdlerCheckStream``) and the takeover by the
standard library (``_StdlibOnAcceleratorError``) make up for that. Each test forces the
accelerator ``ON`` (``AUTO`` engages only from 16 MiB) and compares with ``OFF``:

- a seek, even back to the start, leaves the gzip check armed;
- ``1f 8b 08`` inside a compressed body is not taken for a further gzip member, so a cut
  or damaged one-member gzip still raises;
- a seek that meets bytes after the data (NUL padding) or damage is handed to the
  standard library, as a read is;
- a second zlib stream is trailing data, not content;
- a raw DEFLATE or gzip stream cut where rapidgzip ends it with no error raises, also
  when a declared size equals the output before the cut.
"""

from __future__ import annotations

import base64
import bz2
import functools
import gzip
import io
import random
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

from archivey import open_archive, open_stream
from archivey.config import ArchiveyConfig, DecoderLimits
from archivey.diagnostics import DiagnosticCode, DiagnosticPolicy
from archivey.exceptions import (
    CorruptionError,
    DiagnosticRaisedError,
    TruncatedError,
)
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.streams import codecs
from archivey.internal.streams.archive_stream import ArchiveStreamImpl
from archivey.internal.streams.codecs import (
    Codec,
    open_codec_stream,
)
from archivey.internal.streams.codecs.rapidgzip_child import (
    rapidgzip_child_unavailable_reason,
)
from archivey.internal.streams.codecs.rapidgzip_select import (
    _deflate_family_uses_accelerator,
    _translate_rapidgzip,
)
from archivey.internal.streams.streamtools.binaryio import (
    hold_output,
    read_held_to_end,
)
from archivey.types import ArchiveFormat
from tests.conftest import requires
from tests.test_zip_native_codecs import _build_minimal_zip

_OFF = AcceleratorMode.OFF
_ON = AcceleratorMode.ON
# A gzip header with valid flags, as it can turn up by chance in a compressed body.
_FAKE_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03"


@functools.cache
def _payload() -> bytes:
    """About 1 MB of words and noise: several DEFLATE blocks, and compressible."""
    rng = random.Random(11)
    words = [b"alpha ", b"beta ", b"gamma\n", b"delta "]
    return b"".join(
        rng.choice(words) if rng.random() < 0.8 else bytes([rng.randrange(256)])
        for _ in range(200_000)
    )


@functools.cache
def _noise() -> bytes:
    rng = random.Random(5)
    return bytes(rng.randrange(256) for _ in range(300_000))


@functools.cache
def _gzip_with_magic_in_body() -> bytes:
    """A one-member gzip whose body holds ``1f 8b 08`` and a whole header after it.

    Level 0 stores the payload verbatim, so the bytes are in the compressed file as
    they are in a large file by chance (about once per 16 MiB)."""
    payload = _noise()[:100_000] + _FAKE_HEADER + _noise()[100_000:]
    blob = gzip.compress(payload, compresslevel=0, mtime=0)
    assert _FAKE_HEADER in blob[1:]
    return blob


def _flip(blob: bytes, at: int) -> bytes:
    out = bytearray(blob)
    out[at] ^= 0x55
    return bytes(out)


def _config(mode: AcceleratorMode) -> StreamConfig:
    return StreamConfig(seekable=True, use_rapidgzip=mode)


Outcome = tuple[bytes, "type[Exception] | None"]


def _outcome(
    codec: Codec,
    blob: bytes,
    mode: AcceleratorMode,
    steps: Callable[[BinaryIO], None],
    chunk: int = -1,
) -> Outcome:
    """Run ``steps``, then read to the end in ``chunk`` reads: the bytes that last read
    got and the type of the exception, if any."""
    got = bytearray()
    try:
        with open_codec_stream(codec, io.BytesIO(blob), config=_config(mode)) as s:
            steps(s)
            while block := s.read(chunk):
                got += block
                if chunk < 0:
                    break
    except Exception as exc:  # noqa: BLE001 - compared below
        return bytes(got), type(exc)
    return bytes(got), None


def _no_seek(s: BinaryIO) -> None:
    pass


def _read_then_rewind(s: BinaryIO) -> None:
    s.read(1000)
    s.seek(0)


def _seek_then_rewind(s: BinaryIO) -> None:
    s.seek(5000)
    s.seek(0)


def _end_then_rewind(s: BinaryIO) -> None:
    s.seek(0, io.SEEK_END)
    s.seek(0)


def _skip_forward(s: BinaryIO) -> None:
    s.read(100)
    s.seek(200_000)


_SEEKS = {
    "no-seek": _no_seek,
    "read-then-rewind": _read_then_rewind,
    "seek-then-rewind": _seek_then_rewind,
    "end-then-rewind": _end_then_rewind,
    "skip-forward": _skip_forward,
}


def _assert_same(on: Outcome, off: Outcome) -> None:
    assert (len(on[0]), on[1]) == (len(off[0]), off[1])
    assert on[0] == off[0]


# --- the gzip check survives a seek ----------------------------------------------------


def _gzip_damage(kind: str) -> bytes:
    blob = gzip.compress(_payload(), mtime=0)
    if kind == "cut":
        return blob[: len(blob) * 3 // 4]
    if kind == "wrong-isize":
        return _flip(blob, len(blob) - 2)
    if kind == "intact":
        return blob
    raise AssertionError(kind)


@requires("rapidgzip")
@pytest.mark.parametrize("seek", sorted(_SEEKS))
@pytest.mark.parametrize("kind", ["cut", "wrong-isize", "intact"])
def test_a_seek_leaves_the_gzip_length_check_armed(kind: str, seek: str) -> None:
    """A seek used to turn the ISIZE check off for good: a cut file then read short
    with no error after ``read(1000); seek(0)``."""
    blob = _gzip_damage(kind)
    off = _outcome(Codec.GZIP, blob, _OFF, _SEEKS[seek])
    assert (off[1] is None) == (kind == "intact")
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _SEEKS[seek]), off)


# --- a chance 1f 8b 08 is not a further member -----------------------------------------


def _magic_case(kind: str) -> bytes:
    blob = _gzip_with_magic_in_body()
    if kind == "cut":
        return blob[: len(blob) * 3 // 4]
    if kind == "wrong-isize":
        return _flip(blob, len(blob) - 2)
    if kind == "appended":
        return blob + b"JUNKJUNK"
    if kind == "intact":
        return blob
    if kind == "second-member":
        return blob + gzip.compress(b"tail " * 100, mtime=0)
    if kind == "second-member-cut":
        return blob + gzip.compress(_noise(), mtime=0)[:5000]
    raise AssertionError(kind)


@requires("rapidgzip")
@pytest.mark.parametrize("chunk", [-1, 1 << 16])
@pytest.mark.parametrize(
    "kind",
    [
        "cut",
        "wrong-isize",
        "appended",
        "intact",
        "second-member",
        "second-member-cut",
    ],
)
def test_gzip_magic_in_the_body_does_not_silence_the_length_check(
    kind: str, chunk: int
) -> None:
    blob = _magic_case(kind)
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek, chunk)
    on = _outcome(Codec.GZIP, blob, _ON, _no_seek, chunk)
    assert on[1] is off[1]
    assert (off[1] is None) == (kind in ("appended", "intact", "second-member"))
    if kind == "wrong-isize" and chunk > 0:
        # Not this test's subject: the standard library raises on the chunk that
        # holds the trailer, rapidgzip's check after the last chunk.
        assert on[0].startswith(off[0])
        return
    _assert_same(on, off)


@requires("rapidgzip")
def test_gzip_bytes_after_the_data_are_reported_with_the_accelerator(tmp_path) -> None:
    path = tmp_path / "magic.gz"
    path.write_bytes(_magic_case("appended"))
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(use_rapidgzip=mode)
        with open_archive(path, config=config, seekable_members=True) as reader:
            reader.read(reader.members()[0])
            assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


@requires("rapidgzip")
def test_appended_length_bytes_do_not_hide_a_wrong_gzip_isize() -> None:
    """Four bytes after a wrong ISIZE are not the trailer, even when they equal the length.

    A length check that compared the decoded length with the last four bytes of the file
    would pass here; the standard library still raises on the real trailer, and so must
    the accelerator. The ``gzip_accel`` fuzz target found this shape.
    """
    payload = b"atheris seed payload\n" * 8
    blob = bytearray(gzip.compress(payload, mtime=0))
    blob[-1] ^= 0x01
    blob += len(payload).to_bytes(4, "little")
    off = _outcome(Codec.GZIP, bytes(blob), _OFF, _no_seek)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, bytes(blob), _ON, _no_seek), off)


@requires("rapidgzip")
@pytest.mark.parametrize(
    ("wrong_isize", "after"),
    [
        (False, b""),
        (False, bytes(4)),
        (False, bytes(100_000)),
        (True, b""),
        (True, bytes(4)),
        (True, bytes(100_000)),
        (True, bytes(5) + (168).to_bytes(4, "little")),
        (False, b"junk"),
    ],
    ids=[
        "valid",
        "valid-padded",
        "valid-long-padding",
        "wrong-isize",
        "wrong-isize-padded",
        "wrong-isize-long-padding",
        "wrong-isize-padding-then-length",
        "valid-then-junk",
    ],
)
def test_gzip_last_isize_is_judged_as_with_the_accelerator_off(
    wrong_isize: bool, after: bytes
) -> None:
    """A wrong ISIZE on the last member raises whatever follows it; a right one reads
    with or without zero padding. The trailer is found by its CRC-32, so neither the
    padding nor the bytes after a wrong trailer decide."""
    payload = b"atheris seed payload\n" * 8
    blob = bytearray(gzip.compress(payload, mtime=0))
    if wrong_isize:
        blob[-1] ^= 0x01
    blob = bytes(blob) + after
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    if wrong_isize:
        assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


@requires("rapidgzip")
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "valid-padded",
        "last-wrong-isize",
        "last-wrong-isize-then-length",
        "cut-last",
    ],
)
def test_gzip_concatenated_members_are_judged_as_with_the_accelerator_off(
    case: str,
) -> None:
    """The output's CRC-32 is not the last member's, so it never finds a trailer in a
    concatenated file; the further-member scan and the last member's trailer decide. A
    wrong ISIZE or a cut on the last member raises as with the accelerator off (see
    ``test_gzip_wrong_last_isize_in_a_concatenated_file_raises`` for more members)."""
    first, second = b"first member payload\n" * 5, b"second member payload\n" * 7
    member1 = gzip.compress(first, mtime=0)
    member2 = bytearray(gzip.compress(second, mtime=0))
    after = b""
    if case == "valid-padded":
        after = bytes(9)
    elif case.startswith("last-wrong-isize"):
        member2[-1] ^= 0x01
        if case.endswith("length"):
            after = len(second).to_bytes(4, "little")
    elif case == "cut-last":
        del member2[-6:]
    blob = member1 + bytes(member2) + after
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    assert (off[1] is not None) == (case not in ("valid", "valid-padded"))
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


def _require_the_accelerator_in_use() -> None:
    """Skip where ``ON`` would decode with the standard library: a comparison of the two
    modes then compares nothing."""
    if not _deflate_family_uses_accelerator(_config(_ON)):
        pytest.skip("the accelerator is not selected here")
    reason = rapidgzip_child_unavailable_reason()
    if reason is not None:
        pytest.skip(reason)


@requires("rapidgzip")
@pytest.mark.parametrize(
    ("case", "flip"),
    [
        ("three-members", 1 << 24),
        ("large-last-member", 1 << 24),
        ("three-members", 1),
        ("large-last-member", 1),
    ],
    ids=[
        "three-members-high-byte",
        "large-last-member-high-byte",
        "three-members-low-byte",
        "large-last-member-low-byte",
    ],
)
def test_gzip_wrong_last_isize_in_a_concatenated_file_raises(
    case: str, flip: int
) -> None:
    """A wrong ISIZE on the last of several members raises as with the accelerator off,
    whether the flipped byte makes the length larger than the output (high byte) or
    keeps it inside the output (low byte), with three or more members or a large last
    one."""
    contents = [b"first member payload\n" * 5]
    if case == "three-members":
        contents += [b"middle member payload\n" * 7, b"last member payload\n" * 3]
    else:
        contents += [random.Random(1).randbytes(300_000)]
    members = [bytearray(gzip.compress(c, mtime=0)) for c in contents]
    isize = int.from_bytes(members[-1][-4:], "little") ^ flip
    members[-1][-4:] = isize.to_bytes(4, "little")
    blob = b"".join(members)
    assert (isize <= len(b"".join(contents))) == (flip == 1)
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


def _with_crc(prefix: bytes, target: int, suffix: bytes = b"") -> bytes:
    """``prefix``, four chosen bytes and ``suffix``, with the CRC-32 ``target``.

    The CRC-32 is affine in the four bytes over GF(2) and the map is invertible, so the
    bytes come out of a 32-by-32 elimination. A forger picks the CRC-32 this way, which is
    why no rule here may lean on a CRC-32 being unlikely to repeat itself."""

    def crc(x: int) -> int:
        return zlib.crc32(prefix + x.to_bytes(4, "little") + suffix)

    zero = crc(0)
    basis: dict[int, tuple[int, int]] = {}  # pivot bit -> (vector, bits of x behind it)

    def reduce(vector: int, combo: int) -> tuple[int, int]:
        for pivot in sorted(basis, reverse=True):
            if vector >> pivot & 1:
                vector ^= basis[pivot][0]
                combo ^= basis[pivot][1]
        return vector, combo

    for bit in range(32):
        vector, combo = reduce(crc(1 << bit) ^ zero, 1 << bit)
        if vector:
            basis[vector.bit_length() - 1] = (vector, combo)
    rest, x = reduce(target ^ zero, 0)
    assert rest == 0
    out = prefix + x.to_bytes(4, "little") + suffix
    assert zlib.crc32(out) == target
    return out


def _gzip_with_a_forged_trailer_after_the_real_one(shift: int) -> bytes:
    """A one-member gzip whose ISIZE is wrong, and whose last eight bytes are exactly the
    output's CRC-32 and length, starting ``shift`` bytes after the real trailer.

    Below 4 the copy overlaps the real CRC-32, which then has to repeat itself at that
    distance, so the payload is forced to a CRC-32 that does. From 4 to 8 the copy starts
    in the ISIZE field, and the field's leading bytes are free. Past 8 the copy is wholly
    appended, after ``shift - 8`` other bytes. The CRC-32 and the free bytes are chosen so
    that the CRC-32 occurs nowhere else by accident."""
    target = {1: 0x5A5A5A5A, 2: 0x3C5A3C5A, 3: 0x5A12345A}.get(shift, 0x12345678)
    payload = _with_crc(random.Random(shift).randbytes(2000), target)
    crc = zlib.crc32(payload).to_bytes(4, "little")
    want = crc + len(payload).to_bytes(4, "little")
    blob = bytearray(gzip.compress(payload, mtime=0))
    if shift < 4:
        assert crc[shift:] == want[: 4 - shift]
        blob[-4:] = want[4 - shift : 8 - shift]
        blob += want[8 - shift :]
    elif shift <= 8:
        blob[-4:] = b"\xa5" * (shift - 4) + want[: 8 - shift]
        blob += want[8 - shift :]
    else:
        blob[-1] ^= 0x01
        blob += b"\xa5" * (shift - 8) + want
    assert blob[-8:] == want
    return bytes(blob)


@requires("rapidgzip")
@pytest.mark.parametrize("shift", [1, 2, 3, 4, 5, 6, 7, 8, 9, 12, 70])
def test_gzip_forged_trailer_after_the_real_one_is_not_a_trailer(shift: int) -> None:
    """The eight bytes CRC-32 + length may be built out of the real trailer's tail, its
    ISIZE field and appended bytes, after a wrong real trailer. The file raises as with
    the accelerator off at every shift: rapidgzip checks the real trailer, and raises on
    the bytes appended after it."""
    _require_the_accelerator_in_use()
    blob = _gzip_with_a_forged_trailer_after_the_real_one(shift)
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


@requires("rapidgzip")
def test_gzip_forged_trailer_reaching_back_into_the_compressed_data_is_not_one() -> (
    None
):
    """The copy may also sit before the real trailer, inside the compressed data. A
    stored deflate block ends with the payload's own bytes, so a payload that ends with
    CRC-32 + length, with the CRC-32 forced to zero, puts the copy there; the real
    trailer after it then holds a zero CRC-32 and a zero ISIZE, which is wrong, and the
    file ends in zeros. The real CRC-32 is a second occurrence, so this is turned down."""
    _require_the_accelerator_in_use()
    size = 40 * 21 + 12
    payload = _with_crc(
        b"atheris seed payload\n" * 40, 0, bytes(4) + size.to_bytes(4, "little")
    )
    assert len(payload) == size
    compressor = zlib.compressobj(0, zlib.DEFLATED, 31)
    blob = bytearray(compressor.compress(payload) + compressor.flush())
    assert blob[-16:-8] == bytes(4) + size.to_bytes(4, "little")
    blob[-4:] = bytes(4)  # ISIZE 0: wrong
    off = _outcome(Codec.GZIP, bytes(blob), _OFF, _no_seek)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, bytes(blob), _ON, _no_seek), off)


@requires("rapidgzip")
@pytest.mark.parametrize("members", [1, 2])
@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(b"\x1f\x8b\x08\x04" + bytes(6) + b"\x04\x10", id="long-extra"),
        pytest.param(b"\x1f\x8b\x08\x04" + bytes(7), id="cut-length"),
        pytest.param(b"\x1f\x8b\x08\x24" + bytes(6) + b"\x04\x10", id="reserved-bit"),
    ],
)
def test_gzip_header_running_past_the_end_hides_no_forged_trailer(
    members: int, tail: bytes
) -> None:
    """rapidgzip 0.16 reads a gzip header that runs past the end of the file (an extra
    field longer than what is left, or an extra field whose length is cut) as the end of the
    data, with no error. A copy of the last member's trailer placed after such a header
    then passed the trailer check, so the cut read clean (found by the ``gzip_accel``
    fuzz soak). The standard library reports the cut, and so must the accelerated read."""
    _require_the_accelerator_in_use()
    member = gzip.compress(b"atheris seed payload\n" * 8)
    blob = member * members + tail + bytes(range(1, 51)) + member[-8:]
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


@requires("rapidgzip")
def test_gzip_wrong_isize_after_a_seek_that_skipped_output_is_still_caught() -> None:
    """With bytes skipped there is no CRC-32 of the output; the last four bytes of the
    file stand in for the ISIZE, which still catches a plain wrong ISIZE."""
    payload = b"atheris seed payload\n" * 8
    blob = bytearray(gzip.compress(payload, mtime=0))
    blob[-1] ^= 0x01

    def skip(s: BinaryIO) -> None:
        s.seek(len(payload) - 1)

    off = _outcome(Codec.GZIP, bytes(blob), _OFF, skip)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, bytes(blob), _ON, skip), off)


def _valid_concatenation(kind: str) -> bytes:
    """A whole file of several gzip members."""
    from tests.streams_util import make_bgzf

    first = gzip.compress(b"first member payload\n" * 4000, mtime=0)
    middle = gzip.compress(b"middle member payload\n" * 7, mtime=0)
    if kind == "three-members":
        return first + middle + gzip.compress(b"last\n" * 3, mtime=0)
    if kind == "large-last":
        return first + gzip.compress(random.Random(4).randbytes(300_000), mtime=0)
    if kind == "empty-last":
        return first + middle + gzip.compress(b"", mtime=0)
    assert kind == "bgzf", kind
    return make_bgzf([bytes([i]) * 70_000 for i in range(1, 4)])


@requires("rapidgzip")
@pytest.mark.parametrize(
    "blob",
    [
        pytest.param(_magic_case("second-member"), id="second-member"),
        pytest.param(gzip.compress(bytes(range(256)) * 800, mtime=0), id="one-member"),
        pytest.param(_valid_concatenation("three-members"), id="three-members"),
        pytest.param(_valid_concatenation("large-last"), id="large-last-member"),
        pytest.param(_valid_concatenation("empty-last"), id="empty-last-member"),
        pytest.param(_valid_concatenation("bgzf"), id="bgzf"),
    ],
)
def test_a_real_further_gzip_member_needs_no_stdlib_handover(
    monkeypatch: pytest.MonkeyPatch, blob: bytes
) -> None:
    """A multi-member file's trailer is only its last member's: the mismatch with the
    whole output is expected, and a confirmed further member with a last member's
    trailer that matches keeps the standard library out of it. A healthy one-member file
    matches its trailer, and its decode reaches the end of the source."""
    handovers = _handovers(monkeypatch)
    got, error = _outcome(Codec.GZIP, blob, _ON, _no_seek)
    assert error is None
    assert got == gzip.decompress(blob)
    assert handovers == []


# --- the last member of a concatenated gzip is checked ---------------------------------

# The shape the gzip_accel fuzz target found, minimized: two whole members of b"a", then
# a third member cut right after its 10-byte header. rapidgzip reads the header, meets
# the end of the file, and ends with no error, at the end of the source. The further-member
# scan confirmed the second member, so the cut third one read clean.
_FUZZ_CUT_AFTER_A_HEADER = base64.b64decode(
    "H4sIAAAAAAACA0sEAEO+t+gBAAAAH4sIAAAAAAACA0sEAEO+t+gBAAAAH4sIAAAAAAACAw=="
)


def _gzip_member(content: bytes, *, name: bytes | None = None) -> bytes:
    out = io.BytesIO()
    filename = name.decode("latin-1") if name is not None else ""
    with gzip.GzipFile(fileobj=out, mode="wb", filename=filename, mtime=0) as gz:
        gz.write(content)
    return out.getvalue()


@functools.cache
def _cut_last_members() -> dict[str, bytes]:
    from tests.streams_util import BGZF_EOF, make_bgzf, make_bgzf_block

    first = _gzip_member(b"first member payload\n" * 4000)
    middle = _gzip_member(b"middle member payload\n" * 7)
    last = _gzip_member(b"last member payload\n" * 3, name=b"last.txt")
    large = _gzip_member(random.Random(2).randbytes(300_000))
    parts = [bytes([i]) * 70_000 for i in range(1, 4)]
    return {
        "fuzz-input": _FUZZ_CUT_AFTER_A_HEADER,
        "three-cut-after-the-header": first + middle + last[:10],
        "three-cut-after-the-name": first + middle + last[: 10 + len(b"last.txt\0")],
        "three-cut-in-the-data": first + middle + last[:-12],
        "three-cut-in-the-trailer": first + middle + last[:-3],
        "large-last-cut": first + large[:200_000],
        "bgzf-cut-after-a-block-header": make_bgzf(parts, eof=False)
        + make_bgzf_block(b"tail" * 100)[:18],
        "bgzf-eof-block-cut": make_bgzf(parts)[: -28 + 18],
        "bgzf-eof-block-cut-in-the-trailer": make_bgzf(parts, eof=False)
        + BGZF_EOF[:-4],
        "bgzf-cut-block-then-the-eof-block": make_bgzf(parts, eof=False)
        + make_bgzf_block(b"tail" * 100)[:18]
        + BGZF_EOF,
        "three-cut-after-the-header-then-zeros": first + middle + last[:10] + bytes(20),
    }


@requires("rapidgzip")
@pytest.mark.parametrize("case", sorted(_cut_last_members()))
@pytest.mark.parametrize("chunk", [-1, 1 << 16])
def test_a_cut_last_member_of_a_concatenated_gzip_raises(case: str, chunk: int) -> None:
    """A concatenated file's trailer is its last member's, which the CRC-32 of the whole
    output does not find; a further member used to stand the check down, so a last member
    cut where rapidgzip ends with no error (right after its header) read clean. The
    last member's trailer is now checked against the end of the output."""
    blob = _cut_last_members()[case]
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek, chunk)
    assert off[1] is not None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek, chunk), off)


@requires("rapidgzip")
def test_every_cut_of_the_last_of_three_gzip_members_raises() -> None:
    """Every cut point of the last member, from its first byte to its last, gives the
    standard library's verdict with the accelerator on."""
    _require_the_accelerator_in_use()
    head = _gzip_member(b"first\n" * 50) + _gzip_member(b"middle\n" * 7)
    last = _gzip_member(b"last member payload\n" * 3, name=b"n")
    differ = []
    for cut in range(1, len(last)):
        blob = head + last[:cut]
        off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
        on = _outcome(Codec.GZIP, blob, _ON, _no_seek)
        if (len(on[0]), on[1]) != (len(off[0]), off[1]) or on[0] != off[0]:
            differ.append((cut, on[1], off[1]))
    assert differ == []


def _cut_after_two_members(forged: int) -> bytes:
    """Two members, then a third cut after its header, with its last four bytes forged
    to ``forged``."""
    first = random.Random(6).randbytes(100_000)
    second = b"second member payload\n" * 45 + b"0123456789"
    assert len(second) == 1000
    blob = bytearray(
        gzip.compress(first, mtime=0)
        + gzip.compress(second, mtime=0)
        + gzip.compress(b"third", mtime=0)[:10]
    )
    blob[-4:] = forged.to_bytes(4, "little")
    return bytes(blob)


def _skip_to_50000(s: BinaryIO) -> None:
    s.seek(50_000)


@requires("rapidgzip")
@pytest.mark.parametrize("chunk", [-1, 100])
def test_a_forged_last_trailer_hashed_since_a_skip_raises(chunk: int) -> None:
    """After a seek that skipped output there is no CRC-32 of the whole output, but the
    one kept since reading resumed still covers a last member that starts after the
    seek target, however many reads it took. Four bytes that give a length must not
    stand in for that member: its trailer is checked, and a cut file raises."""
    blob = _cut_after_two_members(1000)  # the second member's length
    off = _outcome(Codec.GZIP, blob, _OFF, _skip_to_50000, chunk)
    assert off[1] is TruncatedError
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _skip_to_50000, chunk), off)


@requires("rapidgzip")
@pytest.mark.parametrize("chunk", [-1, 100])
def test_a_forged_last_trailer_reaching_before_a_skip_raises(chunk: int) -> None:
    """After a seek that skipped output, a last-member trailer whose length reaches back
    before the seek target has no saved CRC-32 for the skipped part. That part is read
    back from rapidgzip, so a cut file forged so still raises as with the accelerator
    off."""
    blob = _cut_after_two_members(101_000)  # the length of the whole output
    off = _outcome(Codec.GZIP, blob, _OFF, _skip_to_50000, chunk)
    assert off[1] is TruncatedError
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _skip_to_50000, chunk), off)


def _skip_into_the_last_member(s: BinaryIO) -> None:
    s.seek(200_000)  # the "large-last" fixture's last member holds 84_000..384_000


@requires("rapidgzip")
@pytest.mark.parametrize(
    "blob",
    [
        pytest.param(
            gzip.compress(b"x" * 100_000, mtime=0)[:10], id="cut-after-header"
        ),
        pytest.param(
            gzip.compress(b"x" * 100_000, mtime=0)[:3]
            + bytes([0x08])  # FNAME
            + bytes(6)
            + b"n" * 5000,
            id="cut-inside-a-long-name",
        ),
        pytest.param(gzip.compress(b"", mtime=0), id="valid-empty"),
    ],
)
def test_a_seek_to_the_end_of_an_empty_output_is_judged_as_with_the_accelerator_off(
    blob: bytes,
) -> None:
    """rapidgzip ends a gzip cut before its first byte of output with no error. A read
    there hands the stream to the standard library; ``seek(0, SEEK_END)`` meets the same
    end without a read, and must do the same: raise on a cut file, return 0 on a valid
    empty one."""
    _require_the_accelerator_in_use()

    def seek_to_the_end(mode: AcceleratorMode) -> int | type[Exception]:
        try:
            with open_codec_stream(
                Codec.GZIP, io.BytesIO(blob), config=_config(mode)
            ) as s:
                return s.seek(0, io.SEEK_END)
        except Exception as exc:  # noqa: BLE001 - compared below
            return type(exc)

    assert seek_to_the_end(_ON) == seek_to_the_end(_OFF)


@requires("rapidgzip")
@pytest.mark.parametrize("valid", [True, False])
def test_a_seek_to_exactly_the_end_then_a_read_is_checked(valid: bool) -> None:
    """``seek(n)`` to exactly the length of the output is not clamped, so it does not
    count as meeting the end (``_seek_reached_end``) and reads nothing through. The read
    after it meets the end: a cut file raises as with the accelerator off, and a valid
    one reads nothing more, with no error."""
    blob = (
        _valid_concatenation("three-members")
        if valid
        else _cut_after_two_members(101_000)
    )
    size = len(gzip.decompress(blob)) if valid else 101_000

    def seek_to_the_end(s: BinaryIO) -> None:
        assert s.seek(size) == size

    off = _outcome(Codec.GZIP, blob, _OFF, seek_to_the_end)
    assert off == (b"", None if valid else TruncatedError)
    _assert_same(_outcome(Codec.GZIP, blob, _ON, seek_to_the_end), off)


@requires("rapidgzip")
@pytest.mark.parametrize("target", [50_000, 84_160])
def test_a_valid_concatenation_after_a_skip_needs_no_stdlib_handover(
    monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    """A skip before the last member, or into it, reads a valid file with no
    handover."""
    _require_the_accelerator_in_use()
    blob = _valid_concatenation("three-members")
    output = gzip.decompress(blob)
    assert target < len(output)

    def skip(s: BinaryIO) -> None:
        s.seek(target)

    handovers = _handovers(monkeypatch)
    got, error = _outcome(Codec.GZIP, blob, _ON, skip)
    assert (got, error) == (output[target:], None)
    assert handovers == []


def _handovers(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Record each switch to the standard library (``switch_to_stdlib``)."""
    handovers: list[object] = []
    takeover = codecs.stdlib_takeover._StdlibOnAcceleratorError
    original = takeover.switch_to_stdlib

    def spy(
        self: codecs.stdlib_takeover._StdlibOnAcceleratorError, *args: object
    ) -> None:
        handovers.append(args)
        original(self, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(takeover, "switch_to_stdlib", spy)
    return handovers


@requires("rapidgzip")
def test_an_empty_last_member_with_a_long_name_reads_as_with_the_accelerator_off() -> (
    None
):
    """An empty last member with a long ``FNAME`` reads as with the accelerator off:
    the same bytes, and no error."""
    _require_the_accelerator_in_use()
    name = b"n" * 1124
    blob = (
        _gzip_member(b"first member payload\n" * 4000)
        + _gzip_member(b"middle member payload\n" * 7)
        + _gzip_member(b"", name=name)
    )
    off = _outcome(Codec.GZIP, blob, _OFF, _no_seek)
    assert off[1] is None
    _assert_same(_outcome(Codec.GZIP, blob, _ON, _no_seek), off)


# --- a seek that meets a data error is handed over -------------------------------------


@requires("rapidgzip")
def test_a_seek_in_a_nul_padded_gzip_reads_the_data() -> None:
    """``gzip -t`` and the standard library accept NUL padding after the last member;
    rapidgzip's seek used to raise on it."""
    payload = _payload()
    blob = gzip.compress(payload, mtime=0) + b"\0" * 1024
    for mode in (_OFF, _ON):
        with open_codec_stream(Codec.GZIP, io.BytesIO(blob), config=_config(mode)) as s:
            target = len(payload) - 5000
            assert s.seek(target) == target
            assert s.read() == payload[-5000:]
            assert s.seek(0) == 0
            assert s.read() == payload


@requires("rapidgzip")
@pytest.mark.parametrize("codec", [Codec.GZIP, Codec.ZLIB])
def test_a_seek_into_damage_gives_the_verdict_of_the_accelerator_off(
    codec: Codec,
) -> None:
    compress = gzip.compress if codec is Codec.GZIP else zlib.compress
    blob = compress(_payload())
    damaged = _flip(blob, len(blob) // 2)

    def seek_far(s: BinaryIO) -> None:
        s.seek(len(_payload()) - 100)

    off = _outcome(codec, damaged, _OFF, seek_far)
    assert off[1] is not None
    on = _outcome(codec, damaged, _ON, seek_far)
    assert on[1] is off[1]


# --- a second zlib stream is trailing data ---------------------------------------------


@functools.cache
def _two_zlib_streams() -> bytes:
    return zlib.compress(_payload()) + zlib.compress(b"second " * 1000)


def _read_one_then_all(s: BinaryIO) -> None:
    s.read(1)


def _end_and_back(s: BinaryIO) -> None:
    assert s.seek(0, io.SEEK_END) == len(_payload())
    s.seek(10)


def _past_the_first_stream(s: BinaryIO) -> None:
    target = len(_payload()) + 100
    assert s.seek(target) == target
    assert s.tell() == target


@requires("rapidgzip")
@pytest.mark.parametrize(
    "steps",
    [_no_seek, _read_one_then_all, _end_and_back, _past_the_first_stream],
    ids=["read", "read-one-then-all", "end-and-back", "past-the-first-stream"],
)
def test_a_second_zlib_stream_is_not_content(steps: Callable[[BinaryIO], None]) -> None:
    blob = _two_zlib_streams()
    off = _outcome(Codec.ZLIB, blob, _OFF, steps)
    assert off[1] is None
    _assert_same(_outcome(Codec.ZLIB, blob, _ON, steps), off)


@requires("rapidgzip")
@pytest.mark.parametrize("back", [0, 1])
def test_a_seek_to_the_end_lands_at_the_first_zlib_streams_end_under_a_ratio(
    back: int,
) -> None:
    """The ratio check finds the end in bounded steps. The caller gets none of their
    bytes, so they do not count as read past the first stream."""
    size = len(_payload())
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(use_rapidgzip=mode)
        with open_stream(
            io.BytesIO(_two_zlib_streams()), config=config, seekable=True
        ) as s:
            assert s.seek(-back, io.SEEK_END) == size - back
            assert s.read() == _payload()[size - back :]
            assert s.seek(size - 50) == size - 50
            assert s.read() == _payload()[-50:]
            assert DiagnosticCode.ARCHIVE_TRAILING_DATA in s.diagnostics.counts


@requires("rapidgzip")
def test_after_a_takeover_only_the_standard_library_judges_trailing_bzip2_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The accelerator reported the trailing data, then the standard library took over:
    its stream asks the policy, and the accelerator's wrapper does not ask as well."""
    _require_the_accelerator_in_use()
    check = codecs.bzip2_codec._Bzip2EmptyStreamCheck
    takeover_type = codecs.stdlib_takeover._StdlibOnAcceleratorError
    takeovers: list[codecs.stdlib_takeover._StdlibOnAcceleratorError] = []
    init, report = takeover_type.__init__, check._report_trailing

    def keep(
        self: codecs.stdlib_takeover._StdlibOnAcceleratorError, *args: Any, **kw: Any
    ) -> None:
        takeovers.append(self)
        init(self, *args, **kw)

    asked: list[bool] = []

    def spy(
        self: codecs.bzip2_codec._Bzip2EmptyStreamCheck, *, again: bool = False
    ) -> None:
        asked.append(again)
        report(self, again=again)

    monkeypatch.setattr(takeover_type, "__init__", keep)
    monkeypatch.setattr(check, "_report_trailing", spy)
    collector = DiagnosticCollector()
    config = StreamConfig(
        seekable=True,
        use_indexed_bzip2=_ON,
        report_trailing_data=True,
        collector=collector,
    )
    blob = bz2.compress(_payload()) + b"trailing junk"
    with open_codec_stream(Codec.BZIP2, io.BytesIO(blob), config=config) as s:
        assert s.read() == _payload()
        assert s.seek(0) == 0
        (takeover,) = takeovers
        takeover.switch_to_stdlib(0)
        assert s.read() == _payload()
    assert asked == [False]


def _seek_to_the_end(s: BinaryIO) -> None:
    s.seek(0, io.SEEK_END)


@requires("rapidgzip")
@pytest.mark.parametrize(
    "steps", [_no_seek, _seek_to_the_end], ids=["read", "seek-end"]
)
def test_a_zlib_stream_cut_before_any_output_is_not_taken_for_an_empty_one(
    steps: Callable[[BinaryIO], None],
) -> None:
    """rapidgzip ends this cut zlib stream (a fixed block and the start of a stored one)
    before any output, with no error, and its last four bytes read as the Adler-32 of no
    output, 1. The standard library reports the cut, so the accelerated read must too
    (found by the ``zlib_accel`` fuzz soak)."""
    _require_the_accelerator_in_use()
    blob = bytes.fromhex("789c0200000001")
    off = _outcome(Codec.ZLIB, blob, _OFF, steps)
    assert off[1] is not None
    _assert_same(_outcome(Codec.ZLIB, blob, _ON, steps), off)


def _forged_second_stream(first: bytes, *rest: bytes) -> bytes:
    """``first`` and ``rest`` as zlib streams one after another, the last one's
    trailer forged to the Adler-32 of all their output, which rapidgzip delivers."""
    streams = [zlib.compress(data) for data in (first, *rest)]
    forged = zlib.adler32(b"".join((first, *rest))).to_bytes(4, "big")
    return b"".join(streams)[:-4] + forged


# Streams whose last trailer matches the Adler-32 of everything rapidgzip delivers, with
# no forging: after empty streams, the last stream's own Adler-32 is that of all output.
_MATCHING_TRAILER_STREAMS = [
    pytest.param(zlib.compress(b"") + zlib.compress(b"hello"), id="one-empty"),
    pytest.param(zlib.compress(b"") * 2 + zlib.compress(b"hello"), id="two-empty"),
]

# The same shape with the last trailer forged. rapidgzip 0.16 took these as one stream;
# 0.17 checks each stream's own Adler-32, so the forged one fails it.
_FORGED_TRAILER_STREAMS = [
    pytest.param(_forged_second_stream(b"first stream", b"second"), id="forged-short"),
    pytest.param(
        _forged_second_stream(b"first stream", random.Random(7).randbytes(1 << 17)),
        id="forged-long",
    ),
    pytest.param(
        _forged_second_stream(b"first stream", b"middle", b"last"), id="forged-three"
    ),
]


@requires("rapidgzip")
@pytest.mark.parametrize("blob", _MATCHING_TRAILER_STREAMS)
def test_a_seek_to_the_end_lands_past_every_zlib_stream_whose_trailer_matches(
    blob: bytes,
) -> None:
    """The same accepted difference as the read below (handbook gzip.md §5): a seek to
    the end takes the trailer match too, so it lands past every stream, where the
    standard library stops at the end of the first, and a read from 0 after it returns
    every stream."""
    _require_the_accelerator_in_use()
    every = _outcome(Codec.ZLIB, blob, _ON, _no_seek)[0]
    first = _outcome(Codec.ZLIB, blob, _OFF, _no_seek)[0]
    for mode, content in ((_OFF, first), (_ON, every)):
        with open_codec_stream(Codec.ZLIB, io.BytesIO(blob), config=_config(mode)) as s:
            assert s.seek(0, io.SEEK_END) == len(content)
            s.seek(0)
            assert s.read() == content
    assert len(every) > len(first)


@requires("rapidgzip")
@pytest.mark.parametrize("blob", _MATCHING_TRAILER_STREAMS)
def test_a_matching_trailer_after_several_zlib_streams_reads_them_all(
    blob: bytes,
) -> None:
    """An accepted difference (handbook gzip.md §5): rapidgzip delivers every stream,
    and the last trailer matches all of it, so a read to the end returns every stream
    as content where the standard library returns the first. Finding the first
    stream's end would take a second decode or a scan for further headers on every
    accelerated read; a caller who needs the standard library's result sets
    ``use_rapidgzip=OFF``."""
    _require_the_accelerator_in_use()
    off = _outcome(Codec.ZLIB, blob, _OFF, _no_seek)
    on = _outcome(Codec.ZLIB, blob, _ON, _no_seek)
    assert off[1] is None and on[1] is None
    assert on[0].startswith(off[0])
    assert len(on[0]) > len(off[0])


@requires("rapidgzip")
@pytest.mark.parametrize("blob", _FORGED_TRAILER_STREAMS)
def test_a_seek_to_the_end_stops_at_the_first_zlib_stream_under_a_forged_trailer(
    blob: bytes,
) -> None:
    """A seek to the end lands at the end of the first stream on both paths, and a read
    from 0 after it returns that stream. rapidgzip 0.16 took the forged trailer's match
    and landed past every stream; 0.17 fails the forged stream's own Adler-32, and the
    read goes to the standard library."""
    _require_the_accelerator_in_use()
    first = _outcome(Codec.ZLIB, blob, _OFF, _no_seek)[0]
    assert _outcome(Codec.ZLIB, blob, _ON, _no_seek)[0] == first
    for mode in (_OFF, _ON):
        with open_codec_stream(Codec.ZLIB, io.BytesIO(blob), config=_config(mode)) as s:
            assert s.seek(0, io.SEEK_END) == len(first)
            s.seek(0)
            assert s.read() == first


@requires("rapidgzip")
@pytest.mark.parametrize("blob", _FORGED_TRAILER_STREAMS)
def test_a_forged_trailer_after_several_zlib_streams_reads_the_first(
    blob: bytes,
) -> None:
    """A read to the end returns the first stream on both paths, even when the last
    trailer is forged to match every stream. rapidgzip 0.16 delivered every stream as
    content (an accepted difference then); 0.17 fails the forged stream's own Adler-32,
    and the read goes to the standard library."""
    _require_the_accelerator_in_use()
    off = _outcome(Codec.ZLIB, blob, _OFF, _no_seek)
    on = _outcome(Codec.ZLIB, blob, _ON, _no_seek)
    assert off[1] is None and on[1] is None
    assert on[0] == off[0]


@requires("rapidgzip")
@pytest.mark.parametrize(
    "limits",
    [
        pytest.param(DecoderLimits(max_ratio=None), id="no-ratio"),
        # The ratio check turns the whole read into bounded reads of the decoder.
        pytest.param(DecoderLimits(), id="defaults"),
    ],
)
@pytest.mark.parametrize("seekable", [False, True], ids=["forward", "seekable"])
@pytest.mark.parametrize(
    "first",
    [
        pytest.param(b"short", id="one-step"),
        # The first stream ends inside a later step of the ratio check.
        pytest.param(bytes(range(256)) * 10_000, id="several-steps"),
        # It ends where a step does.
        pytest.param(bytes(range(256)) * 4096, id="at-a-step"),
    ],
)
def test_a_second_zlib_stream_is_reported_as_trailing_data(
    tmp_path: Path, limits: DecoderLimits, first: bytes, seekable: bool
) -> None:
    path = tmp_path / "two.zz"
    path.write_bytes(zlib.compress(first) + zlib.compress(b"second " * 300_000))
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(use_rapidgzip=mode, decoder_limits=limits)
        with open_archive(
            path, format=ArchiveFormat.ZLIB, config=config, seekable_members=seekable
        ) as reader:
            member = reader.members()[0]
            assert reader.read(member) == first
            assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1
            with reader.open(member) as stream:
                # Bounded reads that stay in the first stream do not change the end.
                assert stream.read(2) == first[:2]
                assert stream.read() == first[2:]
                assert stream.tell() == len(first)
                assert stream.read() == b""


@requires("rapidgzip")
def test_a_seek_to_the_end_after_a_whole_read_and_a_seek_back_finds_the_same_end(
    tmp_path: Path,
) -> None:
    """After the seek back the stream keeps what it decodes, and finds its end from how
    far it has decoded: not from the steps the whole read dropped."""
    first = bytes(range(256)) * 10_000
    path = tmp_path / "two.zz"
    path.write_bytes(zlib.compress(first) + zlib.compress(b"second " * 300_000))
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(use_rapidgzip=mode)
        with (
            open_archive(
                path, format=ArchiveFormat.ZLIB, config=config, seekable_members=True
            ) as reader,
            reader.open(reader.members()[0]) as stream,
        ):
            assert stream.read() == first
            stream.seek(0)
            assert stream.seek(0, io.SEEK_END) == len(first)
            stream.seek(0)
            assert stream.read() == first


@requires("rapidgzip")
@pytest.mark.parametrize("seekable", [False, True], ids=["forward", "seekable"])
def test_a_retry_after_refused_trailing_data_reads_the_first_zlib_stream(
    tmp_path: Path, seekable: bool
) -> None:
    """``STRICT`` raises from the read that finds the second stream. The bytes kept for
    a retry end at the first one, as with the accelerator off."""
    first = bytes(range(256)) * 10_000
    path = tmp_path / "two.zz"
    path.write_bytes(zlib.compress(first) + zlib.compress(b"second " * 300_000))
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(
            use_rapidgzip=mode, diagnostic_policy=DiagnosticPolicy.STRICT
        )
        with (
            open_archive(
                path,
                format=ArchiveFormat.ZLIB,
                config=config,
                seekable_members=seekable,
            ) as reader,
            reader.open(reader.members()[0]) as stream,
        ):
            with pytest.raises(DiagnosticRaisedError):
                stream.read()
            assert stream.read() == first
            assert stream.tell() == len(first)
            if seekable:
                stream.seek(0)
                assert stream.seek(0, io.SEEK_END) == len(first)


@requires("rapidgzip")
def test_a_held_read_to_the_end_drops_the_steps_past_the_first_zlib_stream() -> None:
    """The last step of a held read may be unbounded and start past the first stream's
    end, which lies in a step before it."""
    _require_the_accelerator_in_use()
    first = b"first" * 100
    blob = zlib.compress(first) + zlib.compress(b"second" * 100)
    with open_codec_stream(Codec.ZLIB, io.BytesIO(blob), config=_config(_ON)) as s:
        assert s.read(1) == first[:1]
        inner = cast("ArchiveStreamImpl", s)._inner
        assert inner is not None

        def steps() -> bytes:
            start = inner.read(len(first) + 10)
            assert inner.read() == b""
            return start

        assert hold_output(inner, True)
        assert read_held_to_end(inner, steps) == first[1:]
        assert inner.tell() == len(first)
        assert inner.read() == b""


# --- a cut raw DEFLATE or gzip stream with a declared size -----------------------------

# The input the deflate_accel fuzz target found, without its four-byte size prefix: one
# non-final block of 168 bytes, and no final block. rapidgzip reads it as a whole stream.
_FUZZ_CUT_DEFLATE = base64.b64decode("4izJSE5WLMotKE1NUShIrMzJT0zhShx8ggA=")


def _raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
    return compressor.compress(data) + compressor.flush()


@functools.cache
def _cut_streams() -> dict[str, tuple[Codec, bytes]]:
    deflate = _raw_deflate(_payload())
    whole_blocks = zlib.compressobj(6, zlib.DEFLATED, -15)
    return {
        "fuzz-input": (Codec.DEFLATE, _FUZZ_CUT_DEFLATE),
        "deflate-after-a-block": (
            Codec.DEFLATE,
            whole_blocks.compress(_payload()) + whole_blocks.flush(zlib.Z_FULL_FLUSH),
        ),
        "deflate-in-the-last-block": (Codec.DEFLATE, deflate[:-3]),
        "gzip-in-the-last-block": (
            Codec.GZIP,
            gzip.compress(_payload(), mtime=0)[:-20],
        ),
    }


def _output_before_the_cut(codec: Codec, blob: bytes) -> bytes:
    return zlib.decompressobj(-15 if codec is Codec.DEFLATE else 31).decompress(blob)


def _sized_outcome(
    codec: Codec, blob: bytes, mode: AcceleratorMode, size: int
) -> Outcome:
    config = StreamConfig(
        seekable=True, use_rapidgzip=mode, expected_decompressed_size=size
    )
    try:
        with open_codec_stream(codec, io.BytesIO(blob), config=config) as s:
            return s.read(), None
    except Exception as exc:  # noqa: BLE001 - compared below
        return b"", type(exc)


@requires("rapidgzip")
@pytest.mark.parametrize("case", sorted(_cut_streams()))
@pytest.mark.parametrize("declared", ["output-before-the-cut", "none"])
def test_a_cut_stream_rapidgzip_ends_quietly_raises(case: str, declared: str) -> None:
    codec, blob = _cut_streams()[case]
    if declared == "none":
        off = _outcome(codec, blob, _OFF, _no_seek)
        assert off[1] is TruncatedError
        _assert_same(_outcome(codec, blob, _ON, _no_seek), off)
        return
    size = len(_output_before_the_cut(codec, blob))
    assert _sized_outcome(codec, blob, _OFF, size)[1] is TruncatedError
    assert _sized_outcome(codec, blob, _ON, size)[1] is TruncatedError


@requires("rapidgzip")
@pytest.mark.parametrize("chunk", [-1, 1 << 16])
def test_an_intact_raw_deflate_stream_reads_whole(chunk: int) -> None:
    blob = _raw_deflate(_payload())
    config = StreamConfig(
        seekable=True, use_rapidgzip=_ON, expected_decompressed_size=len(_payload())
    )
    got = bytearray()
    with open_codec_stream(Codec.DEFLATE, io.BytesIO(blob), config=config) as s:
        while block := s.read(chunk):
            got += block
    assert got == _payload()


@requires("rapidgzip")
@pytest.mark.parametrize(
    "case", ["fuzz-input", "deflate-after-a-block", "deflate-in-the-last-block"]
)
def test_a_zip_member_cut_where_its_size_and_crc_end_raises(case: str) -> None:
    """The size and CRC-32 cover the output before the cut, so only the missing final
    block shows the member is cut; that is what a crafted member looks like."""
    _, blob = _cut_streams()[case]
    archive = _build_minimal_zip(
        b"a", blob, _output_before_the_cut(Codec.DEFLATE, blob), method=8
    )
    for mode in (_OFF, _ON):
        config = ArchiveyConfig(use_rapidgzip=mode)
        with (
            open_archive(io.BytesIO(archive), config=config) as reader,
            pytest.raises(TruncatedError),
        ):
            reader.read(reader.members()[0])


@requires("rapidgzip")
@pytest.mark.parametrize("codec", [Codec.ZLIB, Codec.DEFLATE])
def test_a_read_to_the_end_that_failed_midway_loses_no_bytes(
    codec: Codec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read to the end drains the decoder in pieces to run the end check. When a
    later piece fails, the pieces before it have left the decoder; the retry returns
    them, so it gets every byte."""
    from archivey.internal.streams.codecs import stdlib_takeover

    payload = _payload()
    if codec is Codec.ZLIB:
        blob = zlib.compress(payload)
    else:
        compressor = zlib.compressobj(wbits=-15)
        blob = compressor.compress(payload) + compressor.flush()
    monkeypatch.setattr(stdlib_takeover, "_DRAIN_CHUNK", 64 << 10)
    real_read = stdlib_takeover._StdlibOnAcceleratorError.read
    calls = 0

    def fails_on_the_second_read(
        self: stdlib_takeover._StdlibOnAcceleratorError, size: int = -1, /
    ) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("transient")
        return real_read(self, size)

    monkeypatch.setattr(
        stdlib_takeover._StdlibOnAcceleratorError, "read", fails_on_the_second_read
    )
    with open_codec_stream(codec, io.BytesIO(blob), config=_config(_ON)) as s:
        with pytest.raises(OSError, match="transient"):
            s.read()
        assert calls == 2
        assert s.read() == payload


def _damaged_for_an_end_check(codec: Codec) -> tuple[bytes, StreamConfig, str]:
    """A stream only an end check refuses, its config, and the check's method name:
    zlib with a wrong Adler-32, raw DEFLATE and bzip2 with a byte after the end where
    that is refused."""
    import bz2

    payload = _payload()
    if codec is Codec.ZLIB:
        return _flip(zlib.compress(payload), -2), _config(_ON), "_confirm_with_stdlib"
    config = StreamConfig(seekable=True, use_rapidgzip=_ON, refuse_input_after_end=True)
    if codec is Codec.DEFLATE:
        compressor = zlib.compressobj(wbits=-15)
        blob = compressor.compress(payload) + compressor.flush() + b"\0"
        return blob, config, "stream_end"
    config = StreamConfig(
        seekable=True, use_indexed_bzip2=_ON, refuse_input_after_end=True
    )
    return bz2.compress(payload) + b"\0", config, "_check_combined_crcs"


@requires("rapidgzip")
@pytest.mark.parametrize("codec", [Codec.ZLIB, Codec.DEFLATE, Codec.BZIP2])
def test_an_end_check_that_failed_midway_runs_again_on_the_retry(
    codec: Codec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An end check that marked itself run and then failed with an error that is no
    verdict (the source, memory, Ctrl-C) runs again on the retry: the read seeks back
    to where it started, so a retry that skipped the check would return the bytes of
    a stream the check refuses. Either way the retry raises what a read with no
    fault raises."""
    from archivey.exceptions import ArchiveyError
    from archivey.internal.streams.codecs import bzip2_codec, zlib_codec

    blob, config, name = _damaged_for_an_end_check(codec)
    owner: object = {
        Codec.ZLIB: zlib_codec._ZlibAdlerCheckStream,
        Codec.DEFLATE: zlib_codec,  # the module function the check calls
        Codec.BZIP2: bzip2_codec._Bzip2EmptyStreamCheck,
    }[codec]
    with (
        open_codec_stream(codec, io.BytesIO(blob), config=config) as s,
        pytest.raises(ArchiveyError) as verdict,
    ):
        s.read()
    real = getattr(owner, name)
    calls = 0

    def fails_once(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient")
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, fails_once)
    with open_codec_stream(codec, io.BytesIO(blob), config=config) as s:
        with pytest.raises((OSError, verdict.type)) as first:
            s.read()
        with pytest.raises(verdict.type):
            s.read()
    # Some rapidgzip builds refuse the damage themselves, so the check is never
    # reached: the 0.16.0 that CI's py3.15 leg builds from source refuses the byte
    # after the DEFLATE end, and from 0.16.2 rapidgzip also checks the zlib
    # Adler-32. Where the check is reached (the 0.16.0 wheel), the fault met it
    # and the retry ran it again.
    if calls:
        assert first.type is OSError
        assert calls == 2


@requires("rapidgzip")
@pytest.mark.parametrize("via", ["read", "seek"])
def test_a_bzip2_fallback_that_failed_to_open_falls_back_again(
    via: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut bzip2 stream the accelerator reads as empty falls back to the standard
    library. When opening it fails with no verdict, the retry falls back again and
    raises as without the fault, not ``b""`` from the accelerator's empty output."""
    from archivey.internal.streams.codecs import stdlib_takeover

    blob = b"BZh9"
    config = StreamConfig(seekable=True, use_indexed_bzip2=_ON)
    real = stdlib_takeover._SourceViews.for_stdlib
    calls = 0

    def fails_once(self: stdlib_takeover._SourceViews) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient")
        return real(self)

    monkeypatch.setattr(stdlib_takeover._SourceViews, "for_stdlib", fails_once)
    with open_codec_stream(Codec.BZIP2, io.BytesIO(blob), config=config) as s:
        with pytest.raises(OSError, match="transient"):
            if via == "read":
                s.read()
            else:
                s.seek(0, io.SEEK_END)
        with pytest.raises(TruncatedError):
            s.read()
    assert calls == 2


def _fails_once(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> list[int]:
    """Make ``owner.name`` raise ``OSError("transient")`` on its first call only; the
    returned list counts the calls."""
    real = getattr(owner, name)
    calls = [0]

    def fails_once(*args: object, **kwargs: object) -> object:
        calls[0] += 1
        if calls[0] == 1:
            raise OSError("transient")
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, fails_once)
    return calls


@requires("rapidgzip")
def test_a_sized_bzip2_read_whose_layout_check_failed_loses_no_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sized read takes its bytes from the accelerator, then checks the source
    layout behind them; when that check fails with no verdict, the retry still
    starts with those bytes."""
    import bz2

    from archivey.internal.streams.codecs import bzip2_codec

    payload = bytes(range(256)) * 64
    blob = bz2.compress(payload)
    config = StreamConfig(seekable=True, use_indexed_bzip2=_ON)
    calls = _fails_once(monkeypatch, bzip2_codec._Bzip2Layout, "first_gap")
    with open_codec_stream(Codec.BZIP2, io.BytesIO(blob), config=config) as s:
        with pytest.raises(OSError, match="transient"):
            s.read(4096)
        assert s.tell() == 0
        assert s.read() == payload
    assert calls[0] >= 2


@requires("rapidgzip")
@pytest.mark.parametrize("fault", ["_bzip2_stream_starts", "_bzip2_marker_at"])
def test_a_bzip2_layout_walk_that_failed_walks_again_on_the_retry(
    fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk of the source layout that failed with no verdict leaves no blocks
    marked walked, so the retry still finds the gap and stops there, as a read with
    no fault does."""
    import bz2

    from archivey.internal.streams.codecs import CodecParams, bzip2_codec

    blob = bz2.compress(b"first" * 1000) + bz2.compress(b"second" * 1000)
    config = StreamConfig(seekable=True, use_indexed_bzip2=_ON)
    params = CodecParams(single_stream=True)
    with open_codec_stream(
        Codec.BZIP2, io.BytesIO(blob), config=config, params=params
    ) as s:
        expected = s.read()
    assert expected == b"first" * 1000
    calls = _fails_once(monkeypatch, bzip2_codec, fault)
    with open_codec_stream(
        Codec.BZIP2, io.BytesIO(blob), config=config, params=params
    ) as s:
        with pytest.raises(OSError, match="transient"):
            s.read()
        assert s.read() == expected
    assert calls[0] >= 2


@pytest.mark.parametrize(
    "message",
    [
        # macOS: 0.17 builds without ISA-L, so its zlib wrapper reports a body error
        # (seen on a cut BGZF block followed by the EOF block, macOS CI, 2026-12-19).
        (
            "[ZlibInflateWrapper][Thread 0x16f187000] Decoding failed with error code"
            " -3 invalid block type! Already decoded 0 B."
        ),
        (
            "[IsalInflateWrapper][Thread 1] Decoding failed with error code -1:"
            " Invalid deflate block!"
        ),
    ],
)
def test_an_inflate_wrapper_error_is_corruption(message: str) -> None:
    """Both of rapidgzip's inflate wrappers raise a body error as ValueError, and it
    must reach the caller as the same CorruptionError the standard library gives."""
    error = _translate_rapidgzip(ValueError(message), "gzip")
    assert type(error) is CorruptionError
