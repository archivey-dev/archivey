"""Traditional ZipCrypto (PKWARE) stream cipher.

The decrypt stage of the ZIP member pipeline (:class:`ZipCryptoDecryptStream`, ahead of
the shared codec layer) and multi-candidate password confirmation for STORED members
(parallel CRC over raw ciphertext). Independent of :mod:`zipfile`'s private
``_ZipDecrypter``.

APPNOTE.txt §6.1: a 96-bit key state seeded from the password, a 12-byte
encryption header whose final plaintext byte is the verification value, then
payload bytes, each XORed with a keystream byte derived from the evolving state.
"""

from __future__ import annotations

import io
import zlib
from bisect import bisect_right
from collections.abc import Sequence
from typing import BinaryIO

from archivey.internal import kernels
from archivey.internal.excluded_libraries import (
    NO_EXCLUSIONS,
    LibrariesOff,
)
from archivey.internal.kernels import ZipCryptoDecryptor
from archivey.internal.overrides import override
from archivey.internal.streams.decompressor_stream import FEED_SLICE
from archivey.internal.streams.streamtools import (
    ReadOnlyIOStream,
    resolve_seek,
)
from archivey.internal.streams.streamtools.kept import KeptBytes, read_exact_keeping

#: Length of the encryption header in front of every ZipCrypto member's data.
ZIPCRYPTO_HEADER_LEN = 12


def new_keys(
    password: bytes, excluded: LibrariesOff = NO_EXCLUSIONS
) -> ZipCryptoDecryptor:
    """The key state for ``password``, as ``excluded`` allows
    (:func:`archivey.internal.kernels.zipcrypto`)."""
    return kernels.zipcrypto(excluded).Decryptor(password)


def keys_after_header(
    password: bytes,
    header_ciphertext: bytes,
    excluded: LibrariesOff = NO_EXCLUSIONS,
) -> tuple[ZipCryptoDecryptor, int]:
    """Decrypt the 12-byte header; return the state after it and its last plaintext byte.

    The last byte is the check byte a correct password reproduces.
    """
    keys = new_keys(password, excluded)
    plain = keys.decrypt(header_ciphertext[:ZIPCRYPTO_HEADER_LEN])
    return keys, plain[-1]


def password_matches_check_byte(
    password: bytes,
    header_ciphertext: bytes,
    check_byte: int,
    excluded: LibrariesOff = NO_EXCLUSIONS,
) -> bool:
    """Whether ``password`` satisfies ZipCrypto's 1-byte header check.

    ``header_ciphertext`` must be the first 12 encrypted bytes of the member.
    """
    if len(header_ciphertext) < ZIPCRYPTO_HEADER_LEN:
        return False
    _, plain_last = keys_after_header(password, header_ciphertext, excluded)
    return plain_last == check_byte


def parallel_plaintext_crc32(
    passwords: Sequence[bytes],
    header_ciphertext: bytes,
    body: BinaryIO,
    *,
    chunk_size: int = 64 * 1024,
    excluded: LibrariesOff = NO_EXCLUSIONS,
) -> list[tuple[bytes, int]]:
    """Decrypt ``body`` with each password in parallel; return ``(password, crc32)``.

    ``body`` is the ZipCrypto ciphertext *after* the 12-byte encryption header: a stream
    over the member's payload positioned after that header; this function only reads
    forward. Constant memory beyond the current chunk: one ZipCrypto state and running
    CRC per candidate. Candidate order is preserved (ties resolved by the caller via
    first match).
    """
    states = [
        keys_after_header(password, header_ciphertext, excluded)[0]
        for password in passwords
    ]
    crcs = [0] * len(states)
    while True:
        chunk = body.read(chunk_size)
        if not chunk:
            break
        for i, keys in enumerate(states):
            crcs[i] = zlib.crc32(keys.decrypt(chunk), crcs[i])
    return [
        (password, crc & 0xFFFFFFFF)
        for password, crc in zip(passwords, crcs, strict=True)
    ]


# How far apart ZipCryptoDecryptStream keeps the cipher's state at first, and how many
# states it keeps: past that it drops every second one and doubles the distance. The
# pure-Python cipher takes about 40 ms for 64 KiB.
#
# The first distance is the decoder's feed size, because a Deflate restart point sits at
# a multiple of it: a jump in a Deflate member then starts at a kept state and decrypts
# nothing the decoder does not need. Other codecs' restart points fall wherever their
# blocks start, and past ``_MAX_STATES`` the states are further apart, so those jumps
# may decrypt up to one distance more.
_STATE_SPACING = FEED_SLICE
_MAX_STATES = 4096


class ZipCryptoDecryptStream(ReadOnlyIOStream):
    """The plaintext of one ZipCrypto member body: the decrypt stage ahead of the codec.

    ``source`` is the member's payload positioned just after the 12-byte header, ``keys``
    the cipher state after that header (:func:`keys_after_header`), and ``length`` the
    body's declared length (the member's compressed size less the header). Positions
    are plaintext offsets from the start of the body, which is the ciphertext offset
    too: ZipCrypto adds no bytes past the header.

    The cipher state depends on every earlier byte. Over a source that can seek, the
    stream keeps the state at every ``_STATE_SPACING`` bytes it decrypted, and a seek
    decrypts from the last one before its target: a seek past everything read so far
    decrypts all it skips. Seek positions follow
    :class:`~archivey.internal.streams.streamtools.SlicingStream` (and ``BytesIO``):
    only a negative ``SEEK_SET`` raises, a relative seek below 0 clamps to 0, and a
    seek past the end returns the requested position, where reads return ``b""``.
    ``read(n)`` is full-count: ``n`` bytes or what is left before the source ends.
    Close owns ``source``.
    """

    def __init__(
        self, source: BinaryIO, keys: ZipCryptoDecryptor, *, length: int
    ) -> None:
        # First: close() reads it, and IOBase.__del__ runs close() on a refused instance.
        self._source = source
        super().__init__()
        self._length = length
        self._keys = keys
        # The kept states: ``_states[i]`` is the cipher's before byte ``_state_at[i]``,
        # a multiple of ``_spacing``. ``_keep_at`` is where the next one is due.
        self._state_at = [0]
        self._states = [keys.copy()]
        self._spacing = _STATE_SPACING
        self._keep_at = _STATE_SPACING
        self._keeps_states = source.seekable()
        self._pos = 0  # bytes decrypted so far
        self._logical = 0  # the caller's position; past ``_pos`` only after a seek
        self._origin = source.tell() if self._keeps_states else 0
        # Ciphertext a failed read took: not decrypted, and not in ``_pos``.
        self._kept = KeptBytes()

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0 or self._logical != self._pos:
            return b""
        data = read_exact_keeping(self._kept, self._source, -1 if n is None else n)
        if not data:
            return b""
        plain = self._decrypt(data)
        self._logical = self._pos
        return plain

    def _decrypt(self, data: bytes) -> bytes:
        """``data``, the ciphertext at ``_pos``, decrypted, keeping the states due in
        it."""
        end = self._pos + len(data)
        if not self._keeps_states or end < self._keep_at:
            self._pos = end
            return self._keys.decrypt(data)
        parts = []
        rest = memoryview(data)
        while self._keep_at <= end:
            step = self._keep_at - self._pos
            parts.append(self._keys.decrypt(rest[:step]))
            rest = rest[step:]
            self._pos = self._keep_at
            self._keep_state()
        if rest:
            parts.append(self._keys.decrypt(rest))
            self._pos = end
        return b"".join(parts)

    def _keep_state(self) -> None:
        """Keep the state at ``_pos``, which is ``_keep_at``."""
        self._state_at.append(self._pos)
        self._states.append(self._keys.copy())
        if len(self._states) > _MAX_STATES:
            del self._state_at[1::2], self._states[1::2]
            self._spacing *= 2
        self._keep_at = self._state_at[-1] + self._spacing

    def _go_to_state(self, target: int) -> None:
        """Move to the last kept state at or before ``target``, unless decrypting on
        from ``_pos`` is no further."""
        index = bisect_right(self._state_at, target) - 1
        at = self._state_at[index]
        if at <= self._pos <= target:
            return
        self._source.seek(self._origin + at)
        self._keys = self._states[index].copy()
        self._kept.data = b""
        self._pos = at

    def nearest_resume_offset(self, target: int) -> int | None:
        """The last kept state at or before ``target``."""
        if not self._keeps_states:
            return None
        return self._state_at[bisect_right(self._state_at, max(target, 0)) - 1]

    @override
    def seekable(self) -> bool:
        return self._source.seekable()

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._logical

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        target = resolve_seek(
            offset, whence, pos=self._logical, end=lambda: self._length
        )
        reach = min(target, self._length)
        if self._keeps_states or reach < self._pos:
            self._go_to_state(reach)
        self._logical = self._pos
        while self._pos < reach:
            if not self.read(min(64 * 1024, reach - self._pos)):
                break  # the source ended early; reads from here return b""
        self._logical = target
        return target

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._source.close()
        finally:
            super().close()
