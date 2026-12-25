"""The ZipCrypto decrypt loop against the textbook cipher in :mod:`tests.zipcrypto`.

The Python twin's ``zipcrypto.Decryptor.decrypt`` rewrites the APPNOTE §6.1
arithmetic for speed (a keystream lookup table, ``k0`` held as two parts). These tests
pin it to the plain formula the fixture writer encrypts with, across call boundaries
and the internal chunk size.
"""

from __future__ import annotations

import io
import random
import zipfile
from typing import Any, cast

import pytest

from archivey import open_archive
from archivey.internal.backends.zip import zipcrypto as zip_backend
from archivey.internal.kernels.python import zipcrypto
from archivey.internal.streams.native_memory import ZLIB_COPY_LEAKS
from archivey.types import OptionalLibrary
from tests.streams_util import NonSeekableBytesIO
from tests.zipcrypto import _encrypt, _Keys, build_zipcrypto_zip


def test_keystream_table_matches_formula() -> None:
    keys = _Keys(b"")
    table = zipcrypto._keystream_table()
    for k2 in range(0x10000):
        keys.k2 = k2 | 0x5A5A0000  # high bits must not matter
        assert table[k2] == keys.keystream_byte()


@pytest.mark.parametrize("password", [b"", b"x", b"correct horse battery staple"])
def test_password_setup_matches_formula(password: bytes) -> None:
    ours, ref = zipcrypto.Decryptor(password), _Keys(password)
    assert (ours.k0, ours.k1, ours.k2) == (ref.k0, ref.k1, ref.k2)


@pytest.mark.parametrize(
    "split_sizes",
    [
        [0, 1, 11, 1],
        [zipcrypto._DECRYPT_CHUNK - 1, 2, zipcrypto._DECRYPT_CHUNK + 1],
        [3 * zipcrypto._DECRYPT_CHUNK + 5],
    ],
)
def test_decrypt_across_calls_matches_encrypt(split_sizes: list[int]) -> None:
    rng = random.Random(len(split_sizes))
    payload = rng.randbytes(sum(split_sizes))
    ciphertext = _encrypt(b"pw", 0x42, payload)

    # The Python cipher, whose key words are compared below.
    keys, check = zip_backend.keys_after_header(
        b"pw", ciphertext, frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
    )
    assert isinstance(keys, zipcrypto.Decryptor)
    assert check == 0x42
    body = ciphertext[zip_backend.ZIPCRYPTO_HEADER_LEN :]
    pieces, pos = [], 0
    for size in split_sizes:
        pieces.append(keys.decrypt(body[pos : pos + size]))
        pos += size
    assert b"".join(pieces) == payload

    ref = _Keys(b"pw")
    for b in (*bytes(range(11)), 0x42, *payload):
        ref.update(b)
    assert (keys.k0, keys.k1, keys.k2) == (ref.k0, ref.k1, ref.k2)


class _CountingKeys:
    """A decryptor that counts the bytes it and its copies decrypt."""

    def __init__(self, keys: Any, count: list[int]) -> None:
        self._keys, self._count = keys, count

    def decrypt(self, data: bytes) -> bytes:
        self._count[0] += len(data)
        return self._keys.decrypt(data)

    def copy(self) -> _CountingKeys:
        return _CountingKeys(self._keys.copy(), self._count)


def _member(payload: bytes, source_type: type = io.BytesIO) -> tuple[Any, list[int]]:
    """``payload``'s decrypt stream, and the count of bytes it decrypted."""
    ciphertext = _encrypt(b"pw", 0x42, payload)
    keys, _ = zip_backend.keys_after_header(b"pw", ciphertext)
    source = source_type(ciphertext)
    source.read(zip_backend.ZIPCRYPTO_HEADER_LEN)
    count = [0]
    stream = zip_backend.ZipCryptoDecryptStream(
        source, cast("Any", _CountingKeys(keys, count)), length=len(payload)
    )
    return stream, count


def test_a_seek_decrypts_from_the_kept_state_before_its_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(zip_backend, "_STATE_SPACING", 1000)
    payload = random.Random(1).randbytes(20_500)
    stream, count = _member(payload)
    # In pieces that end before, at and past the places a state is kept.
    assert b"".join(iter(lambda: stream.read(700), b"")) == payload
    assert count == [len(payload)]
    for at in (20_499, 1000, 999, 12_345, 0, 20_000):
        count[0] = 0
        assert stream.seek(at) == at
        assert stream.read(10) == payload[at : at + 10]
        assert count[0] <= 1010
    assert stream.seek(7) == 7
    assert stream.read() == payload[7:]


def test_a_short_seek_forward_decrypts_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not back from the kept state, which is further away."""
    monkeypatch.setattr(zip_backend, "_STATE_SPACING", 1000)
    payload = random.Random(2).randbytes(5000)
    stream, count = _member(payload)
    stream.read(1900)
    count[0] = 0
    stream.seek(1950)
    assert stream.read(10) == payload[1950:1960]
    assert count == [60]


def test_the_kept_states_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(zip_backend, "_STATE_SPACING", 10)
    monkeypatch.setattr(zip_backend, "_MAX_STATES", 8)
    payload = random.Random(3).randbytes(3000)
    stream, count = _member(payload)
    assert stream.read() == payload
    assert 4 <= len(stream._states) <= 8
    assert stream._state_at == [i * stream._spacing for i in range(len(stream._states))]
    for at in random.Random(4).choices(range(3000), k=50):
        count[0] = 0
        stream.seek(at)
        assert stream.read(5) == payload[at : at + 5]
        assert count[0] <= 2 * stream._spacing + 5


def test_a_source_that_cannot_seek_keeps_no_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(zip_backend, "_STATE_SPACING", 10)
    payload = bytes(range(100))
    stream, _ = _member(payload, NonSeekableBytesIO)
    assert stream.read() == payload
    assert len(stream._states) == 1


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_a_member_that_was_read_jumps_both_ways(
    monkeypatch: pytest.MonkeyPatch, compression: int
) -> None:
    """Every layer over the decrypt stage passes on where it can start from."""
    decrypted = [0]
    decrypt = zip_backend.ZipCryptoDecryptStream._decrypt

    def counted(self: zip_backend.ZipCryptoDecryptStream, data: bytes) -> bytes:
        decrypted[0] += len(data)
        return decrypt(self, data)

    monkeypatch.setattr(zip_backend.ZipCryptoDecryptStream, "_decrypt", counted)
    payload = random.Random(5).randbytes(4_000_000)
    blob = build_zipcrypto_zip(b"pw", b"a.bin", payload, compression=compression)
    # Stored: one spacing. Compressed: from a zlib restart point, about every MiB, or
    # from the start where zlib gives none (PyPy, whose ``copy()`` leaks).
    if compression == zipfile.ZIP_STORED:
        most = 80_000
    else:
        most = len(blob) if ZLIB_COPY_LEAKS else 1_600_000
    with (
        open_archive(io.BytesIO(blob), password=b"pw", seekable_members=True) as reader,
        reader.open("a.bin") as stream,
    ):
        assert stream.read() == payload
        for at in (100_000, 3_900_000, 1_200_000, 3_000_000):
            decrypted[0] = 0
            stream.seek(at)
            assert stream.read(10) == payload[at : at + 10]
            assert decrypted[0] <= most


def test_a_deflate_restart_point_is_a_kept_cipher_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A jump in a compressed member decrypts nothing before the decoder's own restart
    point: both distances come from the decoder's feed size."""
    landings: list[tuple[int, bool]] = []
    seek = zip_backend.ZipCryptoDecryptStream.seek

    def recorded(
        self: zip_backend.ZipCryptoDecryptStream, offset: int, whence: int = 0, /
    ) -> int:
        at = seek(self, offset, whence)
        landings.append((at, at in self._state_at))
        return at

    monkeypatch.setattr(zip_backend.ZipCryptoDecryptStream, "seek", recorded)
    payload = random.Random(6).randbytes(4_000_000)
    blob = build_zipcrypto_zip(
        b"pw", b"a.bin", payload, compression=zipfile.ZIP_DEFLATED
    )
    with (
        open_archive(io.BytesIO(blob), password=b"pw", seekable_members=True) as reader,
        reader.open("a.bin") as stream,
    ):
        assert stream.read() == payload
        landings.clear()
        for at in (3_500_000, 1_200_000, 2_600_000):
            stream.seek(at)
            assert stream.read(10) == payload[at : at + 10]
    assert landings
    assert all(kept for _, kept in landings), landings
    if not ZLIB_COPY_LEAKS:  # else (PyPy) zlib has no restart point but the start
        assert any(at > 0 for at, _ in landings)
