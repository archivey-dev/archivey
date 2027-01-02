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

from archivey import (
    ArchiveyConfig,
    ArchiveyError,
    DiagnosticCode,
    DiagnosticPolicy,
    open_archive,
)
from archivey.config import DecoderLimits, ListingLimits
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticRaisedError,
)
from archivey.internal.backends.sevenzip.reader import SevenZipReader
from archivey.internal.diagnostic_contexts import SolidReopenContext
from archivey.internal.solid_opens import SolidRun, _SolidDecoded
from archivey.internal.streams.streamtools.solid import _MemberSlice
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

        def interrupt(_n: int = -1) -> bytes:
            raise KeyboardInterrupt

        folder = _solid_reader(stream)
        inner = folder._block
        folder._block = _Reads(inner, interrupt)  # type: ignore[assignment]
        with pytest.raises(KeyboardInterrupt):
            stream.read()
        stream.close()
        assert lent._kept_folder is None
        assert inner.closed
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])


def test_a_read_after_an_interrupt_lost_bytes_is_refused() -> None:
    """Reading on would give bytes from further on in the folder, and then blame the
    archive for a CRC that does not match."""
    with open_archive(io.BytesIO(_archive())) as reader:
        stream = reader.open(_NAMES[1])
        assert stream.read(10) == _data(_NAMES[1])[:10]
        folder = _solid_reader(stream)
        inner = folder._block

        interrupts = [KeyboardInterrupt()]

        def read(n: int = -1) -> bytes:
            data = inner.read(n)
            if interrupts:
                raise interrupts.pop()
            return data

        folder._block = _Reads(inner, read)  # type: ignore[assignment]
        with pytest.raises(KeyboardInterrupt):
            stream.read(100)
        with pytest.raises(ArchiveyUsageError, match="interrupt"):
            stream.read()
        stream.close()
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])


def test_an_interrupt_after_the_bytes_were_counted_does_not_stop_the_next_open() -> (
    None
):
    """The decoder stands where it says, but refuses every later read: kept, it would
    make the open of another member fail."""
    with open_archive(io.BytesIO(_archive())) as reader:
        stream = reader.open(_NAMES[1])
        folder = _solid_reader(stream)
        consume = folder._consume

        def interrupted(n: int) -> bytes:
            consume(n)
            raise KeyboardInterrupt

        folder._consume = interrupted  # type: ignore[method-assign]
        with pytest.raises(KeyboardInterrupt):
            stream.read(100)
        stream.close()
        assert folder._block.closed
        assert _kept(reader) is None
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])


class _Reads(io.RawIOBase):
    def __init__(self, inner, read: Callable[[int], bytes]) -> None:
        self._inner = inner
        self.read = read  # type: ignore[method-assign]

    def close(self) -> None:
        self._inner.close()
        super().close()


def _solid_reader(stream: object):
    """The folder's reader that a member's stream reads from."""
    while not isinstance(stream, _MemberSlice):
        stream = getattr(stream, "_stream", None) or stream._inner  # type: ignore[attr-defined]
    return stream._reader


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
    assert kept[1]._block.closed
    assert _kept(reader) is None


_RAISES = ArchiveyConfig(
    diagnostic_policy=DiagnosticPolicy(
        raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES}
    )
)


@pytest.mark.parametrize("read", [None, 0, 7, 19_999, 20_000])
def test_a_member_left_early_is_not_reported_as_decoded(read: int | None) -> None:
    """The next open goes on from where the decoder stopped, so nothing is decoded
    again, and a policy that raises on that lets it through."""
    with open_archive(io.BytesIO(_archive()), config=_RAISES) as reader:
        with reader.open(_NAMES[1]) as stream:
            if read is not None:
                stream.read(read)
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])
        assert reader.diagnostics.counts == {}


def test_a_stream_still_open_counts_to_its_members_end() -> None:
    """It may read that far. Once it closes, only what it read counts."""
    size = len(_data(_NAMES[1]))
    with open_archive(
        io.BytesIO(_archive()), config=_RAISES, concurrent_operations=True
    ) as reader:
        with reader.open(_NAMES[1]), pytest.raises(DiagnosticRaisedError) as raised:
            reader.read(_NAMES[2])
        context = raised.value.diagnostic.context
        assert cast(SolidReopenContext, context).bytes_again == 2 * size
        assert reader.read(_NAMES[2]) == _data(_NAMES[2])


@pytest.mark.parametrize("lent", [True, False], ids=["given-back", "taken"])
def test_an_open_starts_where_it_was_judged_to(
    lent: bool, decodes: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another thread can give a decoder back, or take it, between the report and the
    open. A reported restart is then a real one; a restart may go unreported."""
    real = SevenZipReader._take_folder
    between: list[Callable[[], object]] = []

    def take(self, folder_index, member):
        while between:
            between.pop()()
        return real(self, folder_index, member)

    monkeypatch.setattr(SevenZipReader, "_take_folder", take)
    with open_archive(io.BytesIO(_archive()), concurrent_operations=True) as reader:
        first = reader.open(_NAMES[0])
        assert first.read() == _data(_NAMES[0])
        if lent:
            between.append(first.close)
        else:
            first.close()
            between.append(cast(SevenZipReader, reader)._close_kept_folder)
        assert reader.read(_NAMES[1]) == _data(_NAMES[1])
        assert decodes == [0, 0]
        reported = DiagnosticCode.SOLID_OPEN_REDECOMPRESSES in reader.diagnostics.counts
        assert reported == lent


def test_a_member_read_between_two_skipped_ones_is_not_counted_as_skipped() -> None:
    size = len(_data(_NAMES[0]))
    with open_archive(io.BytesIO(_archive())) as reader:
        for index in (0, 2, 3, 5):  # skips 1 and 4
            reader.read(_NAMES[index])
        assert reader.diagnostics.counts == {}
        reader.read(_NAMES[3])
        (diagnostic,) = reader.diagnostics.retained
        context = cast(SolidReopenContext, diagnostic.context)
        assert context.bytes_again == 3 * size


@pytest.mark.parametrize("seed", range(100))
def test_skipped_ranges_match_a_byte_map(seed: int) -> None:
    """With opens in flight too, and ranges that touch, overlap and nest."""
    rng = random.Random(seed)
    length = 60

    def run() -> SolidRun:
        start, offset, end = sorted(rng.randrange(length) for _ in range(3))
        return SolidRun("k", offset, end - offset, start)

    record = _SolidDecoded()
    skipped = bytearray(length)
    decoded = bytearray(length)
    for _ in range(12):
        others = [run() for _ in range(rng.randrange(3))]
        claims = [
            (claim.offset, claim.offset + claim.size)
            for claim in (run() for _ in range(rng.randrange(2)))
        ]
        asked = run()
        seen = bytearray(skipped)
        reached = bytearray(decoded)
        for other in others:
            seen[other.start : other.offset] = b"\1" * (other.offset - other.start)
            claims.append((other.start, other.offset + other.size))
        for low, high in claims:
            reached[low:high] = b"\1" * (high - low)
        own = seen.count(1, asked.offset, asked.offset + asked.size)
        prefix = reached.count(1, asked.start, asked.offset)
        assert record.bytes_again(asked, others, claims) == own + prefix
        done = run()
        record.add(done)
        skipped[done.start : done.offset] = b"\1" * (done.offset - done.start)
        stop = done.offset + done.size
        decoded[done.start : stop] = b"\1" * (stop - done.start)


def test_a_folder_of_one_member_keeps_no_decoder() -> None:
    with open_archive(io.BytesIO(_archive(_NAMES[:1]))) as reader:
        for wanted in (0, 5, 20_000):
            with reader.open(_NAMES[0]) as stream:
                stream.read(wanted)
            assert _kept(reader) is None
        reader.open(_NAMES[0]).close()
        assert _kept(reader) is None


@pytest.mark.parametrize("seed", range(40))
def test_the_report_counts_the_bytes_decoded_before(seed: int) -> None:
    """Against a model: every decode starts at 0 or goes on from the kept decoder, so
    the bytes decoded so far are always the folder's first ``end``."""
    rng = random.Random(seed)
    size = len(_data(_NAMES[0]))
    end = kept = 0
    skipped = bytearray(size * _COUNT)
    with open_archive(io.BytesIO(_archive())) as reader:
        real = cast(SevenZipReader, reader)
        for _ in range(12):
            index = rng.randrange(_COUNT)
            offset = index * size
            member = reader.get(_NAMES[index])
            assert member is not None
            run = real._solid_run(member)
            assert run is not None
            start = kept if kept <= offset else 0
            assert run.start == start
            again = real._solid_opens._decoded.get(
                run.key, _SolidDecoded()
            ).bytes_again(run)
            own = skipped.count(1, offset, offset + size)
            assert again == max(0, min(offset, end) - start) + own
            wanted = rng.choice((0, 5, size - 1, size))
            with reader.open(_NAMES[index]) as stream:
                assert stream.read(wanted) == _data(_NAMES[index])[:wanted]
            skipped[start:offset] = b"\1" * (offset - start)
            kept = offset + wanted
            end = max(end, kept)
            record = real._solid_opens._decoded[run.key]
            assert record.decoded.count(0, size * _COUNT) == end
            assert real._solid_opens._claims == {}
            if kept > (_COUNT - 1) * size:
                kept = 0  # nothing further on: the decoder is closed
