"""``reader.verify_all()`` and the member's verification level.

One test (or a few) per item of the contract in the ``verification-level-redesign``
change (design Decision 6), on ZIP and TAR. ``test_verification_contract.py`` runs the
rules that hold for every format across all of them and maps each item to its tests.
"""

from __future__ import annotations

import bz2
import contextlib
import dataclasses
import gzip
import io
import lzma
import random
import struct
import tarfile
import threading
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

from archivey import (
    ArchiveReader,
    ArchiveyConfig,
    DiagnosticCode,
    DiagnosticPolicy,
    open_archive,
)
from archivey.config import DecoderLimits, PasswordRequest
from archivey.diagnostics import VerifyReport
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    DiagnosticRaisedError,
    EncryptionError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.internal.streams.verification import raise_member_level
from archivey.types import ArchiveMember, MemberType, Verification
from tests.conftest import requires_binary, requires_for
from tests.streams_util import CountingBytesIO, NonSeekableBytesIO, open_archive_or_pipe
from tests.test_sequential_verification_levels import _archive

NONE = Verification.NONE
UNLOCKED = Verification.UNLOCKED
LENGTH = Verification.LENGTH
CHECKSUM = Verification.CHECKSUM

_DATA = b"verify all\n" * 4000
_COLLISION = (
    Path(__file__).parent / "fixtures" / "zipcrypto" / "check_byte_collision.zip"
)
_RAR5 = Path(__file__).parent / "fixtures" / "rar" / "encryption__.rar"


def _zip(tmp_path: Path) -> Path:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", _DATA)
        zf.writestr("b.txt", _DATA[::-1])
        zf.writestr("d/", b"")
    return path


def _corrupt_first_crc(path: Path) -> Path:
    """Flip ``a.txt``'s CRC-32 in its local header and the central directory."""
    raw = bytearray(path.read_bytes())
    for at in (raw.index(b"PK\x03\x04") + 14, raw.index(b"PK\x01\x02") + 16):
        (crc,) = struct.unpack_from("<I", raw, at)
        struct.pack_into("<I", raw, at, crc ^ 0xFFFFFFFF)
    path.write_bytes(bytes(raw))
    return path


def _tar(tmp_path: Path, keep: int | None = None) -> Path:
    """Three 5000-byte members; ``keep`` cuts the file to that many bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name in ("a", "b", "c"):
            info = tarfile.TarInfo(name)
            info.size = 5000
            tf.addfile(info, io.BytesIO(name.encode() * 5000))
    path = tmp_path / "a.tar"
    path.write_bytes(buf.getvalue()[:keep])
    return path


def _levels(members: list[ArchiveMember]) -> dict[str, tuple[Verification, ...]]:
    return {m.name: (m.verified, m.verifiable) for m in members}


# --- 1. failures are returned, not raised -----------------------------------------


def test_verify_all_returns_a_damaged_member_and_reads_on(tmp_path: Path) -> None:
    with open_archive(_corrupt_first_crc(_zip(tmp_path))) as reader:
        failures = reader.verify_all().failures
        assert [(m.name, type(e)) for m, e in failures] == [("a.txt", CorruptionError)]
        assert _levels(reader.members())["b.txt"] == (CHECKSUM, CHECKSUM)


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_verify_all_stops_at_listing_damage_without_raising(
    tmp_path: Path, streaming: bool
) -> None:
    # Cut inside b's data: b fails, and the listing cannot find c.
    with open_archive(_tar(tmp_path, keep=512 * 14), streaming=streaming) as reader:
        failures = reader.verify_all().failures
        assert [(m.name, type(e)) for m, e in failures] == [("b", TruncatedError)]
        report = reader.members_report()
        assert isinstance(report.error, TruncatedError)
        assert _levels(list(report.members)) == {
            "a": (LENGTH, LENGTH),
            "b": (UNLOCKED, LENGTH),
        }


def _tar_gz_with_a_bad_trailer(tmp_path: Path, size: int) -> Path:
    """A ``.tar.gz`` of a directory, two ``size``-byte files and a symlink, with the
    gzip trailer's CRC-32 flipped. A large ``size`` keeps the CRC out of the decoder's
    reach until the end-of-archive scan; a small one puts it in the first file's read.
    """
    rnd = random.Random(7)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        directory = tarfile.TarInfo("d")
        directory.type = tarfile.DIRTYPE
        tf.addfile(directory)
        for name in ("d/a", "d/b"):
            info = tarfile.TarInfo(name)
            info.size = size
            tf.addfile(info, io.BytesIO(rnd.randbytes(size)))
        link = tarfile.TarInfo("l")
        link.type = tarfile.SYMTYPE
        link.linkname = "d/a"
        tf.addfile(link)
    raw = bytearray(buf.getvalue())
    raw[-8] ^= 0xFF
    path = tmp_path / "bad.tar.gz"
    path.write_bytes(bytes(raw))
    return path


@pytest.mark.parametrize("size", [5000, 1 << 20], ids=["small", "large"])
@pytest.mark.parametrize("first", ["fresh", "listed", "streaming"])
def test_a_failed_stream_checksum_returns_every_file_it_covers(
    tmp_path: Path, size: int, first: str
) -> None:
    # The gzip CRC covers every file's bytes. Whether the listing ran first, and
    # whether a file's read or the end-of-archive scan reached the CRC, the files come
    # back as failures: the same answer each time.
    path = _tar_gz_with_a_bad_trailer(tmp_path, size)
    with open_archive(path, streaming=first == "streaming") as reader:
        if first == "listed":
            with pytest.raises(CorruptionError):
                reader.members()
        failures = reader.verify_all().failures
        assert [m.name for m, _e in failures] == ["d/a", "d/b"]
        assert all(isinstance(e, CorruptionError) for _m, e in failures)
        assert isinstance(reader.members_report().error, CorruptionError)
        if first != "streaming":
            # A second call answers the same.
            assert [m.name for m, _e in reader.verify_all().failures] == ["d/a", "d/b"]


def test_verify_all_on_a_closed_reader_is_a_usage_error(tmp_path: Path) -> None:
    reader = open_archive(_zip(tmp_path))
    reader.close()
    with pytest.raises(ArchiveyUsageError):
        reader.verify_all()


def test_verify_all_raises_an_escalated_diagnostic(tmp_path: Path) -> None:
    config = ArchiveyConfig(
        diagnostic_policy=DiagnosticPolicy(
            raise_on={DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING}
        )
    )
    path = _tar(tmp_path, keep=512 * 33)  # every member whole, no end marker
    with (
        open_archive(path, config=config) as reader,
        pytest.raises(DiagnosticRaisedError),
    ):
        reader.verify_all()


# --- 2. afterwards every member is at its ceiling -----------------------------------


def test_verify_all_brings_every_member_to_its_ceiling(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        assert reader.verify_all().failures == ()
        assert _levels(reader.members()) == {
            "a.txt": (CHECKSUM, CHECKSUM),
            "b.txt": (CHECKSUM, CHECKSUM),
            # No data of its own: nothing to read, so it is at its ceiling already.
            "d/": (UNLOCKED, UNLOCKED),
        }


def test_verify_all_returns_members_it_has_no_password_for() -> None:
    with open_archive(_COLLISION) as reader:
        failures = reader.verify_all().failures
        assert {m.name for m, _ in failures} == {"stored.txt", "deflated.txt"}
        assert all(isinstance(e, EncryptionError) for _, e in failures)
        assert all(m.verified is NONE for m in reader.members())


def test_verify_all_with_the_password_reaches_checksum() -> None:
    with open_archive(_COLLISION, password="secret") as reader:
        assert reader.verify_all().failures == ()
        assert set(_levels(reader.members()).values()) == {(CHECKSUM, CHECKSUM)}


# --- 3. a stream mirrors its member -------------------------------------------------


def test_a_held_stream_mirrors_what_verify_all_proved(tmp_path: Path) -> None:
    """A held stream's levels mirror its member: a second stream of the same member
    that proves it (``ArchiveStream.verify()``) raises the held one too, and the held
    one has not moved. ``verify_all()`` itself refuses to start beside a held
    stream."""
    with open_archive(
        _zip(tmp_path), seekable_members=True, concurrent_operations=True
    ) as reader:
        stream = reader.open("a.txt")
        assert (stream.verified, stream.verifiable) == (UNLOCKED, CHECKSUM)
        stream.read(10)
        with pytest.raises(ArchiveyUsageError, match="Close it first"):
            reader.verify_all()
        with reader.open("a.txt") as other:
            other.verify()
        assert (stream.verified, stream.verifiable) == (CHECKSUM, CHECKSUM)
        # 10. Proving the member did not touch the held stream.
        assert stream.tell() == 10
        assert stream.read() == _DATA[10:]
        stream.close()


def test_a_stream_read_raises_its_member(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        member = reader.get("a.txt")
        with reader.open(member) as stream:
            stream.read()
        assert (member.verified, member.verifiable) == (CHECKSUM, CHECKSUM)


@pytest.mark.parametrize("seekable", [False, True])
def test_a_full_count_read_raises_its_member_at_once(
    tmp_path: Path, seekable: bool
) -> None:
    # read(size) returns every byte and runs the CRC: the member knows before the
    # stream is read again, closed, or asked for its own level.
    with open_archive(_zip(tmp_path), seekable_members=seekable) as reader:
        member = reader.get("a.txt")
        stream = reader.open(member)
        assert stream.read(len(_DATA)) == _DATA
        assert member.verified is CHECKSUM
        stream.close()


@requires_binary("unrar")
def test_an_open_that_proves_the_password_raises_its_member() -> None:
    # RAR5's password check value is reliable: the open itself proves UNLOCKED.
    with open_archive(_RAR5, password="password") as reader:
        member = next(m for m in reader.members() if m.is_file)
        assert member.verified is NONE
        stream = reader.open(member)
        assert member.verified is UNLOCKED
        stream.close()


def test_a_stream_of_a_copy_raises_the_readers_member(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        member = reader.get("a.txt")
        copy = member.replace(mode=0o600)
        with reader.open(copy) as stream:
            stream.read()
            assert stream.verified is CHECKSUM
        assert member.verified is CHECKSUM
        # The copy keeps the values it was copied with.
        assert copy.verified is UNLOCKED


# --- 4 and 8. a proved member reads nothing ------------------------------------------


@pytest.mark.parametrize("password_only", [False, True])
def test_verify_on_a_proved_member_opens_nothing(
    tmp_path: Path, password_only: bool
) -> None:
    with open_archive(_zip(tmp_path), seekable_members=True) as reader:
        reader.verify_all()
        with reader.open("a.txt") as stream:
            # 8. Asking for the level reads nothing either.
            assert stream.verified is CHECKSUM
            assert stream.verify(password_only=password_only) is CHECKSUM
            assert stream.tell() == 0
            assert stream.read() == _DATA


def test_verify_on_a_forward_only_proved_member_still_consumes_it(
    tmp_path: Path,
) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        reader.verify_all()
        for member, stream in reader.stream_members():
            if stream is None:
                continue
            assert stream.verify() is member.verified
            assert stream._inner is None
            with pytest.raises(ArchiveyUsageError, match="verify"):
                stream.read(1)


def test_a_member_with_no_provable_key_is_still_read() -> None:
    # The target NONE is never "reached": the read runs, so its length checks do.
    # No fixture reaches a NONE ceiling through the public API yet: the shape is a 7z
    # AES folder with no CRC, which 7-Zip does not write (its end-to-end test comes
    # with the 7z folder work). So the ceiling is set by hand here.
    with open_archive(_COLLISION, password="secret") as reader:
        member = reader.get("stored.txt")
        # As a member whose key nothing can prove: its ceiling settles at NONE.
        raise_member_level(member, NONE, NONE)
        assert (member.verified, member.verifiable) == (NONE, NONE)
        with reader.open(member) as stream:
            stream.verify()
            assert stream._inner is not None


# --- 5. levels never fall -----------------------------------------------------------


def test_a_failed_read_leaves_the_level_where_it_was(tmp_path: Path) -> None:
    with open_archive(_corrupt_first_crc(_zip(tmp_path))) as reader:
        member = reader.get("a.txt")
        with reader.open(member) as stream, pytest.raises(CorruptionError):
            stream.read()
        assert (member.verified, member.verifiable) == (UNLOCKED, CHECKSUM)
        assert member.verified <= member.verifiable


def test_raise_member_level_never_lowers(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        member = reader.get("a.txt")
        raise_member_level(member, CHECKSUM, CHECKSUM)
        raise_member_level(member, LENGTH, LENGTH)
        assert (member.verified, member.verifiable) == (CHECKSUM, CHECKSUM)


def test_concurrent_raises_keep_the_maximum(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        member = reader.get("a.txt")
        levels = [LENGTH, CHECKSUM, UNLOCKED] * 200
        barrier = threading.Barrier(3)

        def raise_all(offset: int) -> None:
            barrier.wait()
            for level in levels[offset:] + levels[:offset]:
                raise_member_level(member, level, CHECKSUM)

        threads = [threading.Thread(target=raise_all, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert (member.verified, member.verifiable) == (CHECKSUM, CHECKSUM)


# --- 10. a second call --------------------------------------------------------------


def test_a_second_call_retries_the_members_that_failed() -> None:
    answer: list[str | None] = [None]
    asked: list[PasswordRequest] = []

    def provider(request: PasswordRequest) -> str | None:
        asked.append(request)
        return answer[0]

    with open_archive(_COLLISION, password=provider) as reader:
        assert len(reader.verify_all().failures) == 2
        first = len(asked)
        assert first > 0
        answer[0] = "secret"
        assert reader.verify_all().failures == ()
        assert len(asked) > first
        assert set(_levels(reader.members()).values()) == {(CHECKSUM, CHECKSUM)}


@pytest.mark.parametrize("concurrent", [False, True], ids=["default", "concurrent"])
def test_a_callback_during_verify_all_cannot_call_the_reader(concurrent: bool) -> None:
    """A password provider that runs inside ``verify_all()`` is a callback, not the
    library's own call under its pass: a lookup call or a pass from it raises."""
    outcomes: list[object] = []

    def provider(request: PasswordRequest) -> str | None:
        for call in (
            reader.members,
            lambda: reader.read(name),
            lambda: list(reader.stream_members()),
        ):
            try:
                outcomes.append(call())
            except ArchiveyUsageError as exc:
                outcomes.append(exc)
        return "secret"

    with open_archive(_COLLISION) as plain:
        name = plain.members()[0].name
    with open_archive(
        _COLLISION, password=provider, concurrent_operations=concurrent
    ) as reader:
        assert reader.verify_all().failures == ()
    assert outcomes
    assert all(isinstance(o, ArchiveyUsageError) for o in outcomes), outcomes


def test_a_second_call_skips_proved_members(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        reader.verify_all()
        seen: list[str] = []
        for member, _stream in reader.stream_members(
            lambda m: m.verified < m.verifiable or m.verifiable is NONE
        ):
            seen.append(member.name)
        assert seen == []
        assert reader.verify_all().failures == ()


# --- 11. streaming: one pass --------------------------------------------------------


def test_streaming_verify_all_is_the_one_pass(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path), streaming=True) as reader:
        assert reader.verify_all().failures == ()
        report = reader.members_report()
        assert report.error is None
        assert _levels(list(report.members))["a.txt"] == (CHECKSUM, CHECKSUM)
        with pytest.raises(ArchiveyUsageError):
            reader.verify_all()


# --- 12. archive-level findings are diagnostics, not levels -------------------------


def test_a_missing_end_marker_is_a_diagnostic(tmp_path: Path) -> None:
    with open_archive(_tar(tmp_path, keep=512 * 33)) as reader:
        assert reader.verify_all().failures == ()
        assert reader.members_report().error is None
        assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING]
        assert {m.verified for m in reader.members()} == {LENGTH}


def test_member_level_is_not_part_of_equality(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        member = reader.get("a.txt")
        before = member.replace()
        reader.verify_all()
        assert member == before
        assert member.type is MemberType.FILE


# --- The report: ok, structure_error, raise_for_failure, diagnostics


def test_an_intact_archive_reports_ok(tmp_path: Path) -> None:
    with open_archive(_zip(tmp_path)) as reader:
        report = reader.verify_all()
    assert report.ok
    assert report.failures == ()
    assert report.structure_error is None
    report.raise_for_failure()  # does nothing


@pytest.mark.parametrize("streaming", [False, True])
def test_a_cut_central_directory_is_not_ok_with_no_member_failure(
    tmp_path: Path, streaming: bool
) -> None:
    # The outside review's case: no member failed, but the walk stopped early, so an
    # empty failure list alone would have passed a damaged archive. A streaming reader
    # takes ``structure_error`` from the pass ``verify_all()`` itself ran.
    path = _zip(tmp_path)
    data = path.read_bytes()
    path.write_bytes(data[: len(data) - 30])
    with open_archive(path, streaming=streaming) as reader:
        report = reader.verify_all()
        assert report.failures == ()
        assert isinstance(report.structure_error, TruncatedError)
        assert repr(report.structure_error) == repr(reader.members_report().error)
    assert not report.ok
    with pytest.raises(TruncatedError):
        report.raise_for_failure()


@pytest.mark.parametrize("streaming", [False, True])
def test_a_tar_cut_between_members_is_not_ok(tmp_path: Path, streaming: bool) -> None:
    # No check fails: the cut leaves a shorter TAR whose members are all whole.
    with open_archive(_tar(tmp_path, keep=512 * 33), streaming=streaming) as reader:
        report = reader.verify_all()
    assert report.failures == ()
    assert report.structure_error is None
    (sign,) = report.damage
    assert sign.code is DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    assert not report.ok
    with pytest.raises(DiagnosticRaisedError) as raised:
        report.raise_for_failure()
    assert raised.value.diagnostic is sign


def test_the_error_for_a_sign_of_damage_escapes_its_text_once(tmp_path: Path) -> None:
    with open_archive(_tar(tmp_path, keep=512 * 33)) as reader:
        report = reader.verify_all()
    sign = dataclasses.replace(report.damage[0], message="bad name 'a\x1b.txt'")
    assert sign.message == "bad name 'a\\x1b.txt'"
    with pytest.raises(DiagnosticRaisedError) as raised:
        dataclasses.replace(report, damage=(sign,)).raise_for_failure()
    assert raised.value.message == sign.message
    assert raised.value.raw_message == "bad name 'a\x1b.txt'"


def test_an_ignored_sign_of_damage_leaves_the_report_ok(tmp_path: Path) -> None:
    code = DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy(ignore=[code]))
    with open_archive(_tar(tmp_path, keep=512 * 33), config=config) as reader:
        report = reader.verify_all()
        assert reader.diagnostics.counts[code] == 1
    assert report.damage == ()
    assert report.ok


def test_an_empty_tar_is_whole(tmp_path: Path) -> None:
    # An empty TAR is only zeros, so no byte confirms the format that its name gives.
    # That says how the format was found and nothing about damage. STRICT refuses it.
    path = tmp_path / "empty.tar"
    with tarfile.open(path, "w"):
        pass
    with open_archive(path) as reader:
        report = reader.verify_all()
        counts = dict(reader.diagnostics.counts)
    assert report.damage == ()
    assert report.ok
    assert counts[DiagnosticCode.EXTENSION_FORMAT_UNCONFIRMED] == 1
    strict = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    with (
        pytest.raises(DiagnosticRaisedError, match="extension"),
        open_archive(path, config=strict) as reader,
    ):
        reader.members()


@pytest.mark.parametrize(
    ("data", "code"),
    [
        pytest.param(
            bytes(512), DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING, id="one-block"
        ),
        pytest.param(
            bytes(1024) + b"junk" * 128,
            DiagnosticCode.ARCHIVE_TRAILING_DATA,
            id="data-after-the-end",
        ),
    ],
)
def test_a_memberless_tar_with_a_sign_of_damage_is_not_whole(
    tmp_path: Path, data: bytes, code: DiagnosticCode
) -> None:
    path = tmp_path / "a.tar"
    path.write_bytes(data)
    with open_archive(path) as reader:
        report = reader.verify_all()
    assert [sign.code for sign in report.damage] == [code]
    assert not report.ok


def test_a_sign_of_damage_counts_past_the_retention_budget(tmp_path: Path) -> None:
    config = ArchiveyConfig(max_retained_diagnostic_references=0)
    with open_archive(_tar(tmp_path, keep=512 * 33), config=config) as reader:
        report = reader.verify_all()
        assert reader.diagnostics.retained == ()
    assert [sign.code for sign in report.damage] == [
        DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    ]
    assert not report.ok


def test_a_sign_of_damage_from_an_earlier_read_counts(tmp_path: Path) -> None:
    # The read verifies the member, so verify_all() does not read it again, and what
    # the read found must still count.
    path = tmp_path / "a.txt.gz"
    path.write_bytes(gzip.compress(b"hello") + b"trailing garbage")
    with open_archive(path) as reader:
        (member,) = reader.members()
        assert reader.read(member) == b"hello"
        report = reader.verify_all()
    assert [sign.code for sign in report.damage] == [
        DiagnosticCode.ARCHIVE_TRAILING_DATA
    ]
    assert not report.ok


def test_raise_for_failure_raises_the_first_member_failure(tmp_path: Path) -> None:
    with open_archive(_corrupt_first_crc(_zip(tmp_path))) as reader:
        report = reader.verify_all()
    assert not report.ok
    ((member, error),) = report.failures
    assert member.name == "a.txt"
    with pytest.raises(CorruptionError) as raised:
        report.raise_for_failure()
    assert raised.value is error


def test_the_report_is_not_a_sequence(tmp_path: Path) -> None:
    # ``if not reader.verify_all():`` must not read as "every check passed".
    with open_archive(_zip(tmp_path)) as reader:
        report = reader.verify_all()
    assert not hasattr(report, "__len__")
    assert not hasattr(report, "__iter__")
    with pytest.raises(TypeError, match=r"VerifyReport\.ok"):
        bool(report)


def _no_eof_tar(tmp_path: Path) -> Path:
    """Two members and no end-of-archive blocks."""
    path = tmp_path / "noeof.tar"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name in ("a.txt", "b.txt"):
            info = tarfile.TarInfo(name)
            info.size = len(_DATA)
            tf.addfile(info, io.BytesIO(_DATA))
    member_size = 512 + len(_DATA) + (-len(_DATA)) % 512
    path.write_bytes(buf.getvalue()[: 2 * member_size])
    return path


def _verify_after(
    path: Path, before: Callable[[ArchiveReader], object]
) -> VerifyReport:
    with open_archive(path) as reader:
        before(reader)
        return reader.verify_all()


def _first_member(reader: ArchiveReader) -> object:
    return next(iter(reader))


def _twice(reader: ArchiveReader) -> object:
    return reader.verify_all()


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(lambda reader: None, id="nothing"),
        pytest.param(lambda reader: reader.members(), id="members"),
        pytest.param(_first_member, id="first-member"),
        pytest.param(lambda reader: reader.members_report(), id="members_report"),
        pytest.param(_twice, id="verify_all"),
    ],
)
def test_listing_diagnostics_are_in_the_report_whatever_ran_first(
    tmp_path: Path, before: Callable[[ArchiveReader], object]
) -> None:
    # A TAR with no end-of-archive blocks: the walk reports it, and the archive
    # is not ``ok``. The report holds it once, whether the listing ran before the call,
    # partly before, during it, or in an earlier verify_all().
    report = _verify_after(_no_eof_tar(tmp_path), before)
    assert not report.ok
    assert report.diagnostics.counts == {DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING: 1}
    assert [d.code for d in report.diagnostics.retained] == [
        DiagnosticCode.ARCHIVE_EOF_MARKER_MISSING
    ]


@pytest.mark.parametrize("list_first", [False, True])
def test_findings_at_open_are_in_the_report(tmp_path: Path, list_first: bool) -> None:
    # A ZIP reads its index at open: what it finds there is the listing's, as a TAR
    # walk's findings are, and the report holds it.
    path = tmp_path / "trailing.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", _DATA)
    path.write_bytes(buf.getvalue() + b"JUNK" * 4)
    with open_archive(path) as reader:
        if list_first:
            reader.members()
        report = reader.verify_all()
    assert not report.ok
    assert report.diagnostics.counts == {DiagnosticCode.ARCHIVE_TRAILING_DATA: 1}


def _bad_link_zip(tmp_path: Path, *, trailing: bytes = b"") -> Path:
    """A ZIP whose deflated symlink target does not decode, with ``trailing`` after it."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", _DATA)
        link = zipfile.ZipInfo("lnk")
        link.create_system = 3
        link.external_attr = (0o120777 << 16) | 0x20
        link.compress_type = zipfile.ZIP_DEFLATED
        zf.writestr(link, b"a.txt" * 40)
    raw = bytearray(buf.getvalue())
    at = raw.index(b"lnk") + 3  # just past the name in the local header
    raw[at : at + 4] = b"\xff\xff\xff\xff"
    path = tmp_path / "badlink.zip"
    path.write_bytes(bytes(raw) + trailing)
    return path


def test_link_targets_read_after_the_walk_are_in_the_report(tmp_path: Path) -> None:
    # The listing reads link targets after the walk's last step. A damaged one is the
    # listing's finding too, so the report holds it with members() called first. Red
    # if the listing work outside a walk step does not count in the listing's scope.
    with open_archive(_bad_link_zip(tmp_path)) as reader:
        reader.members()
        report = reader.verify_all()
        assert DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE in reader.diagnostics.counts
    assert DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE in report.diagnostics.counts


@pytest.mark.parametrize("budget", [256, 1, 0])
def test_findings_before_and_during_the_call_join(tmp_path: Path, budget: int) -> None:
    # Trailing data is found at open, before the call; the damaged link target when
    # the call finishes the listing. The report holds both, in the order emitted, and
    # keeps no more of them than the retention budget allows.
    path = _bad_link_zip(tmp_path, trailing=b"JUNK" * 4)
    config = ArchiveyConfig(max_retained_diagnostic_references=budget)
    with open_archive(path, config=config) as reader:
        report = reader.verify_all()
    summary = report.diagnostics
    assert summary.counts == {
        DiagnosticCode.ARCHIVE_TRAILING_DATA: 1,
        DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE: 1,
    }
    assert summary.total_count == 2
    codes = [d.code for d in summary.retained]
    assert (
        codes
        == [
            DiagnosticCode.ARCHIVE_TRAILING_DATA,
            DiagnosticCode.SYMLINK_TARGET_UNAVAILABLE,
        ][: min(budget, 2)]
    )
    assert summary.dropped_count == 2 - len(codes)


def test_a_member_read_before_the_call_keeps_its_findings(tmp_path: Path) -> None:
    # The call skips a member a read before it verified, so what that read found
    # stays on the reader only (the spec's .gz row).
    path = tmp_path / "trailing.gz"
    path.write_bytes(gzip.compress(_DATA) + b"GARBAGE" * 4)
    with open_archive(path) as reader:
        with reader.open(reader.members()[0]) as stream:
            stream.read()
        report = reader.verify_all()
        assert DiagnosticCode.ARCHIVE_TRAILING_DATA in reader.diagnostics.counts
    assert DiagnosticCode.ARCHIVE_TRAILING_DATA not in report.diagnostics.counts


def test_the_open_time_data_probe_is_not_the_listing() -> None:
    # Opening a .gz decodes a byte of its member to check it. With an empty member
    # that read reaches the bytes after it: a member read, not the listing's finding,
    # so the call's own read of the member reports it once, on a first call.
    data = gzip.compress(b"") + b"GARBAGE" * 4
    with open_archive(io.BytesIO(data)) as reader:
        report = reader.verify_all()
    assert report.diagnostics.counts == {DiagnosticCode.ARCHIVE_TRAILING_DATA: 1}


# --- a pass that went back to members an earlier pass had read --------------------


def _compressed(container: str, compress: Callable[[bytes], bytes], size: int) -> bytes:
    """Four ``size``-byte files of random data in a compressed ``container``."""
    rng = random.Random(5)
    files = {name: rng.randbytes(size) for name in "abcd"}
    if container != "tar":
        return compress(_archive(container, files))
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = size
            tf.addfile(info, io.BytesIO(data))
    return compress(out.getvalue())


def _pass_over(reader: ArchiveReader, count: int) -> None:
    """Read the first ``count`` members in a pass, then leave it."""
    with reader.stream_members() as members:
        for index, (_, stream) in enumerate(members, 1):
            assert stream is not None
            stream.read()
            if index == count:
                break


_CODECS = {"gz": gzip.compress, "bz2": bz2.compress, "xz": lzma.compress}


# The members each pass before ``verify_all()`` reads. Every pass starts at the first
# member, so a second one, and ``verify_all()`` itself, goes back in the stream; the
# last case has ended the listing in a pass that went back.
@pytest.mark.parametrize("passes", [(1,), (2, 1), (1, 4)], ids=str)
@pytest.mark.parametrize("size", [900, 200_000])
@pytest.mark.parametrize("codec", list(_CODECS))
@requires_for("archivey_package_formats", "cpio", "ar")
@pytest.mark.parametrize("container", ["tar", "cpio", "ar"])
def test_verify_all_of_an_intact_archive_after_a_pass_left_part_way(
    container: str, codec: str, size: int, passes: tuple[int, ...]
) -> None:
    data = _compressed(container, _CODECS[codec], size)
    with open_archive(io.BytesIO(data)) as reader:
        for count in passes:
            _pass_over(reader, count)
        for _ in range(2):
            assert reader.verify_all().failures == ()
            assert set(_levels(reader.members()).values()) == {(CHECKSUM, CHECKSUM)}


@pytest.mark.parametrize("passes", [(1,), (1, 4)], ids=str)
@requires_for("archivey_package_formats", "cpio")
@pytest.mark.parametrize("container", ["tar", "cpio"])
def test_verify_all_after_a_pass_left_part_way_reads_the_archive_once_at_most(
    container: str, passes: tuple[int, ...]
) -> None:
    source = CountingBytesIO(_compressed(container, gzip.compress, 200_000))
    size = source.seek(0, io.SEEK_END)
    source.seek(0)
    with open_archive(source) as reader:
        for count in passes:
            _pass_over(reader, count)
        before = source.bytes_read
        assert reader.verify_all().ok
        assert source.bytes_read - before < size * 1.1


@pytest.mark.parametrize("passes", [(1,), (2, 1), (1, 4)], ids=str)
@requires_for("archivey_package_formats", "cpio")
@pytest.mark.parametrize("container", ["tar", "cpio"])
def test_verify_all_of_a_cut_archive_after_a_pass_left_part_way(
    container: str, passes: tuple[int, ...]
) -> None:
    # The gzip trailer is cut, so nothing can check the files.
    data = _compressed(container, gzip.compress, 900)[:-4]
    with open_archive(io.BytesIO(data)) as reader:
        for count in passes:
            with contextlib.suppress(TruncatedError):
                _pass_over(reader, count)
        for _ in range(2):
            failed = reader.verify_all().failures
            assert [m.name for m, _ in failed] == ["a", "b", "c", "d"]


def test_verify_all_after_two_passes_reports_trailing_data_once() -> None:
    data = _compressed("tar", gzip.compress, 900) + b"junk after the gzip stream"
    with open_archive(io.BytesIO(data)) as reader:
        _pass_over(reader, 1)
        _pass_over(reader, 4)
        reader.verify_all()
        assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


@pytest.mark.parametrize("mode", ["w:gz", "w:bz2", "w:xz"])
def test_an_intact_tar_padded_to_a_tape_record_passes(
    tmp_path: Path, mode: str
) -> None:
    """``tar -b 4096`` pads to 2 MiB. The checksum past the zeros is still reached, so
    no file is reported as unverified."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 5
        tf.addfile(info, io.BytesIO(b"hello"))
    data = raw.getvalue().ljust(4096 * 512, b"\0")
    pack = {"w:gz": gzip.compress, "w:bz2": bz2.compress, "w:xz": lzma.compress}[mode]
    path = tmp_path / f"tape.tar.{mode[2:]}"
    path.write_bytes(pack(data))
    with open_archive(path) as ar:
        report = ar.verify_all()
    report.raise_for_failure()


@pytest.mark.parametrize("from_pipe", [False, True], ids=["file", "pipe"])
def test_the_padding_of_a_tape_record_is_not_a_decompression_bomb(
    from_pipe: bool,
) -> None:
    """``tar -b 8192`` pads to 4 MiB. The zeros compress about 1000:1, and a member
    that compresses well brings the total past the 5 MiB where the ratio check starts;
    the padding does not count toward it."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.bin")
        info.size = (4 << 20) + 100 * 1024
        tf.addfile(info, io.BytesIO(b"A" * info.size))
    data = gzip.compress(raw.getvalue().ljust(8 << 20, b"\0"), 9)
    assert (8 << 20) / len(data) > 800
    source = NonSeekableBytesIO(data) if from_pipe else io.BytesIO(data)
    with open_archive_or_pipe(source, pipe=from_pipe) as ar:
        ar.verify_all().raise_for_failure()


@pytest.mark.parametrize("mode", ["random", "streaming", "pipe"])
@pytest.mark.parametrize("short_of_limit", [8192, 1536, 1024])
def test_padding_does_not_change_the_ratio_verdict_near_the_limit(
    mode: str, short_of_limit: int
) -> None:
    """The walk reads ahead of the end-of-archive marker, into the padding. A member
    just under the 5 MiB where the check starts passes with or without padding, and one
    that takes the marker over it is refused with or without."""
    size = (5 << 20) - short_of_limit
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.bin")
        info.size = size
        tf.addfile(info, io.BytesIO(b"A" * size))
    bare = raw.getvalue()[: 512 + size + 1024]
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(live_ratio_activation_threshold=5 << 20)
    )

    def passes(tar: bytes) -> bool:
        data = gzip.compress(tar, 9)
        source = NonSeekableBytesIO(data) if mode == "pipe" else io.BytesIO(data)
        try:
            with open_archive_or_pipe(
                source,
                streaming=mode == "streaming",
                pipe=mode == "pipe",
                config=config,
            ) as ar:
                ar.verify_all().raise_for_failure()
        except ResourceLimitError:
            return False
        return True

    # The header and the two zero blocks of the marker count, as they always did.
    fits = short_of_limit >= 512 + 1024
    assert (passes(bare), passes(bare.ljust(6 << 20, b"\0"))) == (fits, fits)


def test_a_member_that_is_a_decompression_bomb_is_still_refused() -> None:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.bin")
        info.size = 12 << 20
        tf.addfile(info, io.BytesIO(bytes(info.size)))
    data = gzip.compress(raw.getvalue(), 9)
    with (
        pytest.raises(ResourceLimitError, match="decompression ratio"),
        open_archive(io.BytesIO(data)) as ar,
    ):
        ar.members()
