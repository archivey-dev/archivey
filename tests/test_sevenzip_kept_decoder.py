"""A 7z reader keeps the decoder of the folder it last read, so an ``open()`` of a
member further on in the folder goes on from it instead of decoding the folder again."""

from __future__ import annotations

import io
import random
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from archivey import ArchiveyConfig, ArchiveyError, open_archive
from archivey.config import DecoderLimits, ListingLimits
from archivey.exceptions import CorruptionError
from archivey.internal.backends.sevenzip.reader import SevenZipReader
from tests.conftest import requires

pytestmark = requires("py7zr")

_COUNT = 12
_NAMES = tuple(f"m{i:02}.bin" for i in range(_COUNT))


def _data(name: str) -> bytes:
    # Seeded random bytes: stored size about the member's own, so damage at an offset
    # lands in a chosen member.
    return random.Random(name).randbytes(20_000)


def _archive(names: tuple[str, ...] = _NAMES, *, password: str | None = None) -> bytes:
    import py7zr

    out = io.BytesIO()
    with py7zr.SevenZipFile(out, "w", password=password) as z:
        for name in names:
            z.writestr(_data(name), name)
    return out.getvalue()


@pytest.fixture
def decodes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The folder index of each decode started from the folder's first byte."""
    started: list[int] = []
    real = SevenZipReader._open_folder_stream

    def spy(self, folder_index, member, **kwargs):
        started.append(folder_index)
        return real(self, folder_index, member, **kwargs)

    monkeypatch.setattr(SevenZipReader, "_open_folder_stream", spy)
    return started


def _kept(reader: object):
    return cast(SevenZipReader, reader)._kept_folder


def test_members_read_in_order_decode_the_folder_once(decodes: list[int]) -> None:
    with open_archive(io.BytesIO(_archive())) as reader:
        for name in _NAMES:
            assert reader.read(name) == _data(name)
        assert decodes == [0]
        # The last member ends the folder: nothing can read on from there.
        assert _kept(reader) is None


def test_a_skipped_or_half_read_member_does_not_restart_the_folder(
    decodes: list[int],
) -> None:
    with open_archive(io.BytesIO(_archive())) as reader:
        with reader.open(_NAMES[1]) as stream:
            assert stream.read(7) == _data(_NAMES[1])[:7]
        with reader.open(_NAMES[2]):
            pass
        assert reader.read(_NAMES[5]) == _data(_NAMES[5])
        assert decodes == [0]


def test_a_member_behind_the_decoder_starts_the_folder_over(
    decodes: list[int],
) -> None:
    with open_archive(io.BytesIO(_archive())) as reader:
        for name in (_NAMES[4], _NAMES[4], _NAMES[2], _NAMES[3]):
            assert reader.read(name) == _data(name)
        assert decodes == [0, 0, 0]


def test_every_order_reads_the_same_bytes() -> None:
    data = _archive()
    rng = random.Random(5)
    for _ in range(8):
        with open_archive(io.BytesIO(data)) as reader:
            for name in rng.choices(_NAMES, k=10):
                size = rng.choice((0, 1, 9_999, 20_000, -1))
                with reader.open(name) as stream:
                    expected = _data(name)
                    assert stream.read(size) == expected[: size if size >= 0 else None]


def test_no_two_folder_decoders_are_open_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept decoder is closed before another decode starts, a pass's too."""
    import archivey.internal.backends.sevenzip.reader as module

    live = 0
    most = 0
    real = module.open_folder_pipeline

    class Counted(io.BufferedReader):
        def close(self) -> None:
            nonlocal live
            if not self.closed:
                live -= 1
            super().close()

    def spy(*args, **kwargs):
        nonlocal live, most
        live += 1
        most = max(most, live)
        return Counted(real(*args, **kwargs))

    monkeypatch.setattr(module, "open_folder_pipeline", spy)
    with open_archive(io.BytesIO(_archive())) as reader:
        reader.read(_NAMES[3])
        assert live == 1  # kept
        reader.read(_NAMES[1])
        assert live == 1
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read(10)
        assert live == 0
        reader.read(_NAMES[0])
        assert live == 1
    assert live == 0
    assert most == 1


def test_a_decoder_that_raised_is_not_kept() -> None:
    """Each member at or after the damage raises, and one before it still reads: what
    a fresh decode for each gives."""
    data = bytearray(_archive())
    at = 32 + 20_000 * 5 + 10_000
    data[at : at + 64] = bytes(64)

    def outcomes(read: Callable[[object, str], bytes]) -> list[object]:
        got: list[object] = []
        with open_archive(io.BytesIO(bytes(data))) as reader:
            for name in (*_NAMES, _NAMES[0]):
                try:
                    got.append(read(reader, name))
                except ArchiveyError as exc:
                    got.append(type(exc))
        return got

    def fresh(reader, name: str) -> bytes:
        reader._close_kept_folder()
        return reader.read(name)

    kept = outcomes(lambda reader, name: reader.read(name))  # type: ignore[attr-defined]
    assert kept == outcomes(fresh)
    assert kept[0] == kept[-1] == _data(_NAMES[0])
    assert CorruptionError in kept


def test_a_read_that_raises_closes_its_decoder() -> None:
    with open_archive(io.BytesIO(_archive())) as reader:
        stream = reader.open(_NAMES[1])
        lent = cast(SevenZipReader, reader)
        real = type(lent)._keep_folder
        kept: list[object] = []
        lent._keep_folder = lambda folder: kept.append(real(lent, folder))  # type: ignore[method-assign]

        def interrupt(_n: int = -1) -> bytes:
            raise KeyboardInterrupt

        folder = _lent_folder(stream)
        inner = folder._inner
        folder._inner = _Reads(inner, interrupt)  # type: ignore[assignment]
        with pytest.raises(KeyboardInterrupt):
            stream.read()
        stream.close()
        assert kept == []
        assert inner.closed
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])


class _Reads(io.RawIOBase):
    def __init__(self, inner, read: Callable[[int], bytes]) -> None:
        self._inner = inner
        self.read = read  # type: ignore[method-assign]

    def close(self) -> None:
        self._inner.close()
        super().close()


def _lent_folder(stream: object):
    from archivey.internal.backends.sevenzip.reader import _LentFolder

    while not isinstance(stream, _LentFolder):
        stream = getattr(stream, "_stream", None) or stream._inner  # type: ignore[attr-defined]
    return stream


def test_an_encrypted_folder_is_kept_with_its_password(decodes: list[int]) -> None:
    data = _archive(password="pw")
    with open_archive(io.BytesIO(data), password="pw") as reader:
        for name in _NAMES:
            assert reader.read(name) == _data(name)
        assert decodes == [0]


def test_seekable_members_decode_as_before(decodes: list[int]) -> None:
    with open_archive(io.BytesIO(_archive()), seekable_members=True) as reader:
        for name in _NAMES[:3]:
            assert reader.read(name) == _data(name)
            assert _kept(reader) is None
        assert decodes == [0, 0, 0]


def test_a_cap_on_listing_work_does_not_count_member_reads() -> None:
    """The kept decoder draws what a member's own open drew: nothing of the listing's."""
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=30_000))
    with open_archive(io.BytesIO(_archive()), config=config) as reader:
        for name in _NAMES:
            assert reader.read(name) == _data(name)


def test_threads_never_share_the_kept_decoder() -> None:
    data = _archive()
    errors: list[BaseException] = []
    with open_archive(io.BytesIO(data), concurrent_operations=True) as reader:

        def work(seed: int) -> None:
            rng = random.Random(seed)
            try:
                for name in sorted(rng.choices(_NAMES, k=15)):
                    assert reader.read(name) == _data(name)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == []
    assert _kept(reader) is None


def test_a_reader_closed_first_closes_the_kept_decoder(tmp_path: Path) -> None:
    path = tmp_path / "a.7z"
    path.write_bytes(_archive())
    reader = open_archive(
        path, config=ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    )
    reader.read(_NAMES[0])
    kept = _kept(reader)
    assert kept is not None
    reader.close()
    assert kept.stream.closed
    assert _kept(reader) is None
