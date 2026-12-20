"""Seekable member streams keep what they decode (``SpoolLimits.max_seek_bytes``).

Design: ``openspec/changes/archive/2026-12-20-public-open-nested/design.md`` D2
(maintainer rulings 12-14, Q1 "copy as you go" and Q1b "fold into
``seekable_members=True``"). A stream from ``reader.open()`` keeps nothing until its
first seek back over bytes it has decoded; from then on it keeps every range it decodes,
and a seek into kept bytes decodes nothing.
"""

from __future__ import annotations

import io
import random
import zipfile
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.config import ArchiveyConfig, DiagnosticPolicy, SpoolLimits
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import DiagnosticRaisedError
from archivey.internal.measurement import enable_measurement, io_stats
from archivey.internal.streams.kept_ranges import KeptRangesStream
from tests.conftest import requires_binary

_PAYLOAD = random.Random(7).randbytes(300_000)


def _zip(tmp_path: Path, method: int = zipfile.ZIP_BZIP2) -> Path:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", method) as zf:
        zf.writestr("m.bin", _PAYLOAD)
        zf.writestr("n.bin", _PAYLOAD[::-1])
    return path


def _config(max_seek_bytes: int | None) -> ArchiveyConfig:
    return ArchiveyConfig(spool_limits=SpoolLimits(max_seek_bytes=max_seek_bytes))


def _kept(stream: object) -> KeptRangesStream | None:
    inner = stream._inner  # type: ignore[attr-defined]
    return inner if isinstance(inner, KeptRangesStream) else None


def _decoded(reader: object) -> int:
    stats = io_stats(reader)  # type: ignore[arg-type]
    assert stats is not None
    return stats.bytes_decompressed


def test_a_forward_read_keeps_nothing(tmp_path: Path) -> None:
    """The fsspec filesystem opens every archive with seekable_members=True: a
    forward ``cat`` of a compressed member must write nothing."""
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read(1000) == _PAYLOAD[:1000]
        assert stream.seek(5000) == 5000  # forward: no seek back
        assert stream.read() == _PAYLOAD[5000:]
        kept = _kept(stream)
        assert kept is not None
        assert not kept.keeping
        assert kept.kept_bytes == 0


def test_the_first_seek_back_starts_keeping_and_a_second_visit_decodes_nothing(
    tmp_path: Path,
) -> None:
    with (
        enable_measurement(),
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read(100_000) == _PAYLOAD[:100_000]
        before = _decoded(reader)
        # The first seek back decodes again, and keeps from now on.
        stream.seek(10)
        assert stream.read(50_000) == _PAYLOAD[10:50_010]
        kept = _kept(stream)
        assert kept is not None
        assert kept.keeping
        assert kept.kept_bytes >= 50_000
        once = _decoded(reader)
        assert once > before
        # A second visit to the same range reads the kept bytes.
        stream.seek(20)
        assert stream.read(40_000) == _PAYLOAD[20:40_020]
        assert _decoded(reader) == once


def test_reverse_order_reads_decode_each_byte_once(tmp_path: Path) -> None:
    """The cost trap of the design: reads from the end to the start of a bzip2
    member decode it once, counted at the decoder, not by wall time."""
    step = 10_000
    with (
        enable_measurement(),
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.seek(0)
        assert stream.read(1) == _PAYLOAD[:1]
        stream.seek(0)  # starts keeping
        for start in range(len(_PAYLOAD) - step, -1, -step):
            stream.seek(start)
            assert stream.read(step) == _PAYLOAD[start : start + step]
        # One byte decoded before keeping began, then the member once.
        assert _decoded(reader) <= len(_PAYLOAD) + 1


def test_a_stored_member_keeps_nothing(tmp_path: Path) -> None:
    """A member stored as-is is a slice of the archive: its seeks cost no decoding."""
    with (
        open_archive(_zip(tmp_path, zipfile.ZIP_STORED), seekable_members=True) as r,
        r.open("m.bin") as stream,
    ):
        stream.read(1000)
        stream.seek(0)
        assert stream.read() == _PAYLOAD
        assert _kept(stream) is None


def test_max_seek_bytes_0_keeps_nothing(tmp_path: Path) -> None:
    with (
        enable_measurement(),
        open_archive(_zip(tmp_path), seekable_members=True, config=_config(0)) as r,
        r.open("m.bin") as stream,
    ):
        assert _kept(stream) is None
        stream.read(100_000)
        stream.seek(0)
        stream.read(100_000)
        stream.seek(0)
        assert stream.read(100_000) == _PAYLOAD[:100_000]
        # Each visit decoded again: today's behaviour.
        assert _decoded(r) >= 300_000


@requires_binary("unrar")
def test_max_seek_bytes_0_still_allows_a_rar_source_copy() -> None:
    """The two allowances are separate: turning keeping off refuses no copy of a RAR
    opened from a stream, which ``unrar`` reads from a temporary file."""
    data = (
        Path(__file__).parent / "fixtures" / "rar" / "basic_solid__.rar"
    ).read_bytes()
    with open_archive(
        io.BytesIO(data), seekable_members=True, config=_config(0)
    ) as reader:
        files = [m for m in reader.members() if m.is_file]
        assert files
        for member in files:
            reader.read(member)
        assert reader._resource_usage().spool_bytes > 0  # type: ignore[attr-defined]


def test_a_full_allowance_stops_keeping_and_never_raises(tmp_path: Path) -> None:
    with (
        enable_measurement(),
        open_archive(
            _zip(tmp_path), seekable_members=True, config=_config(20_000)
        ) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.read(1)
        stream.seek(0)
        assert stream.read() == _PAYLOAD
        kept = _kept(stream)
        assert kept is not None
        assert kept.kept_bytes == 20_000
        assert kept.room_short
        # Inside the kept part: nothing decoded.
        once = _decoded(reader)
        stream.seek(100)
        assert stream.read(1000) == _PAYLOAD[100:1100]
        assert _decoded(reader) == once
        # Past it: decoded again, and still no error.
        stream.seek(50_000)
        assert stream.read(1000) == _PAYLOAD[50_000:51_000]


def test_the_allowance_is_given_back_on_close(tmp_path: Path) -> None:
    with open_archive(
        _zip(tmp_path), seekable_members=True, config=_config(400_000)
    ) as reader:
        for _ in range(3):
            with reader.open("m.bin") as stream:
                stream.read(1)
                stream.seek(0)
                assert stream.read() == _PAYLOAD
                kept = _kept(stream)
                assert kept is not None
                # Room for each in turn: the one before gave its bytes back.
                assert kept.kept_bytes == len(_PAYLOAD)
                assert not kept.room_short
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


def test_one_allowance_covers_a_nest(tmp_path: Path) -> None:
    """A reader opened with parent= draws from the outermost reader's allowance, and
    its own config can lower the cap, not raise it."""
    inner_zip = io.BytesIO()
    with zipfile.ZipFile(inner_zip, "w", zipfile.ZIP_BZIP2) as zf:
        zf.writestr("x.bin", _PAYLOAD)
    outer_path = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer_path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("inner.zip", inner_zip.getvalue())
    with (
        open_archive(outer_path, seekable_members=True, config=_config(100_000)) as o,
        o.open("inner.zip") as member,
        open_archive(
            member, parent=o, seekable_members=True, config=_config(None)
        ) as inner,
        inner.open("x.bin") as stream,
    ):
        stream.read(1)
        stream.seek(0)
        assert stream.read() == _PAYLOAD
        kept = _kept(stream)
        assert kept is not None
        assert kept.kept_bytes == 100_000
        assert o._nest.account.seek_kept == 100_000  # type: ignore[attr-defined]


def _big_zip(tmp_path: Path) -> Path:
    """A member long enough for a seek back to its start to be reported (over
    ``REWIND_REDECODE_WARN_BYTES``)."""
    path = tmp_path / "big.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as zf:
        zf.writestr("m.bin", _PAYLOAD * 5)
    return path


def test_a_seek_back_into_kept_bytes_reports_no_rewind(tmp_path: Path) -> None:
    with (
        open_archive(_big_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.read(1_400_000)
        stream.seek(0)  # decodes again: reported, as before
        stream.read(1_400_000)
        stream.seek(0)  # kept: nothing to decode
        stream.read(1_400_000)
        counts = reader.diagnostics.counts
        assert counts.get(DiagnosticCode.STREAM_REWIND_REDECOMPRESSES, 0) == 1


def test_the_rewind_report_names_the_allowance_when_room_ran_out(
    tmp_path: Path,
) -> None:
    """A seek back that decodes again because the allowance had no room says so. The
    report is recorded once per stream; a policy that raises sees every one."""
    config = ArchiveyConfig(
        spool_limits=SpoolLimits(max_seek_bytes=1000),
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.STREAM_REWIND_REDECOMPRESSES}
        ),
    )
    with (
        open_archive(_big_zip(tmp_path), seekable_members=True, config=config) as r,
        r.open("m.bin") as stream,
    ):
        stream.read(1_400_000)
        # Not kept yet: decodes again, with no word of the allowance.
        with pytest.raises(DiagnosticRaisedError) as first:
            stream.seek(0)
        assert "max_seek_bytes" not in str(first.value)
        stream.read(1_400_000)
        with pytest.raises(DiagnosticRaisedError, match="max_seek_bytes"):
            stream.seek(0)


def test_a_read_error_keeps_the_bytes_before_it(tmp_path: Path) -> None:
    """A sized read that meets damage returns the bytes before it, and the next read
    raises; kept bytes before the damage still read after a seek back."""
    path = tmp_path / "bad.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("m.bin", _PAYLOAD)
    data = bytearray(path.read_bytes())
    # Damage the deflate stream well inside the member.
    start = data.index(b"m.bin") + len(b"m.bin")
    for i in range(start + len(data) // 2, start + len(data) // 2 + 64):
        data[i] ^= 0xFF
    path.write_bytes(data)
    from archivey.exceptions import ArchiveyError

    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.read(1000)
        stream.seek(0)  # keeping
        got = b""
        with pytest.raises(ArchiveyError):
            while chunk := stream.read(4096):
                got += chunk
        assert got
        # The bytes handed out before the error read the same after a seek back.
        stream.seek(0)
        assert stream.read(len(got)) == got


def test_a_seek_to_the_end_keeps_what_it_decodes(tmp_path: Path) -> None:
    """While keeping, a seek to the end of a member whose size the decoder cannot
    give cheaply reads to the end, keeping the bytes on the way."""
    with (
        enable_measurement(),
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.read(1)
        stream.seek(0)  # keeping
        # Byte 0 was decoded before keeping began: this read decodes it again.
        assert stream.read(1) == _PAYLOAD[:1]
        assert stream.seek(-10, io.SEEK_END) == len(_PAYLOAD) - 10
        assert stream.read() == _PAYLOAD[-10:]
        once = _decoded(reader)
        stream.seek(0)
        assert stream.read() == _PAYLOAD
        assert _decoded(reader) == once


@pytest.mark.parametrize("whence", [io.SEEK_CUR, io.SEEK_END])
def test_a_relative_seek_before_the_start_stops_at_it(
    tmp_path: Path, whence: int
) -> None:
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.read(10)
        stream.seek(0)  # keeping
        stream.read(10)
        assert stream.seek(-(len(_PAYLOAD) + 100), whence) == 0
        assert stream.read(10) == _PAYLOAD[:10]


def test_an_encrypted_member_keeps_what_it_decrypts() -> None:
    """An encrypted member needs decoding even when stored: its seeks back decrypt
    again, so it keeps too."""
    path = Path(__file__).parent / "fixtures" / "zipcrypto" / "check_byte_collision.zip"
    with open_archive(path, seekable_members=True, password="secret") as reader:
        for name in ("stored.txt", "deflated.txt"):
            with reader.open(name) as stream:
                data = stream.read()
                stream.seek(0)
                assert stream.read() == data
                kept = _kept(stream)
                assert kept is not None
                assert kept.keeping


# --- Which members keep ----------------------------------------------------------------


def _seven_zip(tmp_path: Path, method: str) -> Path:
    py7zr = pytest.importorskip("py7zr")
    path = tmp_path / "a.7z"
    filters = [{"id": getattr(py7zr, method)}]
    with py7zr.SevenZipFile(path, "w", filters=filters) as out:
        out.writestr(_PAYLOAD, "m.bin")
    return path


def _tar_gz(tmp_path: Path) -> Path:
    import tarfile

    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo("m.bin")
        info.size = len(_PAYLOAD)
        tf.addfile(info, io.BytesIO(_PAYLOAD))
    return path


@pytest.mark.parametrize(
    ("build", "keeps"),
    [
        pytest.param(lambda p: _zip(p, zipfile.ZIP_DEFLATED), True, id="zip-deflate"),
        pytest.param(lambda p: _zip(p, zipfile.ZIP_STORED), False, id="zip-stored"),
        pytest.param(lambda p: _seven_zip(p, "FILTER_LZMA"), True, id="7z-lzma"),
        pytest.param(lambda p: _seven_zip(p, "FILTER_LZMA2"), True, id="7z-lzma2"),
        pytest.param(lambda p: _seven_zip(p, "FILTER_COPY"), False, id="7z-copy"),
        # Listed STORED, but a slice of the decoded archive stream: a seek back
        # decodes that stream again.
        pytest.param(_tar_gz, True, id="tar.gz"),
    ],
)
def test_which_members_keep(tmp_path: Path, build: object, keeps: bool) -> None:
    path = build(tmp_path)  # type: ignore[operator]
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read(1000) == _PAYLOAD[:1000]
        stream.seek(10)
        assert stream.read(10) == _PAYLOAD[10:20]
        kept = _kept(stream)
        assert (kept is not None and kept.kept_bytes > 0) is keeps


# --- Seeks the decoder answers without decoding ----------------------------------------


class _NoSize(io.BytesIO):
    """A decoder that never reports its size, as unrar's and the plugin adapters'
    do: it clamps a seek before the start to 0 and goes past the end where asked."""

    def try_get_size(self) -> int | None:
        return None

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if whence == io.SEEK_END:
            return super().seek(max(len(self.getbuffer()) + offset, 0))
        return super().seek(offset, whence)


def _over(data: bytes) -> KeptRangesStream:
    return KeptRangesStream(
        _NoSize(data),
        reserve=lambda n: n,
        release=lambda n: None,
        keep_from_start=False,
    )


def test_a_seek_past_the_end_leaves_the_size_alone() -> None:
    data = _PAYLOAD[:5000]
    stream = _over(data)
    stream.read(10)
    assert stream.seek(5300) == 5300
    assert stream.read() == b""
    stream.seek(0)  # starts keeping
    assert stream.seek(0, io.SEEK_END) == len(data)
    stream.seek(-10, io.SEEK_END)
    assert stream.read() == data[-10:]


def test_an_over_long_seek_from_the_end_leaves_the_size_alone() -> None:
    data = _PAYLOAD[:5000]
    stream = _over(data)
    assert stream.seek(-9000, io.SEEK_END) == 0
    stream.read(10)
    stream.seek(0)
    assert stream.seek(0, io.SEEK_END) == len(data)
    stream.seek(-10, io.SEEK_END)
    assert stream.read() == data[-10:]


def test_the_first_seek_back_after_a_forward_seek_starts_keeping() -> None:
    # The public handle moves the decoder only when it reads; this layer's own
    # forward seek has the decoder pass over those bytes.
    stream = _over(_PAYLOAD)
    stream.seek(200_000)
    stream.seek(100)
    assert stream.keeping
    assert stream.read(10) == _PAYLOAD[100:110]


def test_a_failed_temporary_file_stops_keeping_and_gives_the_charge_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    from archivey.internal.streams import kept_ranges

    monkeypatch.setattr(kept_ranges, "_MEMORY_FIRST", 100)

    def refuse(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("no temporary directory")

    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)
    with open_archive(_zip(tmp_path), seekable_members=True) as reader:
        with reader.open("m.bin") as stream:
            stream.read(1000)
            stream.seek(0)
            assert stream.read(150) == _PAYLOAD[:150]
            monkeypatch.undo()
            monkeypatch.setattr(kept_ranges, "_MEMORY_FIRST", 100)
            stream.seek(0)
            assert stream.read(5000) == _PAYLOAD[:5000]
            stream.seek(-10, io.SEEK_END)
            assert stream.read() == _PAYLOAD[-10:]
            kept = _kept(stream)
            assert kept is not None
            assert kept.kept_bytes == reader._nest.account.seek_kept  # type: ignore[attr-defined]
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


def test_an_interrupt_while_storing_gives_the_charge_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    from archivey.internal.streams import kept_ranges

    monkeypatch.setattr(kept_ranges, "_MEMORY_FIRST", 100)

    def interrupt(*args: object, **kwargs: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr(tempfile, "TemporaryFile", interrupt)
    with open_archive(_zip(tmp_path), seekable_members=True) as reader:
        with reader.open("m.bin") as stream:
            stream.read(1000)
            stream.seek(0)
            with pytest.raises(KeyboardInterrupt):
                stream.read(150)
            stream.seek(0)
            assert stream.read(5000) == _PAYLOAD[:5000]
            kept = _kept(stream)
            assert kept is not None
            assert kept.kept_bytes == reader._nest.account.seek_kept  # type: ignore[attr-defined]
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


# --- The decoder goes no further back than its own seek would --------------------------


def _xz_streams(tmp_path: Path, parts: list[bytes]) -> Path:
    import lzma

    path = tmp_path / "a.xz"
    path.write_bytes(b"".join(lzma.compress(part) for part in parts))
    return path


def test_a_seek_ahead_in_an_indexed_member_starts_at_its_block(tmp_path: Path) -> None:
    # Twelve xz streams: the decoder's own seek reads the index and jumps to the
    # stream that holds the target. Keeping must not decode the eleven before it.
    parts = [random.Random(i).randbytes(64 * 1024) for i in range(12)]
    target = 11 * 64 * 1024 + 5
    with (
        open_archive(_xz_streams(tmp_path, parts), seekable_members=True) as reader,
        reader.open(reader.members()[0]) as stream,
    ):
        stream.read(10)
        stream.seek(0)  # starts keeping
        stream.seek(target)
        assert stream.read(10) == parts[11][5:15]
        kept = _kept(stream)
        assert kept is not None
        assert kept.keeping
        assert kept.kept_bytes < 2 * 64 * 1024


def test_a_seek_past_a_damaged_stream_does_not_decode_it(tmp_path: Path) -> None:
    import lzma

    first = random.Random(1).randbytes(100_000)
    second = random.Random(2).randbytes(100_000)
    damaged = bytearray(lzma.compress(first))
    damaged[len(damaged) // 2] ^= 0xFF
    path = tmp_path / "a.xz"
    path.write_bytes(bytes(damaged) + lzma.compress(second))
    with (
        open_archive(path, seekable_members=True) as reader,
        reader.open(reader.members()[0]) as stream,
    ):
        stream.seek(len(first) + 90_000)
        stream.seek(len(first) + 10)  # a seek back: keeping starts
        assert stream.read(10) == second[10:20]


def test_verify_does_not_start_the_keeping(tmp_path: Path) -> None:
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        stream.verify()
        assert stream.tell() == 0
        assert stream.read() == _PAYLOAD
        kept = _kept(stream)
        assert kept is not None
        assert not kept.keeping
        assert kept.kept_bytes == 0


def test_a_short_write_to_the_temporary_file_stops_keeping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A full disk shows as a write of nothing on an unbuffered file: it must fail
    # the cache write there, not a later flush or the stream's close. A partial
    # write is not a failure: the store writes on.
    import tempfile

    from archivey.internal.streams import kept_ranges

    real = tempfile.TemporaryFile

    class _Full(io.RawIOBase):
        def __init__(self) -> None:
            self._file = real(buffering=0)
            self._writes = 0

        def writable(self) -> bool:
            return True

        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            return self._file.seek(offset, whence)

        def write(self, data: object) -> int:
            self._writes += 1
            if self._writes > 1:
                return 0
            return self._file.write(bytes(data)[:1])  # type: ignore[call-overload]

        def read(self, size: int = -1) -> bytes:
            return self._file.read(size)

        def close(self) -> None:
            self._file.close()
            super().close()

    def full(*args: object, **kwargs: object) -> io.RawIOBase:
        return _Full()

    monkeypatch.setattr(kept_ranges, "_MEMORY_FIRST", 100)
    monkeypatch.setattr(tempfile, "TemporaryFile", full)
    with open_archive(_zip(tmp_path), seekable_members=True) as reader:
        with reader.open("m.bin") as stream:
            stream.read(1000)
            stream.seek(0)
            assert stream.read(5000) == _PAYLOAD[:5000]
            stream.seek(10)
            assert stream.read(5000) == _PAYLOAD[10:5010]
            kept = _kept(stream)
            assert kept is not None
            assert kept.kept_bytes == reader._nest.account.seek_kept  # type: ignore[attr-defined]
        assert reader._nest.account.seek_kept == 0  # type: ignore[attr-defined]


def test_a_seek_back_from_the_end_starts_keeping(tmp_path: Path) -> None:
    with (
        enable_measurement(),
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read() == _PAYLOAD
        stream.seek(-10, io.SEEK_END)
        assert stream.read() == _PAYLOAD[-10:]
        kept = _kept(stream)
        assert kept is not None
        assert kept.keeping
        before = _decoded(reader)
        stream.seek(-10, io.SEEK_END)
        assert stream.read() == _PAYLOAD[-10:]
        assert _decoded(reader) == before


def test_a_raw_store_that_moves_few_bytes_per_call_still_serves_kept_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raw file reads and writes at most about 2 GiB per call on Linux: a call
    that moves fewer bytes than asked is not a short file or a full disk."""
    import tempfile

    from archivey.internal.streams import kept_ranges

    real = tempfile.TemporaryFile

    class _Small(io.RawIOBase):
        def __init__(self) -> None:
            self._file = real(buffering=0)

        def writable(self) -> bool:
            return True

        def readable(self) -> bool:
            return True

        def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
            return self._file.seek(offset, whence)

        def write(self, data: object) -> int:
            return self._file.write(bytes(data)[:4096])  # type: ignore[call-overload]

        def read(self, size: int = -1) -> bytes:
            return self._file.read(min(size, 4096) if size >= 0 else 4096)

        def close(self) -> None:
            self._file.close()
            super().close()

    def small(*args: object, **kwargs: object) -> io.RawIOBase:
        return _Small()

    monkeypatch.setattr(kept_ranges, "_MEMORY_FIRST", 100)
    monkeypatch.setattr(tempfile, "TemporaryFile", small)
    with (
        open_archive(_zip(tmp_path), seekable_members=True) as reader,
        reader.open("m.bin") as stream,
    ):
        assert stream.read(20_000) == _PAYLOAD[:20_000]
        stream.seek(0)
        assert stream.read(20_000) == _PAYLOAD[:20_000]
        stream.seek(0)
        assert stream.read(20_000) == _PAYLOAD[:20_000]
        kept = _kept(stream)
        assert kept is not None
        assert kept.kept_bytes == 20_000


def test_a_seek_back_from_the_end_reports_the_decoders_restart(
    tmp_path: Path,
) -> None:
    """A seek from the end lets the decoder go back itself, then starts keeping:
    the rewind report still names the decoder's restart, as with keeping off."""
    path = tmp_path / "lzma.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_LZMA) as zf:
        zf.writestr("m.bin", _PAYLOAD * 10)
    for config in (_config(0), None):
        with (
            open_archive(path, seekable_members=True, config=config) as reader,
            reader.open("m.bin") as stream,
        ):
            stream.read()
            stream.seek(-10, io.SEEK_END)
            assert stream.read() == _PAYLOAD[-10:]
            counts = reader.diagnostics.counts
            assert counts.get(DiagnosticCode.STREAM_REWIND_REDECOMPRESSES, 0) == 1
            stream.seek(-10, io.SEEK_END)
            assert stream.read() == _PAYLOAD[-10:]
            counts = reader.diagnostics.counts
            assert counts.get(DiagnosticCode.STREAM_REWIND_REDECOMPRESSES, 0) == 1


class _Allowance:
    """A nest's seek allowance, alone: ``max`` bytes, counted out and back."""

    def __init__(self, max_bytes: int) -> None:
        self.max = max_bytes
        self.kept = 0

    def reserve_seek_bytes(self, want: int) -> int:
        granted = min(want, self.max - self.kept)
        self.kept += granted
        return granted

    def release_seek_bytes(self, n: int) -> None:
        self.kept -= n


class _ForwardOnly(io.RawIOBase):
    """A member decoder built for forward reads: no seek. With ``claims_seek`` it
    says it seeks, and its seek raises, as a decoder that turns out not to."""

    def __init__(self, data: bytes, log: list[str], *, claims_seek: bool) -> None:
        self._data = data
        self._at = 0
        self._log = log
        self._claims_seek = claims_seek

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return self._claims_seek

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR and offset == 0:
            return self._at
        raise io.UnsupportedOperation("seek")

    def tell(self) -> int:
        return self._at

    def readinto(self, buffer: object) -> int:
        # Released on return: ``RawIOBase.read`` resizes the buffer after this, which
        # PyPy refuses while a view the collector has not freed yet still exports it.
        with memoryview(buffer) as view:  # type: ignore[arg-type]
            chunk = self._data[self._at : self._at + len(view)]
            view[: len(chunk)] = chunk
        self._at += len(chunk)
        return len(chunk)

    def close(self) -> None:
        if not self.closed:
            self._log.append("close")
        super().close()


@pytest.mark.parametrize("claims_seek", [False, True], ids=["no-seek", "seek-raises"])
@pytest.mark.parametrize("allowance", [0, 50_000, 1 << 30])
def test_a_member_stream_that_cannot_seek_is_opened_again(
    claims_seek: bool, allowance: int
) -> None:
    """``open_nested``'s layer over a decoder that cannot seek back: a range not
    kept is reached by opening the member again, after the old stream closes (the
    reader may allow one member stream at a time). Fails with the
    ``except io.UnsupportedOperation`` in ``_position_inner`` removed (seek-raises),
    or with the ``self._inner.close()`` in ``_start_again`` removed (the order)."""
    log: list[str] = []

    def reopen() -> io.RawIOBase:
        log.append("open")
        return _ForwardOnly(_PAYLOAD, log, claims_seek=claims_seek)

    nest = _Allowance(allowance)
    stream = KeptRangesStream.for_nested(
        reopen(),
        nest,  # type: ignore[arg-type]
        reopen,
        lambda: True,
    )
    rng = random.Random(5)
    for _ in range(30):
        at = rng.randrange(len(_PAYLOAD))
        size = rng.randrange(1, 20_000)
        stream.seek(at)
        assert stream.read(size) == _PAYLOAD[at : at + size]
    stream.seek(-10, io.SEEK_END)
    assert stream.read() == _PAYLOAD[-10:]
    opens = log.count("open")
    if allowance >= len(_PAYLOAD):
        assert opens == 1  # everything is kept after one pass
    else:
        assert opens > 1
    # Every reopen comes after the stream it replaces has closed.
    assert log[: 2 * (opens - 1)] == ["open", "close"] * (opens - 1)
    stream.close()
    assert nest.kept == 0
