"""Sweep S84 Area 2 (compressors) failing tests for bugs in ``archivey-compressors``.

Each test asserts the promised behaviour from the format handbook and specs, and
stays ``xfail(strict=True)`` until the underlying bug is fixed.

Base commit: ``15c222acd896d5896420850eb486ebec784b6250``
(``claude/project-thread-pl8y2y-compressors``).
"""

from __future__ import annotations

import datetime
import io

import pytest

import archivey
from tests.conftest import requires
from tests.lzop_build import make_lzop


@requires("archivey_compressors")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-COMP-1: lzop stored_metadata returns None when the header extra field "
        "extends past the 512-byte _HEADER_PEEK window"
    ),
)
def test_s84_COMP_1_lzop_extra_field_past_peek_drops_stored_metadata() -> None:
    """🟡 important (CONFIRMED): valid lzop file with a >512-byte extra field drops metadata.

    On a valid ``.lzo`` file whose header sets ``F_H_EXTRA_FIELD`` with an extra
    field that pushes the total header past 512 bytes (here 600 bytes), the payload
    decodes cleanly, but ``member.extra``, ``member.raw_name``, ``member.modified``,
    and ``member.mode`` are all silently dropped (empty / ``None``). The filename,
    timestamp, and mode all precede the extra field and have already passed the
    header checksum well inside the first 512 bytes.

    Breaks ``dev-docs/formats/single-file.md`` §Guarantees ("Sizes, digests and
    stored metadata"): "The filename a gzip or lzop header stores is in
    ``extra["gzip.original_filename"]`` or ``extra["lzop.original_filename"]``, its
    undecoded bytes in ``raw_name``, and the stored time in ``modified``, each when
    the header has one. lzop's stored mode is in ``mode``".

    Bug lives in ``LzopHandler.stored_metadata``
    (``packages/archivey-compressors/src/archivey_compressors/lzop_codec.py:191,203``)
    and ``parse_lzop_header``
    (``packages/archivey-compressors/src/archivey_compressors/lzo_decoder.py:326-346``).

    Suggested fix: let ``parse_lzop_header`` return the checksum-verified header
    fields without requiring the optional extra field to fit in ``_HEADER_PEEK``.
    """
    mtime = 1700000000
    payload = b"hello world"
    data = make_lzop(payload, name=b"orig.txt", mtime=mtime, extra=b"X" * 600)
    buf = io.BytesIO(data)
    buf.name = "test.lzo"  # type: ignore[attr-defined]

    with archivey.open_archive(buf) as reader:
        member = reader.members()[0]
        assert reader.read(member) == payload
        assert member.extra.get("lzop.original_filename") == "orig.txt"
        assert member.raw_name == b"orig.txt"
        assert member.modified == datetime.datetime.fromtimestamp(
            mtime, tz=datetime.UTC
        )
        assert member.mode == 0o644
