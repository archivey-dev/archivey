"""``.Z`` on the public codec interface (plugin plan step 0, the ``.Z`` port).

The codec is a :class:`~archivey.formats.CodecHandler` with ``restart_points``: its
decompressor reports each CLEAR code as a :class:`~archivey.formats.BlockStart`, and a
backward seek builds a new decompressor at one (``CodecCall.restart``). Core's codec
table names the handler and loads it on the first decode, as a manifest entry will.
"""

from __future__ import annotations

import io
import random
from collections.abc import Iterator

import pytest

from archivey import ArchiveyConfig, FormatPolicy, StreamFormat, open_stream
from archivey.exceptions import CorruptionError
from archivey.formats import BlockStart, CodecCall, CodecHandler, Decompressor
from archivey.internal import kernels
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.registry import single_file_codec
from archivey.internal.streams.codecs.unix_compress_codec import (
    UnixCompressDecompressor,
    UnixCompressHandler,
)
from archivey.internal.streams.codecs.unix_compress_decoder import (
    Decompressor as PythonLzw,
)
from tests.conftest import requires
from tests.streams_util import make_unix_compress
from tests.test_codecs import _lzw_compress

# The Rust kernel when archivey-speedups is installed, and the Python twin.
_KERNEL = ArchiveyConfig()
_TWIN = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"archivey-speedups"}))
_ENGINES = [pytest.param(_KERNEL, id="kernel"), pytest.param(_TWIN, id="twin")]


@pytest.fixture
def restarts(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[BlockStart | None]]:
    """Each ``CodecCall.restart`` the handler's ``decompressor()`` is called with."""
    seen: list[BlockStart | None] = []
    original = UnixCompressHandler.decompressor

    def spy(self: UnixCompressHandler, call: CodecCall) -> Decompressor:
        seen.append(call.restart)
        return original(self, call)

    monkeypatch.setattr(UnixCompressHandler, "decompressor", spy)
    yield seen


def _cleared(seed: int = 3) -> tuple[bytes, bytes]:
    """Data whose ``.Z`` has CLEAR codes (text, then random bytes: the ratio drops)."""
    rng = random.Random(seed)
    data = b"the quick brown fox " * 20_000 + rng.randbytes(300_000)
    return data, make_unix_compress(data)


def test_the_core_entry_declares_what_the_handler_does() -> None:
    """Core's entry holds the handler's declarations, so detection needs no import of
    the handler: they must agree."""
    entry = single_file_codec(StreamFormat.UNIX_COMPRESS)
    assert entry is not None
    handler = UnixCompressHandler
    assert issubclass(handler, CodecHandler)
    assert entry.stream_format is StreamFormat.UNIX_COMPRESS
    assert [(m.offset, m.magic) for m in entry.magic] == [
        (m.offset, m.data) for m in handler.magic
    ]
    assert entry.concatenated is handler.concatenated
    assert entry.restart_points is handler.restart_points
    assert entry.holds_back_errors is handler.holds_back_errors


@requires("ncompress")
@pytest.mark.parametrize("config", _ENGINES)
def test_a_read_decodes_with_the_public_handler(
    config: ArchiveyConfig, restarts: list[BlockStart | None]
) -> None:
    data, raw = _cleared()
    with open_stream(
        io.BytesIO(raw), format=StreamFormat.UNIX_COMPRESS, config=config
    ) as stream:
        assert stream.read() == data
    assert restarts == [None]


@requires("ncompress")
@pytest.mark.parametrize("config", _ENGINES)
def test_a_backward_seek_restarts_at_a_clear(
    config: ArchiveyConfig, restarts: list[BlockStart | None]
) -> None:
    data, raw = _cleared()
    target = len(data) - 50_000
    with open_stream(
        io.BytesIO(raw),
        format=StreamFormat.UNIX_COMPRESS,
        config=config,
        seekable=True,
    ) as stream:
        assert stream.read() == data
        stream.seek(target)
        assert stream.read() == data[target:]
    assert restarts[0] is None
    assert len(restarts) == 2
    restart = restarts[1]
    assert restart is not None
    # Past the header and the first stretch of text, before the target, with the
    # header's parameters as its state: 16-bit codes, block mode.
    assert 3 < restart.input_offset < len(raw)
    assert 0 < restart.output_offset <= target
    assert restart.state == (16, True, None, None)


@pytest.mark.parametrize("config", _ENGINES)
@pytest.mark.parametrize("read_size", [1, 997, -1])
def test_a_nine_bit_stream_reports_the_same_blocks_however_it_is_read(
    config: ArchiveyConfig, read_size: int, restarts: list[BlockStart | None]
) -> None:
    """A 9-bit stream's layout after a full table is probed from the bytes after the
    fill, and a decoder restarted at a later CLEAR must keep it: it is in the block's
    state. Every read size reports the same state for a block, so a second decode
    after a seek raises no ``CorruptionError`` for a state that differs."""
    rng = random.Random(9)
    data = b"".join(
        bytes(rng.choices(b"abcd", k=3000)) + rng.randbytes(600) for _ in range(8)
    )
    raw = _lzw_compress(data, 9, block_mode=True, clear_every=700, nine_bit_widens=True)
    with open_stream(
        io.BytesIO(raw),
        format=StreamFormat.UNIX_COMPRESS,
        config=config,
        seekable=True,
    ) as stream:
        got = bytearray()
        while chunk := stream.read(read_size):
            got += chunk
            if read_size < 0:
                break
        assert got == data
        for target in (len(data) - 10, len(data) // 2, len(data) - 5000):
            stream.seek(target)
            assert stream.read() == data[target:]
    restarted = [r for r in restarts if r is not None]
    assert restarted
    assert {r.state[:3] for r in restarted} == {(9, True, True)}  # type: ignore[index]


@pytest.mark.parametrize("config", _ENGINES)
def test_a_bad_code_raises_after_the_bytes_before_it(config: ArchiveyConfig) -> None:
    raw = bytearray(_lzw_compress(b"abcabcabd" * 200, 12, block_mode=True))
    raw[-1] = 0xFF
    raw[-2] = 0xFF
    with open_stream(
        io.BytesIO(bytes(raw)), format=StreamFormat.UNIX_COMPRESS, config=config
    ) as stream:
        got = bytearray()
        with pytest.raises(CorruptionError):
            while chunk := stream.read(100):
                got += chunk
    assert got and (b"abcabcabd" * 200).startswith(bytes(got))


def _all_clears(raw: bytes, make: object) -> list[tuple[int, int]]:
    """Every CLEAR the decoder passes, as (input, output) offsets."""
    d = make()  # type: ignore[operator]
    clears = []
    d.decompress(raw)
    clears += d.clear_offsets
    while not d.eof:
        d.flush()
        clears += d.clear_offsets
    return clears


def _blocks(raw: bytes, chunk: int, make: object) -> tuple[bytes, list[BlockStart]]:
    decoder = UnixCompressDecompressor(make, None)  # type: ignore[arg-type]
    out = bytearray()
    blocks: list[BlockStart] = []
    for start in range(0, len(raw), chunk):
        out += decoder.decompress(raw[start : start + chunk])
        blocks += decoder.block_starts()
        while not decoder.needs_input:
            out += decoder.decompress(b"")
            blocks += decoder.block_starts()
    decoder.end_input()
    while not decoder.eof:
        out += decoder.decompress(b"")
        blocks += decoder.block_starts()
    return bytes(out), blocks


@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
@pytest.mark.parametrize(
    ("clear_every", "widens"),
    # A CLEAR before the table ever fills (the layout is never known), a CLEAR soon
    # after the first fill, and CLEARs well past it.
    [(100, None), (300, True), (700, True)],
)
def test_a_nine_bit_stream_reports_its_clears_with_its_layout(
    twin: bool, clear_every: int, widens: bool | None
) -> None:
    """A CLEAR passed before the layout is known is held and reported once it is,
    the same blocks with the same state whatever the input chunks. Past a fill, no
    CLEAR is lost; a stream that never fills reports its first 64 (the cap: none of
    its CLEARs share an output offset)."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    make = PythonLzw if twin else kernels.lzw(frozenset(), isolated=False).Decompressor
    rng = random.Random(9)
    data = b"".join(
        bytes(rng.choices(b"abcd", k=3000)) + rng.randbytes(600) for _ in range(8)
    )
    raw = _lzw_compress(
        data, 9, block_mode=True, clear_every=clear_every, nine_bit_widens=True
    )
    results = [_blocks(raw, chunk, make) for chunk in (1, 997, len(raw))]
    assert all(out == data for out, _ in results)
    first = results[0][1]
    every = _all_clears(raw, make)
    if widens is None:
        assert len(every) > 64
        assert [(b.input_offset, b.output_offset) for b in first] == every[:64]
    else:
        assert [(b.input_offset, b.output_offset) for b in first] == every
    assert {b.state[:3] for b in first} == {(9, True, widens)}  # type: ignore[index]
    assert all(blocks == first for _, blocks in results)


def _nine_bit_eras(eras: list[int], tail: bytes = b"") -> bytes:
    """A 9-bit block-mode ``.Z`` of literal-only eras, each ending in a CLEAR: ``n``
    literals (``b"x"``) then the CLEAR, padded to its group of eight codes. A 0 is a
    CLEAR alone, at the same output offset as the CLEAR before it. ``tail`` follows
    as literals with no CLEAR."""
    out = bytearray(b"\x1f\x9d\x89")
    for n in [*eras, None]:
        codes = list(tail) if n is None else [ord("x")] * n + [256]
        bits = nbits = 0
        era = bytearray()
        for code in codes:
            bits |= code << nbits
            nbits += 9
            while nbits >= 8:
                era.append(bits & 0xFF)
                bits >>= 8
                nbits -= 8
        if nbits:
            era.append(bits & 0xFF)
        if n is not None:
            era += bytes(-(-len(codes) // 8) * 9 - len(era))
        out += era
    return bytes(out)


@pytest.mark.parametrize("config", _ENGINES)
@pytest.mark.parametrize("read_size", [1, -1])
@pytest.mark.parametrize(
    "tail",
    # The table never fills; a 400-literal tail fills it, so the layout settles.
    [b"", bytes(range(200)) * 2],
    ids=["unsettled", "settles"],
)
def test_two_clears_at_one_offset_past_the_cap_seek_the_same_on_every_pass(
    config: ArchiveyConfig, read_size: int, tail: bytes
) -> None:
    """CLEARs 64 and 65 share an output offset, at the cap of held CLEARs. Every
    pass, whatever its read size or restart point, keeps the later one there, so a
    seek's second decode never disagrees with the first (proof pass P1)."""
    eras = [50] * 80
    eras[64] = 0  # CLEAR 65 alone: CLEARs 64 and 65 share an output offset
    raw = _nine_bit_eras(eras, tail)
    data = b"x" * (50 * 79) + tail
    with open_stream(
        io.BytesIO(raw),
        format=StreamFormat.UNIX_COMPRESS,
        config=config,
        seekable=True,
    ) as stream:
        got = bytearray()
        while chunk := stream.read(read_size):
            got += chunk
            if read_size < 0:
                break
        assert got == data
        stream.seek(151)
        assert stream.read() == data[151:]


@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_a_nine_bit_stream_caps_its_clears_before_the_fill_however_it_is_read(
    twin: bool,
) -> None:
    """80 CLEARs before the table first fills, then a tail that fills it: every read
    size keeps the first 64, even a read that passes them all and the fill in one
    call (Codex C1)."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    make = PythonLzw if twin else kernels.lzw(frozenset(), isolated=False).Decompressor
    tail = bytes(range(200)) * 2
    raw = _nine_bit_eras([50] * 80, tail)
    results = [_blocks(raw, chunk, make) for chunk in (1, 997, len(raw))]
    assert all(out == b"x" * (50 * 80) + tail for out, _ in results)
    first = results[0][1]
    every = _all_clears(raw, make)
    assert [(b.input_offset, b.output_offset) for b in first] == every[:64]
    assert all(blocks == first for _, blocks in results)


@pytest.mark.parametrize("config", _ENGINES)
@pytest.mark.parametrize(
    "tail", [b"", bytes(range(200)) * 2], ids=["unsettled", "settles"]
)
def test_a_restart_keeps_the_cap_on_clears_before_the_fill(
    config: ArchiveyConfig, tail: bytes, restarts: list[BlockStart | None]
) -> None:
    """A decoder restarted at an early CLEAR knows how many CLEARs before the fill
    came before it, so a second pass adds none past the cap (Codex C3)."""
    raw = _nine_bit_eras([50] * 80, tail)
    data = b"x" * (50 * 80) + tail
    with open_stream(
        io.BytesIO(raw),
        format=StreamFormat.UNIX_COMPRESS,
        config=config,
        seekable=True,
    ) as stream:
        assert stream.read() == data
        stream.seek(151)
        assert stream.read() == data[151:]
        stream.seek(3951)
        assert stream.read() == data[3951:]
    last = restarts[-1]
    assert last is not None
    # CLEAR 64, the last kept before the fill, ends era 64.
    assert last.output_offset == 50 * 64


@pytest.mark.parametrize("twin", [False, True], ids=["kernel", "twin"])
def test_a_restart_keeps_the_later_clear_at_the_cap_across_calls(twin: bool) -> None:
    """CLEARs 64 and 65 share an output offset. A decoder restarted with the layout
    known, fed a byte at a time, reports CLEAR 64 in one call and CLEAR 65 in a
    later one: it must still report CLEAR 65, as the first pass kept (Codex C4)."""
    if not twin and not deps.archivey_speedups.available():
        pytest.skip("needs archivey-speedups")
    make = PythonLzw if twin else kernels.lzw(frozenset(), isolated=False).Decompressor
    eras = [50] * 80
    eras[64] = 0
    raw = _nine_bit_eras(eras, bytes(range(200)) * 2)
    _, first = _blocks(raw, len(raw), make)
    kept = {b.output_offset: b for b in first}
    start = first[2]
    assert start.state[2] is not None  # type: ignore[index]
    decoder = UnixCompressDecompressor(make, start)  # type: ignore[arg-type]
    again: list[BlockStart] = []
    for n in range(start.input_offset, len(raw)):
        decoder.decompress(raw[n : n + 1])
        again += decoder.block_starts()
        while not decoder.needs_input:
            decoder.decompress(b"")
            again += decoder.block_starts()
    decoder.end_input()
    while not decoder.eof:
        decoder.decompress(b"")
        again += decoder.block_starts()
    last = {
        b.output_offset + start.output_offset: (
            b.input_offset + start.input_offset,
            b.state,
        )
        for b in again
    }
    for offset, (input_offset, state) in last.items():
        if offset in kept:
            assert (input_offset, state) == (
                kept[offset].input_offset,
                kept[offset].state,
            )
    assert 50 * 64 in last
