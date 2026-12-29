"""RAR key derivation and header decryption.

The password normalisation RAR3 and RAR5 apply, their key-derivation functions
(RAR3's SHA-1 S2K, RAR5's PBKDF2-HMAC-SHA256) behind a per-reader cache, the AES-CBC
stream that decrypts an encrypted header, and RAR5's ``ConvertHashToMAC``. The header
walks (``rar.rar3``, ``rar.rar5``) and the reader (``rar.reader``) call these.

RAR3 SHA-1 / string-to-key are adapted from ``rarfile`` 4.3
(https://github.com/markokr/rarfile), Copyright (c) 2005-2024 Marko Kreen, used under
the ISC License (see the notice at the bottom of this file).
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import struct
from collections.abc import Callable
from hashlib import pbkdf2_hmac
from typing import BinaryIO

from archivey.exceptions import CorruptionError
from archivey.internal.config import KeyDerivationBudget
from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.password import wrong_password_error
from archivey.internal.streams.crypto import AesParams, open_aes_decrypt_stage
from archivey.internal.streams.streamtools import read_exact

_RAR_MAX_PASSWORD = 127
_RAR_MAX_KDF_SHIFT = 24
# RAR3's fixed key-derivation cost: 16 x 0x4000 SHA-1 rounds in ``_rar3_s2k``.
_RAR3_KDF_ROUNDS = 16 * 0x4000


_NO_UNICODE_FORM = (
    "Wrong password: it has no Unicode form, so it cannot be a RAR password"
)


def _normalize_password_utf8(password: str | bytes) -> bytes:
    """RAR5 password normalization: UTF-16LE truncate → UTF-8.

    The truncation counts UTF-16 code units, so a password whose last kept unit is
    the first half of a surrogate pair has no UTF-8 form. That is typed like the
    ``bytes`` case in :func:`_normalize_password_utf16le`: a wrong candidate.
    """
    wstr = _normalize_password_utf16le(password)
    try:
        return wstr.decode("utf-16le").encode("utf8")
    except UnicodeError:
        raise wrong_password_error(_NO_UNICODE_FORM) from None


def _normalize_password_utf16le(password: str | bytes) -> bytes:
    """The password as RAR hashes it: UTF-16LE, truncated to the format's maximum.

    A ``bytes`` candidate that is not UTF-8 has no Unicode form, so it cannot be any
    RAR password: it is a wrong password, and the candidate loop moves on to the next
    one, as the member path already does.
    """
    try:
        pwd = password.decode("utf8") if isinstance(password, bytes) else password
        wstr = pwd.encode("utf-16le")
    except UnicodeError:
        raise wrong_password_error(_NO_UNICODE_FORM) from None
    return wstr[: _RAR_MAX_PASSWORD * 2]


def _rar3_password_forms(password: str | bytes) -> tuple[bytes, ...]:
    """The byte strings a RAR 2.9-4 writer may have hashed for ``password``.

    RARLAB's programs hash one 16-bit unit for each ``wchar_t``. Where that is 32 bits
    wide (Linux, macOS), a character above U+FFFF gives its low 16 bits; a program with
    16-bit characters (Windows) gives its two UTF-16 units. The first was measured with
    ``rar`` 6.23 and ``unrar`` 7.00 on Linux, the second was not. Every other password
    has the one form.
    """
    utf16 = _normalize_password_utf16le(password)
    text = password.decode("utf8") if isinstance(password, bytes) else password
    if all(ord(char) <= 0xFFFF for char in text):
        return (utf16,)
    units = [ord(char) & 0xFFFF for char in text[:_RAR_MAX_PASSWORD]]
    return utf16, struct.pack(f"<{len(units)}H", *units)


def aes_cbc_decrypt(
    ciphertext: bytes, key: bytes, iv: bytes, excluded: LibrariesOff
) -> bytes:
    """``ciphertext``, whole AES blocks, decrypted; the padding is left in."""
    return open_aes_decrypt_stage(AesParams(key=key, iv=iv), excluded=excluded).update(
        ciphertext
    )


class _HeaderDecryptStream:
    """Decrypt one encrypted RAR header with AES-CBC.

    Each encrypted header is its own CBC message: RAR3 prefixes an 8-byte salt,
    RAR5 a 16-byte IV, then ciphertext padded to 16-byte blocks. ``read`` returns
    plaintext; leftover bytes in ``_buf`` are the unread tail of the last
    decrypted block. Mid-header, that tail is still-owed plaintext. After the
    walk has consumed ``header_size``, it is AES padding — not bytes this header
    still owes. Either way ``tell`` is the ciphertext cursor (see below).

    ``tell`` is the underlying **ciphertext** cursor, including unread leftover.
    After a full header read, ``data_offset`` needs that position so the next
    salt/IV (or packed data) starts on a block boundary. Subtracting
    ``len(_buf)`` would report the logical plaintext offset and land inside the
    padding; the next header then decrypts as garbage.

    There is no ``seek``. CBC *can* reposition (``AesDecryptStream`` restarts
    from the preceding ciphertext block as IV), but the parser never needs it:
    after the header is consumed this wrapper is discarded and packed-data
    skips go through ``source``. ``tell`` is the ciphertext cursor rather than
    a plaintext offset. Do not prefetch plaintext and rewind — that is why
    :func:`_read_rar5_block` reads the size vint byte-at-a-time.

    Not :class:`~archivey.internal.streams.crypto.AesDecryptStream`: folding
    this class into it would take three header-only behaviours (refusing
    ``read(-1)``, flagging a cut instead of ``finalize``, and not seeking the
    shared archive handle), and each would be a flag on that class. The decrypt *stage*
    is shared; the pull stream is not. The measurement is the "Keep
    ``_HeaderDecryptStream``" row in ``dev-docs/formats/rar.md``.

    ``read`` rejects unbounded ``n < 0``. It has no per-read size cap: the
    caller already bounds the ask. RAR5 reads a header-size vint of at most 3 bytes,
    so ``hdrlen`` is under ``_RAR5_MAX_HEADER`` (2 MiB) before the body
    ``read_exact``; RAR3 ``header_size`` is a 16-bit
    field (max 65 535). A tighter 8 KiB cap here used to reject a well-formed
    header as ``wrong password?``.
    """

    def __init__(
        self,
        source: BinaryIO,
        key: bytes,
        iv: bytes,
        *,
        excluded: LibrariesOff,
    ) -> None:
        self._source = source
        self._stage = open_aes_decrypt_stage(
            AesParams(key=key, iv=iv), excluded=excluded
        )
        self._buf = bytearray()
        #: Set once a read found fewer than 16 ciphertext bytes left. Whether that
        #: means the file was cut inside this header is the caller's to judge: an
        #: unproved key decrypts a garbage header size that reads to the end of
        #: the file as well.
        self.hit_eof = False

    def tell(self) -> int:
        # Ciphertext position, not plaintext-consumed. Leftover ``_buf`` is the
        # unread tail of the last decrypted block (still-owed mid-header; AES
        # padding after ``header_size``). See the class docstring. Measured:
        # every FILE header on ``encrypted_header__.rar`` /
        # ``encrypted_header__rar4.rar`` has ``header_size % 16 != 0``, and
        # ``tell() - len(_buf)`` fails the parse.
        return self._source.tell()

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            raise CorruptionError("Unbounded read on encrypted RAR header stream")
        if n <= len(self._buf):
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out
        out = bytearray(self._buf)
        self._buf.clear()
        need = n - len(out)
        while need > 0:
            # AES-CBC advances one whole block at a time: a short read must be gathered,
            # not treated as EOF, or the remaining ciphertext decrypts against the wrong
            # IV and every later header looks corrupt.
            enc = read_exact(self._source, 16)
            if len(enc) < 16:
                self.hit_eof = True
                break
            dec = self._stage.update(enc)
            if need >= len(dec):
                out.extend(dec)
                need -= len(dec)
            else:
                out.extend(dec[:need])
                self._buf.extend(dec[need:])
                need = 0
        return bytes(out)


class _Rar3Sha1:
    """SHA-1 plus the WinRAR 3.x KDF buffer-mutation bug.

    WinRAR's SHA-1 runs the message schedule in place on its 64-byte block
    buffer, then writes the expanded words back little-endian. ``hashlib.sha1``
    does not mutate its input, so the digest of *this* ``update`` is correct —
    and then, when ``data`` is a ``bytearray`` containing a complete SHA-1 block
    at a block boundary (``dpos`` skips the already-absorbed prefix), this class
    applies the same in-place corruption so the *next* ``update`` of a reused
    seed matches WinRAR.

    RAR3 string-to-key hashes the same ``password + salt`` seed 0x4000×16
    times. Mutation is not "the first time the seed crosses 64 bytes": it
    fires only when this ``update`` contains a complete SHA-1 block at a
    hasher block boundary (``dpos + 64 <= len(data)``). A 65-byte seed never
    satisfies that, even though ``len(data) > 64``; a 128-byte seed does on
    the first call. Seed ≤ 64 bytes (including the 8-byte salt) never enters
    ``_corrupt``. Ported from ``rarfile`` 4.3 ``Rar3Sha1``; there is no
    non-buggy caller.
    """

    _BLK_BE = struct.Struct(b">16L")
    _BLK_LE = struct.Struct(b"<16L")
    block_size = 64

    def __init__(self) -> None:
        self._md = hashlib.sha1()
        self._nbytes = 0

    def update(self, data: bytes | bytearray) -> None:
        self._md.update(data)
        bufpos = self._nbytes & 63
        self._nbytes += len(data)
        if len(data) > 64:
            # Unrar's hash_process memcpy's the first ``64 - bufpos`` bytes
            # into its own ``ctx->buffer`` and transforms *there*, so the
            # caller's prefix is never rewritten. That includes ``bufpos ==
            # 0``: a whole first block is copied internally, not "no prefix".
            # Only later ``hash_transform(state, &data[i])`` calls mutate the
            # caller's buffer in place. ``dpos`` is that first in-place block.
            dpos = self.block_size - bufpos
            while dpos + self.block_size <= len(data):
                self._corrupt(data, dpos)
                dpos += self.block_size

    def digest(self) -> bytes:
        return self._md.digest()

    def _corrupt(self, data: bytes | bytearray, dpos: int) -> None:
        if not isinstance(data, bytearray):
            raise TypeError(
                "_Rar3Sha1 needs a mutable seed: the WinRAR KDF mutates its "
                "block buffer in place, and a bytes seed silently derives a "
                "different key."
            )
        ws = list(self._BLK_BE.unpack_from(data, dpos))
        for t in range(16, 80):
            tmp = (
                ws[(t - 3) & 15]
                ^ ws[(t - 8) & 15]
                ^ ws[(t - 14) & 15]
                ^ ws[(t - 16) & 15]
            )
            ws[t & 15] = ((tmp << 1) | (tmp >> 31)) & 0xFFFFFFFF
        self._BLK_LE.pack_into(data, dpos, *ws)


def _rar3_s2k(password: str | bytes, salt: bytes) -> tuple[bytes, bytes]:
    """Derive AES-128 key + IV for RAR3 header/file encryption.

    Uses :class:`_Rar3Sha1` so a long ``password + salt`` seed is mutated between
    rounds the way WinRAR's SHA-1 mutates its block buffer.
    """
    return _rar3_key_iv(_normalize_password_utf16le(password), salt)


def _rar3_key_iv(wstr: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """:func:`_rar3_s2k` for a password already in UTF-16LE."""
    if len(wstr) + len(salt) <= _Rar3Sha1.block_size:
        digest, iv = _rar3_rounds_plain(wstr + salt)
    else:
        digest, iv = _rar3_rounds_mutating(bytearray(wstr + salt))
    key_le = struct.pack("<LLLL", *struct.unpack(">LLLL", digest[:16]))
    return key_le, iv


def _rar3_rounds_plain(seed: bytes) -> tuple[bytes, bytes]:
    """The final digest and the IV for a seed :class:`_Rar3Sha1` never mutates (at most
    one SHA-1 block, so a password of up to 28 UTF-16 units).

    Hashes many rounds per call and runs no Python function per round. Speed is one
    reason. The other is that CPython keeps Python frames in 16 KiB chunks and frees a
    chunk when the frame that opened it returns: at some call depths a call per round
    maps and unmaps memory each time, which made one derivation about 20 times slower.
    """
    h = hashlib.sha1()
    iv = bytearray()
    for start in range(0, _RAR3_KDF_ROUNDS, 0x4000):
        rounds = [seed + struct.pack("<L", n)[:3] for n in range(start, start + 0x4000)]
        h.update(rounds[0])
        iv.append(h.digest()[19])
        h.update(b"".join(rounds[1:]))
    return h.digest(), bytes(iv)


def _rar3_rounds_mutating(seed: bytearray) -> tuple[bytes, bytes]:
    """:func:`_rar3_rounds_plain` for a seed of any length, one round at a time, because
    a round can change the seed the next one hashes."""
    h = _Rar3Sha1()
    iv = bytearray()
    for n in range(_RAR3_KDF_ROUNDS):
        h.update(seed)
        h.update(struct.pack("<L", n)[:3])
        if n % 0x4000 == 0:
            iv.append(h.digest()[19])
    return h.digest(), bytes(iv)


def _rar5_s2k(password: str | bytes, salt: bytes, iterations: int) -> bytes:
    """PBKDF2-HMAC-SHA256 for RAR5 (returns 32-byte AES-256 key material)."""
    return _rar5_pbkdf2(_normalize_password_utf8(password), salt, iterations)


def _rar5_pbkdf2(ustr: bytes, salt: bytes, iterations: int) -> bytes:
    """:func:`_rar5_s2k` for a password already normalized to UTF-8."""
    return pbkdf2_hmac("sha256", ustr, salt, iterations, dklen=32)


class RarKdfCache:
    """RAR key derivations, each behind a per-instance ``functools.cache``.

    RAR5's cost is the archive's choice: ``2**kdf_count`` PBKDF2 rounds, accepted up
    to ``2**24`` (about 3-4 s each). RAR3's is a fixed 2**18-round SHA-1 chain:
    ``hashlib`` batches for a password of up to 28 UTF-16 units, a Python loop for
    a longer one. RARLAB writes one salt per archiving run, so every volume of a
    header-encrypted set repeats the same derivation; without a cache each volume paid
    it again.

    The caches are built in ``__init__``, not with ``@functools.cache`` on a method:
    that one cache would live on the class, keyed on ``self``, and keep every reader,
    password and key alive until the process exits. ``RarReader`` holds one instance
    for its lifetime and passes it to every parse and member-side derivation, so the
    keys go when the reader does. :func:`parse_rar_archive` and
    :func:`parse_rar_volumes` run without a reader, which is why the cache is an
    object passed in; they make a fresh one per call when none is.

    The methods only normalize the password before the cache lookup: the reader
    passes ``bytes`` on the header walk and ``str`` on member reads, and both must
    hit one entry. Keyed by the normalized password, the salt and (RAR5) the round
    count, so a wrong candidate never answers for a right one and the three RAR5
    outputs (AES key, HashKey, PswCheck at ``+0``/``+16``/``+32`` rounds) stay
    distinct.

    UnRAR takes all three from one PBKDF2 chain, reading its state at each offset.
    Here each is a separate ``hashlib`` run, because ``pbkdf2_hmac`` returns only
    the end of the chain. A Python loop that walks the chain once and keeps all
    three measured about 40% slower than two ``hashlib`` runs (0.78 s against
    0.55 s at ``2**20`` rounds, Python 3.13), so each output is charged as its own
    derivation: a ``-p`` read through ``unrar`` pays PswCheck and HashKey, a stored
    member archivey decrypts itself pays the AES key as well, and a header-encrypted
    walk pays the header key and PswCheck.

    The caches have no size bound, and need none: an entry is added only on a miss,
    and a miss runs the derivation the caller was about to run anyway, at the
    archive's declared cost. Entries cannot grow faster than the CPU work that
    produces them, so an archive that varies its salts gains no amplification over
    the per-derivation cost it already had. Two threads racing on one entry may both
    derive it, which costs time but never a wrong key. Neither this class nor the
    cache wrappers has a ``repr`` that shows passwords or keys.

    Each miss is charged to ``budget``
    (:attr:`~archivey.config.DecoderLimits.max_key_derivation_rounds`) before it runs:
    RAR5 at its PBKDF2 round count, RAR3 at its fixed ``2**18``. The charge sits inside
    the cached function, which ``functools.cache`` calls only on a miss, so a hit costs
    nothing. Without a budget the cache charges one built from the default limits.
    """

    __slots__ = ("_rar3", "_rar3_form", "_rar5")

    def __init__(self, *, budget: KeyDerivationBudget | None = None) -> None:
        charge = budget if budget is not None else KeyDerivationBudget()

        def rar5(ustr: bytes, salt: bytes, iterations: int) -> bytes:
            charge.spend(iterations, what="RAR5 key derivation")
            return _rar5_pbkdf2(ustr, salt, iterations)

        def rar3(wstr: bytes, salt: bytes) -> tuple[bytes, bytes]:
            charge.spend(_RAR3_KDF_ROUNDS, what="RAR3 key derivation")
            return _rar3_key_iv(wstr, salt)

        self._rar5 = functools.cache(rar5)
        self._rar3 = functools.cache(rar3)
        # The form a password with more than one was proven to have (:meth:`rar3_for`).
        self._rar3_form: dict[tuple[bytes, ...], bytes] = {}

    def rar5(self, password: str | bytes, salt: bytes, iterations: int) -> bytes:
        """:func:`_rar5_s2k`, derived once per distinct input."""
        return self._rar5(_normalize_password_utf8(password), salt, iterations)

    def rar3(self, password: str | bytes, salt: bytes) -> tuple[bytes, bytes]:
        """:func:`_rar3_s2k`, derived once per distinct input. A password with more
        than one form (:func:`_rar3_password_forms`) takes the one
        :meth:`rar3_for` proved, or its UTF-16 one."""
        forms = _rar3_password_forms(password)
        return self._rar3(self._rar3_form.get(forms, forms[0]), salt)

    def rar3_for(
        self,
        password: str | bytes,
        salt: bytes,
        reads: Callable[[bytes, bytes], bool],
        *,
        proof: bool,
    ) -> tuple[bytes, bytes]:
        """:meth:`rar3` with the form of ``password`` whose ``(key, iv)`` ``reads``
        accepts; :meth:`rar3`'s own answer when it accepts none.

        ``reads`` runs only for a password with more than one form. ``proof``: what it
        accepts is no chance match, so :meth:`rar3` uses the first form proven so.
        """
        usual = self.rar3(password, salt)
        forms = _rar3_password_forms(password)
        if len(forms) == 1:
            return usual
        first = self._rar3_form.get(forms, forms[0])
        for form in (first, *(form for form in forms if form != first)):
            key, iv = self._rar3(form, salt)
            if reads(key, iv):
                if proof:
                    self._rar3_form.setdefault(forms, form)
                return key, iv
        return usual


def rar5_hash_key(
    password: str | bytes,
    salt: bytes,
    kdf_count_shift: int,
    *,
    kdf_cache: RarKdfCache | None = None,
) -> bytes:
    """Derive the RAR5 HashKey used by ``ConvertHashToMAC`` (PBKDF2 at ``(1<<kdf)+16``).

    The AES key is at ``1 << kdf_count``, HashKey at ``+16``, and PswCheck at ``+32``
    (UnRAR ``crypt5.cpp``).
    """
    if kdf_count_shift > _RAR_MAX_KDF_SHIFT:
        raise CorruptionError(f"RAR5 kdf_count too large: {kdf_count_shift}")
    derive = kdf_cache.rar5 if kdf_cache is not None else _rar5_s2k
    return derive(password, salt, (1 << kdf_count_shift) + 16)


def rar5_data_key(
    password: str | bytes,
    salt: bytes,
    kdf_count_shift: int,
    *,
    kdf_cache: RarKdfCache | None = None,
) -> bytes:
    """Derive the RAR5 AES-256 key for one member's data (PBKDF2 at ``1 << kdf``).

    The same derivation as the header key; :func:`rar5_hash_key` has the offsets of the
    other two outputs.
    """
    if kdf_count_shift > _RAR_MAX_KDF_SHIFT:
        raise CorruptionError(f"RAR5 kdf_count too large: {kdf_count_shift}")
    derive = kdf_cache.rar5 if kdf_cache is not None else _rar5_s2k
    return derive(password, salt, 1 << kdf_count_shift)


def convert_crc_to_mac(crc: int, hash_key: bytes) -> int:
    """RAR5 ``ConvertHashToMAC`` for CRC32: XOR-fold of ``HMAC-SHA256(HashKey, crc_le4)``."""
    digest = hmac.new(
        hash_key, (crc & 0xFFFFFFFF).to_bytes(4, "little"), hashlib.sha256
    ).digest()
    result = 0
    for (word,) in struct.iter_unpack("<I", digest):
        result ^= word
    return result & 0xFFFFFFFF


def convert_blake2sp_to_mac(digest: bytes, hash_key: bytes) -> bytes:
    """RAR5 ``ConvertHashToMAC`` for BLAKE2sp: ``HMAC-SHA256(HashKey, digest32)``."""
    if len(digest) != 32:
        raise ValueError(f"BLAKE2sp digest must be 32 bytes, got {len(digest)}")
    return hmac.new(hash_key, digest, hashlib.sha256).digest()


# ---------------------------------------------------------------------------
# ISC License notice for algorithms adapted from rarfile
# (RAR3 SHA-1 / string-to-key above)
# ---------------------------------------------------------------------------
#
# Copyright (c) 2005-2024 Marko Kreen <markokr@gmail.com>
#
# Permission to use, copy, modify, and/or distribute this software for any
# purpose with or without fee is hereby granted, provided that the above
# copyright notice and this permission notice appear in all copies.
#
# THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
# WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
# MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
# ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
# WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
# ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
# OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
