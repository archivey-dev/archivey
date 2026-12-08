"""Multi-password ZIP disambiguation for traditional ZipCrypto."""

from __future__ import annotations

import contextlib
import io
import lzma
import os
import struct
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Generator
from typing import Any, BinaryIO, cast

import pytest

from archivey import (
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    MemberType,
    open_archive,
)
from archivey.config import PasswordRequest
from archivey.diagnostics import EncryptedVerificationContext, SymlinkTargetContext
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticRaisedError,
    EncryptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal import kernels, password as password_module, password_confirm
from archivey.internal.backends.zip import (
    passwords as zip_passwords,
    reader as zip_reader,
    zipcrypto,
)
from archivey.internal.password import is_wrong_password
from archivey.internal.password_confirm import PASSWORD_CONFIRM_PREFIX_BYTES
from archivey.types import HashAlgorithm
from tests.conftest import assert_raised_again, requires, requires_zstd, zstd_backend
from tests.corruption_util import raises_corruption_not_truncation
from tests.streams_util import NonSeekableBytesIO
from tests.zip_aes_fixture import build_aes_zip
from tests.zipcrypto import (
    build_stored_zipcrypto_zip,
    build_zipcrypto_zip,
    corrupt_zipcrypto_payload,
    find_check_byte_collision,
    find_check_byte_collisions,
)

RIGHT = b"very_secret_password"
DATA = b"This is very secret" * 8
NAME = "very_secret.txt"
UNCONFIRMED = r"password may be wrong .*or the encrypted member may be corrupt"
PasswordArg = (
    str | bytes | list[str | bytes] | Callable[[PasswordRequest], str | bytes | None]
)

COMPRESSION_METHODS = [
    pytest.param(zipfile.ZIP_STORED, id="stored"),
    pytest.param(zipfile.ZIP_DEFLATED, id="deflated"),
    pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
    pytest.param(zipfile.ZIP_LZMA, id="lzma"),
]


@contextlib.contextmanager
def _open_decoding_header(ar: Any, compression: int) -> Generator[Any, None, None]:
    """``ar.open(NAME)``; for LZMA, the open is where a wrong key first shows.

    The ZIP LZMA header is peeled off the plaintext when the member opens, so garbage
    fails there rather than at the first read. Every other method opens cleanly.
    """
    if compression == zipfile.ZIP_LZMA:
        # Raises; the caller's ``pytest.raises`` sees it.
        ar.open(NAME)
        pytest.fail("a wrong key's LZMA header should not open")
    with ar.open(NAME) as stream:
        yield stream


def _read_member(blob: bytes, password: PasswordArg) -> bytes:
    with open_archive(io.BytesIO(blob), password=password) as ar:
        member = next(m for m in ar.members() if m.name == NAME)
        with ar.open(member) as fh:
            return fh.read()


@pytest.mark.parametrize("compression", COMPRESSION_METHODS)
def test_wrong_candidate_false_accept_does_not_shadow_right_password(
    compression: int,
) -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=compression)
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    assert collider != RIGHT
    assert _read_member(blob, [collider, RIGHT]) == DATA


def test_all_wrong_colliding_passwords_report_ambiguous_failure() -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)
    colliders = find_check_byte_collisions(blob, NAME, RIGHT, count=2)

    with pytest.raises(
        EncryptionError, match=r"password\(s\) may be wrong, or .* may be corrupt"
    ):
        _read_member(blob, colliders)


def test_provider_continues_after_colliding_password() -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)
    collider = find_check_byte_collision(blob, NAME, RIGHT)
    seen: list[PasswordRequest] = []

    def provider(request: PasswordRequest) -> bytes | None:
        seen.append(request)
        return {1: collider, 2: RIGHT}.get(request.attempt)

    assert _read_member(blob, provider) == DATA
    assert [request.attempt for request in seen] == [1, 2]
    assert all(request.member is not None for request in seen)


@pytest.mark.parametrize(
    "passwords", [[RIGHT], [RIGHT, RIGHT]], ids=["one", "duplicate"]
)
@pytest.mark.parametrize("compression", COMPRESSION_METHODS)
def test_single_distinct_candidate_is_not_eagerly_read(
    passwords: list[bytes], compression: int
) -> None:
    blob = corrupt_zipcrypto_payload(
        build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=compression)
    )

    with (
        open_archive(io.BytesIO(blob), password=passwords) as ar,
        pytest.raises(EncryptionError, match=UNCONFIRMED),
        _open_decoding_header(ar, compression) as stream,
    ):
        stream.read()


@pytest.mark.parametrize("compression", COMPRESSION_METHODS)
def test_single_colliding_password_is_reported_as_a_password_failure(
    compression: int,
) -> None:
    """A lone wrong password that passes the check byte is not called corruption."""
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=compression)
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    with pytest.raises(EncryptionError, match=UNCONFIRMED) as caught:
        _read_member(blob, collider)
    assert type(caught.value) is EncryptionError
    # Only the check byte could have said "wrong"; it did not, so no wrong-password mark.
    assert not is_wrong_password(caught.value)
    assert _read_member(blob, RIGHT) == DATA


@pytest.mark.parametrize(
    "compression", [p for p in COMPRESSION_METHODS if p.id != "stored"]
)
def test_single_colliding_password_fails_a_forward_seek(compression: int) -> None:
    """A forward seek decodes what it skips at the next read, which names both causes."""
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=compression)
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    with (
        open_archive(io.BytesIO(blob), password=collider, seekable_members=True) as ar,
        pytest.raises(EncryptionError, match=UNCONFIRMED),
        _open_decoding_header(ar, compression) as stream,
    ):
        stream.seek(len(DATA))
        stream.read(1)


def test_single_colliding_password_stored_seek_reports_unverified() -> None:
    """A STORED member has no decoder to object, and a seek forfeits the CRC.

    So the seek succeeds, and closing the stream reports that the bytes were never
    checked (ADR 0014: a seek off the read frontier gives up the checksum).
    """
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), DATA, compression=zipfile.ZIP_STORED
    )
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    with open_archive(io.BytesIO(blob), password=collider, seekable_members=True) as ar:
        with ar.open(NAME) as stream:
            stream.seek(len(DATA) - 4)
            assert len(stream.read()) == 4
        contexts = [
            d.context
            for d in ar.diagnostics.retained
            if d.code is DiagnosticCode.ENCRYPTED_MEMBER_UNVERIFIED
        ]
    (context,) = contexts
    assert isinstance(context, EncryptedVerificationContext)
    assert context.reason == "seek"


@pytest.mark.parametrize("compression", COMPRESSION_METHODS)
def test_single_colliding_password_fails_readinto(compression: int) -> None:
    """A caller's ``readinto`` on the member names both causes too."""
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=compression)
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    with (
        open_archive(io.BytesIO(blob), password=collider) as ar,
        pytest.raises(EncryptionError, match=UNCONFIRMED),
        _open_decoding_header(ar, compression) as stream,
    ):
        buf = bytearray(len(DATA) + 1)
        while stream.readinto(buf):
            pass


class _FailingInner(io.RawIOBase):
    """An inner stream whose every read and seek raises ``error``."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1, /) -> bytes:
        raise self.error

    def readinto(self, b: Any, /) -> int:
        raise self.error

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        raise self.error


def _call(stream: Any, call: str) -> None:
    if call == "read":
        stream.read(10)
    elif call == "readinto":
        stream.readinto(bytearray(10))
    else:
        stream.seek(5)


@pytest.mark.parametrize(
    ("error", "payload_complete"),
    [
        pytest.param(CorruptionError("Digest mismatch for 'crc32'"), True, id="crc"),
        pytest.param(CorruptionError("invalid block type"), False, id="codec"),
        pytest.param(TruncatedError("File is truncated"), True, id="decoder-short"),
    ],
)
@pytest.mark.parametrize("call", ["read", "readinto", "seek"])
def test_unconfirmed_stream_translates_integrity_failures(
    error: Exception, payload_complete: bool, call: str
) -> None:
    """Each entry point, ``readinto``'s zero-copy path included, names both causes."""
    stream = zip_passwords._UnconfirmedZipCryptoStream(
        cast(Any, _FailingInner(error)),
        payload_complete=lambda: payload_complete,
        confirmed_after=None,
    )
    with pytest.raises(EncryptionError, match=UNCONFIRMED) as caught:
        _call(stream, call)
    assert caught.value.__cause__ is error


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TruncatedError("File is truncated"), id="truncated-file"),
        pytest.param(OSError("source storage unavailable"), id="oserror"),
        pytest.param(ArchiveyUsageError("already closed"), id="lifecycle"),
    ],
)
@pytest.mark.parametrize("call", ["read", "readinto", "seek"])
def test_unconfirmed_stream_passes_other_failures_through(
    error: Exception, call: str
) -> None:
    """Only a failure a wrong password can cause becomes the ambiguous error.

    A payload the file cuts short, an I/O failure or a lifecycle fault stays itself,
    so the ordinary translator still reports it.
    """
    stream = zip_passwords._UnconfirmedZipCryptoStream(
        cast(Any, _FailingInner(error)),
        payload_complete=lambda: False,
        confirmed_after=None,
    )
    with pytest.raises(type(error)) as caught:
        _call(stream, call)
    assert caught.value is error


@pytest.mark.parametrize(
    "passwords", [RIGHT, [RIGHT, b"also-wrong"]], ids=["single", "candidates"]
)
def test_damaged_encrypted_symlink_names_both_causes(passwords: PasswordArg) -> None:
    """A symlink target that fails its check is not reported as a missing password."""
    blob = corrupt_zipcrypto_payload(
        build_zipcrypto_zip(
            RIGHT,
            b"link",
            b"target.txt",
            compression=zipfile.ZIP_STORED,
            unix_mode=0o120777,
        )
    )

    with open_archive(io.BytesIO(blob), password=passwords) as ar:
        (member,) = ar.members()
        assert member.type is MemberType.SYMLINK
        assert member.link_target is None
        (diagnostic,) = [
            d
            for d in ar.diagnostics.retained
            if d.code is DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE
        ]
    assert isinstance(diagnostic.context, SymlinkTargetContext)
    assert diagnostic.context.reason == "password_or_damage"
    assert "may be corrupt" in diagnostic.message


def test_corrupt_encrypted_data_with_multiple_candidates_reports_ambiguity() -> None:
    blob = corrupt_zipcrypto_payload(build_zipcrypto_zip(RIGHT, NAME.encode(), DATA))

    with (
        open_archive(io.BytesIO(blob), password=[RIGHT, b"also-wrong"]) as ar,
        pytest.raises(
            EncryptionError, match=r"password\(s\) may be wrong, or .* may be corrupt"
        ),
    ):
        ar.open(NAME)


def test_a_local_name_that_differs_is_reported_once_under_a_password_list() -> None:
    """The ladder reads the local header once per candidate; the member reads by the
    directory's name and the disagreement is reported once."""
    blob = bytearray(build_zipcrypto_zip(RIGHT, NAME.encode(), DATA))
    blob[30] ^= 0x01  # local-header name no longer matches the central directory

    with open_archive(io.BytesIO(blob), password=[b"also-wrong", RIGHT]) as ar:
        assert ar.read(NAME) == DATA
        assert ar.read(NAME) == DATA
        counts = ar.diagnostics.counts
    assert counts[DiagnosticCode.MEMBER_LOCAL_HEADER_DIFFERS] == 1


def test_stored_confirm_reads_through_the_validated_local_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The STORED CRC pass never runs over a member the open would refuse (S28-K5).

    It used to parse the local header by hand, skipping the name, data-offset and
    overlap checks, so it decrypted the whole member before the open raised. A local
    name that differs is refused only by a policy that raises on it.
    """
    blob = bytearray(
        build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=zipfile.ZIP_STORED)
    )
    blob[30] ^= 0x01  # local-header name no longer matches the central directory
    passes: list[int] = []
    original = zip_reader.parallel_plaintext_crc32

    def counting(*args: Any, **kwargs: Any) -> list[tuple[bytes, int]]:
        passes.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(zip_reader, "parallel_plaintext_crc32", counting)
    with (
        open_archive(
            io.BytesIO(blob),
            password=[b"also-wrong", RIGHT],
            config=ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT),
        ) as ar,
        pytest.raises(DiagnosticRaisedError, match="local header stores the name"),
    ):
        ar.open(NAME)
    assert passes == []


def test_stored_confirm_refuses_an_overlapped_member_before_any_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A STORED member whose declared size runs into the central directory is refused
    as an overlap bomb before the CRC pass decrypts a byte of it."""
    blob = bytearray(
        build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=zipfile.ZIP_STORED)
    )
    cd = blob.index(b"PK\x01\x02")
    compress_size = int.from_bytes(blob[cd + 20 : cd + 24], "little")
    blob[cd + 20 : cd + 24] = (compress_size + 64).to_bytes(4, "little")
    passes: list[int] = []
    original = zip_reader.parallel_plaintext_crc32

    def counting(*args: Any, **kwargs: Any) -> list[tuple[bytes, int]]:
        passes.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(zip_reader, "parallel_plaintext_crc32", counting)
    with (
        open_archive(io.BytesIO(blob), password=[b"also-wrong", RIGHT]) as ar,
        raises_corruption_not_truncation(match="Overlapped entries"),
    ):
        ar.open(NAME)
    assert passes == []


@pytest.mark.parametrize("data", [b"", b"abc"], ids=["empty", "three_bytes"])
def test_stored_crc_under_four_bytes_does_not_confirm_a_password(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    """A CRC over fewer than 4 bytes carries under 32 bits of evidence: it can reject
    a candidate but never confirm one, so the survivor is not recorded as known-good."""
    blob = build_zipcrypto_zip(
        RIGHT, b"small.txt", data, compression=zipfile.ZIP_STORED
    )
    recorded: list[bytes] = []
    original = password_module._PasswordCandidates.record_success

    def spy(self: Any, password: bytes) -> None:
        recorded.append(password)
        original(self, password)

    monkeypatch.setattr(password_module._PasswordCandidates, "record_success", spy)
    with open_archive(io.BytesIO(blob), password=[b"also-wrong", RIGHT]) as ar:
        assert ar.read("small.txt") == data
    assert recorded == []


def test_unverified_zipcrypto_error_keeps_raising_after_a_seek_back() -> None:
    """The password-or-damage error is a content verdict too: it stays (S28-K1)."""
    blob = corrupt_zipcrypto_payload(
        build_zipcrypto_zip(RIGHT, NAME.encode(), DATA, compression=zipfile.ZIP_STORED)
    )
    with (
        open_archive(io.BytesIO(blob), password=RIGHT, seekable_members=True) as ar,
        ar.open(NAME) as stream,
    ):
        with pytest.raises(EncryptionError, match=UNCONFIRMED) as first:
            stream.read()
        stream.seek(0)
        with pytest.raises(EncryptionError) as again:
            stream.read()
        assert_raised_again(again.value, first.value)


def test_stored_crc_floor_counts_the_body_not_the_declared_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member that declares 4 plaintext bytes but stores none still cannot confirm
    a password on its CRC (the empty body's CRC is 0, like the declared one)."""
    blob = bytearray(
        build_zipcrypto_zip(RIGHT, b"small.txt", b"", compression=zipfile.ZIP_STORED)
    )
    blob[22:26] = (4).to_bytes(4, "little")  # local header file_size
    cd = blob.index(b"PK\x01\x02")
    blob[cd + 24 : cd + 28] = (4).to_bytes(4, "little")  # central directory file_size
    recorded: list[bytes] = []
    original = password_module._PasswordCandidates.record_success

    def spy(self: Any, password: bytes) -> None:
        recorded.append(password)
        original(self, password)

    monkeypatch.setattr(password_module._PasswordCandidates, "record_success", spy)
    with (
        open_archive(io.BytesIO(bytes(blob)), password=[b"also-wrong", RIGHT]) as ar,
        contextlib.suppress(ArchiveyError),
    ):
        ar.read("small.txt")
    assert recorded == []


def test_stored_provider_encryption_error_propagates_unchanged() -> None:
    """A provider failure on the STORED path is the same error, with the member named."""
    blob = build_stored_zipcrypto_zip([(RIGHT, NAME.encode(), DATA)])
    provider_error = EncryptionError("password service unavailable")

    def provider(request: PasswordRequest) -> bytes:
        raise provider_error

    with pytest.raises(EncryptionError, match="password service unavailable") as caught:
        _read_member(blob, provider)

    assert caught.value is provider_error
    assert caught.value.member_name == NAME


def test_provider_encryption_error_is_not_rewritten_after_candidate_failure() -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)
    collider = find_check_byte_collision(blob, NAME, RIGHT)
    provider_error = EncryptionError("password service unavailable")

    def provider(request: PasswordRequest) -> bytes:
        if request.attempt == 1:
            return collider
        raise provider_error

    with pytest.raises(EncryptionError, match="password service unavailable") as caught:
        _read_member(blob, provider)

    assert caught.value is provider_error


def test_confirmed_winner_is_reopened_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Confirmation opens the winner once to validate, then re-opens for the caller."""
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    original = zip_reader.keys_after_header
    tried: list[bytes] = []

    def tracking_keys(
        password: bytes, header: bytes, *args: Any
    ) -> tuple[kernels.ZipCryptoDecryptor, int]:
        # One call per decrypt stage the reader opens.
        tried.append(password)
        return original(password, header, *args)

    monkeypatch.setattr(zip_reader, "keys_after_header", tracking_keys)
    with open_archive(io.BytesIO(blob), password=[collider, RIGHT]) as ar:
        assert ar.read(NAME) == DATA

    assert tried == [collider, RIGHT, RIGHT]


def test_provider_password_is_reused_as_known_good() -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)
    calls = 0

    def provider(request: PasswordRequest) -> bytes:
        nonlocal calls
        calls += 1
        return RIGHT

    with open_archive(io.BytesIO(blob), password=provider) as ar:
        assert ar.read(NAME) == DATA
        assert ar.read(NAME) == DATA

    assert calls == 1


def test_stored_zipcrypto_builder_matches_single_member_archive() -> None:
    """The multi-member STORED writer is the single-member writer for one entry."""
    password, name, data = b"pw", b"a.txt", b"hello-stored"
    assert build_stored_zipcrypto_zip([(password, name, data)]) == build_zipcrypto_zip(
        password, name, data, compression=zipfile.ZIP_STORED
    )


def test_stored_zipcrypto_provider_repeat_does_not_end_the_provider() -> None:
    """A known-good password the provider leads with must not end the STORED loop.

    ``a.txt`` succeeds with ``pw_a``, so that password is tried first on ``b.txt``.
    A provider that leads with ``pw_a`` still has ``pw_b`` next. Stopping at the
    repeat leaves ``b.txt`` unread. The shared candidate loop already asks again
    (#430); this is that case on the STORED ZipCrypto path.
    """
    pw_a, pw_b = b"pw_a", b"pw_b"
    data_a, data_b = b"member-a-payload!!", b"member-b-payload!!"
    blob = build_stored_zipcrypto_zip(
        [(pw_a, b"a.txt", data_a), (pw_b, b"b.txt", data_b)]
    )
    answers = [pw_a, pw_b]
    asks: list[tuple[str | None, int]] = []

    def provider(request: PasswordRequest) -> bytes | None:
        name = None if request.member is None else request.member.name
        asks.append((name, request.attempt))
        return answers[request.attempt - 1] if request.attempt <= len(answers) else None

    with open_archive(io.BytesIO(blob), password=provider) as ar:
        assert ar.read("a.txt") == data_a
        assert asks == [("a.txt", 1)]
        asks.clear()
        assert ar.read("b.txt") == data_b
        assert asks == [("b.txt", 1), ("b.txt", 2)]


def test_stored_zipcrypto_provider_repeat_terminates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider that repeats one wrong password stops after one CRC pass.

    Each distinct answer on the STORED path re-reads the member for its CRC-32.
    ``iter_provider_answers`` skips the provider's repeats and ends after three in a
    row, so none of the later calls starts another pass.
    """
    password = b"right-password"
    name = b"a.txt"
    data = b"stored-member-body"
    blob = build_stored_zipcrypto_zip([(password, name, data)])
    wrong = find_check_byte_collision(blob, name.decode(), password)
    asks: list[int] = []
    crc_calls = 0
    original = zip_reader.parallel_plaintext_crc32

    def counting_crc(
        passwords: list[bytes],
        header_ciphertext: bytes,
        body: BinaryIO,
        **kwargs: Any,
    ) -> list[tuple[bytes, int]]:
        nonlocal crc_calls
        crc_calls += 1
        return original(passwords, header_ciphertext, body, **kwargs)

    monkeypatch.setattr(zip_reader, "parallel_plaintext_crc32", counting_crc)

    def provider(request: PasswordRequest) -> bytes:
        asks.append(request.attempt)
        return wrong

    with (
        pytest.raises(EncryptionError, match="integrity"),
        open_archive(io.BytesIO(blob), password=provider) as archive,
    ):
        archive.read(name.decode())

    assert asks == [1, 2, 3, 4]
    assert crc_calls == 1


def test_unrelated_oserror_propagates_and_failed_stream_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)

    class FailingStream(io.BytesIO):
        def read(self, _size: int = -1) -> bytes:
            raise OSError("source storage unavailable")

    failed_stream = FailingStream()

    with open_archive(io.BytesIO(blob), password=[b"one", b"two"]) as ar:
        # Focused ZIP backend test: the member's raw payload is the failing stream.
        monkeypatch.setattr(
            ar, "_raw_member_stream", lambda _info, _member: failed_stream
        )
        with pytest.raises(OSError, match="source storage unavailable"):
            ar.open(NAME)

    assert failed_stream.closed


def test_source_close_failure_after_prefix_confirm_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close failure on a candidate's payload stream must not be swallowed."""
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA)

    class CloseFailingStream(io.BytesIO):
        close_attempted = False

        def read(self, size: int = -1) -> bytes:
            # Pretend confirmation consumed the prefix successfully.
            if size == 0:
                return b""
            return b"x" * (size if size > 0 else 16)

        def close(self) -> None:
            self.close_attempted = True
            super().close()
            raise OSError("source close failed")

    failed_source = CloseFailingStream()

    with open_archive(io.BytesIO(blob), password=[b"one", b"two"]) as ar:
        monkeypatch.setattr(
            ar, "_raw_member_stream", lambda _info, _member: failed_source
        )
        with pytest.raises(OSError, match="source close failed"):
            ar.open(NAME)

    assert failed_source.close_attempted


# ---------------------------------------------------------------------------
# Task 1.2 — wrong-key confirmation fails within the bound (wide margin)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "compression",
    [
        pytest.param(zipfile.ZIP_DEFLATED, id="deflated"),
        pytest.param(zipfile.ZIP_BZIP2, id="bzip2"),
        pytest.param(zipfile.ZIP_LZMA, id="lzma"),
    ],
)
def test_wrong_key_rejected_within_tight_prefix_bound(
    compression: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a 4 KiB confirmation bound rejects colliding wrong keys (≪ 64 KiB)."""
    monkeypatch.setattr(password_confirm, "PASSWORD_CONFIRM_PREFIX_BYTES", 4 * 1024)
    monkeypatch.setattr(zip_reader, "PASSWORD_CONFIRM_PREFIX_BYTES", 4 * 1024)
    monkeypatch.setattr(zip_passwords, "PASSWORD_CONFIRM_PREFIX_BYTES", 4 * 1024)
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), DATA * 64, compression=compression)
    collider = find_check_byte_collision(blob, NAME, RIGHT)
    assert _read_member(blob, [collider, RIGHT]) == DATA * 64


# ---------------------------------------------------------------------------
# Task 3.5 — large compressed member confirmation is bounded
# ---------------------------------------------------------------------------


def test_large_compressed_confirmation_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plaintext = b"bounded-confirm-payload\n" * 8000  # well over 64 KiB when repeated
    plaintext = plaintext * 8  # ~1.5 MiB+
    assert len(plaintext) > PASSWORD_CONFIRM_PREFIX_BYTES
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), plaintext, compression=zipfile.ZIP_DEFLATED
    )
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    created_temps: list[str] = []
    real_named = tempfile.NamedTemporaryFile

    def tracking_temp(*args: Any, **kwargs: Any) -> Any:
        tmp = real_named(*args, **kwargs)
        created_temps.append(tmp.name)
        return tmp

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", tracking_temp)
    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", tracking_temp)

    bytes_read = {"n": 0}
    original_exact = zip_reader.read_exact

    def counting_exact(stream: Any, n: int) -> bytes:
        data = original_exact(stream, n)
        bytes_read["n"] = max(bytes_read["n"], len(data))
        return data

    monkeypatch.setattr(zip_reader, "read_exact", counting_exact)

    assert _read_member(blob, [collider, RIGHT]) == plaintext
    assert created_temps == []
    assert bytes_read["n"] <= PASSWORD_CONFIRM_PREFIX_BYTES


# ---------------------------------------------------------------------------
# Task 3.6 — STORED shared CRC pass
# ---------------------------------------------------------------------------


def test_stored_uses_shared_crc_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    plaintext = os.urandom(128 * 1024)
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), plaintext, compression=zipfile.ZIP_STORED
    )
    collider = find_check_byte_collision(blob, NAME, RIGHT)

    crc_calls = {"n": 0}
    original = zipcrypto.parallel_plaintext_crc32

    def counting_crc(*args: Any, **kwargs: Any) -> Any:
        crc_calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(zipcrypto, "parallel_plaintext_crc32", counting_crc)
    monkeypatch.setattr(zip_reader, "parallel_plaintext_crc32", counting_crc)

    assert _read_member(blob, [collider, RIGHT]) == plaintext
    assert crc_calls["n"] == 1


def test_stored_crc_match_ties_resolve_by_candidate_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plaintext = b"tie-break stored"
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), plaintext, compression=zipfile.ZIP_STORED
    )
    colliders = find_check_byte_collisions(blob, NAME, RIGHT, count=2)
    expected = zlib.crc32(plaintext) & 0xFFFFFFFF

    def fake_crc(
        passwords: list[bytes], header: bytes, body: Any, **kwargs: Any
    ) -> list[tuple[bytes, int]]:
        while body.read(65536):
            pass
        return [(p, expected) for p in passwords]

    monkeypatch.setattr(zipcrypto, "parallel_plaintext_crc32", fake_crc)
    monkeypatch.setattr(zip_reader, "parallel_plaintext_crc32", fake_crc)

    with open_archive(
        io.BytesIO(blob), password=[colliders[0], colliders[1], RIGHT]
    ) as ar:
        stream = ar.open(NAME)
        # Earliest CRC "match" wins confirmation and is recorded known-good.
        assert cast(Any, ar)._passwords._known_good[0] == colliders[0]
        with stream, raises_corruption_not_truncation():
            stream.read()


def test_stored_caller_stream_is_crc_checked() -> None:
    plaintext = b"stored caller crc\n" * 100
    blob = corrupt_zipcrypto_payload(
        build_zipcrypto_zip(
            RIGHT, NAME.encode(), plaintext, compression=zipfile.ZIP_STORED
        )
    )
    with (
        open_archive(io.BytesIO(blob), password=RIGHT) as ar,
        pytest.raises(EncryptionError, match=UNCONFIRMED),
    ):
        ar.read(NAME)


# ---------------------------------------------------------------------------
# Task 3.7 — corruption beyond confirmed prefix surfaces on caller's read
# ---------------------------------------------------------------------------


def test_corruption_beyond_prefix_fails_caller_read_as_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefix confirmation accepts; trailing corruption fails the caller's read.

    Damage this late is the codec's to report, as for an unencrypted member: here
    the deflate stream ends short of the declared size.
    """
    import struct

    plaintext = b"prefix-ok-then-corrupt\n" * 8000
    assert len(plaintext) > 64 * 1024
    blob = bytearray(
        build_zipcrypto_zip(
            RIGHT, NAME.encode(), plaintext, compression=zipfile.ZIP_DEFLATED
        )
    )
    name_len, extra_len = struct.unpack_from("<HH", blob, 26)
    comp_size = struct.unpack_from("<I", blob, 18)[0]
    payload_start = 30 + name_len + extra_len
    # Flip a late ciphertext byte (keep the ZipCrypto header intact).
    late = payload_start + comp_size - 8
    assert late > payload_start + 12
    blob[late] ^= 0xFF

    # Tight bound so confirmation only sees the good prefix.
    monkeypatch.setattr(password_confirm, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_reader, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_passwords, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)

    with open_archive(io.BytesIO(bytes(blob)), password=[RIGHT, b"also-wrong"]) as ar:
        stream = ar.open(NAME)
        with stream, pytest.raises(CorruptionError):
            stream.read()


def _damaged_zipcrypto(compression: int, where: str) -> bytes:
    """A ZipCrypto member of 192 000 bytes with one ciphertext byte flipped: right
    after the encryption header (``early``) or near the end (``late``)."""
    plaintext = b"prefix-ok-then-corrupt\n" * 8000
    blob = bytearray(
        build_zipcrypto_zip(RIGHT, NAME.encode(), plaintext, compression=compression)
    )
    name_len, extra_len = struct.unpack_from("<HH", blob, 26)
    comp_size = struct.unpack_from("<I", blob, 18)[0]
    payload_start = 30 + name_len + extra_len
    at = payload_start + 12 if where == "early" else payload_start + comp_size - 8
    blob[at] ^= 0xFF
    return bytes(blob)


def test_a_seek_past_the_prefix_leaves_a_lone_zipcrypto_password_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forward seek decodes nothing the caller read, so a lone password stays
    unconfirmed and late damage is the ambiguous ``EncryptionError``; a list
    confirmed at open and raises what the codec raises."""
    monkeypatch.setattr(password_confirm, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_reader, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_passwords, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    blob = _damaged_zipcrypto(zipfile.ZIP_DEFLATED, "late")
    for password, expected in (
        (RIGHT, EncryptionError),
        ([b"wrong", RIGHT], CorruptionError),
    ):
        with (
            open_archive(
                io.BytesIO(blob), password=password, seekable_members=True
            ) as ar,
            pytest.raises(expected) as caught,
            ar.open(NAME) as stream,
        ):
            stream.seek(100_000)
            stream.read()
        if expected is CorruptionError:
            assert not isinstance(caught.value, EncryptionError)


@pytest.mark.parametrize(
    "passwords", [[RIGHT], [b"wrong", RIGHT]], ids=["one-password", "password-list"]
)
@pytest.mark.parametrize(
    ("compression", "where", "expected"),
    [
        # The decoder took the prefix, so the password is right: plain damage.
        (zipfile.ZIP_DEFLATED, "late", CorruptionError),
        # The decoder failed inside the prefix: a wrong key looks the same.
        (zipfile.ZIP_DEFLATED, "early", EncryptionError),
        # No decoder to vouch for the key: only the CRC can, so damage stays
        # ambiguous wherever it is.
        (zipfile.ZIP_STORED, "late", EncryptionError),
    ],
    ids=["deflated-late", "deflated-early", "stored-late"],
)
def test_a_damaged_zipcrypto_member_raises_by_what_was_decoded_not_by_password_count(
    monkeypatch: pytest.MonkeyPatch,
    passwords: list[bytes],
    compression: int,
    where: str,
    expected: type[Exception],
) -> None:
    """Damage found after the decoder accepted the confirm prefix is
    ``CorruptionError``; earlier damage, or damage only a CRC finds in a stored member,
    is the ``EncryptionError`` that names both causes. One password or a list gives
    the same type."""
    monkeypatch.setattr(password_confirm, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_reader, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    monkeypatch.setattr(zip_passwords, "PASSWORD_CONFIRM_PREFIX_BYTES", 4096)
    blob = _damaged_zipcrypto(compression, where)
    password: bytes | list[bytes] = passwords[0] if len(passwords) == 1 else passwords
    with (
        open_archive(io.BytesIO(blob), password=password) as ar,
        pytest.raises(expected) as info,
        ar.open(NAME) as stream,
    ):
        stream.read()
    if expected is CorruptionError:
        assert not isinstance(info.value, EncryptionError)


class _BreaksAt(io.RawIOBase):
    """200 decoded bytes whose byte at ``fail_at`` is damaged: a read that would
    return it raises ``CorruptionError``, as a codec or the CRC would."""

    def __init__(self, fail_at: int) -> None:
        self.fail_at = fail_at
        self.pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1, /) -> bytes:
        end = 200 if size < 0 else min(200, self.pos + size)
        if self.pos <= self.fail_at < end:
            raise CorruptionError("damaged")
        data = bytes(end - self.pos)
        self.pos = end
        return data

    def readinto(self, b: Any, /) -> int:
        data = self.read(len(b))
        b[: len(data)] = data
        return len(data)

    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        assert whence == io.SEEK_SET
        self.pos = offset
        return offset


def _confirmed_after_100(fail_at: int) -> Any:
    return zip_passwords._UnconfirmedZipCryptoStream(
        cast(Any, _BreaksAt(fail_at)),
        payload_complete=lambda: True,
        confirmed_after=100,
    )


def test_unconfirmed_stream_splits_no_read_after_a_forward_seek() -> None:
    """A read after a forward seek cannot confirm, so it is not cut at the confirm
    point: a ``readinto`` fills the whole buffer."""
    stream = _confirmed_after_100(fail_at=1000)
    stream.seek(50)
    assert stream.readinto(bytearray(150)) == 150


@pytest.mark.parametrize(
    ("fail_at", "steps", "expected"),
    [
        # The read is split at the confirm point, so the failure lands after it.
        pytest.param(150, [("read", -1)], CorruptionError, id="read-all-past"),
        pytest.param(110, [("read", 120)], CorruptionError, id="read-spans-past"),
        pytest.param(90, [("read", 120)], EncryptionError, id="read-spans-before"),
        # A short readinto at the confirm point, then the failure after it.
        pytest.param(
            150, [("readinto", 150), ("readinto", 150)], CorruptionError, id="readinto"
        ),
        # A forward seek decodes nothing a read returned: no confirmation.
        pytest.param(
            150, [("seek", 120), ("read", -1)], EncryptionError, id="seek-past-prefix"
        ),
        # Nor does a read that starts past what reads from the start decoded.
        pytest.param(
            150,
            [("seek", 120), ("read", 10), ("read", -1)],
            EncryptionError,
            id="read-after-seek-past-prefix",
        ),
        # A seek back inside what reads decoded keeps counting from there.
        pytest.param(
            150,
            [("read", 50), ("seek", 10), ("read", 60), ("read", -1)],
            CorruptionError,
            id="seek-back-inside",
        ),
    ],
)
def test_unconfirmed_stream_counts_only_what_reads_from_the_start_decoded(
    fail_at: int, steps: list[tuple[str, int]], expected: type[Exception]
) -> None:
    """A lone password counts as confirmed once reads from the start decoded
    ``confirmed_after`` bytes without a failure; a forward seek does not count."""
    stream = _confirmed_after_100(fail_at)
    got: list[int] = []
    with pytest.raises(expected) as caught:
        for call, arg in steps:
            if call == "read":
                got.append(len(stream.read(arg)))
            elif call == "readinto":
                got.append(stream.readinto(bytearray(arg)))
            else:
                stream.seek(arg)
    if expected is CorruptionError:
        assert not isinstance(caught.value, EncryptionError)
    if steps[0][0] == "readinto":
        assert got == [100]


# ZipCrypto members decode through the shared codec layer.


@requires_zstd()
def test_zipcrypto_member_decodes_a_method_stdlib_cannot() -> None:
    """ZipCrypto over Zstd (method 93): stdlib ``zipfile`` never decoded this."""
    payload = DATA * 50
    compressed = zstd_backend().compress(payload)
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), payload, compression=93, compressed=compressed
    )
    assert _read_member(blob, RIGHT) == payload
    assert _read_member(blob, [b"wrong", RIGHT]) == payload


@requires_zstd()
def test_zipcrypto_zstd_confirm_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Several candidates on a large Zstd member confirm on a prefix, not the CRC."""
    payload = os.urandom(PASSWORD_CONFIRM_PREFIX_BYTES * 4)
    compressed = zstd_backend().compress(payload)
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), payload, compression=93, compressed=compressed
    )
    plans: list[password_confirm.PasswordConfirmPlan] = []
    real_plan = zip_passwords.plan_password_confirm

    def spy(*args: Any, **kwargs: Any) -> password_confirm.PasswordConfirmPlan:
        plans.append(real_plan(*args, **kwargs))
        return plans[-1]

    monkeypatch.setattr(zip_passwords, "plan_password_confirm", spy)
    assert _read_member(blob, [b"wrong", RIGHT]) == payload
    assert [plan.read_bytes for plan in plans] == [PASSWORD_CONFIRM_PREFIX_BYTES]


def test_zipcrypto_xz_member_decodes() -> None:
    """ZipCrypto over XZ (method 95), with one candidate and with two."""
    payload = DATA * 50
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), payload, compression=95, compressed=lzma.compress(payload)
    )
    assert _read_member(blob, RIGHT) == payload
    assert _read_member(blob, [b"wrong", RIGHT]) == payload


def test_zipcrypto_xz_confirm_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Several candidates on a large XZ member confirm on a prefix, not the CRC.

    Mutation check: dropping ``Codec.XZ`` from ``REJECTING_CODECS`` fails here, as
    the plan then reads the whole member.
    """
    payload = os.urandom(PASSWORD_CONFIRM_PREFIX_BYTES * 4)
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), payload, compression=95, compressed=lzma.compress(payload)
    )
    plans: list[password_confirm.PasswordConfirmPlan] = []
    real_plan = zip_passwords.plan_password_confirm

    def spy(*args: Any, **kwargs: Any) -> password_confirm.PasswordConfirmPlan:
        plans.append(real_plan(*args, **kwargs))
        return plans[-1]

    monkeypatch.setattr(zip_passwords, "plan_password_confirm", spy)
    assert _read_member(blob, [b"wrong", RIGHT]) == payload
    assert [plan.read_bytes for plan in plans] == [PASSWORD_CONFIRM_PREFIX_BYTES]


@pytest.mark.parametrize("compression", COMPRESSION_METHODS)
@pytest.mark.parametrize("passwords", [RIGHT, [b"wrong", RIGHT]], ids=["one", "two"])
def test_zipcrypto_member_seeks(compression: int, passwords: PasswordArg) -> None:
    """Back and forth: the stage restarts from its header for a backward seek."""
    payload = bytes(range(256)) * 300
    blob = build_zipcrypto_zip(RIGHT, NAME.encode(), payload, compression=compression)

    with (
        open_archive(io.BytesIO(blob), password=passwords, seekable_members=True) as ar,
        ar.open(NAME) as stream,
    ):
        stream.seek(40_000)
        assert stream.read(100) == payload[40_000:40_100]
        stream.seek(123)
        assert stream.read(10) == payload[123:133]
        stream.seek(-5, io.SEEK_END)
        assert stream.read() == payload[-5:]


def _seek_outcomes(stream: BinaryIO) -> list[object]:
    """Where out-of-range seeks land (or what they raise), and what a read there returns."""
    out: list[object] = []
    for offset, whence in (
        (-10, io.SEEK_END),
        (-100, io.SEEK_CUR),
        (1000, io.SEEK_SET),
    ):
        try:
            out.append(stream.seek(offset, whence))
        except ArchiveyError as exc:
            out.append(type(exc))
        out += [stream.tell(), stream.read(2)]
    return out


def test_zipcrypto_stored_out_of_range_seeks_match_an_unencrypted_member() -> None:
    """A STORED member's seek reaches the decrypt stage directly, and lands where the
    same member unencrypted does: a relative underflow clamps to 0 and a past-end
    seek keeps its position."""
    payload = b"hello"
    encrypted = build_zipcrypto_zip(
        RIGHT, NAME.encode(), payload, compression=zipfile.ZIP_STORED
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(NAME, payload)
    results = []
    for blob, password in ((encrypted, RIGHT), (buf.getvalue(), None)):
        with (
            open_archive(
                io.BytesIO(blob), password=password, seekable_members=True
            ) as ar,
            ar.open(NAME) as stream,
        ):
            results.append(_seek_outcomes(stream))
    assert results[0] == results[1] == [0, 0, b"he", 0, 0, b"he", 1000, 1000, b""]


def test_zipcrypto_stage_matches_stdlib() -> None:
    """The decrypt stage produces what stdlib's decrypter does, byte for byte."""
    blob = build_zipcrypto_zip(
        RIGHT, NAME.encode(), DATA * 20, compression=zipfile.ZIP_DEFLATED
    )
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        expected = zf.read(NAME, pwd=RIGHT)
    assert _read_member(blob, RIGHT) == expected


@pytest.mark.parametrize("piped", [False, True], ids=["file", "pipe"])
def test_a_zero_central_crc_takes_the_check_byte_from_the_local_crc(
    piped: bool,
) -> None:
    """Without bit 3 the ZipCrypto check byte is the CRC-32's high byte. A central
    CRC-32 of 0 the local header's replaces gives the check byte too, so the right
    password is accepted."""
    blob = bytearray(build_zipcrypto_zip(RIGHT, NAME.encode(), DATA))
    cd = blob.index(b"PK\x01\x02")
    blob[cd + 16 : cd + 20] = b"\0\0\0\0"
    source = NonSeekableBytesIO(bytes(blob)) if piped else io.BytesIO(bytes(blob))
    with open_archive(source, pipe=piped, password=RIGHT) as ar:
        if piped:
            read = []
            for _, stream in ar.stream_members():
                assert stream is not None
                read.append(stream.read())
            assert ar.members_report().error is None
            assert read == [DATA]
        else:
            assert ar.read(NAME) == DATA
        counts = ar.diagnostics.counts
    assert counts[DiagnosticCode.MEMBER_LOCAL_CRC_USED] == 1


def _zero_crc_fields(blob: bytes) -> bytes:
    """``blob`` with the CRC-32 field of its one local header and central entry 0."""
    raw = bytearray(blob)
    local = raw.index(b"PK\x03\x04")
    raw[local + 14 : local + 18] = b"\0\0\0\0"
    cd = raw.index(b"PK\x01\x02")
    raw[cd + 16 : cd + 20] = b"\0\0\0\0"
    return bytes(raw)


@pytest.mark.parametrize(
    "cipher",
    [
        pytest.param("zipcrypto", id="zipcrypto"),
        pytest.param("ae1", id="ae1", marks=requires("cryptography")),
        pytest.param("ae2", id="ae2", marks=requires("cryptography")),
    ],
)
@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED],
    ids=["stored", "deflated"],
)
@pytest.mark.parametrize(
    "repeat", [5, PASSWORD_CONFIRM_PREFIX_BYTES // 16], ids=["small", "past-prefix"]
)
@pytest.mark.parametrize(
    "passwords",
    [RIGHT, [RIGHT, b"other"], [b"other", RIGHT]],
    ids=["one", "right-first", "right-last"],
)
def test_a_directory_with_data_and_a_zero_crc_reads_with_any_password_list(
    cipher: str, compression: int, repeat: int, passwords: PasswordArg
) -> None:
    """A directory's CRC-32 field is 0 by convention, so over declared data it is no
    digest (the member lists no crc32), and AE-2 stores 0 by design. Choosing among
    several passwords must not match a candidate's plaintext against that 0: the
    right password reads the bytes with a password list as with one."""
    data = b"directory data!\n" * repeat
    name = b"d/"
    if cipher == "zipcrypto":
        blob = _zero_crc_fields(
            build_zipcrypto_zip(
                RIGHT, name, data, compression=compression, check_byte=0
            )
        )
    else:
        blob = build_aes_zip(
            [(name, data)],
            password=RIGHT,
            vendor_version=1 if cipher == "ae1" else 2,
            method=compression,
        )
        if cipher == "ae1":
            blob = _zero_crc_fields(blob)

    def read(password: PasswordArg) -> tuple[bytes, dict[DiagnosticCode, int]]:
        with open_archive(io.BytesIO(blob), password=password) as ar:
            member = ar.members()[0]
            assert member.type is MemberType.DIRECTORY
            assert HashAlgorithm.CRC32 not in member.hashes
            with ar.open(member) as stream:
                got = stream.read()
            return got, dict(ar.diagnostics.counts)

    got, reported = read(passwords)
    assert got == data
    # What the read reports is the same too, not just its bytes.
    assert reported == read(RIGHT)[1]


def _with_descriptor(blob: bytes) -> bytes:
    """``blob``'s one member moved to bit 3: the local header's CRC and sizes zeroed
    and a signed data descriptor holding them written after its data."""
    raw = bytearray(blob)
    local = raw.index(b"PK\x03\x04")
    crc, compressed, size = struct.unpack_from("<III", raw, local + 14)
    struct.pack_into("<III", raw, local + 14, 0, 0, 0)
    cd = raw.index(b"PK\x01\x02")
    descriptor = b"PK\x07\x08" + struct.pack("<III", crc, compressed, size)
    raw[cd:cd] = descriptor
    end = raw.rindex(b"PK\x05\x06")
    (offset,) = struct.unpack_from("<I", raw, end + 16)
    struct.pack_into("<I", raw, end + 16, offset + len(descriptor))
    return bytes(raw)


@pytest.mark.parametrize(
    "compression",
    [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED],
    ids=["stored", "deflated"],
)
@pytest.mark.parametrize("deferred", [False, True], ids=["local-crc", "descriptor-crc"])
def test_a_walked_directory_with_data_is_checked_against_its_crc(
    compression: int, deferred: bool
) -> None:
    """With no central directory the members come from their local headers. A
    directory there that declares data and stores a real CRC-32, in its local header
    or in the data descriptor after a bit-3 member's data, carries it as its digest,
    as from the directory, so a wrong password that passes the check byte ahead of
    the right one is rejected and the right one reads."""
    data = b"directory data!\n" * 5
    if deferred:
        # Under bit 3 the check byte is the DOS time's high byte, which is 0 here.
        blob = _with_descriptor(
            build_zipcrypto_zip(
                RIGHT,
                b"d/",
                data,
                compression=compression,
                extra_flags=0x08,
                check_byte=0,
            )
        )
    else:
        blob = build_zipcrypto_zip(RIGHT, b"d/", data, compression=compression)
    wrong = find_check_byte_collision(blob, "d/", RIGHT)
    walked = blob[: blob.index(b"PK\x01\x02")]
    with open_archive(io.BytesIO(walked), password=[wrong, RIGHT]) as ar:
        report = ar.members_report()
        assert isinstance(report.error, TruncatedError)
        member = report.members[0]
        assert member.type is MemberType.DIRECTORY
        with ar.open(member) as stream:
            assert stream.read() == data
        assert member.hashes == {
            HashAlgorithm.CRC32: zlib.crc32(data).to_bytes(4, "big")
        }


def test_a_limit_failed_candidate_stays_failed_once_the_kept_bytes_ran_out() -> None:
    """The candidate failure a decoder limit builds propagates as is from the shared
    trial, even when the pipe's kept bytes have run out: the ``ran_out`` rule, which
    leaves an error raised past them ``INCONCLUSIVE``, must not swallow it.

    Mutation check: deleting ``except EncryptionError: raise`` in
    ``_try_candidate`` makes this return ``INCONCLUSIVE``.
    """
    failures = zip_passwords._CandidateFailures()

    def decode(body: BinaryIO) -> BinaryIO:
        raise ResourceLimitError("LZMA dictionary over max_decoder_memory")

    with pytest.raises(EncryptionError) as raised:
        zip_passwords._try_candidate(
            io.BytesIO(b""),
            decode=decode,
            track=lambda stream: stream,
            judge=lambda decoded: password_confirm.PasswordConfirmVerdict.CONFIRMED,
            failures=failures,
            keyed_settings=True,
            is_aes=False,
            size=None,
            payload_complete=lambda: True,
            ran_out=lambda: True,
        )
    assert isinstance(raised.value.__cause__, ResourceLimitError)
    assert len(failures.limits) == 1


class _PanicException(BaseException):
    """Stands in for PyO3's ``pyo3_runtime.PanicException``."""


_PanicException.__name__ = "PanicException"
_PanicException.__module__ = "pyo3_runtime"


def _kernel_panic_corruption() -> CorruptionError:
    """A ``CorruptionError`` with a speedups kernel panic as its cause: a kernel bug,
    never damage, so the ``ran_out`` rule must not make it ``INCONCLUSIVE``."""
    error = CorruptionError("the ZipCrypto kernel panicked")
    error.__cause__ = _PanicException("index out of bounds")
    assert kernels.caused_by_panic(error)
    return error


@pytest.mark.parametrize(
    "error",
    [
        ResourceLimitError("decoded past max_nest_decoded_bytes"),
        UnsupportedFeatureError("an unsupported feature in the decoded data"),
        _kernel_panic_corruption(),
    ],
    ids=["limit", "unsupported", "kernel-panic"],
)
def test_an_error_no_wrong_key_causes_propagates_once_the_kept_bytes_ran_out(
    error: ArchiveyError,
) -> None:
    """Running out of the pipe's kept bytes can only explain damage the decoder sees
    (``CorruptionError``, ``TruncatedError``). An error a wrong key cannot cause, raised
    while judging a candidate, propagates as it does before the kept bytes run out; it
    never becomes ``INCONCLUSIVE``, which would let the read go on past a limit.
    """

    def judge(decoded: BinaryIO) -> password_confirm.PasswordConfirmVerdict:
        raise error

    with pytest.raises(type(error)) as raised:
        zip_passwords._try_candidate(
            io.BytesIO(b""),
            decode=lambda body: body,
            track=lambda stream: stream,
            judge=judge,
            failures=zip_passwords._CandidateFailures(),
            keyed_settings=False,
            is_aes=False,
            size=None,
            payload_complete=lambda: True,
            ran_out=lambda: True,
        )
    assert raised.value is error


def test_damage_past_the_kept_bytes_stays_inconclusive() -> None:
    """The other side of the ``ran_out`` rule: a ``CorruptionError`` raised once the
    pipe's kept bytes ran out leaves the candidate ``INCONCLUSIVE``."""

    def judge(decoded: BinaryIO) -> password_confirm.PasswordConfirmVerdict:
        raise TruncatedError("the kept bytes ended")

    verdict = zip_passwords._try_candidate(
        io.BytesIO(b""),
        decode=lambda body: body,
        track=lambda stream: stream,
        judge=judge,
        failures=zip_passwords._CandidateFailures(),
        keyed_settings=False,
        is_aes=False,
        size=None,
        payload_complete=lambda: True,
        ran_out=lambda: True,
    )
    assert verdict is password_confirm.PasswordConfirmVerdict.INCONCLUSIVE
