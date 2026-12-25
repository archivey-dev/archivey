"""The ``.Z`` decoder against ncompress, gzip, 7-Zip and streams built by hand.

How the handler answers archivey is in ``test_unix_compress_handler.py``.
"""

from __future__ import annotations

import io
import random
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from archivey_legacy_formats.unix_compress_decoder import (
    _MAX_ENTRY_TAIL,
    _MAX_FLAT_ENTRY,
    Decompressor as PythonLzw,
    LzwState,
    _take,
)

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.config import StreamConfig
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.registry import get_registry
from archivey.internal.streams.codecs import Codec, open_codec_stream
from tests.conftest import (
    CPYTHON,
    requires,
    requires_binary,
    run_7z,
    sevenzip_version,
    sevenzip_version_text,
)
from tests.corruption_util import (
    raises_corruption_not_truncation,
)
from tests.lzw_util import SEVEN_ZIP_WIDENS_NINE_BITS, lzw_compress
from tests.streams_util import NonSeekableBytesIO, make_unix_compress

# open_codec_stream() takes the codecs as they are: archivey adds this package's when its
# registry is first asked for, which every public call does.
get_registry()

CONTENT = b"the quick brown fox jumps over the lazy dog\n" * 50


@requires("ncompress")
def test_unix_compress_backend_roundtrip() -> None:
    """A unix-compress (.Z) stream decompresses via the native LZW backend."""
    compressed = make_unix_compress(CONTENT)
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read() == CONTENT


@requires("ncompress")
def test_corrupt_unix_compress_translates_to_corruption() -> None:
    corrupt = bytearray(make_unix_compress(CONTENT))
    corrupt[10] ^= 0xFF  # break the LZW bitstream
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(bytes(corrupt))) as stream,
        raises_corruption_not_truncation(),
    ):
        stream.read()


@pytest.mark.parametrize("data", [b"", b"\x1f", b"\x1f\x9d"])
def test_unix_compress_source_cut_inside_the_header_is_truncated(data: bytes) -> None:
    """An empty source is a .Z with no header, not a valid empty stream."""
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(data)) as stream,
        pytest.raises(TruncatedError, match="header"),
    ):
        stream.read()


@pytest.mark.parametrize("data", [b"a", b"ab", b"\x1fa"])
def test_unix_compress_short_source_that_is_not_z_is_corrupt(data: bytes) -> None:
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(data)) as stream,
        raises_corruption_not_truncation(match="missing header"),
    ):
        stream.read()


def test_unix_compress_cut_inside_clear_padding_is_truncated() -> None:
    """A CLEAR realigns to a code-width boundary; a source ending before it is cut.

    Header, then the codes ``A``, ``B`` and CLEAR at width 9: the CLEAR asks for
    padding to offset 9 of its era and only 4 bytes follow the header.
    """
    blob = bytes.fromhex("1f9d9041840004")
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(blob)) as stream:
        assert stream.read(2) == b"AB"
        with pytest.raises(TruncatedError, match="padding after a CLEAR"):
            stream.read()


@requires("ncompress")
def test_unix_compress_needs_input_is_false_only_when_progress_is_possible() -> None:
    """``needs_input`` False promises that ``feed(b"")`` makes progress.

    Fed a byte at a time, the decoder is in a partial header, and at CLEAR padding still
    owed with nothing buffered; neither can progress, so both must report True.
    """
    # Enough output that the stream carries CLEARs (dictionary resets).
    data = random.Random(7).randbytes(300_000)
    compressed = make_unix_compress(data)
    state = LzwState()
    out = bytearray()
    for i in range(len(compressed)):
        out += state.feed(compressed[i : i + 1])[0]
        while not state.needs_input:
            before = (len(state._buf), state._pending_skip)
            chunk = state.feed(b"")[0]
            assert chunk or (len(state._buf), state._pending_skip) != before, (
                f"no-op feed at byte {i}"
            )
            out += chunk
    out += state.flush()[0]
    assert bytes(out) == data


@requires("ncompress")
def test_unix_compress_non_seekable_source_streams() -> None:
    """Native LZW forward-decodes a non-seekable source; the stream is not seekable."""
    compressed = make_unix_compress(CONTENT)
    with open_codec_stream(
        Codec.UNIX_COMPRESS, NonSeekableBytesIO(compressed)
    ) as stream:
        assert not stream.seekable()
        assert stream.read() == CONTENT


@requires("ncompress")
def test_unix_compress_truncated_raises_on_next_read() -> None:
    """Chunked reads: deferred TruncatedError surfaces on the empty follow-up read."""
    compressed = make_unix_compress(CONTENT)
    truncated = compressed[: len(compressed) // 2]
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(truncated)) as stream:
        # Bounded chunked idiom: return available bytes, raise on the next empty read.
        chunk = stream.read(256)
        assert chunk  # got a prefix
        buf = bytearray(chunk)
        with pytest.raises(TruncatedError, match="leftover bits"):
            while True:
                c = stream.read(256)
                if not c:
                    break
                buf.extend(c)


@requires("ncompress")
def test_unix_compress_truncated_readall_raises() -> None:
    """Single-shot read()/readall() must raise TruncatedError (not swallow it)."""
    compressed = make_unix_compress(CONTENT)
    truncated = compressed[: len(compressed) // 2]
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(truncated)) as stream,
        pytest.raises(TruncatedError, match="leftover bits"),
    ):
        stream.read()


@requires("ncompress")
def test_unix_compress_truncated_readall_then_rewind_raises_again() -> None:
    compressed = make_unix_compress(CONTENT)
    truncated = compressed[: len(compressed) // 2]
    with open_codec_stream(
        Codec.UNIX_COMPRESS, io.BytesIO(truncated), config=StreamConfig()
    ) as stream:
        with pytest.raises(TruncatedError, match="leftover bits"):
            stream.read()
        with pytest.raises(TruncatedError, match="leftover bits"):
            stream.read()
        stream.seek(0)
        with pytest.raises(TruncatedError, match="leftover bits"):
            stream.read()


@pytest.mark.parametrize("maxbits", [17, 24, 31])
def test_unix_compress_maxbits_above_16_rejected(maxbits: int) -> None:
    """Decoders handle up to 16 bits; 17–31 must be refused, not grow the dictionary.
    gzip and ncompress call it unsupported ("compressed with 17 bits, can only handle
    16 bits"), so it is UnsupportedFeatureError, not corruption."""
    header = bytes([0x1F, 0x9D, 0x80 | maxbits])
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(header)) as stream,
        pytest.raises(UnsupportedFeatureError, match=f"width {maxbits}"),
    ):
        stream.read()


@requires("ncompress")
def test_unix_compress_maxbits_16_accepted() -> None:
    compressed = make_unix_compress(CONTENT)
    # ncompress emits a legal maxbits ≤ 16; a full decode must succeed.
    assert (compressed[2] & 0x1F) <= 16
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read() == CONTENT


def _lzw_decode_in_chunks(compressed: bytes, chunk: int) -> bytes:
    state = LzwState()
    out = bytearray()
    for i in range(0, len(compressed), chunk):
        out += state.feed(compressed[i : i + chunk])[0]
        while not state.needs_input:
            out += state.feed(b"")[0]
    out += state.flush()[0]
    return bytes(out)


def _lzw_block_mode_run(codes: int, repeats: int) -> bytes:
    """A 16-bit block-mode ``.Z`` of ``codes`` KwKwK codes (entry ``k`` is ``k`` bytes
    of ``a``), then the longest code ``repeats`` more times."""
    out = bytearray(b"\x1f\x9d\x90")
    width, in_era, bits, nbits = 9, 0, 0, 0
    seq = [97] + [256 + i for i in range(1, codes)]
    for code in seq + [seq[-1]] * repeats:
        bits |= code << nbits
        nbits += width
        in_era += 1
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8
        if in_era >= 1 << (width - 1) and width < 16:
            width, in_era = width + 1, 0
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)


@requires("ncompress")
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(bytes(3 << 20), id="zeros"),
        pytest.param(b"ab" * (1 << 20), id="abab"),
        # A period that does not divide the tail length puts different bytes in each
        # link, so a walk that joins its tails out of order shows.
        pytest.param(b"abcdefg" * 300_000, id="period-7"),
        pytest.param(bytes(range(256)) * 4000 + b"z" * 70_000, id="period-256"),
        pytest.param(
            b"".join(
                random.Random(i).randbytes(150_000) + bytes(200_000 + i)
                for i in range(3)
            ),
            id="random-and-zeros-with-clears",
        ),
    ],
)
def test_unix_compress_long_dictionary_entries_decode_exactly(data: bytes) -> None:
    """Entries longer than the flat cap are rebuilt from linked tails; the output must
    match the input and the C reference decoder, whatever the feed size."""
    import ncompress

    compressed = make_unix_compress(data)
    assert ncompress.decompress(compressed) == data
    for chunk in (1 << 20, 4097, 3):
        if chunk == 3 and len(compressed) > 100_000:
            continue
        assert _lzw_decode_in_chunks(compressed, chunk) == data


def test_unix_compress_repeated_longest_code_decodes_exactly() -> None:
    """Emitting the longest entry again walks its whole chain of tails."""
    codes, repeats = 3000, 40
    compressed = _lzw_block_mode_run(codes, repeats)
    expected = b"a" * (codes * (codes + 1) // 2 + repeats * codes)
    assert _lzw_decode_in_chunks(compressed, 4097) == expected


def _lzw_table_bytes(state: LzwState) -> int:
    """Bytes held by an ``LzwState``'s dictionary, links included, each object once."""
    if not CPYTHON:
        pytest.skip("sys.getsizeof has no answer on PyPy")
    seen: set[int] = set()
    total = 0

    def add(obj: object) -> None:
        nonlocal total
        if id(obj) not in seen:
            seen.add(id(obj))
            total += sys.getsizeof(obj)

    add(state._dictionary)
    for entry in state._dictionary:
        add(entry)
        if isinstance(entry, tuple):
            base, tail = entry
            add(base)
            add(tail)
    return total


@pytest.mark.parametrize("shape", ["flat", "linked"])
def test_unix_compress_worst_case_table_stays_under_the_stated_bound(
    shape: str,
) -> None:
    """The dictionary bound stated in ``unix_compress_decoder.py`` and ``unix-compress.md`` §4.

    The run's last entry is one byte short of a cap, so every repeat of its code adds
    an entry exactly at that cap: a distinct flat entry of the largest flat size, or a
    link with a full tail. The shapes follow the constants, so raising either one
    raises what this test measures.
    """
    if shape == "flat":
        codes = _MAX_FLAT_ENTRY - 1
    else:
        codes = _MAX_FLAT_ENTRY + _MAX_ENTRY_TAIL - 1
    data = _lzw_block_mode_run(codes, 65_536)
    state = LzwState()
    for i in range(0, len(data), 4096):
        state.feed(data[i : i + 4096])
        while not state.needs_input:
            state.feed(b"")
    assert len(state._dictionary) == 1 << 16  # the table is full
    links = sum(isinstance(entry, tuple) for entry in state._dictionary)
    if shape == "flat":
        assert links == 0
    else:
        assert links > 65_000
    # A free-threaded build's bytes and int headers are 16 bytes larger; it measures
    # up to 20.3 MiB where the default build measures 18.8 MiB.
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    limit_mib = 21 if free_threaded else 19
    assert _lzw_table_bytes(state) < limit_mib * 2**20


def _lzw_non_block_mode_run(codes: int) -> bytes:
    """A 16-bit ``.Z`` without block mode, laid out the way ``compress -C`` writes it.

    Every code is the KwKwK case, so entry ``k`` is ``k`` bytes of ``a``. Without
    block mode the first free code is 256, not 257, so the reference widens a code
    later: after 257 codes at 9 bits rather than 256. At each widening the writer
    pads the current group of eight codes with zero codes.
    """
    out = bytearray(b"\x1f\x9d\x10")
    width, in_group, bits, nbits = 9, 0, 0, 0
    free_code = 256

    def emit(code: int) -> None:
        nonlocal bits, nbits, in_group
        bits |= code << nbits
        nbits += width
        in_group = (in_group + 1) % 8
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8

    for i, code in enumerate([97] + [255 + k for k in range(1, codes)]):
        emit(code)
        if i:
            free_code += 1
        if free_code > (1 << width) - 1 and width < 16:
            while in_group:
                emit(0)
            width += 1
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)


def test_unix_compress_non_block_mode_fixture_is_what_gzip_reads() -> None:
    """Pins the fixture for the test below to the reference decoder."""
    codes = 600
    reference = _gnu_gzip_decompress(_lzw_non_block_mode_run(codes))
    if reference is None:
        pytest.skip("needs GNU gzip as the .Z reference")
    assert reference == b"a" * (codes * (codes + 1) // 2)


def test_unix_compress_non_block_mode_decodes_like_the_reference() -> None:
    codes = 600
    compressed = _lzw_non_block_mode_run(codes)
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read() == b"a" * (codes * (codes + 1) // 2)


_NON_BLOCK_PAYLOADS = {
    "text": CONTENT * 2_000,
    "random": random.Random(7).randbytes(200_000),
    "zeros": bytes(1_000_000),
}


def _gnu_gzip_decompress(compressed: bytes) -> bytes | None:
    """GNU gzip's ``-dc`` output, or None where the ``gzip`` on PATH is not GNU gzip.

    GNU gzip's LZW decoder derives from ncompress, the format's reference. macOS ships
    Apple's gzip, which disagreed with GNU gzip on the zero-run streams below, so it is
    not used as a reference.
    """

    gzip_path = shutil.which("gzip")
    if gzip_path is None:
        return None
    version = subprocess.run(
        [gzip_path, "--version"], capture_output=True, text=True, check=False
    )
    if not version.stdout.startswith("gzip "):
        return None
    return subprocess.run(
        [gzip_path, "-dc"], input=compressed, capture_output=True, check=True
    ).stdout


@pytest.mark.parametrize("max_bits", [10, 12, 16])
@pytest.mark.parametrize("payload", sorted(_NON_BLOCK_PAYLOADS))
def test_unix_compress_non_block_mode_streams_match_gzip(
    payload: str, max_bits: int
) -> None:
    """Non-block streams at 10, 12 and 16 bits decode to their input, whatever the feed
    size, and GNU gzip agrees where it is installed. The random payload fills the table
    at 10 and 12 bits. 9 bits has its own test, since gzip refuses 9-bit streams."""
    data = _NON_BLOCK_PAYLOADS[payload]
    compressed = lzw_compress(data, max_bits)
    reference = _gnu_gzip_decompress(compressed)
    if reference is not None:
        assert reference == data
    for chunk in (1 << 20, 4097, 7):
        assert _lzw_decode_in_chunks(compressed, chunk) == data


def _seven_zip_decompress(
    compressed: bytes, tmp_path: Path, program: str = "7z"
) -> bytes:
    """``program``'s reading of a ``.Z`` stream, through a file in ``tmp_path``.

    A refusal fails with the 7-Zip version and its stderr, so a CI log says which
    7-Zip read the stream and why it stopped."""
    path = tmp_path / "data.Z"
    path.write_bytes(compressed)
    result = run_7z(["e", "-so", str(path)], program=program)
    if result.returncode != 0:
        pytest.fail(
            f"{program} (7-Zip {sevenzip_version_text(sevenzip_version(program))}) "
            f"exited {result.returncode} on "
            f"{path.name}: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def _requires_nine_bit_7z() -> pytest.MarkDecorator:
    """Skip unless ``7z`` is a 7-Zip that keeps 9-bit codes once the table fills."""
    version = sevenzip_version()
    return pytest.mark.skipif(
        version is not None and version >= SEVEN_ZIP_WIDENS_NINE_BITS,
        reason=(
            f"7z is 7-Zip {sevenzip_version_text(version)}, which widens a full 9-bit"
            " .Z table to 10 bits"
        ),
    )


def _seven_zip_widening_nine_bits() -> str | None:
    """The first of ``7zz`` and ``7z`` that is 7-Zip 26.05 or later, or None."""
    for program in ("7zz", "7z"):
        version = sevenzip_version(program)
        if version is not None and version >= SEVEN_ZIP_WIDENS_NINE_BITS:
            return program
    return None


# (block_mode, clear_every): without block mode, block mode with no CLEAR, and block
# mode with a CLEAR every 300 codes, which lands both before and after the table fills.
_NINE_BIT_LAYOUTS = [(False, 0), (True, 0), (True, 300)]


@pytest.mark.parametrize("widens", [True, False], ids=["compress-4.0", "ncompress"])
@pytest.mark.parametrize(("block_mode", "clear_every"), _NINE_BIT_LAYOUTS)
@pytest.mark.parametrize("payload", sorted(_NON_BLOCK_PAYLOADS))
def test_unix_compress_nine_bit_streams_decode_exactly(
    payload: str, block_mode: bool, clear_every: int, widens: bool
) -> None:
    """At 9 bits the table fills. compress 4.0 then writes 10-bit codes, ncompress keeps
    9-bit ones; after a CLEAR the table restarts at 9 bits. Both layouts decode to their
    input whatever the feed size, down to one byte, which feeds the layout probe a
    byte at a time. See ``dev-docs/formats/unix-compress.md`` §3."""
    data = _NON_BLOCK_PAYLOADS[payload]
    compressed = lzw_compress(
        data, 9, block_mode=block_mode, clear_every=clear_every, nine_bit_widens=widens
    )
    for chunk in (1 << 20, 4097, 7):
        assert _lzw_decode_in_chunks(compressed, chunk) == data
    # A byte at a time is slow, so that pass reads the first 20 000 input bytes.
    short = data[:20_000]
    short_compressed = lzw_compress(
        short, 9, block_mode=block_mode, clear_every=clear_every, nine_bit_widens=widens
    )
    assert _lzw_decode_in_chunks(short_compressed, 1) == short


@pytest.mark.parametrize(("block_mode", "clear_every"), _NINE_BIT_LAYOUTS)
@pytest.mark.parametrize("payload", sorted(_NON_BLOCK_PAYLOADS))
def test_unix_compress_nine_bit_compress_4_0_layout_matches_gzip(
    payload: str, block_mode: bool, clear_every: int
) -> None:
    """GNU gzip reads compress 4.0's 9-bit layout, as archivey does."""
    data = _NON_BLOCK_PAYLOADS[payload]
    compressed = lzw_compress(
        data, 9, block_mode=block_mode, clear_every=clear_every, nine_bit_widens=True
    )
    reference = _gnu_gzip_decompress(compressed)
    if reference is None:
        pytest.skip("needs GNU gzip as the .Z reference")
    assert reference == data


@pytest.mark.skipif(
    _seven_zip_widening_nine_bits() is None, reason="needs 7-Zip 26.05 or later"
)
@pytest.mark.parametrize(("block_mode", "clear_every"), _NINE_BIT_LAYOUTS)
def test_unix_compress_nine_bit_compress_4_0_layout_matches_7zip_26_05(
    block_mode: bool, clear_every: int, tmp_path: Path
) -> None:
    """7-Zip 26.05 reads compress 4.0's 9-bit layout, as archivey does."""
    program = _seven_zip_widening_nine_bits()
    assert program is not None
    data = _NON_BLOCK_PAYLOADS["random"]
    compressed = lzw_compress(
        data, 9, block_mode=block_mode, clear_every=clear_every, nine_bit_widens=True
    )
    assert _seven_zip_decompress(compressed, tmp_path, program) == data


@requires_binary("7z")
@_requires_nine_bit_7z()
@pytest.mark.parametrize(("block_mode", "clear_every"), _NINE_BIT_LAYOUTS)
@pytest.mark.parametrize("payload", sorted(_NON_BLOCK_PAYLOADS))
def test_unix_compress_nine_bit_streams_match_7zip_up_to_26_04(
    payload: str, block_mode: bool, clear_every: int, tmp_path: Path
) -> None:
    """``7z`` up to 26.04 reads ncompress's 9-bit layout, as archivey does."""
    data = _NON_BLOCK_PAYLOADS[payload]
    compressed = lzw_compress(data, 9, block_mode=block_mode, clear_every=clear_every)
    assert _seven_zip_decompress(compressed, tmp_path) == data


def _nine_bit_fill_offset(block_mode: bool) -> int:
    """Where the first 9-bit era ends: the header, then 256 codes (257 without block
    mode, padded to 264) of 9 bits."""
    codes = 256 if block_mode else 264
    return 3 + codes * 9 // 8


@pytest.mark.parametrize("block_mode", [True, False])
def test_unix_compress_nine_bit_short_tail_after_the_fill(block_mode: bool) -> None:
    """A source that ends inside the layout probe is decided on what it has, and the
    original layout wins a tie. So compress 4.0's layout reads back from every end
    point near the fill. ncompress's reads back once a probe's worth of codes follows
    the fill; with only a few codes after it, it can be read as the 10-bit layout."""
    data = random.Random(1).randbytes(400)  # one code per byte until the table fills
    probe_codes = 32
    for end in range(250, len(data)):
        prefix = data[:end]
        for widens in (True, False):
            encoded = lzw_compress(
                prefix, 9, block_mode=block_mode, nine_bit_widens=widens
            )
            if not widens and end < 257 + 3 + probe_codes:
                continue
            for chunk in (1 << 20, 1):
                assert _lzw_decode_in_chunks(encoded, chunk) == prefix, (end, widens)


# Few distinct bytes keep the codes after a CLEAR small, which is where the probe has
# the least to go on: a reading off by a byte still sees literals.
_LOW_VARIETY_PAYLOADS = {
    "four-symbol": bytes(random.Random(3).choices(range(4), k=30_000)),
    "nine-symbol": bytes(random.Random(5).choices(b"abcdefgh ", k=30_000)),
}


@pytest.mark.parametrize("widens", [True, False], ids=["compress-4.0", "ncompress"])
@pytest.mark.parametrize("payload", ["text", "random", "four-symbol", "nine-symbol"])
def test_unix_compress_nine_bit_clear_inside_the_probe(
    payload: str, widens: bool
) -> None:
    """A CLEAR soon after a 9-bit table fills sends both layouts back to 9-bit codes
    inside the probe. Both are still told apart for every CLEAR position measured here,
    the very first code after the fill included, where an ncompress CLEAR reads as a
    CLEAR in the 10-bit layout too."""
    data = _LOW_VARIETY_PAYLOADS.get(payload) or _NON_BLOCK_PAYLOADS[payload][:30_000]
    for clear_every in range(250, 320):
        compressed = lzw_compress(
            data, 9, block_mode=True, clear_every=clear_every, nine_bit_widens=widens
        )
        assert _lzw_decode_in_chunks(compressed, 1 << 20) == data, clear_every


def test_unix_compress_nine_bit_ten_bit_era_refuses_code_512() -> None:
    """In compress 4.0's 10-bit era the table stays at 511 entries, so code 512 has no
    entry to stand for and is corrupt."""
    data = _NON_BLOCK_PAYLOADS["random"][:2000]
    compressed = bytearray(lzw_compress(data, 9, block_mode=True, nine_bit_widens=True))
    fill = _nine_bit_fill_offset(True)
    # The probe must still see the 10-bit layout, so the bad code goes after it.
    at = fill + 80
    value = int.from_bytes(compressed[at : at + 10], "little")
    value = (value & ~((1 << 10) - 1)) | 512
    compressed[at : at + 10] = value.to_bytes(10, "little")
    with pytest.raises(CorruptionError, match="invalid code 512"):
        _lzw_decode_in_chunks(bytes(compressed), 1 << 20)


@pytest.mark.parametrize("widens", [True, False], ids=["compress-4.0", "ncompress"])
@pytest.mark.parametrize(("block_mode", "clear_every"), _NINE_BIT_LAYOUTS)
@pytest.mark.parametrize("max_length", [7, 1000, 4096])
def test_unix_compress_output_budget_holds_across_the_nine_bit_fill(
    max_length: int, block_mode: bool, clear_every: int, widens: bool
) -> None:
    """A budgeted ``feed`` stops at the first code that reaches ``max_length``, so it
    overshoots by less than one code's string (at most 256 bytes at 9 bits). That holds
    when one call runs past a 9-bit table fill into the next step, which gets only
    what is left of the budget. Everything is buffered up front, so each call's size is
    set by the budget alone."""
    data = _NON_BLOCK_PAYLOADS["text"][:60_000]
    compressed = lzw_compress(
        data, 9, block_mode=block_mode, clear_every=clear_every, nine_bit_widens=widens
    )
    state = LzwState()
    chunks = [state.feed(compressed, max_length=max_length)[0]]
    while not state.needs_input:
        chunks.append(state.feed(b"", max_length=max_length)[0])
    largest = max(len(chunk) for chunk in chunks)
    assert largest <= max_length + 256, largest
    assert b"".join(chunks) + state.flush()[0] == data


def test_unix_compress_nine_bit_layout_survives_a_seek_back() -> None:
    """A decoder recreated at a CLEAR point keeps the layout the stream was read with."""
    data = _NON_BLOCK_PAYLOADS["text"][:60_000]
    compressed = lzw_compress(
        data, 9, block_mode=True, clear_every=2000, nine_bit_widens=True
    )
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read() == data
        for offset in (len(data) - 1000, 40_000, 5, 0):
            stream.seek(offset)
            assert stream.read(500) == data[offset : offset + 500]


@pytest.mark.skipif(
    _seven_zip_widening_nine_bits() is None, reason="needs 7-Zip 26.05 or later"
)
def test_unix_compress_nine_bit_full_table_is_refused_by_7zip_26_05(
    tmp_path: Path,
) -> None:
    """7-Zip 26.05 reads codes after a full 9-bit table as 10 bits wide, so a stream
    that keeps 9-bit codes, which archivey decodes to its input, is a data error there.
    The same 7-Zip reads a 16-bit stream, so the refusal is about 9 bits, not ``.Z``.
    If 7-Zip goes back to 9-bit codes this fails, and the skip above can go."""
    program = _seven_zip_widening_nine_bits()
    assert program is not None
    data = _NON_BLOCK_PAYLOADS["random"]
    control = tmp_path / "control"
    control.mkdir()
    assert _seven_zip_decompress(lzw_compress(data, 16), control, program) == data
    compressed = lzw_compress(data, 9, block_mode=True)
    assert _lzw_decode_in_chunks(compressed, 1 << 20) == data
    path = tmp_path / "data.Z"
    path.write_bytes(compressed)
    result = run_7z(["e", "-so", str(path)], program=program)
    assert result.returncode == 2, result
    assert b"Data Error" in result.stderr


def _ncompress_5_0_nine_bit_damage() -> tuple[bytes, bytes]:
    """(the input, its 9-bit stream with ncompress 5.0's extra code 512)."""
    data = _NON_BLOCK_PAYLOADS["random"]
    return data, lzw_compress(data, 9, block_mode=True, table_limit=512)


def test_unix_compress_ncompress_5_0_nine_bit_damage_reads_as_wrong_bytes() -> None:
    """ncompress 5.0's ``-b9`` bug: the table takes code 512, which is later written in
    9 bits. The stream decodes with no error to wrong bytes, because nothing in the
    format marks the damage (``unix-compress.md`` §3)."""
    data, damaged = _ncompress_5_0_nine_bit_damage()
    assert damaged != lzw_compress(data, 9, block_mode=True)
    state = LzwState()
    out, _ = state.feed(damaged)
    tail, _ = state.flush()
    assert out + tail != data
    assert state.truncation is None


@requires_binary("7z")
@_requires_nine_bit_7z()
def test_unix_compress_ncompress_5_0_nine_bit_damage_matches_7zip_up_to_26_04(
    tmp_path: Path,
) -> None:
    """``7z`` up to 26.04 reads the damaged stream to the same wrong bytes as archivey."""
    _data, damaged = _ncompress_5_0_nine_bit_damage()
    state = LzwState()
    out, _ = state.feed(damaged)
    tail, _ = state.flush()
    assert out + tail == _seven_zip_decompress(damaged, tmp_path)


def test_unix_compress_non_block_mode_may_end_at_a_widening() -> None:
    """A stream whose last code is the one that fills 9-bit codes has no padding after
    it: the writer pads only before a next code. That end is not a cut."""
    data = bytes(range(256)) + b"\x00"  # 257 codes, the last widening the table
    compressed = lzw_compress(data, 16)
    state = LzwState()
    out, _ = state.feed(compressed)
    tail, _ = state.flush()
    assert out + tail == data
    assert state.truncation is None


@pytest.mark.parametrize("padding_present", [1, 3, 6])
def test_unix_compress_non_block_mode_cut_inside_widening_padding_is_truncated(
    padding_present: int,
) -> None:
    """The writer puts a widening's padding down whole, so a source carrying only part
    of it was cut. The first 16-bit era is 257 9-bit codes (290 bytes), padded by 7."""
    data = bytes(range(256)) + b"\x00" * 2000
    compressed = lzw_compress(data, 16)
    cut = 3 + 290 + padding_present
    for chunks in ([compressed[:cut]], [compressed[:293], compressed[293:cut]]):
        state = LzwState()
        for chunk in chunks:
            state.feed(chunk)
        state.flush()
        assert state.truncation is not None
        assert "code-width increase" in state.truncation


@requires("ncompress")
def test_unix_compress_read_one_bounds_internal_buffer() -> None:
    payload = b"A" * 2_000_000
    compressed = make_unix_compress(payload)
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read(1) == b"A"
        # DecompressorStream buffer after a budgeted feed: one decoder call asks for
        # 64 KiB of output (fixed feeding), and LZW may finish the code it is in.
        assert len(stream._inner._buffer) < 2 * 65_536


@requires("ncompress")
def test_unix_compress_reserved_header_flags_unsupported() -> None:
    compressed = bytearray(make_unix_compress(CONTENT))
    compressed[2] |= 0x60  # classic compress reserved flag bits
    with (
        open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(bytes(compressed))) as stream,
        pytest.raises(UnsupportedFeatureError, match="reserved flags"),
    ):
        stream.read()


@requires("ncompress")
def test_unix_compress_valid_stream_has_zero_leftover_padding() -> None:
    """Finished compressors zero-pad; a full read must not arm TruncatedError."""
    compressed = make_unix_compress(CONTENT)
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(compressed)) as stream:
        assert stream.read() == CONTENT
        assert stream.read() == b""
        assert stream.read() == b""


@requires("ncompress")
def test_unix_compress_clear_seek_points() -> None:
    """CLEAR boundaries become SeekPoints, so a short step back resumes at a CLEAR point.

    That step back from the end is not a reported rewind. The full rewinds after it
    discard more than 1 MiB and are reported whatever the index holds, so the count is
    asserted before them.
    """
    # Distinct words force dictionary growth until classic compress emits CLEAR. The
    # payload is past the 1 MiB rewind-report threshold, so a rewind that restarted at
    # the origin instead of a CLEAR point would be reported.
    payload = b"".join(i.to_bytes(4, "big") for i in range(400_000))
    compressed = make_unix_compress(payload)
    config = StreamConfig(seekable=True)
    with open_codec_stream(
        Codec.UNIX_COMPRESS,
        io.BytesIO(compressed),
        config=config,
        collector=DiagnosticCollector(),
    ) as stream:
        assert stream.seekable()
        # Drive a full pass so CLEAR points accumulate, then seek via ArchiveStream.
        assert stream.read() == payload
        # A short step back from the end resumes at the last CLEAR point, so it
        # discards little and is not reported.
        near_end = len(payload) - 1000
        stream.seek(near_end)
        assert stream.read(8) == payload[near_end : near_end + 8]
        assert (
            stream.diagnostics.counts.get(
                DiagnosticCode.STREAM_REWIND_REDECOMPRESSES, 0
            )
            == 0
        )
        stream.seek(0)
        assert stream.read(16) == payload[:16]
        mid = len(payload) // 2
        stream.seek(mid)
        assert stream.read(8) == payload[mid : mid + 8]
        stream.seek(100)
        assert stream.read(4) == payload[100:104]


def test_unix_compress_consecutive_clear_seek_points_no_assert() -> None:
    """Atheris: consecutive CLEARs at the same decompressed offset must not assert.

    Empty CLEAR segments re-emit a SeekPoint at the prior decompressed offset with a
    later compressed resume point; indexing must forward-refine rather than crash.
    """
    # CI crash input (detect_format target, 2026-07-15): triggers the collision during
    # a seekable decode of a short hostile .Z prefix.
    compressed = bytes.fromhex(
        "1f9d8b008b000000000000000000000000000000000000000000000000000000"
        "0000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000002e0100000010000003550100000000"
        "0000035500e00008"
    )
    config = StreamConfig(seekable=True)
    with open_codec_stream(
        Codec.UNIX_COMPRESS, io.BytesIO(compressed), config=config
    ) as stream:
        # May raise typed ArchiveyError on corrupt payload; must not AssertionError.
        try:
            stream.read(4096)
        except ArchiveyError:
            pass


@requires("ncompress")
def test_unix_compress_truncated_close_quiet_and_size_unknown() -> None:
    compressed = make_unix_compress(CONTENT)
    truncated = compressed[: len(compressed) // 2]
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(truncated)) as stream:
        chunk = stream.read(256)
        assert chunk
        with pytest.raises(TruncatedError, match="leftover bits"):
            while True:
                c = stream.read(256)
                if not c:
                    break
        stream.close()  # quiet
    with open_codec_stream(Codec.UNIX_COMPRESS, io.BytesIO(truncated)) as stream:
        with pytest.raises(TruncatedError):
            stream.read()
        # Must not publish the prefix length as a clean complete size.
        assert stream.size is None
        with pytest.raises(TruncatedError):
            stream.seek(0, io.SEEK_END)


def test_take_hands_back_the_whole_bytes_and_copies_a_part() -> None:
    data = bytes(range(10))
    assert _take(memoryview(data), len(data)) is data
    tail = _take(memoryview(data)[1:], len(data) - 1)
    assert tail == data[1:]
    assert tail is not data
    assert _take(memoryview(data), 3) == data[:3]
    assert type(_take(memoryview(bytearray(data)), len(data))) is bytes


def test_the_python_lzw_decoder_hands_a_step_on_as_it_is(monkeypatch) -> None:
    piece = bytes(1 << 20)
    steps = iter([(b"", []), (piece, [])])

    def feed(self: LzwState, data: bytes, max_length: int = -1):
        del max_length
        self.queue(data)
        return next(steps)

    monkeypatch.setattr(LzwState, "feed", feed)
    monkeypatch.setattr(LzwState, "needs_input", property(lambda self: False))
    assert PythonLzw().decompress(b"input", 1 << 20) is piece
