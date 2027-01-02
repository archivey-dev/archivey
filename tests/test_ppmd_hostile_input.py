"""PPMd on damaged or hostile input fails cleanly, with pyppmd in this process.

pyppmd before 1.3.3 could crash or hang on such input (``dev-docs/known-issues.md``), so
archivey needs 1.3.3 (``deps.PYPPMD_MINIMUM``) and then decodes PPMd in the caller's
process. The hostile-input tests run in a fresh interpreter so that a regression fails
the test instead of ending the session.
"""

from __future__ import annotations

import io
import random
import struct
import subprocess
import sys
import textwrap

import pytest

from archivey.config import ProcessIsolation
from archivey.exceptions import TruncatedError
from archivey.internal.config import StreamConfig
from archivey.internal.streams.codecs import Codec, CodecParams, open_codec_stream
from tests.conftest import requires
from tests.test_ppmd_raw_streams import (
    _MEM,
    _ORDER,
    _encode_ppmd7,
    _run_ppmd_child,
)

pytestmark = [
    requires("pyppmd"),
    # archivey-speedups' decoder is tried first.
    pytest.mark.usefixtures("ppmd_through_pyppmd"),
]


def _params(variant: int, packed_len: int, unpack_size: int | None) -> CodecParams:
    if variant == 7:
        return CodecParams(
            properties=struct.pack("<BL", _ORDER, _MEM),
            unpack_size=unpack_size,
            pack_size=packed_len,
        )
    return CodecParams(
        ppmd_order=_ORDER,
        ppmd_mem_size=_MEM,
        unpack_size=unpack_size,
        pack_size=packed_len,
    )


@pytest.mark.parametrize("variant", [7, 8])
def test_random_input_raises_and_never_crashes(variant: int) -> None:
    """Random bytes (a wrong key, a hostile member) raise an archivey error.

    Every input starts with a zero byte, so PPMd7's range decoder accepts it and the
    model decodes garbage until it reaches an end. Reads alternate between ``read()``
    and 4 KiB ``read(n)``.
    """
    _run_ppmd_child(
        textwrap.dedent(
            f"""\
            import io, random
            from archivey.exceptions import ArchiveyError
            from archivey.internal.streams.codecs import Codec, open_codec_stream
            from tests.test_ppmd_hostile_input import _params

            decoded_cleanly = 0
            for seed in range(40):
                data = b"\\\\0" + random.Random(seed).randbytes(128 * 1024 - 1)
                params = _params({variant}, len(data), 2 * len(data))
                try:
                    with open_codec_stream(
                        Codec.PPMD, io.BytesIO(data), params=params
                    ) as stream:
                        if seed % 2:
                            stream.read()
                        else:
                            while stream.read(4096):
                                pass
                except ArchiveyError:
                    pass
                else:
                    decoded_cleanly += 1
            # Twice the input's size is never what random bytes decode to.
            assert decoded_cleanly == 0, decoded_cleanly
            print("ok")
            """
        ),
        timeout=180.0,
    )


# A long run of one byte compresses to a long run of zero bytes, and a chunk boundary
# inside it raises pyppmd's ``eof`` on a valid stream (it never clears). A decoder that
# took "short at eof" as the end mid-member cut this member short.
# Its compressed size, about 200 KB, is several 64 KiB reads.
_ZERO_RUN = (
    random.Random(7).randbytes(100_000)
    + bytes(600_000)
    + random.Random(8).randbytes(100_000)
)


@pytest.mark.parametrize("read_size", [-1, 1000, 65536])
def test_valid_member_with_zero_runs_decodes_in_full(read_size: int) -> None:
    """PPMd7 only: pyppmd's own PPMd8 encoder cannot round-trip this payload (its
    decoder reports corruption on the encoder's output), while a 7-Zip-written ZIP
    PPMd member of it reads back intact."""
    packed = _encode_ppmd7(_ZERO_RUN)
    params = _params(7, len(packed), len(_ZERO_RUN))
    with open_codec_stream(Codec.PPMD, io.BytesIO(packed), params=params) as stream:
        if read_size < 0:
            got = stream.read()
        else:
            parts = []
            while chunk := stream.read(read_size):
                parts.append(chunk)
            got = b"".join(parts)
    assert got == _ZERO_RUN


def test_truncated_member_returns_its_prefix_then_raises() -> None:
    """A member cut short: ``flush`` returns the first 64 KiB of output and the stream
    drains the rest, so a chunked reader still gets everything the truncated input
    decodes to (well past 64 KiB here) before ``TruncatedError``.
    """
    payload, packed, cut = _truncated_text_member()
    params = _params(7, len(packed), len(payload))
    got = bytearray()
    with (
        open_codec_stream(Codec.PPMD, io.BytesIO(cut), params=params) as stream,
        pytest.raises(TruncatedError),
    ):
        while chunk := stream.read(4096):
            got += chunk
    assert len(got) > 65536
    assert bytes(got) == payload[: len(got)]


def _truncated_text_member() -> tuple[bytes, bytes, bytes]:
    """``(payload, packed, cut)``: a text member and its first three quarters."""
    rng = random.Random(9)
    words = [rng.randbytes(6).hex().encode() for _ in range(20_000)]
    payload = b" ".join(rng.choice(words) for _ in range(60_000))  # ~780 KB of text
    packed = _encode_ppmd7(payload)
    return payload, packed, packed[: len(packed) * 3 // 4]


@pytest.mark.parametrize("isolation", list(ProcessIsolation))
def test_a_member_decodes_here_and_starts_no_child(
    monkeypatch: pytest.MonkeyPatch, isolation: ProcessIsolation
) -> None:
    def no_child(*args: object, **kwargs: object) -> None:
        raise AssertionError("no child process may be started")

    monkeypatch.setattr(subprocess, "Popen", no_child)
    packed = _encode_ppmd7(_ZERO_RUN)
    params = _params(7, len(packed), len(_ZERO_RUN))
    config = StreamConfig(process_isolation=isolation)
    with open_codec_stream(
        Codec.PPMD, io.BytesIO(packed), params=params, config=config
    ) as stream:
        assert stream.read(10) == _ZERO_RUN[:10]
        assert stream.read() == _ZERO_RUN[10:]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is enforced on Linux"
)
@pytest.mark.parametrize("variant", [7, 8])
def test_a_model_past_the_address_space_is_a_shortage(variant: int) -> None:
    """pyppmd 1.3.1 aborted the process when it could not allocate the model; 1.3.3
    raises ``MemoryError``. The limit leaves half the model's 1 GiB, counted from what
    the process has, since a free-threaded interpreter reserves over 1 GiB."""
    _run_ppmd_child(
        textwrap.dedent(
            f"""\
            import io, resource, struct
            from archivey.exceptions import ResourceUnavailableError
            from archivey.internal.streams.codecs import (
                Codec, CodecParams, open_codec_stream,
            )
            import pyppmd

            model = (
                dict(properties=struct.pack("<BL", 6, 1 << 30))
                if {variant} == 7
                else dict(ppmd_order=6, ppmd_mem_size=1 << 30)
            )
            params = CodecParams(unpack_size=10, pack_size=20, **model)
            with open("/proc/self/statm") as statm:
                limit = int(statm.read().split()[0]) * resource.getpagesize()
            limit += 512 << 20
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
            with open_codec_stream(
                Codec.PPMD, io.BytesIO(bytes(20)), params=params
            ) as stream:
                for _ in range(2):  # the refusal sticks
                    try:
                        stream.read(10)
                    except ResourceUnavailableError as exc:
                        assert "mem_size=1073741824" in str(exc), exc
                    else:
                        raise SystemExit("expected ResourceUnavailableError")
            print("ok")
            """
        )
    )
