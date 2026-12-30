"""``ArchiveReader.open_nested``: open the archive stored in a member.

Design: ``openspec/changes/archive/2026-12-20-public-open-nested/design.md`` (D1 shape
and the lifetime and busy rules, D2 the stream it reads from, D3 detection, D4 errors,
D6 password).
Maintainer rulings: Q1/Q1b 2026-12-14, Q2-Q5 2026-12-15.
"""

from __future__ import annotations

import io
import random
import tarfile
import zipfile
from pathlib import Path
from typing import Any, assert_type

import pytest

import archivey
from archivey import (
    ArchiveReader,
    ArchiveyConfig,
    ArchiveyUsageError,
    FormatDetectionError,
    ForwardArchiveReader,
    ResourceLimitError,
    UnsupportedFeatureError,
)
from archivey.config import DecoderLimits, ListingLimits, SpoolLimits
from archivey.internal.measurement import enable_measurement, io_stats
from archivey.internal.nesting import MAX_NESTED_DEPTH
from archivey.internal.streams.kept_ranges import KeptRangesStream

_PAYLOAD = random.Random(3).randbytes(50_000)


def _zip(files: dict[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_INNER = _zip({"a.bin": _PAYLOAD, "b.txt": b"bee", "c.bin": _PAYLOAD[::-1]})


def _sources() -> list[KeptRangesStream]:
    """Every open kept-ranges stream (the inner readers' sources)."""
    import gc

    gc.collect()
    return [
        o for o in gc.get_objects() if isinstance(o, KeptRangesStream) and not o.closed
    ]


# --- 2.1 / 2.2: opens without seekable_members, at any depth -------------------------


@pytest.mark.parametrize(
    "method", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2]
)
def test_a_zip_in_a_zip_opens_without_seekable_members(method: int) -> None:
    outer = _zip({"inner.zip": _INNER}, method)
    with (
        archivey.open_archive(io.BytesIO(outer)) as reader,
        reader.open_nested("inner.zip") as inner,
    ):
        assert inner.format.container is archivey.ContainerFormat.ZIP
        names = [m.name for m in inner.members()]
        assert names == ["a.bin", "b.txt", "c.bin"]
        # Out of order: the inner reader seeks back in the member.
        assert inner.read("c.bin") == _PAYLOAD[::-1]
        assert inner.read("a.bin") == _PAYLOAD
        assert inner.read("b.txt") == b"bee"


def test_three_levels_need_seekable_members_nowhere() -> None:
    outer = _zip({"mid.tar": _tar({"inner.zip": _INNER})}, zipfile.ZIP_BZIP2)
    with (
        archivey.open_archive(io.BytesIO(outer)) as top,
        top.open_nested("mid.tar") as middle,
        middle.open_nested("inner.zip") as bottom,
    ):
        assert bottom.read("c.bin") == _PAYLOAD[::-1]
        assert bottom.read("a.bin") == _PAYLOAD


def test_a_tenth_archive_in_a_chain_is_refused() -> None:
    data = _zip({"a": b"a"}, zipfile.ZIP_STORED)
    for _ in range(MAX_NESTED_DEPTH + 1):
        data = _zip({"n.zip": data}, zipfile.ZIP_STORED)
    readers = [archivey.open_archive(io.BytesIO(data))]
    try:
        for _ in range(MAX_NESTED_DEPTH):
            readers.append(readers[-1].open_nested("n.zip"))
        with pytest.raises(UnsupportedFeatureError, match="nested more than") as deep:
            readers[-1].open_nested("n.zip")
        assert "open_nested() was called on a reader already" in str(deep.value)
    finally:
        for reader in reversed(readers):
            reader.close()


@pytest.mark.parametrize(
    ("arguments", "named"),
    [
        ({"streaming": "yes"}, "open_nested(streaming=…)"),
        ({"format": 3}, "open_nested(format=…)"),
        ({"source_read_step": -1}, "open_nested(source_read_step=…)"),
        (
            {"streaming": True, "concurrent_operations": True},
            "open_nested(streaming=True)",
        ),
    ],
)
def test_a_refused_argument_names_open_nested(
    arguments: dict[str, Any], named: str
) -> None:
    with (
        archivey.open_archive(io.BytesIO(_zip({"inner.zip": _INNER}))) as reader,
        pytest.raises(ArchiveyUsageError) as refused,
    ):
        reader.open_nested("inner.zip", **arguments)
    assert named in str(refused.value)
    assert "open_archive(" not in str(refused.value)


def test_a_refused_inherited_salvage_config_does_not_name_parent() -> None:
    config = archivey.ArchiveyConfig(salvage=archivey.config.SalvageLimits())
    source = io.BytesIO(_zip({"inner.zip": _INNER}))
    with (
        archivey.open_archive(source, config=config) as reader,
        pytest.raises(ArchiveyUsageError, match="the config of the outer") as refused,
    ):
        reader.open_nested("inner.zip", streaming=True)
    assert "parent=" not in str(refused.value)


# --- 2.3: nest totals --------------------------------------------------------------


def test_the_nest_totals_hold_through_open_nested() -> None:
    inner = _zip({f"m{i}.bin": bytes([i]) * 100_000 for i in range(3)})
    outer = _zip({"inner.zip": inner}, zipfile.ZIP_STORED)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_nest_decoded_bytes=150_000, max_ratio=None)
    )
    with (
        archivey.open_archive(io.BytesIO(outer), config=config) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        assert len(nested.read("m0.bin")) == 100_000
        with pytest.raises(ResourceLimitError, match="max_nest_decoded_bytes"):
            nested.read("m1.bin")


def test_the_nest_member_total_holds_through_open_nested() -> None:
    inner = _zip({f"m{i}": b"x" for i in range(5)})
    outer = _zip({"inner.zip": inner, "other": b"y"})
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=4))
    with (
        archivey.open_archive(io.BytesIO(outer), config=config) as reader,
        pytest.raises(ResourceLimitError, match="max_members"),
        reader.open_nested("inner.zip") as nested,
    ):
        nested.members()


# --- 2.4: not an archive -------------------------------------------------------------


def test_a_member_that_is_no_archive_raises_and_frees_the_reader() -> None:
    outer = _zip({"plain.txt": _PAYLOAD, "inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    with archivey.open_archive(io.BytesIO(outer)) as reader:
        with pytest.raises(FormatDetectionError):
            reader.open_nested("plain.txt")
        assert not _sources()
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
        # The outer reader is free for the next open.
        with reader.open("plain.txt") as stream:
            assert stream.read() == _PAYLOAD


def test_an_unknown_name_raises_key_error() -> None:
    with (
        archivey.open_archive(io.BytesIO(_zip({"inner.zip": _INNER}))) as reader,
        pytest.raises(KeyError),
    ):
        reader.open_nested("missing.zip")


# --- 2.5: detection parity -----------------------------------------------------------

_NESTED_FIXTURES = sorted((Path(__file__).parent / "fixtures" / "nested").glob("*.rar"))


@pytest.mark.parametrize("fixture", _NESTED_FIXTURES, ids=lambda p: p.name)
def test_detection_matches_the_member_extracted_to_a_file(
    fixture: Path, tmp_path: Path
) -> None:
    pytest.importorskip("archivey.internal.backends.rar")
    try:
        reader = archivey.open_archive(fixture)
    except archivey.ArchiveyError as exc:
        pytest.skip(f"cannot read the fixture here: {exc}")
    with reader:
        for member in reader.members():
            if not member.is_file:
                continue
            copy = tmp_path / Path(member.name).name
            try:
                copy.write_bytes(reader.read(member))
            except archivey.ArchiveyError as exc:
                pytest.skip(f"cannot read the member here: {exc}")
            try:
                expected = archivey.detect_format(copy).format
            except FormatDetectionError:
                with pytest.raises(FormatDetectionError):
                    reader.open_nested(member).close()
                continue
            try:
                with reader.open_nested(member) as nested:
                    assert nested.format == expected
            except (archivey.PackageNotInstalledError, UnsupportedFeatureError):
                continue


# --- 2.6: cleanup --------------------------------------------------------------------


def test_closing_the_inner_reader_removes_its_kept_bytes() -> None:
    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    with archivey.open_archive(io.BytesIO(outer)) as reader:
        with reader.open_nested("inner.zip") as nested:
            nested.read("a.bin")
            (source,) = _sources()
            assert source.kept_bytes > 0
            assert reader._nest.account.seek_kept > 0  # type: ignore[attr-defined]
        assert source.closed
        assert source.kept_bytes == 0
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
        # The member stream is closed too: the reader takes the next open.
        reader.open("inner.zip").close()


def test_an_error_during_the_inner_open_cleans_up() -> None:
    from archivey.config import ListingLimits

    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    refuse = ArchiveyConfig(listing_limits=ListingLimits(max_members=1))
    with archivey.open_archive(io.BytesIO(outer)) as reader:
        with pytest.raises(archivey.ArchiveyError):
            reader.open_nested("inner.zip", config=refuse)
        assert not _sources()
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
        reader.open("inner.zip").close()


# --- 2.7: lifetime and busy, the same over every source -------------------------------

_MODES = [
    pytest.param(zipfile.ZIP_STORED, None, id="stored"),
    pytest.param(zipfile.ZIP_DEFLATED, None, id="deflated"),
    pytest.param(zipfile.ZIP_DEFLATED, 0, id="max_seek_bytes=0"),
]


def _mode_config(max_seek_bytes: int | None) -> ArchiveyConfig | None:
    if max_seek_bytes is None:
        return None
    return ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=max_seek_bytes))


@pytest.mark.parametrize(("method", "max_seek_bytes"), _MODES)
def test_a_call_after_the_outer_reader_closes_raises(
    method: int, max_seek_bytes: int | None
) -> None:
    outer = _zip({"inner.zip": _INNER}, method)
    reader = archivey.open_archive(
        io.BytesIO(outer), config=_mode_config(max_seek_bytes)
    )
    nested = reader.open_nested("inner.zip")
    nested.read("a.bin")
    reader.close()
    try:
        with pytest.raises(ArchiveyUsageError):
            nested.read("c.bin")
    finally:
        nested.close()


@pytest.mark.parametrize(("method", "max_seek_bytes"), _MODES)
def test_the_inner_reader_counts_as_an_open_stream(
    method: int, max_seek_bytes: int | None
) -> None:
    outer = _zip({"inner.zip": _INNER, "x": b"x"}, method)
    with archivey.open_archive(
        io.BytesIO(outer), config=_mode_config(max_seek_bytes)
    ) as reader:
        with reader.open_nested("inner.zip") as nested:
            nested.read("a.bin")
            with pytest.raises(ArchiveyUsageError, match="concurrent_operations"):
                reader.open("x")
            with pytest.raises(ArchiveyUsageError, match="concurrent_operations"):
                reader.open_nested("inner.zip")
        assert reader.read("x") == b"x"


def test_concurrent_operations_allows_sibling_inner_readers() -> None:
    """2.12: two sibling inner readers share one allowance."""
    outer = _zip({"one.zip": _INNER, "two.zip": _INNER}, zipfile.ZIP_BZIP2)
    with (
        archivey.open_archive(io.BytesIO(outer), concurrent_operations=True) as reader,
        reader.open_nested("one.zip") as one,
        reader.open_nested("two.zip") as two,
    ):
        assert one.read("c.bin") == two.read("c.bin")
        kept = sum(s.kept_bytes for s in _sources())
        assert kept == reader._nest.account.seek_kept  # type: ignore[attr-defined]
        assert kept >= 2 * len(_INNER)


def test_a_stream_member_of_the_outer_reader_is_refused_while_streaming() -> None:
    outer = _zip({"inner.zip": _INNER})
    with (
        archivey.open_archive(io.BytesIO(outer), streaming=True) as reader,
        pytest.raises(ArchiveyUsageError, match="open_nested"),
    ):
        reader.open_nested("inner.zip")  # type: ignore[attr-defined]


# --- 2.8: cost -----------------------------------------------------------------------


def test_reverse_order_reads_decode_the_outer_member_once() -> None:
    inner = _zip({f"m{i}.bin": random.Random(i).randbytes(20_000) for i in range(30)})
    outer = _zip({"inner.zip": inner}, zipfile.ZIP_BZIP2)
    with (
        enable_measurement(),
        archivey.open_archive(io.BytesIO(outer)) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        names = [m.name for m in nested.members()]
        for name in reversed(names):
            nested.read(name)
        stats = io_stats(reader)
        assert stats is not None
        # The outer member decoded once, whatever order the inner reader went in.
        assert stats.bytes_decompressed == len(inner)


@pytest.mark.parametrize("mode", ["w:gz", "w:xz"])
def test_reverse_order_reads_decode_a_compressed_tar_once(mode: str) -> None:
    """A member of a compressed TAR is listed STORED, but a seek back in it decodes
    the TAR's stream again: it is kept, so reverse-order reads decode it once."""
    inner = _zip({f"m{i}.bin": random.Random(i).randbytes(20_000) for i in range(30)})
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        info = tarfile.TarInfo("inner.zip")
        info.size = len(inner)
        tf.addfile(info, io.BytesIO(inner))
    with (
        enable_measurement(),
        archivey.open_archive(io.BytesIO(buf.getvalue())) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        names = [m.name for m in nested.members()]
        for name in reversed(names):
            nested.read(name)
        stats = io_stats(reader)
        assert stats is not None
        # The TAR holds one header block, the member and its end blocks.
        assert stats.bytes_decompressed <= len(inner) + 20 * 512


def test_a_stored_member_keeps_nothing() -> None:
    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_STORED)
    with (
        archivey.open_archive(io.BytesIO(outer)) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        for member in reversed(nested.members()):
            nested.read(member)
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


def test_no_room_decodes_again_and_still_reads() -> None:
    """2.10's fallback: with nothing kept the inner reader still reads, by the
    member decoder's own seek back. (Opening the member again, for a decoder that
    cannot seek, is tested on the layer in ``test_seek_kept_ranges.py``.)"""
    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    with (
        archivey.open_archive(io.BytesIO(outer), config=_mode_config(0)) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        assert nested.read("c.bin") == _PAYLOAD[::-1]
        assert nested.read("a.bin") == _PAYLOAD
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


def test_a_member_that_declares_less_than_it_holds_still_reads() -> None:
    """2.10: an inner archive past a small allowance reads, decoding again past
    the kept part; a RAR the outer reader copies from a stream is still allowed."""
    inner = _zip({f"m{i}.bin": random.Random(i).randbytes(30_000) for i in range(5)})
    outer = _zip({"inner.zip": inner}, zipfile.ZIP_BZIP2)
    config = _mode_config(len(inner) // 3)
    with (
        archivey.open_archive(io.BytesIO(outer), config=config) as reader,
        reader.open_nested("inner.zip") as nested,
    ):
        for member in reversed(nested.members()):
            assert len(nested.read(member)) == 30_000


# --- 2.9: typing -----------------------------------------------------------------------


def test_the_overloads_give_the_reader_type() -> None:
    with archivey.open_archive(io.BytesIO(_zip({"inner.zip": _INNER}))) as reader:
        with reader.open_nested("inner.zip") as random_access:
            assert_type(random_access, ArchiveReader)
        with reader.open_nested("inner.zip", streaming=True) as forward:
            assert_type(forward, ForwardArchiveReader)


# --- 2.11: streaming -----------------------------------------------------------------


@pytest.mark.parametrize("method", [zipfile.ZIP_STORED, zipfile.ZIP_BZIP2])
def test_streaming_gives_the_same_members(method: int) -> None:
    outer = _zip({"inner.zip": _INNER, "inner.tar": _tar({"t": b"tee"})}, method)
    with archivey.open_archive(io.BytesIO(outer)) as reader:
        with reader.open_nested("inner.zip") as nested:
            expected = [(m.name, m.type) for m in nested.members()]
        with reader.open_nested("inner.zip", streaming=True) as forward:
            got = [(m.name, m.type) for m in forward]
        assert got == expected


def test_a_streamed_inner_tar_is_decoded_once() -> None:
    inner = _tar({f"t{i}": random.Random(i).randbytes(10_000) for i in range(10)})
    outer = _zip({"inner.tar": inner}, zipfile.ZIP_BZIP2)
    with (
        enable_measurement(),
        archivey.open_archive(io.BytesIO(outer)) as reader,
        reader.open_nested("inner.tar", streaming=True) as forward,
    ):
        for _, stream in forward.stream_members():
            if stream is not None:
                stream.read()
        stats = io_stats(reader)
        assert stats is not None
        assert stats.bytes_decompressed == len(inner)


# --- D6: password ----------------------------------------------------------------------


def test_the_outer_password_is_not_passed_on() -> None:
    inner = (
        Path(__file__).parent / "fixtures" / "zipcrypto" / "check_byte_collision.zip"
    ).read_bytes()
    with archivey.open_archive(io.BytesIO(inner), password="secret") as plain:
        member = next(m for m in plain.members() if m.is_file)
        expected = plain.read(member)
    outer = _zip({"inner.zip": inner})
    with archivey.open_archive(io.BytesIO(outer), password="secret") as reader:
        with (
            reader.open_nested("inner.zip") as nested,
            pytest.raises(archivey.EncryptionError),
        ):
            nested.read(member.name)
        with reader.open_nested("inner.zip", password="secret") as nested:
            assert nested.read(member.name) == expected


def test_a_stored_member_one_level_up_keeps_no_second_copy() -> None:
    """``middle.zip`` (deflated) holds ``inner.zip`` stored: the middle source keeps
    what it decodes, so a seek back in the stored member decodes nothing and its own
    stream keeps nothing, under ``open_nested`` and ``seekable_members=True`` alike."""
    inner = _zip({f"m{i}.bin": random.Random(i).randbytes(10_000) for i in range(30)})
    middle = _zip({"inner.zip": inner}, zipfile.ZIP_STORED)
    outer = _zip({"middle.zip": middle})
    with (
        archivey.open_archive(io.BytesIO(outer)) as reader,
        reader.open_nested("middle.zip") as mid,
        mid.open_nested("inner.zip") as nested,
    ):
        for member in reversed(nested.members()):
            nested.read(member)
        # One copy of the middle member, none of the stored one inside it.
        assert reader._nest.account.seek_kept == len(middle)  # type: ignore[attr-defined]
    with (
        archivey.open_archive(io.BytesIO(outer), seekable_members=True) as reader,
        reader.open("middle.zip") as stream,
        archivey.open_archive(stream, parent=reader, seekable_members=True) as mid,
        mid.open("inner.zip") as stream2,
        archivey.open_archive(stream2, parent=mid) as nested,
    ):
        for member in reversed(nested.members()):
            nested.read(member)
        assert reader._nest.account.seek_kept <= len(middle)  # type: ignore[attr-defined]


def test_a_call_after_the_outer_reader_closes_raises_for_a_buffered_member() -> None:
    """An inner archive small enough to sit whole in a read buffer (8 KiB before
    Python 3.15, 128 KiB from it): the call still raises once the outer closes."""
    outer = _zip({"inner.zip": _zip({"a.txt": b"a", "c.txt": b"c"})})
    reader = archivey.open_archive(io.BytesIO(outer))
    nested = reader.open_nested("inner.zip")
    assert nested.read("a.txt") == b"a"
    reader.close()
    try:
        with pytest.raises(ArchiveyUsageError, match="has been closed"):
            nested.read("c.txt")
    finally:
        nested.close()


def test_closing_the_first_reader_of_a_chain_refuses_the_third() -> None:
    """Every reader below a closed one in an ``open_nested`` chain has lost its
    source: a call on the third raises, though its bytes sit in a buffer."""
    inner = _zip({"a.txt": b"a", "c.txt": b"c"}, zipfile.ZIP_STORED)
    middle = _zip({"inner.zip": inner}, zipfile.ZIP_STORED)
    first = archivey.open_archive(io.BytesIO(_zip({"middle.zip": middle})))
    second = first.open_nested("middle.zip")
    third = second.open_nested("inner.zip")
    assert third.read("a.txt") == b"a"
    first.close()
    try:
        with pytest.raises(ArchiveyUsageError, match="has been closed"):
            third.read("c.txt")
    finally:
        third.close()
        second.close()


def test_closing_the_outer_reader_closes_the_inner_one() -> None:
    """Design D1: closing the outer reader closes every reader ``open_nested``
    returned from it, so its member stream and kept bytes go at once; closing the
    inner reader again is harmless."""
    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    reader = archivey.open_archive(io.BytesIO(outer))
    nested = reader.open_nested("inner.zip")
    assert nested.read("c.bin") == _PAYLOAD[::-1]
    assert reader._nest.account.seek_kept > 0  # type: ignore[attr-defined]
    (source,) = [s for s in _sources() if not s.closed]
    reader.close()
    assert source.closed
    assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
    with pytest.raises(ArchiveyUsageError, match="has been closed"):
        nested.members()
    nested.close()


def test_an_interrupted_inner_close_is_finished_by_the_next_outer_close() -> None:
    """An interrupt (``KeyboardInterrupt``) inside an inner reader's close, during
    the outer reader's close, leaves the inner reader recorded: the next outer
    ``close()`` finishes it, as a later close finishes any interrupted one."""
    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    reader = archivey.open_archive(io.BytesIO(outer))
    nested = reader.open_nested("inner.zip")
    assert nested.read("c.bin") == _PAYLOAD[::-1]
    real_close = nested.close
    interrupts = [KeyboardInterrupt()]

    def close_once_interrupted() -> None:
        if interrupts:
            raise interrupts.pop()
        real_close()

    nested.close = close_once_interrupted  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        reader.close()
    assert reader._nest.account.seek_kept > 0  # type: ignore[attr-defined]
    reader.close()
    assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
    with pytest.raises(ArchiveyUsageError, match="has been closed"):
        nested.members()


def test_a_close_during_open_nested_closes_the_new_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``close()`` on another thread may land after ``open_nested``'s admission and
    before the new reader is recorded: the call raises and the reader it built is
    closed, its kept bytes given back."""
    import archivey.core

    real = archivey.core.open_archive
    outer_box: list[archivey.ArchiveReader] = []

    def open_then_close(*args: object, **kwargs: object) -> object:
        inner = real(*args, **kwargs)  # type: ignore[arg-type]
        outer_box[0].close()
        return inner

    outer = _zip({"inner.zip": _INNER}, zipfile.ZIP_BZIP2)
    reader = archivey.open_archive(io.BytesIO(outer))
    outer_box.append(reader)
    monkeypatch.setattr(archivey.core, "open_archive", open_then_close)
    with pytest.raises(ArchiveyUsageError, match="has been closed"):
        reader.open_nested("inner.zip")
    assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]
    assert not _sources()
