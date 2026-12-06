"""WinZip AES (AE-1 / AE-2) decryption for ZIP members.

Wire format (APPNOTE / WinZip AE-x)::

    [salt][pw_verify(2)][AES-CTR ciphertext][HMAC-SHA1(10)]

The member's ``compress_type`` is 99; extra field ``0x9901`` carries vendor version
(AE-1=1 / AE-2=2), strength (1/2/3 → 128/192/256), and the actual compression method.
Key material is PBKDF2-HMAC-SHA1(password, salt, 1000) → enc_key ‖ auth_key ‖ pw_verify.
CTR uses a little-endian counter starting at 1 (no nonce). HMAC covers ciphertext only.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import struct
from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO, NamedTuple

from archivey.exceptions import (
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.excluded_libraries import NO_EXCLUSIONS
from archivey.internal.overrides import override
from archivey.internal.password import wrong_password_error
from archivey.internal.streams.crypto import (
    CRYPTO_PACKAGE,
    AesCtrParams,
    KeystreamStage,
    _crypto_available,
    crypto_missing,
    open_aes_ctr_stage,
)
from archivey.internal.streams.streamtools import (
    DelegatingStream,
    ReadOnlyIOStream,
    read_exact,
    resolve_seek,
)
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    read_blocking,
)
from archivey.internal.streams.verification import VerificationProofs
from archivey.types import OptionalLibrary

# The wrong-password message of every ZIP decrypt path (ZipCrypto and WinZip AES), so
# the paths cannot drift apart.
ZIP_WRONG_PASSWORD_MSG = "Wrong password for this ZIP member"

# WinZip AES extra-field header id.
_AES_EXTRA_ID = 0x9901
_HMAC_LEN = 10
_PBKDF2_ITERS = 1000
#: What :class:`WinZipAesForwardStream` reads from its source at once. A caller that
#: sizes ``hold_back`` from how far its own reads run ahead adds this.
FORWARD_READ = 1 << 16


@dataclass(frozen=True)
class WinZipAesInfo:
    """Parsed AE-x parameters from extra field ``0x9901``."""

    vendor_version: int  # 1 = AE-1, 2 = AE-2
    strength: int  # 1 / 2 / 3 → 128 / 192 / 256 bits
    actual_method: int  # underlying ZIP compression method id

    @property
    def key_bits(self) -> int:
        return {1: 128, 2: 192, 3: 256}[self.strength]

    @property
    def key_len(self) -> int:
        return self.key_bits // 8

    @property
    def salt_len(self) -> int:
        return self.key_bits // 16

    @property
    def is_ae2(self) -> bool:
        return self.vendor_version == 2


_FIELD_HEADER = struct.Struct("<HH")
_new_tuple = tuple.__new__


class ExtraField(NamedTuple):
    # Also built positionally (split_extra_fields); test_zip_aes pins this order.
    tag: int
    data: bytes
    complete: bool  # False: the declared size ran past the end of the blob


def iter_extra_fields(extra: bytes) -> Iterator[ExtraField]:
    """Yield each field of a ZIP extra-field blob lazily, as
    :func:`split_extra_fields` returns them.

    For callers that stop at the first match (the ZIP64 and AES probes): a blob can
    hold 16 000 fields, and splitting all of them to find the first costs thousands of
    times more. ``test_zip_aes`` checks that the two walks agree.
    """
    end_of_blob = len(extra)
    pos = 0
    while pos + 4 <= end_of_blob:
        tag, size = _FIELD_HEADER.unpack_from(extra, pos)
        start = pos + 4
        pos = start + size
        yield ExtraField(tag, extra[start:pos], pos <= end_of_blob)


def split_extra_fields(extra: bytes) -> tuple[ExtraField, ...]:
    """Every field of a ZIP extra-field blob, AES or not.

    It is the walk every ZIP extra-field parser that reads all the fields uses;
    :func:`iter_extra_fields` is its lazy twin for callers that stop early. Both live
    here rather than in ``zip.reader`` because ``zip.reader`` imports this module, so
    the reverse import would be a cycle. The listing splits a member's blob once and
    reads the fields for its name, times, owner and leftovers.

    A last field whose declared size runs past the blob comes back with the bytes
    that are there and ``complete`` false; each caller decides what that means (the
    Unicode Path field reports it as malformed). Trailing bytes too short for a header
    are ignored.
    """
    if not extra:
        return ()
    fields: list[ExtraField] = []
    end_of_blob = len(extra)
    pos = 0
    while pos + 4 <= end_of_blob:
        tag, size = _FIELD_HEADER.unpack_from(extra, pos)
        start = pos + 4
        pos = start + size
        # tuple.__new__ directly: the NamedTuple constructor adds a Python call. The
        # order is ExtraField's, pinned by test_zip_aes.
        fields.append(
            _new_tuple(  # pyrefly: ignore[bad-specialization]  # a NamedTuple is a tuple
                ExtraField, (tag, extra[start:pos], pos <= end_of_blob)
            )
        )
    return tuple(fields)


def aes_record_differences(
    local: WinZipAesInfo | None, central: WinZipAesInfo | None
) -> list[str]:
    """How a member's local WinZip AES record differs from its central one: empty
    when the two are equal, else one item per differing field, each "local against
    central" (:func:`local_first` words the order), or the side that holds no valid
    record. Unequal records always give at least one item.

    Every field decides what a read yields: the version whether the CRC is checked,
    the strength the key and salt lengths, the method the codec. A file read decodes
    by the central record and the forward pass by the local one, so any difference
    refuses the member on both (``ZipReader._with_local_method``,
    ``_header_disagreements``).
    """
    if local == central:
        return []
    if local is None:
        return ["the local header holds no valid WinZip AES record"]
    if central is None:
        return ["the directory holds no valid WinZip AES record"]
    differ = []
    if local.vendor_version != central.vendor_version:
        differ.append(f"AE-{local.vendor_version} against AE-{central.vendor_version}")
    if local.strength != central.strength:
        differ.append(f"AES key strength {local.strength} against {central.strength}")
    if local.actual_method != central.actual_method:
        differ.append(
            f"AES compression method {local.actual_method} against "
            f"{central.actual_method}"
        )
    if not differ:
        # Unequal records whose compared fields all match: a field added to
        # WinZipAesInfo and not compared above. Still a difference, so both reads
        # still refuse; test_zip_aes pins the fields compared.
        differ.append("the WinZip AES records differ")
    return differ


def local_first(differ: list[str]) -> str:
    """The suffix that says which side of an "X against Y" item is the local
    header's, for a message listing ``differ``; empty when no item is a pair."""
    return ", local first" if any(" against " in item for item in differ) else ""


def parse_winzip_aes_extra(extra: bytes) -> WinZipAesInfo | None:
    """Return AE info from a ZIP extra field blob, or ``None`` when absent/malformed."""
    for field in iter_extra_fields(extra):
        if not field.complete:
            break
        if field.tag == _AES_EXTRA_ID and len(field.data) >= 7:
            vendor_version, vendor_id, strength, actual_method = struct.unpack(
                "<H2sBH", field.data[:7]
            )
            if vendor_id != b"AE" or strength not in (1, 2, 3):
                return None
            if vendor_version not in (1, 2):
                return None
            return WinZipAesInfo(vendor_version, strength, actual_method)
    return None


def derive_winzip_aes_keys(
    password: bytes, *, salt: bytes, key_len: int
) -> tuple[bytes, bytes, bytes]:
    """PBKDF2-HMAC-SHA1 → ``(enc_key, auth_key, pw_verify)``."""
    derived = hashlib.pbkdf2_hmac(
        "sha1", password, salt, _PBKDF2_ITERS, dklen=key_len * 2 + 2
    )
    enc_key = derived[:key_len]
    auth_key = derived[key_len : key_len * 2]
    pw_verify = derived[key_len * 2 :]
    return enc_key, auth_key, pw_verify


def _mac_mismatch() -> CorruptionError:
    return CorruptionError(
        "WinZip AES HMAC mismatch (wrong password or tampered ciphertext)"
    )


class WinZipAesDecryptStream(ReadOnlyIOStream):
    """Decrypt an AE ciphertext body and verify the trailing HMAC-SHA1(10).

    ``source`` must be positioned at the start of the ciphertext (after salt +
    pw_verify) and bounded to ``cipher_len + 10`` (ciphertext + MAC). The HMAC is
    checked by the read that returns the last plaintext byte, before it returns,
    unless :meth:`defer_verdict` handed the check to the member's end
    (:class:`WinZipAesCodecEnd`). ``close`` is teardown only — it does not drain or
    authenticate (ADR 0014).

    Positions are plaintext offsets, equal to ciphertext offsets: CTR adds no bytes.
    Seeking needs a seekable ``source``. CTR decrypts from any offset (the counter
    for byte ``p`` is ``1 + p // 16``). The HMAC covers the ciphertext, not the
    plaintext, so a seek does not give it up: the HMAC takes in ciphertext only while
    reads continue its hashed prefix, and the read that reaches the end re-reads the
    rest of the ciphertext from ``source`` to complete it. That costs one sequential
    read of the unhashed ciphertext and no decryption. Seek positions follow
    :class:`~archivey.internal.streams.streamtools.SlicingStream` (and ``BytesIO``):
    only a negative ``SEEK_SET`` raises, a relative seek below 0 clamps to 0, and a
    seek past the end returns the requested position, where reads return ``b""``.

    Not :class:`~archivey.internal.streams.crypto.AesDecryptStream` (7z CBC). Close
    always owns ``source`` — the ZIP member payload slice has no borrow caller, so
    there is no ``owns_inner``.
    """

    def __init__(
        self,
        source: BinaryIO,
        *,
        enc_key: bytes,
        auth_key: bytes,
        cipher_len: int,
        excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    ) -> None:
        super().__init__()
        # First: close() reads it, and IOBase.__del__ runs close() on a refused instance.
        self._source = source
        self._excluded = excluded
        if cipher_len < 0:
            raise ValueError("cipher_len must be non-negative")
        if CRYPTO_PACKAGE in excluded or not _crypto_available():
            raise crypto_missing("WinZip AES decryption", excluded)
        self._enc_key = enc_key
        self._ctr = self._ctr_stage_at(0)
        self._hmac = hmac.new(auth_key, digestmod=hashlib.sha1)
        self._hashed = 0  # length of the ciphertext prefix the HMAC has taken in
        self._authenticated = False
        self._mac_failed = False
        self._mac_matched = False
        self._cipher_len = cipher_len
        # The plaintext length, exactly (CTR adds no bytes). ``source_byte_size`` reads
        # it, so the codec layer's accelerator threshold and source bound see the true
        # input size of a member decoded from this stage.
        self.size = cipher_len
        self._cipher_remaining = cipher_len
        self._origin = source.tell() if source.seekable() else 0
        self._buf = bytearray()
        self._overshoot = 0  # how far a seek put the position past the ciphertext end
        self._verdict_deferred = False

    def defer_verdict(self) -> None:
        """Leave the HMAC to :meth:`authenticate`: no read of this stream checks it.

        For a stage under a codec, which can read the whole ciphertext to answer the
        caller's first read; the verdict belongs to the read that completes the
        member (ADR 0014), which :class:`WinZipAesCodecEnd` turns into a call here.
        """
        self._verdict_deferred = True

    def authenticate(self) -> None:
        """Complete the HMAC over the whole ciphertext and check it, once.

        Raises ``CorruptionError`` on a mismatch, again on every later call. Reads
        the ciphertext this stream has not yet hashed from ``source``, and puts
        ``source`` back where this stream's reads left it, so a codec that has not
        read to the end can still read on. A ``source`` that cannot seek is read
        forward instead, and this stream then ends after the plaintext it already
        holds.
        """
        if self._mac_failed:
            raise _mac_mismatch()
        if self._authenticated:
            return
        resume = (
            self._origin + self._cipher_len - self._cipher_remaining
            if self._cipher_remaining > 0 and self._source.seekable()
            else None
        )
        try:
            if resume is not None and self._hashed >= self._cipher_len:
                # Hashed to the end, then seeked back: the MAC is not at the read
                # position.
                self._source.seek(self._origin + self._cipher_len)
            self._authenticate()
        finally:
            if resume is not None:
                self._source.seek(resume)

    def _ctr_stage_at(self, offset: int) -> KeystreamStage:
        # WinZip AE: the whole 16-byte counter block, little-endian, starting at 1.
        block, into = divmod(offset, 16)
        stage = open_aes_ctr_stage(
            AesCtrParams(
                self._enc_key, initial_counter=1 + block, counter_byteorder="little"
            ),
            excluded=self._excluded,
        )
        if into:
            stage.process(bytes(into))  # discard the keystream before ``offset``
        return stage

    def _pull(self) -> None:
        """Decrypt the next chunk; at the ciphertext end, authenticate instead."""
        if self._cipher_remaining > 0:
            at = self._cipher_len - self._cipher_remaining
            chunk = self._source.read(min(65536, self._cipher_remaining))
            if not chunk:
                raise TruncatedError("Truncated WinZip AES ciphertext before HMAC")
            self._cipher_remaining -= len(chunk)
            if at <= self._hashed < at + len(chunk):
                # Extend the hashed prefix by whatever of this chunk continues it.
                self._hmac.update(chunk[self._hashed - at :])
                self._hashed = at + len(chunk)
            self._buf.extend(self._ctr.process(chunk))
            return
        if not self._verdict_deferred:
            self._authenticate()

    def _authenticate(self) -> None:
        """Complete the HMAC over the whole ciphertext and compare it with the MAC.

        Runs once, from a read at the ciphertext end or from :meth:`authenticate`. The
        source must be at the MAC, or anywhere when part of the ciphertext is still
        unhashed: that part is then read from the source again first (read on from
        where it is, when the source cannot seek). The source ends after the MAC
        either way.
        """
        if self._authenticated:
            return
        if self._hashed < self._cipher_len:
            if self._source.seekable():
                self._source.seek(self._origin + self._hashed)
            else:
                # No seek has moved it: the source is at the end of the hashed
                # prefix, and the ciphertext read here is not decrypted.
                self._cipher_remaining = 0
            while self._hashed < self._cipher_len:
                chunk = self._source.read(min(65536, self._cipher_len - self._hashed))
                if not chunk:
                    raise TruncatedError("Truncated WinZip AES ciphertext before HMAC")
                self._hmac.update(chunk)
                self._hashed += len(chunk)
        mac = read_exact(self._source, _HMAC_LEN)
        if len(mac) != _HMAC_LEN:
            raise TruncatedError("Truncated WinZip AES HMAC")
        self._authenticated = True
        expected = self._hmac.digest()[:_HMAC_LEN]
        if not hmac.compare_digest(mac, expected):
            # Every later read raises too: the last chunk it withheld stays withheld.
            self._mac_failed = True
            raise _mac_mismatch()
        self._mac_matched = True

    def _verification_proofs(self) -> VerificationProofs:
        # The HMAC covers the whole ciphertext, so its match covers every byte decoded
        # from it, below any codec. The source is ciphertext: nothing below counts.
        return VerificationProofs(content=self._mac_matched, content_possible=True)

    @override
    def read(self, size: int | None = -1) -> bytes:
        if size is None:  # read to EOF, as on any ``io`` stream
            size = -1
        # Past the end nothing is left to read, and a position the caller seeked
        # past the end is not a read that reached it: no verdict there.
        if size == 0 or self._overshoot:
            return b""
        if self._mac_failed:
            raise _mac_mismatch()
        while size < 0 or len(self._buf) < size:
            if self._cipher_remaining <= 0 and self._authenticated:
                break
            before = len(self._buf)
            self._pull()
            if len(self._buf) == before and self._cipher_remaining <= 0:
                break
        if size < 0:
            out = bytes(self._buf)
            self._buf.clear()
        else:
            out = bytes(self._buf[:size])
            del self._buf[:size]
        if (
            out
            and not self._buf
            and self._cipher_remaining <= 0
            and not self._verdict_deferred
        ):
            # This read hands out the last plaintext byte: authenticate before it
            # returns, so a consumer that knows the size and never reads past it
            # still gets the verdict (and a mismatch withholds the last chunk).
            self._authenticate()
        return out

    @override
    def seekable(self) -> bool:
        return self._source.seekable()

    @override
    def tell(self) -> int:
        return (
            self._cipher_len - self._cipher_remaining - len(self._buf) + self._overshoot
        )

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        pos = self.tell()
        target = resolve_seek(offset, whence, pos=pos, end=lambda: self._cipher_len)
        if target == pos:
            return pos
        reach = min(target, self._cipher_len)
        self._source.seek(self._origin + reach)
        self._buf.clear()
        self._cipher_remaining = self._cipher_len - reach
        self._ctr = self._ctr_stage_at(reach)
        self._overshoot = target - reach
        return target

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            # Do not drain remaining ciphertext for HMAC: close is teardown,
            # not a verdict (ADR 0014).
            self._source.close()
        finally:
            super().close()


class WinZipAesCodecEnd(DelegatingStream):
    """A codec's output over a WinZip AES stage, whose HMAC the member's end checks.

    A codec reads ahead: answering the caller's first read can take the whole
    ciphertext, and a stage that checked its HMAC at its own end would give the
    verdict there, long before the member's end (ADR 0014 puts it on the read that
    completes the member). This takes the check from the stage
    (:meth:`WinZipAesDecryptStream.defer_verdict`) and runs it on a read here that
    finds the end of the decoded data: one that returns nothing, or a ``read(-1)``,
    which reads to the end. The member verifier's read past the declared size is
    such a read, so a member read to its end gets the verdict before that read
    returns, and a partial read then ``close()`` gets none. A codec read that
    raises a finding about the bytes, at any position, also runs the check first:
    ``CorruptionError`` (damage, truncation included) or ``UnsupportedFeatureError``.
    A mismatch replaces the codec's error (chained from it), and a match lets the
    codec's error through. The check reads the ciphertext the codec has not yet
    pulled. Any other codec error passes without the check.

    Owns both: ``close`` closes the codec stream, then the stage, which the codec
    borrows. The stage's own ``close`` returns at once when it is already closed, so
    another owner closing it too is harmless.
    """

    # The stage's HMAC match is the proof; it changes no byte.
    forwards_verification = True
    # ``readinto`` must run ``read``, or a read to the end would skip the check.
    readinto_passthrough = False

    def __init__(self, decoded: BinaryIO, stage: WinZipAesDecryptStream) -> None:
        # Before anything that can raise, so close() can read it.
        self._stage = stage
        stage.defer_verdict()
        super().__init__(decoded)

    def nearest_resume_offset(self, target: int) -> int | None:
        # The codec stream's offsets: this layer changes no byte.
        return ask_resume_offset(self._inner, target)

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        if n is None:
            n = -1
        try:
            data = read_blocking(self._inner, n)
        except (CorruptionError, UnsupportedFeatureError) as exc:
            # A codec read can also make a finding about the bytes it decoded, at its
            # end or before it: damage (its own stream cut short, a declared size it
            # checks) or a setting it cannot decode, which a changed byte can produce.
            # The read fails either way, so the HMAC verdict comes first: a mismatch is
            # the stronger finding, and a match lets the codec's error through. Any
            # other error (a resource limit, a missing package, a raised diagnostic)
            # is not about the bytes: it passes as it is, and the ciphertext stays
            # unread.
            try:
                self._stage.authenticate()
            except CorruptionError as mismatch:
                raise mismatch from exc
            raise
        if n < 0 or (n and not data):
            self._stage.authenticate()
        return data

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            # Unset only when the constructor was never run.
            stage = getattr(self, "_stage", None)
            if stage is not None:
                stage.close()


class WinZipAesForwardStream(ReadOnlyIOStream):
    """Decrypt an AE ciphertext whose length is not known up front, read forward once.

    A bit-3 member's sizes come after its data, so where the ciphertext ends is
    learned only at the end, in one of two ways:

    - ``hold_back=None``: ``source`` ends where the member's data ends (a STORED
      member's descriptor scan found it). The last 10 bytes are the HMAC, so the
      stream holds back 10 and authenticates when ``source`` ends, before the read
      that returns ``b""``.
    - ``hold_back=n``: ``source`` runs on past the data (a codec member, whose codec
      finds its own end). Everything is decrypted as it is read, and the last ``n``
      bytes read are kept out of the HMAC until :meth:`authenticate_end` says where
      the data ended. ``n`` must cover how far past the end the codec's layers can
      have read.

    ``source`` must be positioned at the start of the ciphertext. Close owns it.
    """

    def __init__(
        self,
        source: BinaryIO,
        *,
        enc_key: bytes,
        auth_key: bytes,
        header_len: int,
        hold_back: int | None,
        read_ahead: bytes = b"",
        excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
    ) -> None:
        # First: close() reads it, and IOBase.__del__ runs close() on a refused instance.
        self._source = source
        super().__init__()
        if CRYPTO_PACKAGE in excluded or not _crypto_available():
            raise crypto_missing("WinZip AES decryption", excluded)
        self._ctr = open_aes_ctr_stage(
            AesCtrParams(enc_key, initial_counter=1, counter_byteorder="little"),
            excluded=excluded,
        )
        self._hmac = hmac.new(auth_key, digestmod=hashlib.sha1)
        self._header_len = header_len
        self._ends_with_data = hold_back is None
        self._hold_back = _HMAC_LEN if hold_back is None else hold_back
        # Bytes read from ``source`` and not yet in the HMAC: the last ones read.
        # ``read_ahead`` is ciphertext the opener read past the header.
        self._held = bytearray(read_ahead)
        # Ciphertext bytes read from ``source``, MAC and beyond included.
        self._read = len(read_ahead)
        self._buf = bytearray()
        self._ended = False
        self._mac_failed = False
        self._mac_matched = False
        #: The data length (salt to MAC) a matched code covered.
        self._matched_len: int | None = None
        #: The data length another stage's code over the same bytes already proved
        #: (:meth:`carry_proof`): this one hashes nothing and checks no code.
        self._proven_len: int | None = None

    def _pull(self) -> None:
        """Read one chunk from ``source``.

        Bytes go into the HMAC once more than ``self._hold_back`` have been read after
        them. A ``hold_back=n`` stream decrypts each chunk as it is read. A
        ``hold_back=None`` stream decrypts bytes as they enter the HMAC, so the MAC
        is never decrypted, and when ``source`` ends it checks the held bytes as the
        MAC. After :meth:`carry_proof` nothing is hashed, and the end is checked
        against the carried length instead of the MAC.
        """
        chunk = self._source.read(FORWARD_READ)
        if not chunk:
            self._ended = True
            if self._ends_with_data:
                self._end_at(self._header_len + self._read, bytes(self._held))
            return
        self._read += len(chunk)
        if not self._ends_with_data:
            self._buf += self._ctr.process(chunk)
        held = self._held
        held += chunk
        over = len(held) - self._hold_back
        if over > 0:
            if self._proven_len is None:
                self._hmac.update(held[:over])
            if self._ends_with_data:
                self._buf += self._ctr.process(bytes(held[:over]))
            del held[:over]

    def carry_proof(self, data_len: int) -> None:
        """Take a code another stage matched over these same bytes, ``data_len`` of
        them (salt to MAC), instead of checking it again.

        A password confirm (``_PassData._confirm_password``) checks the winner's code
        over data that ended inside the bytes it kept, then replays those bytes to a
        fresh stage. Call before the first read. The data must still end at
        ``data_len``: an end elsewhere contradicts the code that matched there, and
        raises ``CorruptionError`` as a size the code does not fit does.
        """
        self._proven_len = data_len

    def proven_length(self) -> int | None:
        """The data length (salt to MAC) whose code matched, for :meth:`carry_proof`;
        ``None`` before a match."""
        return self._matched_len

    def _end_at(self, data_len: int, mac: bytes) -> None:
        """Check ``mac`` for data ``data_len`` bytes long, or take the carried proof."""
        if self._proven_len is None:
            self._check_mac(mac)
        elif data_len != self._proven_len:
            self._mac_failed = True
            raise CorruptionError(
                f"WinZip AES member's data ends after {data_len} bytes, not the "
                f"{self._proven_len} its code was checked over"
            )
        else:
            self._mac_matched = True
        self._matched_len = data_len

    def _check_mac(self, mac: bytes) -> None:
        if not hmac.compare_digest(mac, self._hmac.digest()[:_HMAC_LEN]):
            # Every later read raises too: the last chunk it withheld stays withheld.
            self._mac_failed = True
            raise _mac_mismatch()
        self._mac_matched = True

    def _verification_proofs(self) -> VerificationProofs:
        # The HMAC covers the whole ciphertext, so its match covers every byte decoded
        # from it, below any codec. The source is ciphertext: nothing below counts.
        return VerificationProofs(content=self._mac_matched, content_possible=True)

    @override
    def readall(self) -> bytes:
        # Through ``read(-1)``, so a ``hold_back`` stream refuses it too.
        return self.read(-1)

    def authenticate_end(self, data_len: int, passed_over: bytes) -> None:
        """Authenticate a ``hold_back`` stream once the data's end is known.

        ``data_len`` is the member's whole data length (its descriptor's compressed
        size, salt to MAC); ``passed_over`` the data's bytes after those this stream
        read, which the end's search read instead. Raises ``CorruptionError`` on a
        data length too short for the envelope, one that ends before the bytes the
        codec already read or past the bytes at hand, or a code that does not match.
        After :meth:`carry_proof` it checks ``data_len`` against the carried length
        instead of the code.
        """
        assert not self._ends_with_data, (
            "a stream that ends with its data checks itself"
        )
        cipher_len = data_len - self._header_len - _HMAC_LEN
        if cipher_len < 0:
            raise CorruptionError(
                "WinZip AES member too short for salt/verify/HMAC "
                f"({data_len} < {self._header_len + _HMAC_LEN})"
            )
        hashed = self._read - len(self._held)
        rest = bytes(self._held) + passed_over
        # The codec's layers read at most ``hold_back`` past the data's real end, so
        # a true ``data_len`` lands inside ``rest``. One that does not is the
        # archive's own claim gone wrong, such as a damaged descriptor size.
        if not hashed <= cipher_len <= hashed + len(rest) - _HMAC_LEN:
            raise CorruptionError(
                "WinZip AES member's recorded size does not match where its data "
                f"ended ({data_len} bytes recorded)"
            )
        if self._proven_len is None:
            self._hmac.update(rest[: cipher_len - hashed])
        self._end_at(
            data_len, rest[cipher_len - hashed : cipher_len - hashed + _HMAC_LEN]
        )

    @override
    def read(self, size: int | None = -1) -> bytes:
        if size is None:
            size = -1
        if size < 0 and not self._ends_with_data:
            # As the walk's codec data refuses it: the source runs on past the data.
            raise ValueError(
                "a codec member's ciphertext has no known end; read it in pieces"
            )
        if size == 0:
            return b""
        if self._mac_failed:
            raise _mac_mismatch()
        while (size < 0 or len(self._buf) < size) and not self._ended:
            self._pull()
        if size < 0:
            out = bytes(self._buf)
            self._buf.clear()
        else:
            out = bytes(self._buf[:size])
            del self._buf[:size]
        return out

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._source.close()
        finally:
            super().close()


def open_winzip_aes_forward(
    raw: BinaryIO,
    *,
    aes: WinZipAesInfo,
    password: bytes,
    hold_back: int | None,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
) -> WinZipAesForwardStream:
    """Like :func:`open_winzip_aes_member`, for data whose size is not known up front
    (see :class:`WinZipAesForwardStream` for ``hold_back``).

    A ``hold_back=None`` source ends with the member's data, so the code's length is
    read with the header: a member too short for both is refused before the password
    is checked (``CorruptionError``), as the sized read refuses it. A ``hold_back``
    source that ends inside the header was cut (``TruncatedError``). The order is
    :func:`open_winzip_aes_member`'s: the impossible member before the availability
    gate (no library reads it), the cut source after it.
    """
    header_len = aes.salt_len + 2
    overhead = header_len + _HMAC_LEN
    head = read_exact(raw, overhead if hold_back is None else header_len)
    if hold_back is None and len(head) < overhead:
        raise CorruptionError(
            f"WinZip AES member too short for salt/verify/HMAC ({len(head)} < {overhead})"
        )
    if CRYPTO_PACKAGE in excluded or not _crypto_available():
        raise crypto_missing("WinZip AES decryption", excluded)
    if len(head) < header_len:
        raise TruncatedError("Truncated WinZip AES salt or password-verification value")
    salt, stored_verify = head[: aes.salt_len], head[aes.salt_len : header_len]
    enc_key, auth_key, pw_verify = derive_winzip_aes_keys(
        password, salt=salt, key_len=aes.key_len
    )
    if not hmac.compare_digest(stored_verify, pw_verify):
        raise wrong_password_error(ZIP_WRONG_PASSWORD_MSG)
    return WinZipAesForwardStream(
        raw,
        enc_key=enc_key,
        auth_key=auth_key,
        header_len=header_len,
        hold_back=hold_back,
        read_ahead=head[header_len:],
        excluded=excluded,
    )


def open_winzip_aes_member(
    raw: BinaryIO,
    *,
    aes: WinZipAesInfo,
    password: bytes,
    compress_size: int,
    excluded: frozenset[OptionalLibrary] = NO_EXCLUSIONS,
) -> BinaryIO:
    """Peel salt/pw_verify from ``raw``, verify the password, return a decrypt stream.

    ``raw`` is the full member payload (salt + verify + ciphertext + HMAC) of length
    ``compress_size``. Raises ``EncryptionError`` on a wrong password (fast-fail on the
    2-byte verification value) and ``PackageNotInstalledError`` when ``cryptography``
    (the ``[recommended]`` extra) is absent, unless the header is impossible.
    """
    salt_len = aes.salt_len
    overhead = salt_len + 2 + _HMAC_LEN
    # A declared size too small for the envelope is an impossible header, not a short
    # read, so it stays CorruptionError; the four short reads below are TruncatedError.
    # It runs before the availability gate: no library can read such a member, so the
    # error type does not depend on the install (DR-5).
    if compress_size < overhead:
        raise CorruptionError(
            f"WinZip AES member too short for salt/verify/HMAC ({compress_size} < {overhead})"
        )
    if CRYPTO_PACKAGE in excluded or not _crypto_available():
        raise crypto_missing("WinZip AES decryption", excluded)
    salt = read_exact(raw, salt_len)
    if len(salt) != salt_len:
        raise TruncatedError("Truncated WinZip AES salt")
    stored_verify = read_exact(raw, 2)
    if len(stored_verify) != 2:
        raise TruncatedError("Truncated WinZip AES password-verification value")

    enc_key, auth_key, pw_verify = derive_winzip_aes_keys(
        password, salt=salt, key_len=aes.key_len
    )
    if not hmac.compare_digest(stored_verify, pw_verify):
        raise wrong_password_error(ZIP_WRONG_PASSWORD_MSG)

    cipher_len = compress_size - overhead
    return WinZipAesDecryptStream(
        raw,
        enc_key=enc_key,
        auth_key=auth_key,
        cipher_len=cipher_len,
        excluded=excluded,
    )
