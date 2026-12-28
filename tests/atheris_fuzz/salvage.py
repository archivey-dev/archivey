"""Salvage targets, one per codec whose streams can go on past damage.

Each input is read as a single compressed file and as a TAR inside the codec, with
salvage off and then on. Besides the typed-error contract, a target fails with
``AssertionError`` when salvage does more than add:

- the members the default listing gives come first, in the same order, with the same
  data;
- a listing ends in an error with salvage exactly when it does without, or, for a single
  file, when reading it does: without salvage its listing does not decode it.

One difference is by design: a unit past the damage that asks for more memory than
``max_decoder_memory`` ends salvage's listing with that error, and the default listing
never reaches it.

An input is a few units of the codec, some of them damaged, so the search for the next
unit runs from the first iteration. A magic number is a few bytes long, so a mutation
rarely makes a second unit out of a seed that has one.
"""

from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import lzma
import random
import tarfile
from collections.abc import Callable
from dataclasses import replace

from archivey import (
    ArchiveFormat,
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyError,
    ContainerFormat,
    ResourceLimitError,
    StreamFormat,
    open_archive,
)
from archivey.config import AcceleratorMode, SalvageLimits
from archivey.exceptions import UnsupportedFeatureError
from archivey.internal.streams.codecs import Codec
from tests.atheris_fuzz.targets import _FUZZ_DECODER_LIMITS

_CONFIG = ArchiveyConfig(
    use_rapidgzip=AcceleratorMode.OFF,
    decoder_limits=_FUZZ_DECODER_LIMITS,
)
_SALVAGE_CONFIG = replace(_CONFIG, salvage=SalvageLimits(max_search_bytes=1 << 20))

_MAX_MEMBERS = 500
_MAX_READ = 1 << 20
_ERR = "ERR:"
# A first unit archivey cannot decode is no damage: only reading the member raises it.
_UNSUPPORTED = _ERR + UnsupportedFeatureError.__name__

Row = tuple[str, str, str]


def _rows(reader: ArchiveReader) -> tuple[list[Row], bool]:
    """Each listed member's name, type and data, and whether the listing ended in an
    error."""
    report = reader.members_report()
    rows: list[Row] = []
    for member in report.members[:_MAX_MEMBERS]:
        digest = hashlib.sha256()
        error = ""
        if member.is_file:
            try:
                with reader.open(member) as stream:
                    # A damaged stream gives its good bytes, then raises.
                    while chunk := stream.read(_MAX_READ):
                        digest.update(chunk)
            except ArchiveyError as exc:
                error = f"{_ERR}{type(exc).__name__}"
        rows.append((member.name, member.type.value, digest.hexdigest() + error))
    return rows, report.error is not None


def _listing(
    data: bytes, format: ArchiveFormat, config: ArchiveyConfig
) -> tuple[list[Row], bool] | None:
    """``None`` when the archive does not open."""
    try:
        with open_archive(io.BytesIO(data), format=format, config=config) as reader:
            return _rows(reader)
    except ArchiveyError:
        return None


def _memory_limit_ends_the_search(data: bytes, format: ArchiveFormat) -> bool:
    try:
        with open_archive(
            io.BytesIO(data), format=format, config=_SALVAGE_CONFIG
        ) as reader:
            reader.members_report()
    except ResourceLimitError as exc:
        return "max_decoder_memory" in str(exc)
    except ArchiveyError:
        pass
    return False


def make_salvage_one(stream: StreamFormat) -> Callable[[bytes], None]:
    def salvage_one(data: bytes) -> None:
        for container in (ContainerFormat.RAW_STREAM, ContainerFormat.TAR):
            format = ArchiveFormat(container, stream)
            plain = _listing(data, format, _CONFIG)
            salvaged = _listing(data, format, _SALVAGE_CONFIG)
            if plain is None:
                continue
            if salvaged is None and _memory_limit_ends_the_search(data, format):
                continue
            assert salvaged is not None, f"{container}: salvage does not open"
            rows, failed = plain
            if container is ContainerFormat.RAW_STREAM:
                failed = failed or any(
                    _ERR in row[2] and not row[2].endswith(_UNSUPPORTED) for row in rows
                )
            found, found_failed = salvaged
            assert found[: len(rows)] == rows, (
                f"{container}: salvage changed the default members: "
                f"{rows[:4]} became {found[:4]}"
            )
            assert found_failed == failed, (
                f"{container}: the listing ends in an error: default {failed}, "
                f"salvage {found_failed}"
            )
            assert failed or len(found) == len(rows), (
                f"{container}: salvage added members to a clean listing"
            )

    salvage_one.__name__ = f"salvage_{stream.value}_one"
    salvage_one.__qualname__ = salvage_one.__name__
    return salvage_one


def _tar() -> bytes:
    """A TAR of about 60 KiB whose members end inside and across its 16 KiB parts."""
    noise = random.Random(0x5A1).randbytes(20_010)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, size in (("a", 300), ("b", 20_000), ("c", 9_000), ("d", 700)):
            for i in range(2):
                info = tarfile.TarInfo(f"{name}{i}.bin")
                info.size = size
                tar.addfile(info, io.BytesIO(noise[i : i + size]))
    return buf.getvalue()


_PART = 16_384


def _damaged(blob: bytes, second: int, last: int) -> list[bytes]:
    """``blob``, then with a damaged second unit, whose middle is at ``second``, with its
    first header gone, and cut at ``last``."""
    return [
        blob,
        blob[:second] + bytes(64) + blob[second + 64 :],
        bytes(8) + blob[8:],
        blob[:last],
    ]


def _joined(make: Callable[[bytes], bytes]) -> list[bytes]:
    """The TAR cut into parts, each a whole unit (a member, stream or frame)."""
    raw = _tar()
    units = [make(raw[at : at + _PART]) for at in range(0, len(raw), _PART)]
    blob = b"".join(units)
    second = len(units[0]) + len(units[1]) // 2
    return _damaged(blob, second, len(blob) - len(units[-1]) // 2)


def _one(blob: bytes) -> list[bytes]:
    """One stream of several blocks, damaged past its first."""
    return _damaged(blob, len(blob) * 3 // 4, len(blob) * 7 // 8)


def _bzip2_seeds() -> list[bytes]:
    return _joined(bz2.compress) + _one(bz2.compress(_tar() * 2, 1))


def _xz_seeds() -> list[bytes]:
    from tests.streams_util import make_multiblock_xz, xz_cli_available

    blocks = _one(make_multiblock_xz(_tar(), _PART)) if xz_cli_available() else []
    return _joined(lzma.compress) + blocks


def _gzip_seeds() -> list[bytes]:
    from tests.streams_util import make_bgzf_block, make_mgzip_member

    return (
        _joined(lambda part: gzip.compress(part, mtime=0))
        + _joined(make_bgzf_block)
        + _joined(lambda part: make_mgzip_member(part, name=b"x"))
    )


def _lzip_seeds() -> list[bytes]:
    from tests.streams_util import make_lzip_member

    return _joined(make_lzip_member)


def _zstd_seeds() -> list[bytes]:
    from tests.conftest import zstd_backend

    zstd = zstd_backend()
    options = {zstd.CompressionParameter.checksum_flag: True}
    return _joined(lambda part: zstd.compress(part, options=options))


def _lz4_seeds() -> list[bytes]:
    import lz4.frame

    def blocks(**options: bool) -> bytes:
        return lz4.frame.compress(
            _tar() * 3,
            block_size=lz4.frame.BLOCKSIZE_MAX64KB,
            block_linked=False,
            **options,
        )

    return (
        _joined(lambda part: lz4.frame.compress(part, content_checksum=True))
        + _one(blocks(block_checksum=True))
        + _one(blocks(content_checksum=True))
    )


# Target name, the codec that must be available, the stream format, the seeds.
SalvageTarget = tuple[str, Codec, StreamFormat, Callable[[], list[bytes]]]

SALVAGE_TARGETS: tuple[SalvageTarget, ...] = (
    ("salvage_bzip2", Codec.BZIP2, StreamFormat.BZIP2, _bzip2_seeds),
    ("salvage_xz", Codec.XZ, StreamFormat.XZ, _xz_seeds),
    ("salvage_gzip", Codec.GZIP, StreamFormat.GZIP, _gzip_seeds),
    ("salvage_lzip", Codec.LZIP, StreamFormat.LZIP, _lzip_seeds),
    ("salvage_zstd", Codec.ZSTD, StreamFormat.ZSTD, _zstd_seeds),
    ("salvage_lz4", Codec.LZ4, StreamFormat("lz4"), _lz4_seeds),
)
