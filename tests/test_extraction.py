"""Safe-extraction tests: universal filters, policy transforms, BombTracker, and the
ExtractionCoordinator across ZIP / TAR / directory backends.

Covers ``dev-docs/topics/extraction.md`` and the hostile archives of
``topics/testing.md`` (path traversal, symlink escape, zip bomb, entry-count bomb).
"""

from __future__ import annotations

import contextlib
import errno
import gzip
import io
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import time
import unicodedata
import warnings
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from archivey import ArchiveyConfig, ExtractionPolicy, open_archive
from archivey.config import DecoderLimits, ExtractionLimits
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ExtractionError,
    FilterRejectionError,
    LinkTargetNotFoundError,
    ResourceLimitError,
    TruncatedError,
)
from archivey.internal import (
    extraction as extraction_module,
    filters as filters_module,
    spellings,
)
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError, BombTracker
from archivey.internal.extraction import _CHUNK, ExtractionCoordinator
from archivey.internal.filters import (
    POLICY_TRANSFORMS,
    _names_passed_on_windows,
    _resolve_with_pathlib,
    apply_name_policy,
    check_universal,
    parent_resolves_within_root,
    resolve_or_raise_on_loop,
    resolves_through_itself,
    transform_standard,
    transform_strict,
)
from archivey.internal.link_watch import LinkWatch
from archivey.internal.streams.archive_stream import MemberStreamParts
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    ExtractionResult,
    ExtractionStatus,
    MemberType,
    OnProblem,
    OverwritePolicy,
)
from tests.conftest import binary_refusal, case_sensitive
from tests.corruption_util import raises_corruption_not_truncation
from tests.extract_util import open_and_extract
from tests.memory_util import collector_paused
from tests.streams_util import NonSeekableBytesIO, SizedNonSeekable, open_mode

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _member(
    name: str,
    *,
    raw: bytes | None = None,
    type: MemberType = MemberType.FILE,
    mode: int | None = None,
    link_target: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
) -> ArchiveMember:
    return ArchiveMember(
        type=type,
        name=name,
        raw_name=raw if raw is not None else name.encode(),
        mode=mode,
        link_target=link_target,
        uid=uid,
        gid=gid,
    )


def _tar_bytes(specs: list[tuple], *, mode: str = "w") -> bytes:
    """Build a tar from (kind, name, payload) specs.

    kind: "file" (payload=bytes), "sym"/"hard" (payload=linkname), "dir" (payload=None).
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as t:
        for kind, name, payload in specs:
            if kind == "file":
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = 0o644
                t.addfile(info, io.BytesIO(payload))
            elif kind == "dir":
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                t.addfile(info)
            elif kind == "sym":
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = payload
                t.addfile(info)
            elif kind == "hard":
                info = tarfile.TarInfo(name)
                info.type = tarfile.LNKTYPE
                info.linkname = payload
                t.addfile(info)
    return buf.getvalue()


def _write_zip(path: Path, entries: dict[str, bytes], mode: int | None = None) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            if mode is not None:
                info = zipfile.ZipInfo(name)
                info.create_system = 3  # Unix
                info.external_attr = mode << 16
                z.writestr(info, data)
            else:
                z.writestr(name, data)


# ---------------------------------------------------------------------------
# check_universal — universal path-safety (task 1.4 / topics/testing.md)
# ---------------------------------------------------------------------------


# Names are faithful now (normalization keeps a leading "/" and every ".."), so the
# check runs on member.name directly.
@pytest.mark.parametrize(
    "name",
    [
        "../evil",  # escaping traversal
        "../../etc/passwd",
        "foo/../bar",  # internal traversal is also rejected under the default RAISE
        "/etc/x",  # absolute
    ],
)
def test_check_universal_rejects_traversal(tmp_path: Path, name: str) -> None:
    with pytest.raises(FilterRejectionError):
        check_universal(_member(name), tmp_path)


def test_check_universal_rejects_null_byte(tmp_path: Path) -> None:
    with pytest.raises(FilterRejectionError):
        check_universal(_member("a\x00b"), tmp_path)


@pytest.mark.parametrize("name", ["C:evil", "c:evil", "C:\\evil"])
def test_check_universal_rejects_drive_letter(tmp_path: Path, name: str) -> None:
    with pytest.raises(FilterRejectionError, match="Absolute path"):
        check_universal(_member(name), tmp_path)


@pytest.mark.parametrize("name", ["Ä:foo", "Ω:foo", "日:foo"])
def test_non_ascii_letter_before_colon_is_not_a_drive_letter(name: str) -> None:
    """A drive letter is a single *ASCII* letter, as the comment beside the test says.

    ``str.isalpha()`` is Unicode-wide, so these names were classified as Windows
    absolute paths. Asserted on the predicate rather than through ``check_universal``
    because what happens to such a name afterwards is platform-specific: on Windows the
    colon makes it a drive-relative / ADS spelling and the destination-root check
    rejects it, correctly and for a different reason.
    """
    from archivey.internal.filters import _is_absolute

    assert _is_absolute(name) is False
    assert _is_absolute("C" + name[1:]) is True


@pytest.mark.skipif(
    os.name != "posix", reason="a colon in a filename is only ordinary on POSIX"
)
@pytest.mark.parametrize("name", ["Ä:foo", "Ω:foo", "日:foo"])
def test_check_universal_allows_non_ascii_letter_before_colon(
    tmp_path: Path, name: str
) -> None:
    """Under TRUSTED this check is the only thing between the member and the disk.

    These are ordinary POSIX filenames, and the drive-letter test was blocking them.
    """
    check_universal(_member(name), tmp_path)


def test_check_universal_rejects_root_named_file(tmp_path: Path) -> None:
    with pytest.raises(FilterRejectionError, match="extraction root"):
        check_universal(_member("."), tmp_path)
    with pytest.raises(FilterRejectionError, match="extraction root"):
        check_universal(_member(""), tmp_path)


@pytest.mark.parametrize("name", ["./.", "././", ".//."])
def test_check_universal_rejects_a_file_named_as_the_root_in_several_segments(
    tmp_path: Path, name: str
) -> None:
    for kind in (MemberType.FILE, MemberType.SYMLINK, MemberType.HARDLINK):
        with pytest.raises(FilterRejectionError, match="extraction root"):
            check_universal(_member(name, type=kind, link_target="x"), tmp_path)


@pytest.mark.parametrize("name", [".\\.", ".\\"])
def test_a_backslash_name_is_the_root_only_where_a_backslash_separates(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(filters_module, "_BACKSLASH_SEPARATES", False)
    filters_module.check_name_shape(_member(name))
    monkeypatch.setattr(filters_module, "_BACKSLASH_SEPARATES", True)
    with pytest.raises(FilterRejectionError, match="extraction root"):
        filters_module.check_name_shape(_member(name))


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
@pytest.mark.parametrize("name", [".\\.", ".\\"])
def test_trusted_writes_a_file_named_with_dots_and_a_backslash(
    tmp_path: Path, name: str
) -> None:
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", name, b"x")])),
        tmp_path,
        policy=ExtractionPolicy.TRUSTED,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED]
    assert (tmp_path / name).read_bytes() == b"x"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_a_hard_link_to_an_unselected_file_refused_as_the_root_is_refused(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """``.\\.`` is the root only once the policy writes its ``\\`` as ``/``, so the
    source is refused on the rewritten name."""
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", ".\\.", b"x"), ("hard", "h", ".\\.")])),
        tmp_path,
        policy=policy,
        streaming=streaming,
        members=["h"],
    )
    assert [r.status for r in report.results] == [ExtractionStatus.BLOCKED]
    assert isinstance(report.results[0].error, FilterRejectionError)
    assert list(tmp_path.iterdir()) == []


def test_check_universal_rejects_a_file_win32_trims_to_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Win32 drops a trailing run of dots and spaces, so ``out\\...`` is ``out``.
    Elsewhere ``...`` is a name like any other."""
    monkeypatch.setattr(filters_module, "_TRIMS_NAMES", False)
    check_universal(_member("..."), tmp_path)
    monkeypatch.setattr(filters_module, "_TRIMS_NAMES", True)
    for name in ("...", " ", "./.. ", ". /..."):
        with pytest.raises(FilterRejectionError):
            check_universal(_member(name), tmp_path)
    check_universal(_member(".../x"), tmp_path)


@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_a_file_never_takes_the_place_of_the_destination(
    tmp_path: Path, policy: ExtractionPolicy, overwrite: OverwritePolicy
) -> None:
    """The caller's empty destination was removed for the file ``.\\.`` under
    ``REPLACE``, and ``RENAME`` aimed at ``out (1)`` beside it. ``TRUSTED`` on POSIX
    writes that name as a file of its own, so there it is ``./.``."""
    name = "./." if policy is ExtractionPolicy.TRUSTED else ".\\."
    dest = tmp_path / "out"
    dest.mkdir()
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", name, b"x")])),
        dest,
        policy=policy,
        overwrite=overwrite,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.BLOCKED]
    assert isinstance(report.results[0].error, FilterRejectionError)
    assert [p.name for p in tmp_path.iterdir()] == ["out"]
    assert list(dest.iterdir()) == []


def test_check_universal_allows_root_directory(tmp_path: Path) -> None:
    check_universal(_member(".", type=MemberType.DIRECTORY), tmp_path)


def test_check_universal_rejects_special_file(tmp_path: Path) -> None:
    with pytest.raises(FilterRejectionError):
        check_universal(_member("dev", type=MemberType.OTHER), tmp_path)


def test_check_universal_rejects_symlink_escape(tmp_path: Path) -> None:
    m = _member("link", type=MemberType.SYMLINK, link_target="../../etc/passwd")
    with pytest.raises(FilterRejectionError):
        check_universal(m, tmp_path)


def test_check_universal_names_a_symlink_escape_not_a_hardlink_target(
    tmp_path: Path,
) -> None:
    sym = _member("link", type=MemberType.SYMLINK, link_target="../outside.txt")
    with pytest.raises(
        FilterRejectionError, match="Symlink target escapes destination"
    ):
        check_universal(sym, tmp_path)
    # A hardlink target names a member and never becomes a path, so it is not
    # checked here; the coordinator refuses a link whose source was refused instead.
    hard = _member("h", type=MemberType.HARDLINK, link_target="../outside.txt")
    check_universal(hard, tmp_path)


def test_check_universal_rejects_null_byte_in_symlink_target(tmp_path: Path) -> None:
    m = _member("link", type=MemberType.SYMLINK, link_target="target\x00hidden")
    with pytest.raises(FilterRejectionError, match="Null byte in link target"):
        check_universal(m, tmp_path)


def test_check_universal_allows_internal_symlink(tmp_path: Path) -> None:
    m = _member("sub/link", type=MemberType.SYMLINK, link_target="../file.txt")
    check_universal(m, tmp_path)  # resolves to <dest>/file.txt, inside root


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize(
    ("name", "in_loop"),
    [("p/f", False), ("f", True), ("", True)],
    ids=["parent", "dest", "dest-root-member"],
)
def test_check_universal_names_a_loop_in_the_destination(
    tmp_path: Path, name: str, in_loop: bool
) -> None:
    # A loop the destination already had, below dest or at dest itself. Path.resolve()
    # raises on it before Python 3.13 and returns a path from 3.13; the answer must not
    # depend on which.
    os.symlink("p", tmp_path / "p")
    dest = tmp_path / "p" if in_loop else tmp_path
    member = _member(name, type=MemberType.DIRECTORY) if name == "" else _member(name)
    with pytest.raises(ExtractionError) as info:
        check_universal(member, dest)
    assert type(info.value) is ExtractionError
    assert "A path in the destination does not resolve (a symlink loop)" in str(
        info.value
    )


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
def test_check_universal_names_a_path_past_path_max_in_the_destination(
    tmp_path: Path,
) -> None:
    # Not a loop: the destination's link chain is longer than PATH_MAX when expanded.
    _link_chain_past_path_max(tmp_path)
    with pytest.raises(ExtractionError) as info:
        check_universal(_member("up/f"), tmp_path)
    assert type(info.value) is ExtractionError
    assert (
        "A path in the destination does not resolve (a path that cannot be looked up)"
        in str(info.value)
    )


def test_check_universal_enforced_under_trusted(tmp_path: Path) -> None:
    # Universal checks are non-bypassable, even under TRUSTED.
    with pytest.raises(FilterRejectionError):
        check_universal(_member("../evil"), tmp_path)
    # ...and TRUSTED's transform itself is identity (path safety is separate).
    m = _member("ok", mode=0o777)
    assert POLICY_TRANSFORMS[ExtractionPolicy.TRUSTED](m).mode == 0o777


@pytest.mark.skipif(
    os.name != "posix", reason="surrogateescape filename bytes are a POSIX concept"
)
@pytest.mark.parametrize(
    "name_bytes",
    [
        b"caf\xe9.txt",  # Latin-1 'é' — undecodable as UTF-8, kept via surrogateescape
        b"\xff\xfe.bin",  # arbitrary high bytes
        b"dir\xe9/file\xff.txt",  # hostile bytes in a subdir component too
    ],
    ids=["latin1", "highbytes", "subdir"],
)
def test_surrogateescape_name_extracts_safely_or_is_cleanly_refused(
    tmp_path: Path, name_bytes: bytes
) -> None:
    # The accept side of the encoding contract (companion to the check_universal
    # totality/materializability property tests). A member name carrying non-UTF-8
    # filename bytes is decoded with surrogateescape on read and PASSES the universal
    # filter (the bytes are fsencodable, so representable *as bytes*). What happens at
    # the write() syscall is then the *target filesystem's* call, and we only promise
    # safety, not faithful round-trip:
    #   * On a bytes-transparent FS (ext4/most Linux) the file lands under the exact
    #     original filename bytes — no crash, no mojibake.
    #   * On a UTF-8-enforcing FS (APFS/macOS raises OSError EILSEQ "Illegal byte
    #     sequence") the OS refuses the name; extraction surfaces that as a normal
    #     write failure — no traversal, nothing created outside dest, no process abort.
    # Sanitizing such names into an always-writable "safe" form is a deliberate,
    # policy-gated feature (threat-model O3/O7), intentionally NOT done here.
    stored = name_bytes.decode("utf-8", errors="surrogateescape")
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", encoding="utf-8", errors="surrogateescape"
    ) as tf:
        info = tarfile.TarInfo(stored)
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))

    dest = tmp_path / "out"
    try:
        open_and_extract(
            io.BytesIO(buf.getvalue()), dest, policy=ExtractionPolicy.TRUSTED
        )
    except ExtractionError:
        # The filesystem rejected the byte sequence at write time (e.g. APFS/macOS
        # raises OSError EILSEQ); the coordinator translates that to a typed
        # ExtractionError. That is the honest "the OS won't represent this name"
        # outcome — safe. The only guarantee is that nothing escaped: whatever
        # exists is under dest.
        for p in dest.rglob("*"):
            assert (
                dest.resolve() in p.resolve().parents or p.resolve() == dest.resolve()
            )
        return

    # The FS accepted the bytes: the file exists under the exact original filename bytes.
    on_disk = {os.fsencode(p.name) for p in dest.rglob("*") if p.is_file()}
    assert os.path.basename(name_bytes) in on_disk


def test_unrepresentable_name_oserror_is_translated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A destination filesystem that refuses a filter-accepted name at write time
    # (OSError EILSEQ, e.g. non-UTF-8 bytes on APFS/macOS) must surface as a typed
    # ExtractionError naming the member, not a bare OSError. Simulated here (ext4
    # accepts any bytes) by making the atomic file write raise EILSEQ.
    import archivey.internal.extraction as extraction_mod

    def fake_replace(src: object, dst: object, /, **kwargs: object) -> None:
        raise OSError(errno.EILSEQ, "Illegal byte sequence")

    monkeypatch.setattr(extraction_mod.os, "replace", fake_replace)
    # Under ERROR a file lands with os.link first (POSIX) or os.rename (Windows).
    monkeypatch.setattr(extraction_mod.os, "link", fake_replace)
    monkeypatch.setattr(extraction_mod.os, "rename", fake_replace)

    archive = _tar_bytes([("file", "member.txt", b"hi")])
    dest = tmp_path / "out"
    with pytest.raises(ExtractionError, match="member.txt"):
        open_and_extract(io.BytesIO(archive), dest, policy=ExtractionPolicy.TRUSTED)


# ---------------------------------------------------------------------------
# Policy transforms (task 1.4)
# ---------------------------------------------------------------------------


def test_strict_keeps_execute_and_strips_group_other_write() -> None:
    out = transform_strict(_member("f", mode=0o777))
    assert out.mode == 0o755  # execute kept, group/other write stripped
    assert out.uid is None and out.gid is None


def test_strict_dir_loses_group_other_write() -> None:
    out = transform_strict(_member("d/", type=MemberType.DIRECTORY, mode=0o777))
    assert out.mode == 0o755


def test_strict_strips_setuid() -> None:
    out = transform_strict(_member("f", mode=0o4755))
    assert out.mode & 0o7000 == 0
    assert out.mode == 0o755


def test_standard_preserves_execute() -> None:
    out = transform_standard(_member("f", mode=0o755))
    assert out.mode == 0o755  # execute kept
    out2 = transform_standard(_member("f", mode=0o4755))
    assert out2.mode == 0o755  # only setuid stripped


def test_strict_mode_none_defaults() -> None:
    assert transform_strict(_member("f")).mode == 0o644
    assert transform_strict(_member("d/", type=MemberType.DIRECTORY)).mode == 0o755


@pytest.mark.parametrize(
    "stored,expected",
    [
        (0o600, 0o600),
        (0o640, 0o640),
        (0o660, 0o640),  # umask 007: group-shared, must not gain other-read
        (0o664, 0o644),
        (0o666, 0o644),
        (0o755, 0o755),
        (0o700, 0o700),
        (0o744, 0o744),
        (0o011, 0o000),  # no owner execute: group/other execute go too, as in tarfile
        (0o655, 0o644),
        (0o604, 0o604),
        (0o000, 0o000),
    ],
)
def test_strict_file_mode_is_masked_never_widened(stored: int, expected: int) -> None:
    """STRICT clears bits a file stored; it never sets one the file did not have.

    ``min(mode, 0o644)`` compared the modes as integers, so ``0o660`` came out as
    ``0o644`` and gained other-read under the policy meant to distrust the archive.
    """
    out = transform_strict(_member("f", mode=stored))
    assert out.mode == expected
    assert out.mode is not None and out.mode & ~stored == 0


@pytest.mark.parametrize(
    "stored,expected",
    [
        (0o700, 0o700),  # a private folder stays private
        (0o750, 0o750),
        (0o711, 0o711),
        (0o755, 0o755),
        (0o775, 0o755),
        (0o777, 0o755),
        (0o2775, 0o755),  # setgid
        (0o1777, 0o755),  # sticky
        (0o4755, 0o755),
        (0o644, 0o744),  # ``tarfile.TarInfo``'s default mode, on a folder
        (0o555, 0o755),
        (0o500, 0o700),
        (0o000, 0o700),
        (0o070, 0o750),
    ],
)
def test_strict_dir_mode_keeps_the_owner_in_and_widens_nobody_else(
    stored: int, expected: int
) -> None:
    """STRICT gives a folder's owner full access and nobody else a bit it did not store.

    Every folder used to come out ``0o755``, so a folder stored ``0o700`` became
    readable by everyone under the policy meant to distrust the archive. The owner
    bits are always set: a folder stored without them (``0o644`` is what a
    hand-made ``TarInfo`` carries) would shut the extracting user out of the files
    in it, and one stored ``0o555`` could not be extracted into again or deleted.
    """
    out = transform_strict(_member("d/", type=MemberType.DIRECTORY, mode=stored))
    assert out.mode == expected
    assert out.mode is not None
    assert out.mode & 0o077 & ~stored == 0
    assert out.mode & 0o700 == 0o700


# ---------------------------------------------------------------------------
# BombTracker (task 2.3)
# ---------------------------------------------------------------------------


def test_cumulative_byte_limit() -> None:
    t = BombTracker(max_bytes=100, max_ratio=1e9)
    t.start_member(_member("f"))
    t.count(60)
    with pytest.raises(AlwaysStopResourceLimitError):
        t.count(50)  # crosses 100


def test_per_member_ratio() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=10)
    t.start_member(_member("f").replace(compressed_size=1))
    with pytest.raises(ResourceLimitError) as ei:
        t.count(20)  # member_bytes 20 > floor 10, ratio 20:1 > 2
    assert not isinstance(ei.value, AlwaysStopResourceLimitError)  # skippable
    assert not isinstance(ei.value, ExtractionError)


def test_ratio_activation_threshold_false_positive_guard() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=100)
    t.start_member(_member("f").replace(compressed_size=1))
    t.count(50)  # below floor 100 -> no trip despite 50:1


def test_archive_wide_ratio() -> None:
    # Static denominator: the reader reports a cheaply-known outer compressed size.
    t = BombTracker(
        max_bytes=10**12,
        max_ratio=2.0,
        ratio_activation_threshold=10,
        source=SimpleNamespace(
            compressed_source_size=10, compressed_bytes_consumed=None
        ),
    )
    t.start_member(_member("f"))  # no per-member compressed_size
    with pytest.raises(AlwaysStopResourceLimitError):
        t.count(30)  # total 30 > floor 10, 30/10 = 3 > 2


def test_archive_wide_ratio_live_denominator() -> None:
    # No static size (e.g. a pipe): the tracker samples the reader's live count of
    # compressed bytes consumed instead.
    t = BombTracker(
        max_bytes=10**12,
        max_ratio=2.0,
        ratio_activation_threshold=10,
        source=SimpleNamespace(
            compressed_source_size=None, compressed_bytes_consumed=10
        ),
        live_ratio_activation_threshold=10,
    )
    t.start_member(_member("f"))
    with pytest.raises(AlwaysStopResourceLimitError):
        t.count(30)  # total 30 > floor 10, live 30/10 = 3 > 2


def test_live_ratio_waits_for_its_own_floor() -> None:
    # The live denominator is what has been read so far, so a blank start reads far
    # above the ratio the whole archive ends at. The live check waits for its own,
    # larger floor; the static check keeps the ordinary one.
    source = SimpleNamespace(compressed_source_size=None, compressed_bytes_consumed=10)
    t = BombTracker(
        max_bytes=10**12,
        max_ratio=2.0,
        ratio_activation_threshold=10,
        source=source,
        live_ratio_activation_threshold=100,
    )
    t.start_member(_member("f"))
    t.count(90)  # 90:10 is 9:1, but output is still under the live floor
    source.compressed_bytes_consumed = 60  # the data after the blank start arrives
    t.count(20)  # past the floor: 110:60 is under 2:1
    with pytest.raises(AlwaysStopResourceLimitError, match="Live decompression"):
        t.count(30)  # 140:60 is over 2:1


def test_live_ratio_default_floor() -> None:
    # The default live floor sits between the ordinary floor and the byte cap, so the
    # live ratio is reachable under default limits and judges a pipe before the cap.
    d = ExtractionLimits()
    r = DecoderLimits()
    assert (
        r.ratio_activation_threshold
        <= r.live_ratio_activation_threshold
        < d.max_extracted_bytes
    )
    floor = r.live_ratio_activation_threshold
    for output, trips in [(floor, False), (floor + 1, True)]:
        t = BombTracker(
            d.max_extracted_bytes,
            r.max_ratio,
            r.ratio_activation_threshold,
            d.max_entries,
            source=SimpleNamespace(
                compressed_source_size=None, compressed_bytes_consumed=1024
            ),
            live_ratio_activation_threshold=floor,
        )
        t.start_member(_member("f"))
        if trips:
            with pytest.raises(AlwaysStopResourceLimitError, match="Live"):
                t.count(output)
        else:
            t.count(output)


def test_extraction_limits_holds_no_ratio_field() -> None:
    # The ratio fields left ExtractionLimits in 0.4.0: DecoderLimits holds them.
    limits = ExtractionLimits(2 * 2**30, max_entries=1000)
    assert limits.max_entries == 1000
    # 0.3's second positional was max_ratio: it must not become an entry cap.
    with pytest.raises(TypeError):
        ExtractionLimits(2**30, 100)  # type: ignore[misc]
    with pytest.raises(TypeError):
        ExtractionLimits(max_ratio=10.0)  # type: ignore[call-arg]


def test_ratio_skipped_when_denominators_unknown() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=1)
    t.start_member(_member("f"))  # compressed_size None, no source size
    t.count(10_000)  # no ratio applies; cumulative under limit


def test_recorded_size_refuses_a_member_before_its_data() -> None:
    # The member's recorded size already decides the per-member ratio, so the member
    # is refused before count() sees a byte, with the same skippable error.
    t = BombTracker(max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=10)
    t.start_member(_member("f").replace(size=21, compressed_size=10))
    with pytest.raises(ResourceLimitError, match="from recorded sizes") as ei:
        t.check_recorded_size()
    assert not isinstance(ei.value, AlwaysStopResourceLimitError)
    assert t.total_bytes == 0


@pytest.mark.parametrize(
    ("size", "compressed_size"),
    [
        (20, 10),  # exactly at the ratio: count() would not trip either
        (10, 1),  # 10:1, but not past the 10-byte floor
        (None, 1),  # no recorded size: left to count()
        (10**6, None),  # no compressed size: per-member ratio does not apply
        (10**6, 0),
    ],
)
def test_recorded_size_passes_what_count_would_pass(
    size: int | None, compressed_size: int | None
) -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=10)
    t.start_member(_member("f").replace(size=size, compressed_size=compressed_size))
    t.check_recorded_size()
    if size is not None:
        t.count(size)  # and the measured check agrees


def test_recorded_size_leaves_the_archive_wide_ratio_to_count() -> None:
    # The archive's recorded sizes are not checked up front: a size nothing has
    # verified must not stop the whole run (see the forged-size test below).
    source = SimpleNamespace(compressed_source_size=10, compressed_bytes_consumed=None)
    t = BombTracker(
        max_bytes=10**12, max_ratio=2.0, ratio_activation_threshold=10, source=source
    )
    t.start_member(_member("f").replace(size=1000))
    t.check_recorded_size()
    with pytest.raises(AlwaysStopResourceLimitError, match="Archive-wide"):
        t.count(1000)


def test_max_entries_guard() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=1e9, max_entries=2)
    t.start_member(_member("a"))
    t.start_member(_member("b"))
    with pytest.raises(AlwaysStopResourceLimitError):
        t.start_member(_member("c"))


def test_entry_count_independent_of_bytes() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=1e9, max_entries=1)
    t.start_member(_member("a"))
    with pytest.raises(AlwaysStopResourceLimitError):
        t.start_member(_member("b"))  # trips on count, not bytes


def test_bomb_tracker_member_bytes_mirrors_count() -> None:
    t = BombTracker(max_bytes=10**12, max_ratio=1e9)
    t.start_member(_member("f"))
    assert t.member_bytes == 0
    t.count(100)
    assert t.member_bytes == 100
    assert t.total_bytes == 100
    t.start_member(_member("g"))
    assert t.member_bytes == 0
    assert t.total_bytes == 100


def test_file_writer_rejects_missing_stream() -> None:
    # A FILE reaching the writer with stream=None is a backend bug (a zero-byte FILE still
    # yields a real, empty stream). The writer must raise rather than silently create an
    # empty file and mask the bug (task 5a.5).
    with pytest.raises(ExtractionError, match="no data stream"):
        ExtractionCoordinator._copy_to_fileobj(None, io.BytesIO(), None)


# ---------------------------------------------------------------------------
# Coordinator — ZIP vertical slice (tasks 3.x, 5.x)
# ---------------------------------------------------------------------------


def test_extract_zip_basic(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"hello.txt": b"hi", "dir/nested.txt": b"deep"})
    dest = tmp_path / "out"
    results = open_and_extract(src, dest).results
    assert (dest / "hello.txt").read_bytes() == b"hi"
    assert (dest / "dir" / "nested.txt").read_bytes() == b"deep"
    assert {r.status for r in results} == {ExtractionStatus.EXTRACTED}


# Windows has no Unix permission bits — os.chmod there can only toggle the read-only
# flag, so a regular file always reads back ~0o666 with no execute/group/other bits. The
# permission-normalization behavior is a POSIX concept, so assert it only on POSIX.
_posix_perms = pytest.mark.skipif(
    os.name != "posix", reason="Unix permission bits (chmod) are a no-op on Windows"
)


@_posix_perms
def test_extract_zip_strict_normalizes_mode(tmp_path: Path) -> None:
    src = tmp_path / "m.zip"
    _write_zip(src, {"x.sh": b"#!/bin/sh"}, mode=0o777)
    dest = tmp_path / "out"
    open_and_extract(src, dest, policy=ExtractionPolicy.STRICT)
    assert (dest / "x.sh").stat().st_mode & 0o777 == 0o755


@_posix_perms
def test_trusted_mode_less_file_gets_the_umask_default(tmp_path: Path) -> None:
    """A member storing no mode extracts like an ordinary file creation under TRUSTED.

    A Windows-created ZIP entry stores no Unix mode. STRICT and STANDARD substitute
    ``0o644``; TRUSTED passes ``None`` through, and the file used to keep ``mkstemp``'s
    ``0o600`` — the most permissive policy producing the least readable files.
    """
    src = tmp_path / "w.zip"
    with zipfile.ZipFile(src, "w") as z:
        info = zipfile.ZipInfo("a.txt")
        info.create_system = 0  # MS-DOS: no Unix mode in external_attr
        info.external_attr = 0
        z.writestr(info, b"hello")
    with open_archive(src) as r:
        assert next(iter(r.members())).mode is None

    umask = os.umask(0o022)
    os.umask(umask)
    dest = tmp_path / "out"
    open_and_extract(src, dest, policy=ExtractionPolicy.TRUSTED)
    assert (dest / "a.txt").stat().st_mode & 0o7777 == 0o666 & ~umask
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert not [p for p in dest.iterdir() if p.name.startswith(".archivey-tmp-")]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="chown to another uid needs root",
)
@pytest.mark.parametrize("mode", [0o4755, 0o2755, 0o6755, 0o1755])
def test_trusted_as_root_keeps_setuid_setgid_through_chown(
    tmp_path: Path, mode: int
) -> None:
    """TRUSTED as root applies the stored mode *after* the ownership.

    Linux ``chown`` clears setuid/setgid on a regular file even for root, so chmod then
    chown landed ``0o4755`` as ``0o755``. ``tar -xp`` as root keeps them; so must this.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("tool")
        info.size = 2
        info.mode = mode
        info.uid = info.gid = 1000
        t.addfile(info, io.BytesIO(b"hi"))
    dest = tmp_path / "out"
    open_and_extract(io.BytesIO(buf.getvalue()), dest, policy=ExtractionPolicy.TRUSTED)
    st = (dest / "tool").stat()
    assert st.st_mode & 0o7777 == mode
    assert (st.st_uid, st.st_gid) == (1000, 1000)


def _tar_file_and_link(file_mode: int, link_mode: int) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("src.bin")
        info.size = 3
        info.mode = file_mode
        t.addfile(info, io.BytesIO(b"abc"))
        link = tarfile.TarInfo("link.bin")
        link.type = tarfile.LNKTYPE
        link.linkname = "src.bin"
        link.mode = link_mode
        t.addfile(link)
    return buf.getvalue()


@_posix_perms
@pytest.mark.parametrize(
    "policy,expected",
    [(ExtractionPolicy.STRICT, 0o755), (ExtractionPolicy.STANDARD, 0o777)],
)
def test_materialized_hardlink_mode_is_capped_like_a_files(
    tmp_path: Path, policy: ExtractionPolicy, expected: int
) -> None:
    """A hardlink written as real content gets the policy's file-mode treatment.

    Extracting only the link orphans its source, so the link carries the content and
    its own mode. The transforms used to cap only FILE members, so ``0o4777`` landed
    as is under STRICT and STANDARD alike.
    """
    archive = _tar_file_and_link(0o600, 0o4777)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as r:
        r.extract_all(dest, members=["link.bin"], policy=policy, on_problem="continue")
    assert (dest / "link.bin").read_bytes() == b"abc"
    assert (dest / "link.bin").stat().st_mode & 0o7777 == expected


@_posix_perms
def test_cross_device_hardlink_copy_mode_is_capped_under_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The EXDEV copy takes the link's mode, so that mode has to be capped first."""

    def always_exdev(source: object, target: object, *a: object, **k: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "link", always_exdev)
    dest = tmp_path / "out"
    open_and_extract(io.BytesIO(_tar_file_and_link(0o600, 0o4777)), dest)
    assert (dest / "src.bin").stat().st_mode & 0o7777 == 0o600
    assert (dest / "link.bin").stat().st_mode & 0o7777 == 0o755


@_posix_perms
@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_filter_dropping_the_mode_still_gets_the_policy_default(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """A filter runs after the transform; a ``mode=None`` it returns is not TRUSTED's.

    The umask-default creation mode belongs to TRUSTED alone. Under a permissive
    umask it would give a group- or world-writable file, so STRICT and STANDARD fall
    back to their documented ``0o644`` for a file and ``0o755`` for a directory.
    """
    archive = _tar_bytes([("dir", "d", None), ("file", "d/f.txt", b"x")])

    def drop_mode(m: ArchiveMember) -> ArchiveMember:
        return m.replace(mode=None)

    old = os.umask(0o002)
    try:
        dest = tmp_path / "out"
        with open_archive(io.BytesIO(archive)) as r:
            r.extract_all(dest, filter=drop_mode, policy=policy, on_problem="continue")
    finally:
        os.umask(old)
    assert (dest / "d" / "f.txt").stat().st_mode & 0o7777 == 0o644
    assert (dest / "d").stat().st_mode & 0o7777 == 0o755


@_posix_perms
@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_strict_folder_modes_on_disk(tmp_path: Path, umask: int) -> None:
    """Under STRICT a folder member keeps its stored group and other bits, masked.

    The owner always gets full access, so the files in a folder stored without
    owner search or write can be read and replaced afterwards. A parent folder no
    member names is created like any new folder, so the umask decides its mode.
    """
    buf = io.BytesIO()
    stored = {
        "p700": 0o700,
        "p750": 0o750,
        "p777": 0o777,
        "psgid": 0o2775,
        "p000": 0o000,
        "p555": 0o555,
        "p644": 0o644,
    }
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, mode in stored.items():
            info = tarfile.TarInfo(name + "/")
            info.type = tarfile.DIRTYPE
            info.mode = mode
            tf.addfile(info)
            member = tarfile.TarInfo(name + "/f")
            member.size = 1
            tf.addfile(member, io.BytesIO(b"x"))
        member = tarfile.TarInfo("implied/sub/f")
        member.size = 1
        tf.addfile(member, io.BytesIO(b"x"))

    dest = tmp_path / "out"
    old = os.umask(umask)
    try:
        with open_archive(io.BytesIO(buf.getvalue())) as r:
            r.extract_all(dest, policy=ExtractionPolicy.STRICT)
    finally:
        os.umask(old)

    def mode_of(name: str) -> int:
        return (dest / name).lstat().st_mode & 0o7777

    got = {name: mode_of(name) for name in stored}
    assert got == {
        "p700": 0o700,
        "p750": 0o750,
        "p777": 0o755,
        "psgid": 0o755,
        "p000": 0o700,
        "p555": 0o755,
        "p644": 0o744,
    }
    assert mode_of("implied") == 0o777 & ~umask
    assert mode_of("implied/sub") == 0o777 & ~umask
    for name in stored:
        assert (dest / name / "f").read_bytes() == b"x"


@_posix_perms
def test_strict_extracts_twice_into_a_folder_stored_read_only(tmp_path: Path) -> None:
    """A folder stored ``0o555`` can be extracted into again, and deleted, under STRICT.

    The owner's bits are always set on a folder, so the second run can replace the
    file in it and ``rmtree`` needs no ``chmod`` first. The modes are asserted, since
    a test run as root is refused nothing.
    """
    archive = _tar_with_dir_modes([("ro/", 0o555, 0), ("ro/f", 0o644, 0)])
    dest = tmp_path / "out"
    for _ in range(2):
        with open_archive(io.BytesIO(archive)) as r:
            report = r.extract_all(
                dest, policy=ExtractionPolicy.STRICT, overwrite=OverwritePolicy.REPLACE
            )
        assert all(
            r.status in (ExtractionStatus.EXTRACTED, ExtractionStatus.OVERWRITTEN)
            for r in report.results
        )
        assert (dest / "ro").stat().st_mode & 0o7777 == 0o755
    shutil.rmtree(dest)
    assert not dest.exists()


def _tar_with_dir_modes(specs: list[tuple[str, int | None, int]]) -> bytes:
    """A tar from ``(name, mode, mtime)`` specs: a name ending in ``/`` is a
    directory, anything else a one-byte file; a ``mode`` of ``None`` is a symlink
    whose target is that name with the ``->`` part split off (``"l->t"``)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, mode, mtime in specs:
            if mode is None:
                link, target = name.split("->")
                info = tarfile.TarInfo(link)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)
                continue
            info = tarfile.TarInfo(name.rstrip("/"))
            info.mode = mode
            info.mtime = mtime
            if name.endswith("/"):
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            else:
                info.size = 1
                tf.addfile(info, io.BytesIO(b"x"))
    return buf.getvalue()


def _restore_modes(root: Path) -> None:
    """Make every directory under ``root`` writable again, so pytest can remove it."""
    for path in [root, *root.rglob("*")]:
        if path.is_dir() and not path.is_symlink():
            os.chmod(path, 0o700)


_DIR_MTIME = 1_500_000_000
_SUB_MTIME = 1_400_000_000


@_posix_perms
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize(
    ("policy", "stored", "expected"),
    [
        (ExtractionPolicy.STANDARD, 0o644, 0o644),
        (ExtractionPolicy.STANDARD, 0o555, 0o555),
        (ExtractionPolicy.TRUSTED, 0o000, 0o000),
        (ExtractionPolicy.STRICT, 0o500, 0o700),
    ],
)
def test_directory_metadata_is_applied_after_its_children(
    tmp_path: Path,
    streaming: bool,
    policy: ExtractionPolicy,
    stored: int,
    expected: int,
) -> None:
    """A directory stored without owner write or search permission still gets its
    children, and ends with its stored mode and mtime, as with GNU tar and bsdtar.

    The directory's mode and mtime are applied once the run is done, deepest first:
    applied at once, the mode refused every child to a non-root user, and every child
    written moved the mtime. Root skips the permission checks, so there only the
    final mode and mtime show the order.
    """
    archive = _tar_with_dir_modes(
        [
            ("etc/", stored, _DIR_MTIME),
            ("etc/a", 0o644, 0),
            ("etc/sub/", stored, _SUB_MTIME),
            ("etc/sub/b", 0o644, 0),
        ]
    )
    dest = tmp_path / "out"
    try:
        report = open_and_extract(
            io.BytesIO(archive), dest, policy=policy, streaming=streaming
        )
        assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 4
        # Each directory is read, then opened up so the one below it can be read: a
        # chmod leaves the mtime alone.
        etc, sub = dest / "etc", dest / "etc" / "sub"
        for directory, mtime in ((etc, _DIR_MTIME), (sub, _SUB_MTIME)):
            st = directory.stat()
            assert st.st_mode & 0o7777 == expected
            assert int(st.st_mtime) == mtime
            os.chmod(directory, 0o700)
        assert (etc / "a").read_bytes() == b"x"
        assert (sub / "b").read_bytes() == b"x"
    finally:
        _restore_modes(dest)


class _NoInode:
    """A stat result that reports inode 0, as some FUSE and network mounts do."""

    def __init__(self, st: os.stat_result) -> None:
        self._st = st

    @property
    def st_ino(self) -> int:
        return 0

    def __getattr__(self, name: str) -> object:
        return getattr(self._st, name)


@_posix_perms
def test_the_destinations_own_mode_is_applied_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tar -c .`` stores ``./`` first. Its mode went on before that of a top-level
    folder, and one without search permission kept a user who is not root from the
    folder. The order is recorded, as root is never refused."""
    order: list[Path] = []
    real = os.chmod

    # Replaced, ``os.chmod`` is not in ``os.supports_fd``, so the run passes paths.
    def chmod(path: str | Path, mode: int, **kwargs: bool) -> None:
        if os.path.isdir(path):
            order.append(Path(path))
        real(path, mode, **kwargs)

    monkeypatch.setattr(os, "chmod", chmod)
    dest = tmp_path / "out"
    specs = [("dir", "./", None), ("dir", "./a", None), ("dir", "./a/b", None)]
    open_and_extract(
        io.BytesIO(_tar_bytes(specs)), dest, policy=ExtractionPolicy.STANDARD
    )
    assert order == [dest / "a" / "b", dest / "a", dest]


@_posix_perms
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_directory_metadata_is_applied_where_inodes_are_zero(
    tmp_path: Path, streaming: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every directory gets its own member's metadata on a filesystem that reports
    inode 0 for every entry: two directories are not taken for one."""
    lstat, fstat = os.lstat, os.fstat
    monkeypatch.setattr(os, "lstat", lambda *a, **k: _NoInode(lstat(*a, **k)))
    monkeypatch.setattr(os, "fstat", lambda fd: _NoInode(fstat(fd)))
    archive = _tar_with_dir_modes(
        [("one/", 0o555, _DIR_MTIME), ("two/", 0o551, _SUB_MTIME)]
    )
    dest = tmp_path / "out"
    try:
        open_and_extract(
            io.BytesIO(archive),
            dest,
            policy=ExtractionPolicy.STANDARD,
            streaming=streaming,
        )
        monkeypatch.undo()
        for name, mode, mtime in (
            ("one", 0o555, _DIR_MTIME),
            ("two", 0o551, _SUB_MTIME),
        ):
            st = (dest / name).stat()
            assert (name, st.st_mode & 0o7777, int(st.st_mtime)) == (name, mode, mtime)
    finally:
        monkeypatch.undo()
        _restore_modes(dest)


@_posix_perms
def test_directory_metadata_is_applied_when_the_run_stops(tmp_path: Path) -> None:
    """A refused member stops the run (``OnProblem.STOP``), and the
    directories written before it still end with their stored mode and mtime."""
    archive = _tar_with_dir_modes(
        [("d/", 0o555, _DIR_MTIME), ("d/f", 0o644, 0), ("../x", 0o644, 0)]
    )
    dest = tmp_path / "out"
    try:
        with pytest.raises(FilterRejectionError):
            open_and_extract(
                io.BytesIO(archive),
                dest,
                policy=ExtractionPolicy.STANDARD,
                on_problem="stop",
                streaming=True,
            )
        assert (dest / "d").stat().st_mode & 0o7777 == 0o555
        assert int((dest / "d").stat().st_mtime) == _DIR_MTIME
        assert (dest / "d" / "f").read_bytes() == b"x"
    finally:
        _restore_modes(dest)


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_deferred_directory_metadata_never_follows_a_symlink(tmp_path: Path) -> None:
    """A directory replaced by a symlink before the run ends keeps nothing of its
    member's metadata: the symlink's target is not changed."""
    archive = _tar_with_dir_modes(
        [
            ("t/", 0o755, 0),
            ("d/", 0o700, _DIR_MTIME),
            ("d->t", None, 0),
        ]
    )
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "d").is_symlink()
    assert (dest / "t").stat().st_mode & 0o7777 == 0o755
    assert int((dest / "t").stat().st_mtime) != _DIR_MTIME


def _extract_removing_a_directory(
    dest: Path,
    monkeypatch: pytest.MonkeyPatch,
    specs: list[tuple[str, int | None, int]],
    policy: ExtractionPolicy = ExtractionPolicy.STANDARD,
) -> list[ExtractionStatus]:
    """Extract ``specs`` under ``policy`` and REPLACE, where a symlink member named ``d``
    is refused after REPLACE has removed the empty directory at its name.

    Python 3.11 and 3.12 refuse the loop ``d -> d`` because ``Path.resolve()`` raises
    on it; from 3.13 it does not raise, and the link is kept. The re-check is patched
    to refuse it on every version. Inodes are reported as 0, so the identity check
    cannot tell two directories at one place apart, as on a filesystem that reuses a
    freed inode."""
    import archivey.internal.extraction as extraction_mod

    problem = extraction_mod._symlink_problem
    monkeypatch.setattr(
        extraction_mod,
        "_symlink_problem",
        lambda link, target, root: (
            extraction_mod.SYMLINK_LOOPS
            if link.name == "d"
            else problem(link, target, root)
        ),
    )
    lstat, fstat = os.lstat, os.fstat
    monkeypatch.setattr(os, "lstat", lambda *a, **k: _NoInode(lstat(*a, **k)))
    monkeypatch.setattr(os, "fstat", lambda fd: _NoInode(fstat(fd)))
    try:
        report = open_and_extract(
            io.BytesIO(_tar_with_dir_modes(specs)),
            dest,
            policy=policy,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    finally:
        monkeypatch.undo()
    return [r.status for r in report.results]


def _callers_symlink(dest: Path, name: str, target: str) -> None:
    """Make ``dest`` with the caller's symlink ``name -> target`` in it. A member is
    never written through a symlink the same run created, so a test that needs a
    second spelling of one path uses a symlink that was there before the run.
    ``target`` names a directory, which may not exist yet: Windows makes a file
    symlink by default, which a path cannot go through."""
    dest.mkdir(parents=True, exist_ok=True)
    os.symlink(target.replace("/", os.sep), dest / name, target_is_directory=True)


def _assert_plain_parent(directory: Path) -> None:
    """``directory`` was made as a parent: the creation default and the current time."""
    umask = os.umask(0)
    os.umask(umask)
    st = directory.stat()
    assert st.st_mode & 0o7777 == 0o777 & ~umask
    assert abs(st.st_mtime - time.time()) < 300


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_deferred_metadata_of_a_directory_removed_by_another_spelling_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``s/d/`` is written through the caller's ``s -> .``, so it is the
    directory ``d``. REPLACE removes that empty directory for the symlink ``d -> d``,
    which is then refused, and ``d/x`` creates ``d`` again as a plain parent. The
    removed member's mode and mtime must not land on that new directory: the removal
    names ``d``, and the pending metadata has to be found from that name."""
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", ".")
    statuses = _extract_removing_a_directory(
        dest,
        monkeypatch,
        [
            ("s/d/", 0o700, _DIR_MTIME),
            ("d->d", None, 0),
            ("d/x", 0o644, 0),
        ],
    )
    assert statuses == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.BLOCKED,
        ExtractionStatus.EXTRACTED,
    ]
    _assert_plain_parent(dest / "d")


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize(
    "policy",
    [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED],
    ids=["standard", "trusted"],
)
def test_deferred_metadata_of_a_directory_removed_by_a_case_variant_is_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: ExtractionPolicy,
) -> None:
    """On a case-insensitive filesystem ``D/`` and ``d`` are one entry. REPLACE removes
    the empty ``D/`` for the refused symlink ``d``, and ``d/x`` creates it again as a
    plain parent, which must not get ``D/``'s mode and mtime. The filesystem reports
    inode 0, so it is asked whether it joins the two names."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where D/ and d are one entry")
    statuses = _extract_removing_a_directory(
        dest,
        monkeypatch,
        [("D/", 0o700, _DIR_MTIME), ("d->d", None, 0), ("d/x", 0o644, 0)],
        policy,
    )
    assert statuses == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.BLOCKED,
        ExtractionStatus.EXTRACTED,
    ]
    _assert_plain_parent(dest / "d")


@_posix_perms
@pytest.mark.parametrize(
    "policy",
    [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED],
    ids=["standard", "trusted"],
)
def test_deferred_metadata_of_a_case_variant_directory_still_there_is_kept(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """On a case-sensitive filesystem ``X/`` and ``x/`` are two directories under one
    casefolded key. REPLACE removing ``x/`` for the file ``x`` must not drop the
    pending metadata of ``X/``, which is still there."""
    dest = tmp_path / "out"
    dest.mkdir()
    if not case_sensitive(dest):
        pytest.skip(
            "needs a case-sensitive filesystem, where X/ and x/ are two entries"
        )
    archive = _tar_with_dir_modes(
        [("X/", 0o700, _DIR_MTIME), ("x/", 0o750, _SUB_MTIME), ("x", 0o644, 0)]
    )
    open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=policy,
        overwrite=OverwritePolicy.REPLACE,
    )
    st = (dest / "X").stat()
    assert (st.st_mode & 0o7777, int(st.st_mtime)) == (0o700, _DIR_MTIME)
    assert (dest / "x").read_bytes() == b"x"


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize(
    ("specs", "mode", "mtime"),
    [
        # The run creates ``d`` as the parent of ``s/d/f``; ``d/`` names it again.
        (
            [("s/d/f", 0o644, 0), ("d/", 0o700, _DIR_MTIME)],
            0o700,
            _DIR_MTIME,
        ),
        # Two directory members reach one directory: the one written last applies.
        (
            [("d/", 0o700, _DIR_MTIME), ("s/d/", 0o750, _SUB_MTIME)],
            0o750,
            _SUB_MTIME,
        ),
        (
            [("s/d/", 0o750, _SUB_MTIME), ("d/", 0o700, _DIR_MTIME)],
            0o700,
            _DIR_MTIME,
        ),
    ],
    ids=["created-as-parent", "written-then-through-link", "through-link-then-written"],
)
def test_a_directory_this_run_made_is_ours_under_every_spelling(
    tmp_path: Path, specs: list[tuple[str, int | None, int]], mode: int, mtime: int
) -> None:
    """A directory member that names, through the caller's ``s -> .``, a directory
    this run already wrote or created is not the caller's directory: its stored mode
    and mtime are applied, and no ``kept_mode`` is reported."""
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", ".")
    report = open_and_extract(
        io.BytesIO(_tar_with_dir_modes(specs)), dest, policy=ExtractionPolicy.STANDARD
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert all(r.kept_mode is None for r in report.results)
    st = (dest / "d").stat()
    assert (st.st_mode & 0o7777, int(st.st_mtime)) == (mode, mtime)


@_posix_perms
@pytest.mark.parametrize(
    "policy",
    [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED],
    ids=["standard", "trusted"],
)
def test_a_directory_this_run_made_is_ours_under_a_case_variant(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """On a case-insensitive filesystem ``D/`` and ``d/`` are one directory, under
    every policy. ``d/`` names the directory ``D/`` wrote, so it is not the caller's:
    no ``kept_mode`` is reported, and its stored mode and mtime, written last, apply."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip(
            "needs a case-insensitive filesystem, where D/ and d/ are one entry"
        )
    archive = _tar_with_dir_modes(
        [("D/", 0o700, _DIR_MTIME), ("d/", 0o750, _SUB_MTIME)]
    )
    report = open_and_extract(io.BytesIO(archive), dest, policy=policy)
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert all(r.kept_mode is None for r in report.results)
    st = (dest / "d").stat()
    assert (st.st_mode & 0o7777, int(st.st_mtime)) == (0o750, _SUB_MTIME)


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_deferred_metadata_reaches_a_directory_through_a_locked_spelling(
    tmp_path: Path,
) -> None:
    """``s/u/`` is written through the caller's ``s -> a/b/c/../../../t``, so it is
    the directory ``t/u``, reached through ``a/b/c``. ``a/b/c`` is stored ``0o000``
    and is deeper, so its mode is applied first. ``t/u`` still gets its stored mode
    and mtime: it is opened as ``t/u``, not through ``a/b/c``, which the owner can no
    longer search."""
    probe = tmp_path / "probe"
    probe.mkdir(mode=0o000)
    try:
        os.listdir(probe)
    except PermissionError:
        pass
    else:
        pytest.skip("permission checks are bypassed here (root with DAC override)")
    archive = _tar_with_dir_modes(
        [
            ("t/", 0o755, 0),
            ("a/b/c/", 0o000, _SUB_MTIME),
            ("s/u/", 0o750, _DIR_MTIME),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "a/b/c/../../../t")
    try:
        report = open_and_extract(
            io.BytesIO(archive), dest, policy=ExtractionPolicy.STANDARD
        )
        assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
        st = (dest / "t" / "u").stat()
        assert (st.st_mode & 0o7777, int(st.st_mtime)) == (0o750, _DIR_MTIME)
        assert (dest / "a" / "b" / "c").stat().st_mode & 0o7777 == 0o000
    finally:
        # The link resolves through the locked ``a/b/c``: removed before the walk
        # that unlocks, which would stat through it.
        (dest / "s").unlink()
        _restore_modes(dest)


@_posix_perms
def test_extract_zip_standard_keeps_execute(tmp_path: Path) -> None:
    src = tmp_path / "m.zip"
    _write_zip(src, {"x.sh": b"#!/bin/sh"}, mode=0o755)
    dest = tmp_path / "out"
    open_and_extract(src, dest, policy=ExtractionPolicy.STANDARD)
    assert (dest / "x.sh").stat().st_mode & 0o111  # execute preserved


def test_subset_selection(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"})
    dest = tmp_path / "out"
    with open_archive(src) as r:
        results = r.extract_all(
            dest, members=["a.txt", "c.txt"], on_problem="continue"
        ).results
    assert (dest / "a.txt").exists() and (dest / "c.txt").exists()
    assert not (dest / "b.txt").exists()
    assert len(results) == 2


def test_user_filter_rename(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"a"})
    dest = tmp_path / "out"

    def rename(m: ArchiveMember) -> ArchiveMember:
        return m.replace(name="renamed.txt")

    with open_archive(src) as r:
        r.extract_all(dest, filter=rename, on_problem="continue")
    assert (dest / "renamed.txt").read_bytes() == b"a"


def test_user_filter_skip(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"a", "b.txt": b"b"})
    dest = tmp_path / "out"

    def skip_b(m: ArchiveMember) -> ArchiveMember | None:
        return None if m.name == "b.txt" else m

    with open_archive(src) as r:
        report = r.extract_all(dest, filter=skip_b, on_problem="continue")
    assert (dest / "a.txt").exists()
    assert not (dest / "b.txt").exists()
    # Filter returning None is a caller-elected exclusion: no ExtractionResult (D1).
    assert [r.member.name for r in report.results] == ["a.txt"]
    assert report.results[0].status is ExtractionStatus.EXTRACTED


# ---------------------------------------------------------------------------
# Overwrite policy (task 3.x)
# ---------------------------------------------------------------------------


def test_overwrite_error(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"old")
    with pytest.raises(ExtractionError):
        open_and_extract(src, dest, overwrite=OverwritePolicy.ERROR)
    assert (dest / "a.txt").read_bytes() == b"old"  # untouched


def test_overwrite_skip(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"old")
    results = open_and_extract(src, dest, overwrite=OverwritePolicy.SKIP).results
    assert (dest / "a.txt").read_bytes() == b"old"
    assert results[0].status is ExtractionStatus.NOT_OVERWRITTEN


def test_overwrite_replace(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"old")
    open_and_extract(src, dest, overwrite=OverwritePolicy.REPLACE)
    assert (dest / "a.txt").read_bytes() == b"new"


@pytest.mark.parametrize(
    "overwrite", [OverwritePolicy.REPLACE, OverwritePolicy.ERROR, OverwritePolicy.SKIP]
)
def test_error_when_dest_is_a_file_never_deletes_it(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """A file at the dest path is a hard error under every policy — never deleted.

    Extracting must not remove a path the caller pointed at by mistake (e.g. a CLI given
    a file where a directory was meant), and must not surface a raw ``FileExistsError``.
    """
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.write_bytes(b"important data")
    with pytest.raises(ExtractionError, match="not a directory"):
        open_and_extract(src, dest, overwrite=overwrite)
    assert dest.is_file()
    assert dest.read_bytes() == b"important data"  # untouched


@pytest.mark.parametrize(
    "overwrite", [OverwritePolicy.REPLACE, OverwritePolicy.ERROR, OverwritePolicy.SKIP]
)
def test_error_when_dest_is_a_dangling_symlink_never_deletes_it(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """A dangling symlink at the dest is a hard error — the link is preserved, not removed.

    ``lexists`` (not ``exists``) sees the broken link; otherwise ``exists`` reports False
    and ``mkdir`` raises a raw ``FileExistsError`` on the occupied path.
    """
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    target = tmp_path / "nonexistent-target"
    dest.symlink_to(target)  # dangling: target does not exist
    assert dest.is_symlink() and not dest.exists()

    with pytest.raises(ExtractionError, match="not a directory"):
        open_and_extract(src, dest, overwrite=overwrite)

    assert dest.is_symlink()  # preserved, not unlinked
    assert not target.exists()  # never created behind the link


def test_dest_created_by_another_writer_during_the_check_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two readers extracting into one new folder: the second one uses it.

    The other writer creates the folder after this run saw no directory there and
    before it asks whether anything else is, which used to be reported as a dest that
    is not a directory.
    """
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    real_lexists = os.path.lexists

    def created_meanwhile(path: str | os.PathLike[str]) -> bool:
        dest.mkdir(exist_ok=True)
        return real_lexists(path)

    monkeypatch.setattr(os.path, "lexists", created_meanwhile)
    open_and_extract(src, dest)

    assert (dest / "a.txt").read_bytes() == b"new"


@pytest.mark.skipif(os.name == "nt", reason="Windows folders have no POSIX mode")
def test_dest_created_by_another_writer_keeps_its_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dest another writer creates just before this run would is not this run's.

    The archive's ``./`` member gives its mode only to a folder the run created, as
    with any folder of the caller's.
    """
    src = tmp_path / "a.zip"
    root = zipfile.ZipInfo("./")
    root.create_system = 3
    root.external_attr = (stat.S_IFDIR | 0o700) << 16
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr(root, b"")
        zf.writestr("a.txt", b"new")
    dest = tmp_path / "out"
    real_lexists = os.path.lexists

    def created_after_the_check(path: str | os.PathLike[str]) -> bool:
        found = real_lexists(path)
        if not found and not dest.exists():
            dest.mkdir()
            dest.chmod(0o751)
        return found

    monkeypatch.setattr(os.path, "lexists", created_after_the_check)
    open_and_extract(src, dest)

    assert (dest / "a.txt").read_bytes() == b"new"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o751


def test_dest_symlink_to_dir_is_followed_into_target(tmp_path: Path) -> None:
    """A dest symlink pointing at a real directory is followed (tar -C / unzip -d).

    Members land in the pointed-to directory and the caller's symlink is left in place;
    the dest root is trusted, unlike archive-internal symlinks.
    """
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    target = tmp_path / "real_target"
    target.mkdir()
    dest = tmp_path / "out"
    dest.symlink_to(target)

    open_and_extract(src, dest, overwrite=OverwritePolicy.REPLACE)

    assert dest.is_symlink()  # symlink preserved, not replaced with a real dir
    assert (target / "a.txt").read_bytes() == b"new"  # extracted into the target


def test_replace_symlink_no_write_through(tmp_path: Path) -> None:
    # A planted symlink at the destination path must be unlinked, not written through.
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    os.symlink(outside, dest / "a.txt")
    open_and_extract(src, dest, overwrite=OverwritePolicy.REPLACE)
    assert (dest / "a.txt").read_bytes() == b"new"
    assert not (dest / "a.txt").is_symlink()
    assert outside.read_bytes() == b"secret"  # target never written through


def test_dangling_symlink_counts_as_existing(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"new"})
    dest = tmp_path / "out"
    dest.mkdir()
    os.symlink(tmp_path / "does-not-exist", dest / "a.txt")  # dangling
    with pytest.raises(ExtractionError):
        open_and_extract(src, dest, overwrite=OverwritePolicy.ERROR)


def test_replace_failure_preserves_existing_file(tmp_path: Path) -> None:
    # A mid-extraction failure under REPLACE must not clobber the existing file: FILE writes
    # land via a temp + os.replace, so the old data survives and no temp is left behind.
    src = tmp_path / "big.zip"
    _write_zip(src, {"a.txt": b"x" * 100_000})
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"OLD DATA")
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            overwrite=OverwritePolicy.REPLACE,
            limits=ExtractionLimits(max_extracted_bytes=1000),
        )
    assert (dest / "a.txt").read_bytes() == b"OLD DATA"  # untouched
    assert not list(dest.glob(".archivey-tmp-*"))  # temp cleaned up


def test_no_temp_files_after_success(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"hi", "dir/b.txt": b"bye"})
    dest = tmp_path / "out"
    open_and_extract(src, dest)
    assert not list(dest.rglob(".archivey-tmp-*"))


# ---------------------------------------------------------------------------
# OnProblem policy
# ---------------------------------------------------------------------------


def test_on_error_continue_records_rejected(tmp_path: Path) -> None:
    # A member with a hostile stored name is rejected; CONTINUE keeps going.
    src = tmp_path / "a.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("../evil.txt", b"bad")
        z.writestr("good.txt", b"good")
    dest = tmp_path / "out"
    results = open_and_extract(src, dest, on_problem="continue").results
    statuses = {r.member.name: r.status for r in results}
    assert ExtractionStatus.BLOCKED in statuses.values()
    assert (dest / "good.txt").read_bytes() == b"good"


def test_on_error_stop_raises_on_member_failure(tmp_path: Path) -> None:
    # Genuine member failure (CRC mismatch) still raises immediately under STOP.
    from tests.zip_corrupt import zip_with_flipped_cd_crc

    src = zip_with_flipped_cd_crc(
        tmp_path / "badcrc.zip",
        {"a.txt": b"hello", "b.txt": b"world", "c.txt": b"after"},
        corrupt_name="b.txt",
    )
    dest = tmp_path / "out"
    with raises_corruption_not_truncation():
        open_and_extract(src, dest, on_problem="stop")
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert not (dest / "b.txt").exists()
    assert not (dest / "c.txt").exists()


# ---------------------------------------------------------------------------
# Bomb limits end-to-end (task 6.2)
# ---------------------------------------------------------------------------


def test_cumulative_bomb_halts_even_under_continue(tmp_path: Path) -> None:
    src = tmp_path / "big.zip"
    _write_zip(src, {"a.txt": b"x" * 5000, "b.txt": b"y" * 5000})
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            limits=ExtractionLimits(max_extracted_bytes=6000),
            on_problem="continue",
        )


def test_zip_bomb_per_member_ratio(tmp_path: Path) -> None:
    # Highly compressible payload above the activation threshold trips the ratio.
    src = tmp_path / "bomb.zip"
    payload = b"\x00" * (8 * 1024 * 1024)  # 8 MiB of zeros -> tiny compressed
    _write_zip(src, {"bomb.bin": payload})
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            config=ArchiveyConfig(
                decoder_limits=DecoderLimits(
                    max_ratio=10.0, ratio_activation_threshold=1024
                )
            ),
        )


def _zero_zip(tmp_path: Path) -> Path:
    """A ZIP whose ``bomb.bin`` (8 MiB of zeros) is far over 10:1, next to a small file."""
    src = tmp_path / "bomb.zip"
    _write_zip(src, {"small.txt": b"hello", "bomb.bin": b"\x00" * (8 * 2**20)})
    return src


_TIGHT_RATIO = ArchiveyConfig(
    decoder_limits=DecoderLimits(max_ratio=10.0, ratio_activation_threshold=1024)
)


def test_zip_bomb_member_is_refused_before_any_byte_is_written(tmp_path: Path) -> None:
    # Its recorded size decides the verdict, so nothing of it is decoded or written;
    # under on_problem="continue" it fails alone and the other member is extracted.
    dest = tmp_path / "out"
    written: list[int] = []
    report = open_and_extract(
        _zero_zip(tmp_path),
        dest,
        config=_TIGHT_RATIO,
        on_problem="continue",
        on_progress=lambda p: written.append(p.bytes_written),
    )
    by_name = {r.member.name: r for r in report.results}
    bomb = by_name["bomb.bin"]
    assert bomb.status is ExtractionStatus.FAILED
    assert isinstance(bomb.error, ResourceLimitError)
    assert "from recorded sizes" in str(bomb.error)
    assert by_name["small.txt"].status is ExtractionStatus.EXTRACTED
    assert max(written) == len(b"hello")
    assert not (dest / "bomb.bin").exists()


_RAR_FIXTURES = Path(__file__).parent / "fixtures" / "rar"

# A tight ratio with a low live floor, so a pipe's live ratio judges early.
_LIVE_RATIO = ArchiveyConfig(
    decoder_limits=DecoderLimits(
        max_ratio=10.0,
        ratio_activation_threshold=1024,
        live_ratio_activation_threshold=1024,
    )
)


def _bomb_7z(tmp_path: Path) -> tuple[Path, str, str]:
    exe = shutil.which("7z")
    if exe is None:
        pytest.skip("7z not installed")
    work = tmp_path / "in"
    work.mkdir()
    (work / "small.txt").write_bytes(b"hello")
    (work / "bomb.bin").write_bytes(b"\x00" * (8 * 2**20))
    subprocess.run(
        [exe, "a", "-bd", "-bso0", "-ms=off", "bomb.7z", "small.txt", "bomb.bin"],
        cwd=work,
        check=True,
    )
    return work / "bomb.7z", "bomb.bin", "small.txt"


def _bomb_rar(tmp_path: Path) -> tuple[Path, str, str]:
    # Committed, so the leg runs wherever unrar is installed (no rar writer needed).
    # prefix.bin records 1 MiB from 91 bytes. unrar reads tail.txt.
    if (refusal := binary_refusal("unrar")) is not None:
        pytest.skip(refusal)
    return _RAR_FIXTURES / "seek_respawn_solid__.rar", "prefix.bin", "tail.txt"


@pytest.mark.parametrize("build", [_bomb_7z, _bomb_rar], ids=["7z", "rar"])
def test_7z_and_rar_bomb_members_are_refused_before_any_byte_is_written(
    tmp_path: Path, build
) -> None:
    src, bomb, small = build(tmp_path)
    written: list[int] = []
    report = open_and_extract(
        src,
        tmp_path / "out",
        config=_TIGHT_RATIO,
        on_problem="continue",
        on_progress=lambda p: written.append(p.bytes_written),
    )
    by_name = {r.member.name: r for r in report.results}
    assert "from recorded sizes" in str(by_name[bomb].error)
    assert by_name[small].status is ExtractionStatus.EXTRACTED
    assert max(written) == by_name[small].member.size


def test_orphan_hardlink_source_is_refused_from_its_recorded_size(
    tmp_path: Path,
) -> None:
    # Extracting only a hard link writes its excluded source's content at the link's
    # path, so the source's recorded sizes decide (8 bytes from 5 here).
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError, match="from recorded sizes"):
        open_and_extract(
            _RAR_FIXTURES / "hardlinks_solid__.rar",
            dest,
            members=["hardlink_to_file2.txt"],
            config=ArchiveyConfig(
                decoder_limits=DecoderLimits(
                    max_ratio=1.0, ratio_activation_threshold=1
                )
            ),
        )
    assert not (dest / "hardlink_to_file2.txt").exists()


def test_recorded_size_check_runs_on_a_dry_run(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError, match="from recorded sizes"):
        open_and_extract(_zero_zip(tmp_path), dest, config=_TIGHT_RATIO, dry_run=True)
    assert not dest.exists()


def test_recorded_size_check_skips_members_the_run_does_not_decode(
    tmp_path: Path,
) -> None:
    # A member left out by members=, dropped by the filter, or skipped over an existing
    # file is never decoded, so neither check refuses it.
    src = _zero_zip(tmp_path)
    report = open_and_extract(
        src, tmp_path / "a", config=_TIGHT_RATIO, members=["small.txt"]
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED]
    report = open_and_extract(
        src,
        tmp_path / "b",
        config=_TIGHT_RATIO,
        filter=lambda m: None if m.name == "bomb.bin" else m,
    )
    assert [r.member.name for r in report.results] == ["small.txt"]
    dest = tmp_path / "c"
    dest.mkdir()
    (dest / "bomb.bin").write_bytes(b"kept")
    report = open_and_extract(
        src, dest, config=_TIGHT_RATIO, overwrite=OverwritePolicy.SKIP
    )
    assert {r.member.name: r.status for r in report.results} == {
        "small.txt": ExtractionStatus.EXTRACTED,
        "bomb.bin": ExtractionStatus.NOT_OVERWRITTEN,
    }
    assert (dest / "bomb.bin").read_bytes() == b"kept"


def test_forged_recorded_size_fails_only_its_member(tmp_path: Path) -> None:
    # A member whose recorded sizes overstate its data fails alone; the intact member
    # after it is still extracted and the report comes back. An up-front archive-wide
    # check on the recorded sizes stopped the whole run here.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.bin", b"\x01" * (2 * 2**20), compress_type=zipfile.ZIP_STORED)
        z.writestr("bomb.bin", b"hello", compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("c.txt", b"intact", compress_type=zipfile.ZIP_STORED)
    raw = bytearray(buf.getvalue())
    with zipfile.ZipFile(io.BytesIO(bytes(raw))) as z:
        local = z.getinfo("bomb.bin").header_offset
    # Compressed 1 MiB, uncompressed 8 MiB, in the local header and the directory.
    struct.pack_into("<II", raw, local + 18, 2**20, 8 * 2**20)
    entry = raw.index(b"PK\x01\x02")
    while raw[entry + 46 : entry + 54] != b"bomb.bin":
        entry = raw.index(b"PK\x01\x02", entry + 4)
    struct.pack_into("<II", raw, entry + 20, 2**20, 8 * 2**20)
    src = tmp_path / "forged.zip"
    src.write_bytes(bytes(raw))
    dest = tmp_path / "out"
    report = open_and_extract(
        src,
        dest,
        config=ArchiveyConfig(
            decoder_limits=DecoderLimits(max_ratio=1.2, ratio_activation_threshold=1024)
        ),
        on_problem="continue",
    )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses == {
        "a.bin": ExtractionStatus.EXTRACTED,
        "bomb.bin": ExtractionStatus.FAILED,
        "c.txt": ExtractionStatus.EXTRACTED,
    }
    assert (dest / "c.txt").read_bytes() == b"intact"


def test_entry_count_bomb(tmp_path: Path) -> None:
    src = tmp_path / "many.zip"
    _write_zip(src, {f"f{i}.txt": b"" for i in range(50)})
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            limits=ExtractionLimits(max_entries=10),
            on_problem="continue",
        )


def test_selector_skips_do_not_count_toward_max_entries(tmp_path: Path) -> None:
    # Only members actually written count toward max_entries (resolved 2026-07 decision):
    # a member excluded by the selector creates nothing on disk, so a tiny cap survives a
    # huge archive when only one member is selected.
    src = tmp_path / "many.zip"
    _write_zip(src, {f"f{i}.txt": b"x" for i in range(20)})
    dest = tmp_path / "out"
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["f0.txt"],
            limits=ExtractionLimits(max_entries=1),
            on_problem="continue",
        ).results
    assert (dest / "f0.txt").read_bytes() == b"x"
    assert len(results) == 1


def test_filter_skips_do_not_count_toward_max_entries(tmp_path: Path) -> None:
    # A member the user filter drops (returns None) likewise creates nothing on disk and
    # must not consume the entry-count budget.
    src = tmp_path / "many.zip"
    _write_zip(src, {f"f{i}.txt": b"x" for i in range(20)})
    dest = tmp_path / "out"

    def keep_one(m: ArchiveMember) -> ArchiveMember | None:
        return m if m.name == "f0.txt" else None

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            filter=keep_one,
            limits=ExtractionLimits(max_entries=1),
            on_problem="continue",
        ).results
    assert (dest / "f0.txt").read_bytes() == b"x"
    assert [res.status for res in results] == [ExtractionStatus.EXTRACTED]


def test_rejected_members_do_not_count_toward_max_entries(tmp_path: Path) -> None:
    # A member rejected by the universal safety check writes nothing, so it must not
    # consume the entry-count budget either: two good files + one hostile member with
    # max_entries=2 completes under CONTINUE (before the fix the rejected member counted
    # and tripped the guard on the second good file).
    src = tmp_path / "a.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("good1.txt", b"a")
        z.writestr("../evil.txt", b"bad")
        z.writestr("good2.txt", b"b")
    dest = tmp_path / "out"
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            limits=ExtractionLimits(max_entries=2),
            on_problem="continue",
        ).results
    statuses = {res.member.name: res.status for res in results}
    assert statuses["good1.txt"] is ExtractionStatus.EXTRACTED
    assert statuses["good2.txt"] is ExtractionStatus.EXTRACTED
    assert ExtractionStatus.BLOCKED in statuses.values()


@pytest.mark.parametrize("overwrite", [OverwritePolicy.SKIP, OverwritePolicy.ERROR])
@pytest.mark.parametrize("order", ["held-first", "held-last"])
@pytest.mark.parametrize("kind", ["file", "dir-parent", "sym", "hard"])
def test_a_member_an_existing_entry_keeps_out_does_not_count_toward_max_entries(
    tmp_path: Path, overwrite: OverwritePolicy, order: str, kind: str
) -> None:
    """A second extraction into the same folder writes only what is missing, so only
    that counts, wherever the members already there come in the archive."""
    dest = tmp_path / "out"
    dest.mkdir()
    held = {
        "file": ("file", "held", b"1"),
        "dir-parent": ("file", "held/x", b"1"),
        "sym": ("sym", "held", "b"),
        "hard": ("hard", "held", "b"),
    }[kind]
    (dest / "held").write_bytes(b"kept")
    new = ("file", "b", b"2")
    # A hard link names an earlier member, so it cannot come first.
    first = order == "held-first" and kind != "hard"
    specs = [held, new] if first else [new, held]
    report = open_and_extract(
        io.BytesIO(_tar_bytes(specs)),
        dest,
        overwrite=overwrite,
        limits=ExtractionLimits(max_entries=1),
        on_problem="continue",
    )
    kept_out = (
        ExtractionStatus.NOT_OVERWRITTEN
        if overwrite is OverwritePolicy.SKIP
        else ExtractionStatus.FAILED
    )
    assert {r.member.name: r.status for r in report.results} == {
        held[1]: kept_out,
        "b": ExtractionStatus.EXTRACTED,
    }
    assert (dest / "held").read_bytes() == b"kept"


@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_a_link_whose_source_streamed_past_does_not_count_toward_max_entries(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """A streaming pass cannot make a hard link to a member that was left out. The
    link writes nothing, neither an entry nor its parent folder."""
    dest = tmp_path / "out"
    specs = [("file", "left-out", b"1"), ("hard", "d/h", "left-out")]
    specs.append(("file", "ok", b"2"))
    report = open_and_extract(
        io.BytesIO(_tar_bytes(specs)),
        dest,
        streaming=True,
        filter=lambda m: None if m.name == "left-out" else m,
        overwrite=overwrite,
        limits=ExtractionLimits(max_entries=1),
        on_problem="continue",
    )
    assert {r.member.name: r.status for r in report.results} == {
        "d/h": ExtractionStatus.FAILED,
        "ok": ExtractionStatus.EXTRACTED,
    }
    assert [path.name for path in dest.iterdir()] == ["ok"]


def test_a_skipped_copy_taken_back_gives_no_entry_back(tmp_path: Path) -> None:
    """The first ``a`` was skipped, so it never counted. Taking it back when the
    second ``a`` arrives must not lower the count, or each pair would let one more
    entry through."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a").write_bytes(b"kept")
    specs = [("file", "a", b"1")] * 6 + [("file", f"f{n}", b"2") for n in range(3)]
    for streaming in (False, True):
        with pytest.raises(ResourceLimitError, match="max_entries=2"):
            open_and_extract(
                io.BytesIO(_tar_bytes(specs)),
                dest,
                streaming=streaming,
                overwrite=OverwritePolicy.SKIP,
                limits=ExtractionLimits(max_entries=2),
            )
        assert sorted(p.name for p in dest.iterdir()) == ["a", "f0", "f1"]
        (dest / "f0").unlink()
        (dest / "f1").unlink()


@pytest.mark.parametrize("dry_run", [False, True])
def test_parent_folders_the_run_creates_count_toward_max_entries(
    tmp_path: Path, dry_run: bool
) -> None:
    """``max_entries`` counts what the run creates: files, folders and links. A
    folder that no member names, made for a file under it, is one of them, or a small
    archive of deep paths could use up the disk's inodes under any limit."""
    deep = "/".join(f"d{i}" for i in range(40))
    archive = _tar_bytes([("file", f"{deep}/f", b"1")])
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError, match="max_entries=10"):
        open_and_extract(
            io.BytesIO(archive),
            dest,
            dry_run=dry_run,
            limits=ExtractionLimits(max_entries=10),
        )
    # Refused before the first of them is made.
    made = sum(len(dirs) + len(files) for _, dirs, files in os.walk(dest))
    assert made == 0


def test_max_entries_counts_each_created_folder_once(tmp_path: Path) -> None:
    """Two folders and four files are six entries, however the members are ordered:
    a folder made as a parent is not counted again when its own member arrives, and a
    folder that is already there is not counted for the files under it."""
    specs = [
        ("file", "a/b/f1", b"1"),
        ("dir", "a/b", None),
        ("dir", "a", None),
        ("file", "a/b/f2", b"2"),
        ("file", "a/f3", b"3"),
        ("file", "f4", b"4"),
    ]
    for limit, fits in ((6, True), (5, False)):
        dest = tmp_path / f"out{limit}"
        limits = ExtractionLimits(max_entries=limit)
        if fits:
            open_and_extract(io.BytesIO(_tar_bytes(specs)), dest, limits=limits)
            assert (dest / "f4").read_bytes() == b"4"
        else:
            with pytest.raises(ResourceLimitError, match="max_entries=5"):
                open_and_extract(io.BytesIO(_tar_bytes(specs)), dest, limits=limits)


@pytest.mark.skipif(os.name == "nt", reason="needs a symlink to a directory")
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("through", ["dest", "inner"])
def test_a_folder_reached_through_a_link_is_not_counted_for_the_files_under_it(
    tmp_path: Path, dry_run: bool, through: str
) -> None:
    """A parent that is a symlink to a directory is already there, so the three files
    under it are three entries: the destination itself given as a link, or the
    caller's ``l -> d`` inside it. The dry run counts the same."""
    real = tmp_path / "real"
    (real / "d").mkdir(parents=True)
    if through == "dest":
        dest = tmp_path / "out"
        os.symlink(real, dest)
        names = ["f1", "f2", "f3"]
    else:
        dest = real
        os.symlink("d", dest / "l")
        names = ["l/x", "l/y", "l/z"]
    archive = _tar_bytes([("file", name, b"1") for name in names])
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        dry_run=dry_run,
        limits=ExtractionLimits(max_entries=3),
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3


def test_a_folder_two_directory_members_name_is_counted_once(tmp_path: Path) -> None:
    """An appended tar names one folder twice. After a file made the folder as its
    parent, both directory members merge into it: ``a``, ``a/b``, ``a/b/c`` and the
    two files are five entries."""
    specs = [
        ("file", "a/b/c/f", b"1"),
        ("dir", "a/b/c", None),
        ("dir", "a/b/c", None),
        ("file", "a/b/c/g", b"2"),
    ]
    dest = tmp_path / "out"
    open_and_extract(
        io.BytesIO(_tar_bytes(specs)), dest, limits=ExtractionLimits(max_entries=5)
    )
    assert (dest / "a/b/c/g").read_bytes() == b"2"
    with pytest.raises(ResourceLimitError, match="max_entries=4"):
        open_and_extract(
            io.BytesIO(_tar_bytes(specs)),
            tmp_path / "out4",
            limits=ExtractionLimits(max_entries=4),
        )


@pytest.mark.parametrize("dry_run", [False, True])
def test_folders_under_a_file_in_the_way_are_not_counted(
    tmp_path: Path, dry_run: bool
) -> None:
    """``d`` is a file of this run, so nothing can be made under it: the member
    ``d/a/b/c/e/f`` fails alone, its four folders use none of the limit, and the
    members after it are written."""
    specs = [
        ("file", "d", b"1"),
        ("file", "d/a/b/c/e/f", b"2"),
        ("file", "ok1", b"3"),
        ("file", "ok2", b"4"),
    ]
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar_bytes(specs)),
        dest,
        dry_run=dry_run,
        on_problem="continue",
        limits=ExtractionLimits(max_entries=5),
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.FAILED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
    ]
    assert isinstance(report.results[1].error, ExtractionError)


def test_the_entry_limit_trips_before_replace_removes_anything(tmp_path: Path) -> None:
    """The member past the limit is not written, so what it would replace stays."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "d").write_bytes(b"kept")
    (dest / "e").mkdir()
    for last in (("dir", "d", None), ("file", "e", b"2"), ("file", "d/x", b"2")):
        with pytest.raises(ResourceLimitError, match="max_entries=1"):
            open_and_extract(
                io.BytesIO(_tar_bytes([("file", "a", b"1"), last])),
                dest,
                overwrite=OverwritePolicy.REPLACE,
                limits=ExtractionLimits(max_entries=1),
            )
        assert (dest / "d").read_bytes() == b"kept"
        assert (dest / "e").is_dir()


@pytest.mark.parametrize(
    ("spec", "needed"),
    [(("file", "block/child/f", b"2"), 3), (("dir", "block/child", None), 2)],
    ids=["file", "directory"],
)
def test_the_entry_limit_counts_parents_before_replace_removes_anything(
    tmp_path: Path, spec: tuple[str, str, bytes | None], needed: int
) -> None:
    """The member fits, but the folders its path needs do not: the caller's file that
    one of them would replace is still there after the refusal."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "block").write_bytes(b"kept")
    with pytest.raises(ResourceLimitError, match=f"max_entries={needed - 1}"):
        open_and_extract(
            io.BytesIO(_tar_bytes([spec])),
            dest,
            overwrite=OverwritePolicy.REPLACE,
            limits=ExtractionLimits(max_entries=needed - 1),
        )
    assert (dest / "block").read_bytes() == b"kept"
    # With room for every entry the file is replaced.
    open_and_extract(
        io.BytesIO(_tar_bytes([spec])),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        limits=ExtractionLimits(max_entries=needed),
    )
    assert (dest / "block/child").is_dir()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink in the folder")
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "names",
    [("alias/sub/x", "real/sub"), ("real/sub/x", "alias/sub")],
    ids=["made-through-link", "named-through-link"],
)
def test_a_folder_made_as_a_parent_is_counted_once_by_any_path(
    tmp_path: Path, dry_run: bool, names: tuple[str, str]
) -> None:
    """The caller's ``alias -> real``: the folder ``real/sub`` that a file made as its
    parent and a directory member then names by the other path is one entry, so
    ``sub``, the file and ``tail`` fit in three."""
    dest = tmp_path / "out"
    (dest / "real").mkdir(parents=True)
    (dest / "alias").symlink_to("real")
    specs = [("file", names[0], b"1"), ("dir", names[1], None), ("file", "tail", b"2")]
    report = open_and_extract(
        io.BytesIO(_tar_bytes(specs)),
        dest,
        limits=ExtractionLimits(max_entries=3),
        dry_run=dry_run,
    )
    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    assert (dest / "tail").exists() is not dry_run


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
def test_a_folder_at_the_path_of_a_replaced_link_is_counted_again(
    tmp_path: Path, dry_run: bool
) -> None:
    """The caller's ``alias -> real``: two files make ``real/s1`` and ``real/s2`` through
    it. A directory member then replaces the link, so ``alias/s1`` and ``alias/s2``
    are new folders at paths the run already spelled, and each is an entry: the run
    would make nine, which seven do not hold."""
    dest = tmp_path / "out"
    (dest / "real").mkdir(parents=True)
    (dest / "alias").symlink_to("real")
    specs = [
        ("file", "alias/s1/x", b"1"),
        ("file", "alias/s2/x", b"2"),
        ("dir", "alias", None),
        ("dir", "alias/s1", None),
        ("dir", "alias/s2", None),
        ("file", "t1", b"3"),
        ("file", "t2", b"4"),
    ]
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            io.BytesIO(_tar_bytes(specs)),
            dest,
            overwrite="replace",
            limits=ExtractionLimits(max_entries=7),
            dry_run=dry_run,
        )


@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry"])
def test_a_folder_at_the_path_of_a_replaced_parent_is_counted_again(
    tmp_path: Path, dry_run: bool
) -> None:
    """``sub/x`` fails after the run made ``sub`` for it, and a file named ``sub``
    then replaces the empty folder. A directory member ``sub/`` would put a new folder
    there, a fourth entry: the limit of three stops it before the file is removed."""
    from tests.zip_corrupt import zip_with_flipped_cd_crc

    src = zip_with_flipped_cd_crc(
        tmp_path / "badcrc.zip",
        {"sub/x": b"broken", "sub": b"a file", "sub/": b""},
        corrupt_name="sub/x",
    )
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            overwrite="replace",
            on_problem="continue",
            limits=ExtractionLimits(max_entries=3),
            dry_run=dry_run,
        )
    if not dry_run:
        assert (dest / "sub").read_bytes() == b"a file"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("overwrite", ["skip", "error"])
def test_a_rerun_from_a_pipe_counts_a_case_twin_as_a_file_does(
    tmp_path: Path, pipe: bool, overwrite: str
) -> None:
    """``README`` is there from an earlier run, so it and its case twin are kept out
    and only the two other files are entries: the staging pass over a pipe must not
    charge the twin before placement keeps it out. It leaves at most ``max_entries``
    staged members uncounted, which the two here stay within."""
    from tests.streams_util import NonSeekableBytesIO

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name in ("README", "readme", "more", "tail"):
            zf.writestr(name, name.encode())
    raw = buffer.getvalue()
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "README").write_bytes(b"old")
    report = open_and_extract(
        NonSeekableBytesIO(raw) if pipe else io.BytesIO(raw),
        dest,
        overwrite=overwrite,
        on_problem="continue",
        limits=ExtractionLimits(max_entries=2),
    )
    assert (dest / "README").read_bytes() == b"old"
    assert (dest / "tail").read_bytes() == b"tail"
    assert not (dest / "readme").exists() or (dest / "readme").samefile(dest / "README")
    assert report.results[-1].status is ExtractionStatus.EXTRACTED


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize(
    "group",
    [
        # The link adopts the superseded file it names.
        [("file", "c{}", b"x" * 1000), ("hard", "c{}", "c{}")],
        # The same through a second link, and taken back once more.
        [
            ("file", "c{}", b"x" * 1000),
            ("hard", "c{}", "c{}"),
            ("hard", "c{}", "c{}"),
        ],
        # A case variant replaces the file, whose bytes its other link keeps, and
        # the next copy of the name supersedes it.
        [
            ("file", "c{}", b"x" * 1000),
            ("hard", "h{}", "c{}"),
            ("file", "C{}", b""),
            ("file", "c{}", b""),
        ],
        # The last link of a superseded file is replaced by a link to that file.
        [
            ("file", "c{}", b"x" * 1000),
            ("hard", "h{}", "c{}"),
            ("file", "c{}", b""),
            ("hard", "h{}", "h{}"),
        ],
    ],
    ids=["own-name", "own-name-twice", "case-variant", "last-link"],
)
def test_bytes_a_hard_link_keeps_on_disk_count_toward_the_byte_limit(
    tmp_path: Path, streaming: bool, group: list[tuple]
) -> None:
    """Each group leaves 1000 bytes on disk under a hard link, though the member that
    wrote them was superseded. None of them may leave the count, or a small limit
    lets any number of bytes through."""
    specs = [
        (kind, name.format(n), extra.format(n) if isinstance(extra, str) else extra)
        for n in range(6)
        for kind, name, extra in group
    ]
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError, match="max_extracted_bytes=2500"):
        open_and_extract(
            io.BytesIO(_tar_bytes(specs)),
            dest,
            streaming=streaming,
            overwrite=OverwritePolicy.REPLACE,
            limits=ExtractionLimits(max_extracted_bytes=2500),
        )
    files = {os.lstat(p).st_ino: p.stat().st_size for p in dest.iterdir()}
    assert sum(files.values()) <= 2500


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_a_superseded_file_stops_counting_when_its_last_hard_link_goes(
    tmp_path: Path, streaming: bool
) -> None:
    """``tar -r`` appends a newer copy of a file and of the hard link to it: the old
    1000 bytes are gone once the link is replaced too, so 1300 bytes are written in
    the end, and fit a limit of 1400."""
    archive = _tar_bytes(
        [
            ("file", "c", b"1" * 1000),
            ("hard", "h", "c"),
            ("hard", "i", "c"),
            ("file", "c", b"2" * 300),
            ("hard", "h", "c"),
            ("hard", "i", "c"),
            ("file", "d", b"3" * 1000),
        ]
    )
    dest = tmp_path / "out"
    limits = ExtractionLimits(max_extracted_bytes=1400)
    open_and_extract(io.BytesIO(archive), dest, streaming=streaming, limits=limits)
    assert (dest / "h").read_bytes() == (dest / "i").read_bytes() == b"2" * 300
    assert (dest / "d").stat().st_size == 1000
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            io.BytesIO(archive),
            tmp_path / "less",
            streaming=streaming,
            limits=ExtractionLimits(max_extracted_bytes=1299),
        )


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_bytes_stay_counted_while_one_hard_link_of_several_is_left(
    tmp_path: Path, streaming: bool
) -> None:
    archive = _tar_bytes(
        [
            ("file", "c", b"1" * 1000),
            ("hard", "h", "c"),
            ("hard", "i", "c"),
            ("file", "c", b"2" * 300),
            ("hard", "h", "c"),
            ("file", "d", b"3" * 1000),
        ]
    )
    with pytest.raises(ResourceLimitError, match="written 1300 bytes"):
        open_and_extract(
            io.BytesIO(archive),
            tmp_path / "out",
            streaming=streaming,
            limits=ExtractionLimits(max_extracted_bytes=2299),
        )


# ---------------------------------------------------------------------------
# Progress callback
# ---------------------------------------------------------------------------


def test_on_progress_called_per_member(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"a", "b.txt": b"b"})
    dest = tmp_path / "out"
    seen: list[str] = []
    open_and_extract(src, dest, on_progress=lambda p: seen.append(p.member.name))
    assert set(seen) == {"a.txt", "b.txt"}


@pytest.mark.parametrize("chunks", [1, 2])
def test_one_report_says_that_all_of_a_member_is_written(
    tmp_path: Path, chunks: int
) -> None:
    """A size that is a multiple of the copy chunk: the report after the last chunk
    said the whole size was written while ``members_done`` left the member out."""
    size = chunks * _CHUNK
    archive = _tar_bytes([("file", "a", bytes(size))])
    seen: list[tuple[int, int]] = []
    open_and_extract(
        io.BytesIO(archive),
        tmp_path / "out",
        on_progress=lambda p: seen.append((p.member_bytes_written, p.members_done)),
    )
    assert seen == [(_CHUNK, 0)] * (chunks - 1) + [(size, 1)]


def test_one_report_says_that_all_of_a_staged_member_is_written(tmp_path: Path) -> None:
    """The same for a member a ZIP from a pipe stages."""
    source = tmp_path / "a.zip"
    _write_zip(source, {"a": bytes(_CHUNK), "b": b"b"})
    seen: list[tuple[str, int, int]] = []
    open_and_extract(
        NonSeekableBytesIO(source.read_bytes()),
        tmp_path / "out",
        streaming=True,
        on_progress=lambda p: seen.append(
            (p.member.name, p.member_bytes_written, p.members_done)
        ),
    )
    assert [s for s in seen if s[0] == "a"] == [("a", _CHUNK, 1)]


def test_progress_totals_respect_selector(tmp_path: Path) -> None:
    # Totals cover what the call will actually attempt: with a selector, members_total
    # and total_bytes_estimated count only the selected members, and members_done can
    # reach members_total.
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"aaaa", "b.txt": b"b" * 100, "c.txt": b"cc"})
    dest = tmp_path / "out"
    progress = []
    with open_archive(src) as r:
        r.extract_all(
            dest,
            members=["a.txt", "c.txt"],
            on_progress=progress.append,
            on_problem="continue",
        )
    last = progress[-1]
    assert last.members_total == 2
    assert last.members_done == 2
    assert last.total_bytes_estimated == 6  # a.txt (4) + c.txt (2); b.txt excluded


def test_progress_counts_filter_skipped_members_as_done(tmp_path: Path) -> None:
    # A user-filter skip is still a processed member: members_done must reach
    # members_total at the end (the filter cannot be pre-applied to the totals).
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"})
    dest = tmp_path / "out"
    progress = []
    with open_archive(src) as r:
        r.extract_all(
            dest,
            filter=lambda m: None if m.name == "b.txt" else m,
            on_progress=progress.append,
            on_problem="continue",
        )
    last = progress[-1]
    assert last.members_total == 3
    assert last.members_done == 3
    assert not (dest / "b.txt").exists()


def test_on_progress_large_file_emits_intra_member(tmp_path: Path) -> None:
    # A FILE larger than one copy chunk must produce multiple callbacks with
    # non-decreasing member_bytes_written, ending at the member size.
    payload = b"x" * (2 * _CHUNK + 100)
    src = tmp_path / "big.zip"
    _write_zip(src, {"big.bin": payload})
    dest = tmp_path / "out"
    reports: list = []
    open_and_extract(src, dest, on_progress=reports.append)

    for_member = [p for p in reports if p.member.name == "big.bin"]
    assert len(for_member) > 1
    mbw = [p.member_bytes_written for p in for_member]
    assert mbw == sorted(mbw)
    assert mbw[-1] == len(payload)
    # Intra-member reports keep members_done at the pre-completion count; the
    # terminal report advances it.
    assert for_member[0].members_done == 0
    assert for_member[-1].members_done == 1
    assert (dest / "big.bin").read_bytes() == payload


def test_on_progress_sub_chunk_file_single_callback(tmp_path: Path) -> None:
    src = tmp_path / "a.zip"
    _write_zip(src, {"small.txt": b"hello"})
    dest = tmp_path / "out"
    reports: list = []
    open_and_extract(src, dest, on_progress=reports.append)
    assert len(reports) == 1
    assert reports[0].member_bytes_written == 5
    assert reports[0].member.name == "small.txt"


def test_on_progress_dir_symlink_hardlink_zero_member_bytes(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("dir", "d/", None),
                ("file", "d/f.txt", b"data"),
                ("sym", "link", "d/f.txt"),
                ("hard", "hard.txt", "d/f.txt"),
            ]
        )
    )
    dest = tmp_path / "out"
    reports: list = []
    open_and_extract(src, dest, on_progress=reports.append)

    dir_reports = [p for p in reports if p.member.type == MemberType.DIRECTORY]
    assert len(dir_reports) == 1
    assert dir_reports[0].member_bytes_written == 0

    sym_reports = [p for p in reports if p.member.type == MemberType.SYMLINK]
    assert len(sym_reports) == 1
    assert sym_reports[0].member_bytes_written == 0

    hard_reports = [p for p in reports if p.member.type == MemberType.HARDLINK]
    assert len(hard_reports) == 1
    assert hard_reports[0].member_bytes_written == 0

    file_reports = [p for p in reports if p.member.is_file]
    assert len(file_reports) == 1
    assert file_reports[0].member_bytes_written == 4


def test_on_progress_unknown_size_terminal_equals_observed(tmp_path: Path) -> None:
    payload = b"z" * 12345
    src = tmp_path / "blob.gz"
    src.write_bytes(gzip.compress(payload))
    dest = tmp_path / "out"
    reports: list = []
    with open_archive(src) as r:
        assert r.members()[0].size is None
        r.extract_all(dest, on_progress=reports.append, on_problem="continue")

    assert len(reports) >= 1
    terminal = reports[-1]
    assert (
        terminal.member.size is None
        or terminal.member_bytes_written == terminal.member.size
    )
    assert terminal.member_bytes_written == len(payload)
    assert (dest / "blob").read_bytes() == payload


def test_on_progress_none_leaves_byte_totals_unchanged(tmp_path: Path) -> None:
    # Zero-cost path: no callback must not change written bytes or bomb accounting.
    payload = b"y" * (_CHUNK + 50)
    src = tmp_path / "a.zip"
    _write_zip(src, {"a.txt": payload, "b.txt": b"bb"})
    dest = tmp_path / "out"
    results = open_and_extract(src, dest).results
    assert {r.status for r in results} == {ExtractionStatus.EXTRACTED}
    assert (dest / "a.txt").read_bytes() == payload
    assert (dest / "b.txt").read_bytes() == b"bb"
    # Ratio/limits still enforced when on_progress is unset.
    dest2 = tmp_path / "out2"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest2,
            limits=ExtractionLimits(max_extracted_bytes=100),
        )


def test_extract_from_non_seekable_pipe_in_streaming_mode(tmp_path: Path) -> None:
    # Extraction is a single forward pass, so a pipe opened with streaming=True
    # extracts in full: it needs no random access.
    from tests.streams_util import NonSeekableBytesIO

    raw = _tar_bytes(
        [("file", "a.txt", b"hello"), ("file", "b.txt", b"world")], mode="w:gz"
    )
    dest = tmp_path / "out"
    results = open_and_extract(NonSeekableBytesIO(raw), dest, streaming=True).results
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert (dest / "b.txt").read_bytes() == b"world"
    assert {r.status for r in results} == {ExtractionStatus.EXTRACTED}


# ---------------------------------------------------------------------------
# TAR symlinks (tasks 3.4, 4.5)
# ---------------------------------------------------------------------------


def test_tar_symlink_created(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("file", "file.txt", b"data"), ("sym", "link", "file.txt")])
    )
    dest = tmp_path / "out"
    open_and_extract(src, dest)
    link = dest / "link"
    assert link.is_symlink()
    assert os.readlink(link) == "file.txt"
    assert link.read_bytes() == b"data"


def test_tar_symlink_dangling_to_filtered_target(tmp_path: Path) -> None:
    # A symlink is target-independent: it is created even when its target is excluded,
    # and may dangle. No copy, no error.
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("file", "file.txt", b"data"), ("sym", "link", "file.txt")])
    )
    dest = tmp_path / "out"
    with open_archive(src) as r:
        r.extract_all(dest, members=["link"], on_problem="continue")  # exclude file.txt
    link = dest / "link"
    assert link.is_symlink()
    assert not (dest / "file.txt").exists()
    assert not link.exists()  # dangles (target excluded)


def test_tar_symlink_escape_rejected(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    src.write_bytes(_tar_bytes([("sym", "evil", "../../etc/passwd")]))
    dest = tmp_path / "out"
    report = open_and_extract(src, dest)  # default STOP; blocks always continue
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message == "Symlink target escapes destination"
    assert not (dest / "evil").exists()


def test_tar_symlink_escape_continue_records_rejected(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("sym", "evil", "../../etc/passwd"), ("file", "ok.txt", b"ok")])
    )
    dest = tmp_path / "out"
    results = open_and_extract(src, dest, on_problem="continue").results
    statuses = {r.member.name: r.status for r in results}
    assert statuses["evil"] is ExtractionStatus.BLOCKED
    assert (dest / "ok.txt").read_bytes() == b"ok"


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize(
    "links",
    [
        [("d", "d")],
        [("a", "b"), ("b", "a")],
        [("a", "b"), ("b", "c"), ("c", "a")],
        [("x/a", "../y/b"), ("y/b", "../x/a")],
    ],
    ids=["self", "pair", "triple", "across-dirs"],
)
def test_tar_symlink_closing_a_loop_is_rejected(
    tmp_path: Path, links: list[tuple[str, str]]
) -> None:
    # The link that closes the loop is refused, on every Python version: Path.resolve()
    # raises on a loop before 3.13 and returns a path from 3.13, so the check must
    # not depend on it raising.
    src = tmp_path / "a.tar"
    src.write_bytes(_tar_bytes([("sym", name, target) for name, target in links]))
    dest = tmp_path / "out"
    results = open_and_extract(src, dest, on_problem="continue").results
    statuses = {r.member.name: r.status for r in results}
    closing = links[-1][0]
    assert statuses == {
        name: ExtractionStatus.BLOCKED
        if name == closing
        else ExtractionStatus.EXTRACTED
        for name, _ in links
    }
    error = next(r.error for r in results if r.member.name == closing)
    assert isinstance(error, FilterRejectionError)
    # Named as a loop, not as an escape: every target here is inside dest.
    assert error.message == "Symlink target is part of a symlink loop"
    assert not os.path.lexists(dest / closing)


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
@pytest.mark.parametrize("source", ["directory", "tar"])
def test_extracting_under_a_symlink_loop_raises_eloop(
    tmp_path: Path, source: str, dry_run: bool
) -> None:
    # A dest below a looping link is refused with the OSError mkdir raises, for every
    # backend and on every Python version. Before 3.13 Path.resolve() raised
    # RuntimeError there, and the directory backend's into-itself check let it out.
    if source == "directory":
        src = tmp_path / "src"
        src.mkdir()
        (src / "f.txt").write_bytes(b"x")
    else:
        src = tmp_path / "a.tar"
        src.write_bytes(_tar_bytes([("file", "f.txt", b"x")]))
    os.symlink("loop", tmp_path / "loop")
    with open_archive(src) as reader, pytest.raises(OSError) as info:
        reader.extract_all(
            tmp_path / "loop" / "out", dry_run=dry_run, on_problem="continue"
        )
    assert info.value.errno == errno.ELOOP
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([src.name, "loop"])


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize("dry_run", [False, True], ids=["real", "dry-run"])
@pytest.mark.parametrize("source", ["directory", "tar"])
def test_extracting_into_a_self_looping_symlink_raises_extraction_error(
    tmp_path: Path, source: str, dry_run: bool
) -> None:
    # A dest that is itself a looping link exists and is not a directory, so every
    # backend refuses it as it refuses a regular file there. The directory backend's
    # into-itself check must not answer first with the loop's OSError.
    if source == "directory":
        src = tmp_path / "src"
        src.mkdir()
        (src / "f.txt").write_bytes(b"x")
    else:
        src = tmp_path / "a.tar"
        src.write_bytes(_tar_bytes([("file", "f.txt", b"x")]))
    os.symlink("loop", tmp_path / "loop")
    with (
        open_archive(src) as reader,
        pytest.raises(ExtractionError, match="exists and is not a directory"),
    ):
        reader.extract_all(tmp_path / "loop", dry_run=dry_run, on_problem="continue")
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([src.name, "loop"])


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize("shape", ["self", "ancestor"])
def test_resolve_or_raise_on_loop_raises_eloop(tmp_path: Path, shape: str) -> None:
    # One OSError on every Python version, naming the path asked about: before 3.13
    # resolve() raises RuntimeError itself, from 3.13 only the stat sees the loop.
    os.symlink("loop", tmp_path / "loop")
    path = tmp_path / "loop" if shape == "self" else tmp_path / "loop" / "x" / "y"
    with pytest.raises(OSError) as info:
        resolve_or_raise_on_loop(path)
    assert type(info.value) is OSError
    assert info.value.errno == errno.ELOOP
    assert info.value.filename == str(path)


def test_resolve_or_raise_on_loop_keeps_a_missing_component(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    path = tmp_path / "d" / "missing" / "f"
    assert resolve_or_raise_on_loop(path) == tmp_path.resolve() / "d" / "missing" / "f"


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
@pytest.mark.parametrize(
    ("rel", "inside"),
    [
        ("f", True),
        ("d/f", True),
        ("d//e/f", True),
        ("d/./e/f", True),
        ("missing/f", True),
        ("in/f", True),
        ("in/deeper/f", True),
        ("out/f", False),
        ("abs/f", False),
        ("file/x/f", True),
        ("loop/f", None),
        ("out/.", True),
        ("out/./", True),
        ("d/./.", True),
    ],
)
def test_parent_resolves_within_root_matches_the_full_resolution(
    tmp_path: Path, rel: str, inside: bool | None
) -> None:
    # The coordinator resolves the destination once and walks only below it. The
    # answer, and the error, must be the full walk's from `/`.
    root = tmp_path / "root"
    (root / "d" / "e").mkdir(parents=True)
    (root / "file").write_bytes(b"")
    (tmp_path / "outside").mkdir()
    os.symlink("d", root / "in")
    os.symlink("../outside", root / "out")
    os.symlink(str(tmp_path / "outside"), root / "abs")
    os.symlink("loop", root / "loop")
    root = resolve_or_raise_on_loop(root)

    def outcome(within: Callable[[], bool]) -> object:
        try:
            return within()
        except OSError as exc:
            return (exc.errno, exc.filename)

    def full() -> bool:
        return resolve_or_raise_on_loop((root / rel).parent).is_relative_to(root)

    expected = outcome(full)
    assert expected == (
        inside if inside is not None else (errno.ELOOP, str(root / "loop"))
    )
    assert outcome(lambda: parent_resolves_within_root(root, rel)) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX root")
@pytest.mark.parametrize("rel", ["x", "tmp/x", "x/."])
def test_parent_resolves_within_root_takes_the_filesystem_root(rel: str) -> None:
    # "/" + "/" is no prefix of any resolved path, so the root needs its own spelling.
    assert parent_resolves_within_root(Path("/"), rel)


def _link_chain_past_path_max(root: Path) -> None:
    """``root/up``: links whose expansion is longer than PATH_MAX, leading to
    ``root``'s parent.

    Linux counts the links of one lookup against its limit of 40 across the lookup's
    retries too: a lookup that drops out of its lock-free walk starts again with the
    count it had. So no lookup here goes through more than 20 links (``up``, the
    chain, ``x``): with 200-character names the chain was 21 links long, and a retried
    lookup failed with "Too many levels of symbolic links"."""
    component = "d" * os.pathconf(root, "PC_NAME_MAX")
    path_max = os.pathconf(root, "PC_PATH_MAX")
    depth = path_max // (len(component) + 1) + 1
    assert depth + 2 <= 20, depth
    here = root
    for _ in range(depth):
        (here / component).mkdir()
        os.symlink(component, here / "s")
        here = here / "s"  # The short spelling, which stays under PATH_MAX.
    os.symlink(os.path.join(*[".."] * (depth + 1)), here / "x")
    os.symlink(os.path.join(*["s"] * depth, "x", ".."), root / "up")


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
def test_resolve_or_raise_on_loop_raises_when_a_component_cannot_be_looked_up(
    tmp_path: Path,
) -> None:
    # os.path.realpath keeps the long name and drops it again at the "..", so it
    # gives a path inside tmp_path, while the kernel follows `up` one link at a time
    # to tmp_path's parent.
    _link_chain_past_path_max(tmp_path)
    assert os.path.realpath(tmp_path / "up").startswith(str(tmp_path.resolve()))
    with pytest.raises(OSError) as info:
        resolve_or_raise_on_loop(tmp_path / "up")
    assert info.value.errno == errno.ENAMETOOLONG
    assert info.value.filename == str(tmp_path / "up")


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX symlinks")
def test_resolve_or_raise_on_loop_swallows_enoent_from_the_stat(
    tmp_path: Path,
) -> None:
    # A dangling link inside dest must resolve to its target name, not count as a loop
    # (an escape, at the call sites).
    os.symlink("nowhere", tmp_path / "dangling")
    assert resolve_or_raise_on_loop(tmp_path / "dangling") == (
        tmp_path.resolve() / "nowhere"
    )


def test_windows_resolution_treats_winerror_1921_as_a_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows reports a loop as ERROR_CANT_RESOLVE_FILENAME, not ELOOP. Raised here by
    # a stubbed stat so the branch runs on every platform.
    def stat(self: Path, **kwargs: object) -> os.stat_result:
        exc = OSError(errno.EINVAL, "The name of the file cannot be resolved")
        exc.winerror = 1921  # type: ignore[attr-defined]
        raise exc

    # resolve() is stubbed to return the path as 3.13+ does on a loop: before 3.13
    # resolve() calls stat itself and would turn the stub's error into RuntimeError,
    # so the stat branch would never run.
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    monkeypatch.setattr(Path, "stat", stat)
    path = tmp_path / "x"
    with pytest.raises(OSError) as info:
        _resolve_with_pathlib(path)
    assert type(info.value) is OSError
    assert info.value.errno == errno.ELOOP
    assert info.value.filename == str(path)
    # The Windows code stays visible on the chained original.
    assert getattr(info.value.__cause__, "winerror", None) == 1921


# ---------------------------------------------------------------------------
# Chained-symlink attack (task 5a.4, ported from the DEV oracle suite)
#
# The classic escape: member 1 plants a directory symlink `sub` that points OUTSIDE the
# destination, then member 2 is written "through" it as `sub/<payload>`, so a naive
# extractor lands the payload outside dest. archivey blocks this on two layers, and both
# the SYMLINK-payload and FILE-payload variants of member 2 must be neutralized:
#   * the escaping parent symlink is rejected up front by the universal check
#     ("Symlink target escapes destination"), so it is never planted, and
#   * the universal check re-resolves each member's PARENT directory on the real
#     filesystem, so a payload written through an already-planted hostile parent symlink
#     is rejected ("Member resolves outside the destination root") before any bytes are
#     written outside dest.
# Both are FilterRejectionError; the message says which layer caught the member.
# ---------------------------------------------------------------------------


def test_chained_symlink_attack_symlink_payload_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    src = tmp_path / "attack.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("sym", "sub", str(outside)),  # parent symlink escaping dest
                ("sym", "sub/leak", "target"),  # SYMLINK payload written through it
            ]
        )
    )
    dest = tmp_path / "out"
    report = open_and_extract(src, dest)  # default STOP; blocks always continue
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["sub"] is ExtractionStatus.BLOCKED
    sub_error = next(r.error for r in report.results if r.member.name == "sub")
    assert isinstance(sub_error, FilterRejectionError)
    # The absolute target is a drive path on Windows, refused by that rule first.
    assert sub_error.message == (
        "Symlink target is a Windows drive or UNC path"
        if os.name == "nt"
        else "Symlink target escapes destination"
    )
    # Parent escape never planted, so the payload symlink resolves inside dest.
    assert list(outside.iterdir()) == []  # nothing leaked outside the destination
    assert not (dest / "sub").is_symlink()


def test_chained_symlink_attack_file_payload_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    src = tmp_path / "attack.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("sym", "sub", str(outside)),  # parent symlink escaping dest
                ("file", "sub/leak.txt", b"pwned"),  # FILE payload written through it
            ]
        )
    )
    dest = tmp_path / "out"
    # Under CONTINUE the escaping parent symlink is rejected (never planted) while the run
    # proceeds, proving the FILE payload cannot follow it out of dest.
    results = open_and_extract(src, dest, on_problem="continue").results
    statuses = {r.member.name: r.status for r in results}
    assert statuses["sub"] is ExtractionStatus.BLOCKED
    assert not (outside / "leak.txt").exists()
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(
    os.name != "posix",
    reason="directory symlinks / os.symlink semantics are POSIX here",
)
def test_file_payload_through_preexisting_parent_symlink_rejected(
    tmp_path: Path,
) -> None:
    # The runtime layer: a hostile symlink already sits at the destination (e.g. planted by
    # a prior partial run). The universal check resolves the member's parent on disk, so a
    # FILE written through it is rejected before any bytes escape.
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "out"
    dest.mkdir()
    os.symlink(outside, dest / "sub", target_is_directory=True)
    src = tmp_path / "a.tar"
    src.write_bytes(_tar_bytes([("file", "sub/leak.txt", b"pwned")]))
    report = open_and_extract(src, dest)  # default STOP; blocks always continue
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message == "Member resolves outside the destination root"
    assert not (outside / "leak.txt").exists()


@pytest.mark.skipif(
    os.name != "posix",
    reason="directory symlinks / os.symlink semantics are POSIX here",
)
def test_symlink_payload_through_preexisting_parent_symlink_rejected(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "out"
    dest.mkdir()
    os.symlink(outside, dest / "sub", target_is_directory=True)
    src = tmp_path / "a.tar"
    src.write_bytes(_tar_bytes([("sym", "sub/leak", "x")]))
    report = open_and_extract(src, dest)  # default STOP; blocks always continue
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message == "Member resolves outside the destination root"
    assert not (outside / "leak").exists()


# ---------------------------------------------------------------------------
# TAR hardlinks (tasks 4.1, 4.3)
# ---------------------------------------------------------------------------


def test_tar_hardlink_shares_inode(tmp_path: Path) -> None:
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("file", "file.txt", b"data"), ("hard", "hard.txt", "file.txt")])
    )
    dest = tmp_path / "out"
    open_and_extract(src, dest)
    assert (dest / "file.txt").read_bytes() == b"data"
    assert (dest / "hard.txt").read_bytes() == b"data"
    assert os.path.samefile(dest / "file.txt", dest / "hard.txt")


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("second_link", "overwrite"),
    [
        # A tar that lists the same hard link twice: the second copy supersedes the
        # first, whose parked name is already the same file as the source.
        ("h", OverwritePolicy.ERROR),
        # Under REPLACE, STANDARD folds ``H`` onto ``h``, a link to the same file.
        ("H", OverwritePolicy.REPLACE),
    ],
)
def test_link_onto_a_name_of_the_same_file_leaves_no_temp(
    tmp_path: Path, streaming: bool, second_link: str, overwrite: OverwritePolicy
) -> None:
    # POSIX rename(2) does nothing, and reports success, when the temp link and the
    # destination are already names of the same file. The temp name then stayed in the
    # destination as a stray ``.archivey-tmp-*`` entry.
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [("file", "f", b"data"), ("hard", "h", "f"), ("hard", second_link, "f")]
        )
    )
    dest = tmp_path / "out"

    report = open_and_extract(src, dest, streaming=streaming, overwrite=overwrite)

    assert report.results[-1].status is ExtractionStatus.EXTRACTED
    assert sorted(p.name for p in dest.iterdir()) == ["f", "h"]
    assert (dest / "h").read_bytes() == b"data"
    assert os.path.samefile(dest / "f", dest / "h")


@pytest.mark.parametrize("windows", [False, True])
def test_a_temp_that_cannot_be_removed_does_not_fail_the_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    # The swap removes the temp name after ``os.replace``: always on Windows, and on
    # POSIX for a hard link placed through a temp. When that unlink fails (on Windows,
    # a scanner holding the file open), the member is already in place, so the failure
    # must not turn a completed write into FAILED. A file this write created leaves no
    # temp name on POSIX, so no unlink is tried for it there. REPLACE takes that path;
    # the ERROR landing on a free name is the last block.
    real_unlink = os.unlink
    refused: list[str] = []

    def unlink(path, *args, **kwargs):
        if os.path.basename(path).startswith(".archivey-tmp-"):
            refused.append(os.fspath(path))
            raise PermissionError(errno.EACCES, "held open", str(path))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(extraction_module, "_WINDOWS", windows)

    src = tmp_path / "file.tar"
    src.write_bytes(_tar_bytes([("file", "f", b"AAA")]))
    with open_archive(src) as r:
        report = r.extract_all(
            tmp_path / "file", overwrite="replace", on_problem="continue"
        )
    assert [res.status for res in report.results] == [ExtractionStatus.EXTRACTED]
    assert (tmp_path / "file" / "f").read_bytes() == b"AAA"
    assert len(refused) == (1 if windows else 0)

    refused.clear()
    src = tmp_path / "link.tar"
    src.write_bytes(_tar_bytes([("file", "f", b"AAA"), ("hard", "h", "f")]))
    with open_archive(src) as r:
        report = r.extract_all(
            tmp_path / "link", overwrite="replace", on_problem="continue"
        )
    assert [res.status for res in report.results] == [ExtractionStatus.EXTRACTED] * 2
    assert (tmp_path / "link" / "h").read_bytes() == b"AAA"
    assert refused

    # Under ERROR, POSIX lands a new name with a link and then removes the temp name;
    # Windows renames it and has none left.
    refused.clear()
    src = tmp_path / "error.tar"
    src.write_bytes(_tar_bytes([("file", "f", b"AAA")]))
    with open_archive(src) as r:
        report = r.extract_all(tmp_path / "error", on_problem="continue")
    assert [res.status for res in report.results] == [ExtractionStatus.EXTRACTED]
    assert (tmp_path / "error" / "f").read_bytes() == b"AAA"
    assert len(refused) == (0 if windows else 1)


def test_tar_hardlink_orphan_recovered_seekable(tmp_path: Path) -> None:
    # A filter excludes the source but keeps the link; a seekable source recovers the
    # content in a second pass, writing it to the link path (source name never created).
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("file", "file.txt", b"data"), ("hard", "hard.txt", "file.txt")])
    )
    dest = tmp_path / "out"

    def drop_source(m: ArchiveMember) -> ArchiveMember | None:
        return None if m.name == "file.txt" else m

    with open_archive(src) as r:
        results = r.extract_all(dest, filter=drop_source, on_problem="continue").results
    assert (dest / "hard.txt").read_bytes() == b"data"
    assert not (dest / "file.txt").exists()
    assert [r.status for r in results] == [ExtractionStatus.EXTRACTED]


@pytest.mark.parametrize("linked", [False, True], ids=["written", "linked"])
def test_orphan_written_file_blocks_a_later_orphan_under_it(
    tmp_path: Path, linked: bool
) -> None:
    # The second pass records what it writes as the run's own, as the main pass does:
    # a later orphan that needs that file as a parent directory gets the same error
    # naming the file, not a bare FileExistsError. With ``linked``, an earlier link
    # ``x`` carries the content and ``a`` is linked to it, so ``a`` is recorded by the
    # link path rather than the write path.
    first_links = [("hard", "x", "s1")] if linked else []
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("file", "s1", b"one"),
                ("file", "s2", b"two"),
                *first_links,
                ("hard", "a", "s1"),
                ("hard", "a/b", "s2"),
            ]
        )
    )

    def drop_sources(m: ArchiveMember) -> ArchiveMember | None:
        return None if m.name in ("s1", "s2") else m

    with open_archive(src) as r:
        results = r.extract_all(
            tmp_path / "out",
            filter=drop_sources,
            on_problem="continue",
        ).results
    by_name = {res.member.name: res for res in results}
    assert by_name["a"].status is ExtractionStatus.EXTRACTED
    failed = by_name["a/b"]
    assert failed.status is ExtractionStatus.FAILED
    assert isinstance(failed.error, ExtractionError)
    assert "'a' is a non-directory already extracted" in str(failed.error)


def test_tar_hardlink_orphan_forward_only_onerror(tmp_path: Path) -> None:
    from tests.streams_util import NonSeekableBytesIO

    raw = _tar_bytes([("file", "file.txt", b"data"), ("hard", "hard.txt", "file.txt")])

    def drop_source(m: ArchiveMember) -> ArchiveMember | None:
        return None if m.name == "file.txt" else m

    # STOP: raises on the unrecoverable orphan.
    dest = tmp_path / "out_stop"
    with (
        open_archive(NonSeekableBytesIO(raw), pipe=True) as r,
        pytest.raises(ExtractionError),
    ):
        r.extract_all(dest, filter=drop_source, on_problem="stop")

    # CONTINUE: records FAILED, does not raise.
    dest2 = tmp_path / "out_continue"
    with open_archive(NonSeekableBytesIO(raw), pipe=True) as r:
        results = r.extract_all(
            dest2, filter=drop_source, on_problem="continue"
        ).results
    statuses = {r.member.name: r.status for r in results}
    assert statuses["hard.txt"] is ExtractionStatus.FAILED
    assert not (dest2 / "hard.txt").exists()


# ---------------------------------------------------------------------------
# Seekable + non-seekable compressed TAR (tasks 5.3, 6.3)
# ---------------------------------------------------------------------------


def test_seekable_targz_extract(tmp_path: Path) -> None:
    src = tmp_path / "a.tar.gz"
    src.write_bytes(
        _tar_bytes([("file", "a.txt", b"hello"), ("dir", "d", None)], mode="w:gz")
    )
    dest = tmp_path / "out"
    open_and_extract(src, dest)
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert (dest / "d").is_dir()


def test_seekable_targz_archive_wide_ratio(tmp_path: Path) -> None:
    # A small .tar.gz whose decompressed output far exceeds max_ratio * file_size trips
    # the archive-wide ratio (member compressed_size is unknown for TAR).
    src = tmp_path / "bomb.tar.gz"
    payload = b"\x00" * (4 * 1024 * 1024)
    src.write_bytes(_tar_bytes([("file", "z.bin", payload)], mode="w:gz"))
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError):
        open_and_extract(
            src,
            dest,
            config=ArchiveyConfig(
                decoder_limits=DecoderLimits(
                    max_ratio=5.0, ratio_activation_threshold=1024
                )
            ),
        )


def test_non_seekable_targz_extract(tmp_path: Path) -> None:
    from tests.streams_util import NonSeekableBytesIO

    raw = _tar_bytes(
        [("file", "a.txt", b"hello"), ("file", "b.txt", b"world")], mode="w:gz"
    )
    dest = tmp_path / "out"
    with open_archive(NonSeekableBytesIO(raw), pipe=True) as r:
        r.extract_all(dest, on_problem="continue")
    assert (dest / "a.txt").read_bytes() == b"hello"
    assert (dest / "b.txt").read_bytes() == b"world"


def test_cross_device_hardlink_reuses_sibling(tmp_path: Path, monkeypatch) -> None:
    # B->A lands "cross-device" (os.link against A fails EXDEV -> copy). A later C->A on
    # the same device as B is created with os.link(B, C), reusing the sibling copy.
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("file", "A.txt", b"payload"),
                ("hard", "B.txt", "A.txt"),
                ("hard", "C.txt", "A.txt"),
            ]
        )
    )
    dest = tmp_path / "out"
    real_link = os.link

    def fake_link(source, target, *a, **k):
        # Every attempt against A's own copy is "cross-device"; links to B's copy work.
        if os.fspath(source).endswith("A.txt"):
            raise OSError(errno.EXDEV, "cross-device")
        return real_link(source, target, *a, **k)

    monkeypatch.setattr(os, "link", fake_link)
    open_and_extract(src, dest)

    assert (dest / "B.txt").read_bytes() == b"payload"
    assert (dest / "C.txt").read_bytes() == b"payload"
    assert os.path.samefile(dest / "B.txt", dest / "C.txt")  # C linked to B's copy
    assert not os.path.samefile(dest / "A.txt", dest / "B.txt")  # B is a separate copy


def test_cross_device_hardlink_copy_counts_toward_max_extracted_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The EXDEV fallback writes a full copy, so the byte cap has to see it.

    Every link fails cross-device here, so each of the four links is a 1000-byte copy:
    5000 bytes land on disk from a member that decodes to 1000. A 2500-byte cap has to
    stop that, where before it saw only the source's own 1000.
    """
    payload = os.urandom(1000)
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [("file", "A.bin", payload)]
            + [("hard", f"L{i}.bin", "A.bin") for i in range(4)]
        )
    )

    def always_exdev(source: object, target: object, *a: object, **k: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "link", always_exdev)
    dest = tmp_path / "out"
    with pytest.raises(ResourceLimitError, match="max_extracted_bytes=2500"):
        open_and_extract(src, dest, limits=ExtractionLimits(max_extracted_bytes=2500))

    # Under the cap, every copy still lands, byte for byte.
    dest2 = tmp_path / "out2"
    open_and_extract(src, dest2, limits=ExtractionLimits(max_extracted_bytes=5000))
    for i in range(4):
        assert (dest2 / f"L{i}.bin").read_bytes() == payload


def test_copied_bytes_count_toward_the_byte_cap_but_not_the_ratio() -> None:
    """Nothing decompressed a cross-device copy, so only the byte cap sees it.

    Whether the copy happens depends on the destination's mount points, not on the
    archive, so letting it trip the archive-wide ratio would blame the archive.
    """
    source = SimpleNamespace(compressed_source_size=10, compressed_bytes_consumed=10)
    t = BombTracker(
        max_bytes=5000,
        max_ratio=2.0,
        ratio_activation_threshold=0,
        source=source,  # type: ignore[arg-type]
    )
    t.start_member(_member("a"))
    t.count(15)  # decoded: ratio 1.5, under the limit
    t.count_copy(4000, at_link_limit=False)  # copied: would be ratio 400 if counted
    t.count(1)  # the next decoded chunk re-checks the ratio on decoded bytes only
    assert t.total_bytes == 4016
    with pytest.raises(AlwaysStopResourceLimitError, match="max_extracted_bytes"):
        t.count_copy(1000, at_link_limit=False)


def test_link_limit_copies_count_toward_the_archive_wide_ratio() -> None:
    """A copy made at the filesystem's link-count limit is driven by the archive's
    declared link count, so the archive-wide ratio counts it; the per-member ratio does
    not, since the link member's compressed size says nothing about the copy."""
    source = SimpleNamespace(compressed_source_size=10, compressed_bytes_consumed=10)
    t = BombTracker(
        max_bytes=None,
        max_ratio=2.0,
        ratio_activation_threshold=0,
        source=source,  # type: ignore[arg-type]
    )
    t.start_member(_member("link").replace(compressed_size=1))
    t.count_copy(15, at_link_limit=True)  # ratio 1.5 archive-wide; 15:1 per member
    with pytest.raises(
        AlwaysStopResourceLimitError,
        match=r"\(0 bytes decoded, plus 25 bytes copied for hard links",
    ):
        t.count_copy(10, at_link_limit=True)


@_posix_perms
def test_cross_device_hardlink_copy_takes_the_link_members_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hand-written copy still lands with the link member's own mode.

    The copy is created private and chmodded before the swap, the same as a FILE write,
    so the source's ``0o600`` does not leak onto a link that stored ``0o640``.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("A.bin")
        info.size = 3
        info.mode = 0o600
        t.addfile(info, io.BytesIO(b"abc"))
        link = tarfile.TarInfo("L.bin")
        link.type = tarfile.LNKTYPE
        link.linkname = "A.bin"
        link.mode = 0o640
        t.addfile(link)

    def always_exdev(source: object, target: object, *a: object, **k: object) -> None:
        raise OSError(errno.EXDEV, "cross-device")

    monkeypatch.setattr(os, "link", always_exdev)
    dest = tmp_path / "out"
    open_and_extract(io.BytesIO(buf.getvalue()), dest, policy=ExtractionPolicy.TRUSTED)
    assert (dest / "A.bin").stat().st_mode & 0o7777 == 0o600
    assert (dest / "L.bin").stat().st_mode & 0o7777 == 0o640
    assert (dest / "L.bin").read_bytes() == b"abc"


# ---------------------------------------------------------------------------
# Live (streaming) decompression-ratio guard (live-decompression-ratio-guard)
# ---------------------------------------------------------------------------


def test_counting_reader_counts_bytes() -> None:
    from archivey.internal.streams.counting import CountingReader

    cr = CountingReader(io.BytesIO(b"abcdefghij"))
    assert cr.bytes_read == 0
    assert cr.read(4) == b"abcd"
    assert cr.bytes_read == 4
    assert cr.read() == b"efghij"
    assert cr.bytes_read == 10


def test_compressed_bytes_consumed_grows_on_piped_targz() -> None:
    from tests.streams_util import NonSeekableBytesIO

    raw = _tar_bytes([("file", "a.txt", b"x" * 200_000)], mode="w:gz")
    with open_archive(NonSeekableBytesIO(raw), pipe=True) as r:
        # A compressed pipe has no cheaply-knowable total, but the live counter is present.
        assert r.compressed_source_size is None
        assert r.compressed_bytes_consumed is not None
        for _member, stream in r.stream_members():
            if stream is not None:
                stream.read()
        assert r.compressed_bytes_consumed > 0


def test_streaming_targz_bomb_caught_by_live_ratio(tmp_path: Path) -> None:
    from tests.streams_util import NonSeekableBytesIO

    # 8 MiB of zeros -> a tiny gz; from a pipe both static denominators are unknown, so
    # only the live ratio (and the absolute cap, set high) can catch it.
    raw = _tar_bytes([("file", "z.bin", b"\x00" * (8 * 1024 * 1024))], mode="w:gz")
    dest = tmp_path / "out"
    with open_archive(NonSeekableBytesIO(raw), pipe=True, config=_LIVE_RATIO) as r:
        assert r.compressed_source_size is None  # no static archive-wide denominator
        with pytest.raises(ResourceLimitError):
            r.extract_all(
                dest,
                # High, so the cap is not what trips.
                limits=ExtractionLimits(max_extracted_bytes=100 * 2**20),
                on_problem="continue",
            )


def test_streaming_live_ratio_halts_under_continue(tmp_path: Path) -> None:
    from tests.streams_util import NonSeekableBytesIO

    raw = _tar_bytes([("file", "z.bin", b"\x00" * (8 * 1024 * 1024))], mode="w:gz")
    dest = tmp_path / "out"
    with (
        open_archive(NonSeekableBytesIO(raw), pipe=True, config=_LIVE_RATIO) as r,
        pytest.raises(ResourceLimitError),
    ):
        r.extract_all(
            dest,
            limits=ExtractionLimits(max_extracted_bytes=100 * 2**20),
            on_problem="continue",  # global guard halts anyway
        )


def test_streaming_plain_tar_no_live_ratio_trip(tmp_path: Path) -> None:
    from tests.streams_util import NonSeekableBytesIO

    payload = os.urandom(2 * 1024 * 1024)  # incompressible; plain (uncompressed) tar
    raw = _tar_bytes([("file", "a.bin", payload)], mode="w")
    dest = tmp_path / "out"
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=10.0, ratio_activation_threshold=1024)
    )
    with open_archive(NonSeekableBytesIO(raw), pipe=True, config=config) as r:
        # Uncompressed: the live denominator is what the pipe gave, so the output
        # stays near 1:1 of it and the ratio never trips.
        r.extract_all(dest, on_problem="continue")
        assert r.compressed_bytes_consumed == len(raw)
    assert (dest / "a.bin").read_bytes() == payload


def test_seekable_targz_uses_static_not_live(tmp_path: Path) -> None:
    # A path (seekable) .tar.gz has a knowable compressed_source_size, so the static
    # archive-wide ratio applies and no live counter is created.
    src = tmp_path / "a.tar.gz"
    src.write_bytes(_tar_bytes([("file", "a.txt", b"hi")], mode="w:gz"))
    with open_archive(src) as r:
        assert r.compressed_source_size is not None
        assert r.compressed_bytes_consumed is None


def test_streaming_bare_gz_bomb_caught_by_live_ratio(tmp_path: Path) -> None:
    # A bare .gz single-file compressor from a pipe (SingleFileReader) is covered too.

    from tests.streams_util import NonSeekableBytesIO

    raw = gzip.compress(b"\x00" * (8 * 1024 * 1024))
    dest = tmp_path / "out"
    with open_archive(NonSeekableBytesIO(raw), pipe=True, config=_LIVE_RATIO) as r:
        assert r.compressed_source_size is None
        assert (
            r.compressed_bytes_consumed is not None
        )  # counter wired for single-file too
        with pytest.raises(ResourceLimitError):
            r.extract_all(
                dest,
                limits=ExtractionLimits(max_extracted_bytes=100 * 2**20),
                on_problem="continue",
            )


@pytest.mark.parametrize("mode", ["gz", "tar.gz"])
def test_pipe_size_claim_does_not_switch_off_live_ratio(
    tmp_path: Path, mode: str
) -> None:
    # Regression: a non-seekable caller stream's ``size`` attribute became the static
    # archive-wide denominator, and because a static denominator existed the live byte
    # counter was not installed. An inflated claim (1 GB for a ~1 KiB gzip) therefore
    # switched off both archive-wide ratio guards. Nothing can check a pipe's claim, so
    # the claim is not a denominator: the live counter stays.
    payload = b"\x00" * (1024 * 1024)
    if mode == "gz":
        raw = gzip.compress(payload)
    else:
        raw = _tar_bytes([("file", "z.bin", payload)], mode="w:gz")
    # High, so the cap is not what trips.
    limits = ExtractionLimits(max_extracted_bytes=100 * 2**20)
    with open_archive(
        SizedNonSeekable(raw, size=10**9), pipe=True, config=_LIVE_RATIO
    ) as r:
        assert r.compressed_source_size is None
        assert r.compressed_bytes_consumed is not None
        with pytest.raises(ResourceLimitError, match="Live decompression ratio"):
            r.extract_all(tmp_path / "out", limits=limits, on_problem="continue")


def test_piped_blank_start_passes_like_a_file(tmp_path: Path) -> None:
    # Regression: a .tar.gz whose member starts with a long run of zeros was refused
    # from a pipe ("Live decompression ratio 1008:1") while the same file extracted
    # from disk. The live denominator is only what has been read so far, so the blank
    # start read as a bomb until the data after it arrived. Scaled down here: 16 MiB of
    # zeros then 1 MiB of random bytes, about 17:1 overall.
    from tests.streams_util import NonSeekableBytesIO

    payload = b"\x00" * (16 * 2**20) + os.urandom(2**20)
    raw = _tar_bytes([("file", "img.bin", payload)], mode="w:gz")
    limits = DecoderLimits(
        max_ratio=100.0,
        ratio_activation_threshold=1024,
        # Over the blank start, under the whole output: the pipe leg crosses the live
        # floor once the data has arrived, and passes on the true ratio.
        live_ratio_activation_threshold=16 * 2**20 + 512 * 1024,
    )
    for name, src in [
        ("file", io.BytesIO(raw)),
        ("pipe", NonSeekableBytesIO(raw)),
    ]:
        config = ArchiveyConfig(decoder_limits=limits)
        with open_archive(src, **open_mode(src, streaming=True), config=config) as r:
            r.extract_all(tmp_path / name, on_problem="continue")
        assert (tmp_path / name / "img.bin").read_bytes() == payload

    # A live floor under the blank start judges it before the data arrives: this is the
    # trade-off the floor sets, and what the old behaviour did at 5 MiB.
    low = ArchiveyConfig(
        decoder_limits=replace(limits, live_ratio_activation_threshold=1024)
    )
    with (
        open_archive(NonSeekableBytesIO(raw), pipe=True, config=low) as r,
        pytest.raises(ResourceLimitError, match="Live decompression ratio"),
    ):
        r.extract_all(tmp_path / "low", on_problem="continue")


def test_non_seekable_member_stream_keeps_its_declared_size(tmp_path: Path) -> None:
    # A member stream is non-seekable without ``seekable_members``, but its ``size`` is
    # the length its container declares, not a caller's claim: it stays the static
    # denominator, and no live counter is installed.
    inner = gzip.compress(b"\x00" * 4096)
    outer = tmp_path / "outer.tar"
    with tarfile.open(outer, "w") as t:
        info = tarfile.TarInfo("inner.gz")
        info.size = len(inner)
        t.addfile(info, io.BytesIO(inner))
    with open_archive(outer) as outer_ar, outer_ar.open("inner.gz") as member_stream:
        assert not member_stream.seekable()
        with open_archive(member_stream, pipe=True) as inner_ar:
            assert inner_ar.compressed_source_size == len(inner)
            assert inner_ar.compressed_bytes_consumed is None


def test_plain_tar_from_sized_pipe_counts_what_the_pipe_gave() -> None:
    # A plain tar from a non-seekable caller stream has no trusted size (its ``size``
    # is the caller's claim) and no codec counter: the live denominator is what the
    # source has taken from the pipe, the whole archive once it is read to its end.
    raw = _tar_bytes([("file", "a.bin", b"x" * 4096)])
    with open_archive(SizedNonSeekable(raw, size=len(raw)), pipe=True) as r:
        assert r.compressed_source_size is None
        for _member, stream in r.stream_members():
            if stream is not None:
                stream.read()
        assert r.compressed_bytes_consumed == len(raw)


def test_forged_member_declaration_is_refused_only_after_the_decode(
    tmp_path: Path,
) -> None:
    # Pins the documented gap: a nested archive's static denominator is the length
    # its container declares, unchecked until the member ends. An outer ZIP declaring
    # 1 GB for a ~4 KiB inner.gz makes the ratio unreachable, so the inner payload
    # decodes to its end; the container's end-of-member check then refuses it, and
    # the failed extraction leaves no file behind.
    inner = gzip.compress(b"\x00" * (4 * 2**20))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("inner.gz", inner)
    raw = bytearray(buf.getvalue())
    forged = 10**9
    struct.pack_into("<I", raw, 22, forged)  # local header: uncompressed size
    cd = raw.index(b"PK\x01\x02")
    struct.pack_into("<I", raw, cd + 24, forged)  # central directory: same field
    outer = tmp_path / "outer.zip"
    outer.write_bytes(bytes(raw))
    limits = ExtractionLimits(max_extracted_bytes=100 * 2**20)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_ratio=10.0, ratio_activation_threshold=1024)
    )
    out = tmp_path / "out"
    with open_archive(outer) as outer_ar, outer_ar.open("inner.gz") as member_stream:
        assert not member_stream.seekable()
        with open_archive(member_stream, pipe=True, config=config) as inner_ar:
            assert inner_ar.compressed_source_size == forged
            assert inner_ar.compressed_bytes_consumed is None
            with pytest.raises(TruncatedError):
                inner_ar.extract_all(out, limits=limits, on_problem="stop")
    assert not out.exists() or not any(out.iterdir())


# ---------------------------------------------------------------------------
# Orphaned-hardlink second pass + selector semantics + live-guard coverage
# (post-4b review regressions — each test pins a bug found reviewing #28/#31)
# ---------------------------------------------------------------------------


def _orphan_tar(tmp_path: Path, links: list[str]) -> Path:
    """A tar with source ``A.txt`` followed by hardlinks to it (the orphan-recovery shape:
    extracting only the links leaves the source excluded)."""
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [("file", "A.txt", b"hello world")]
            + [("hard", ln, "A.txt") for ln in links]
        )
    )
    return src


@pytest.mark.parametrize("copy_began", [False, True], ids=["temp-refused", "read"])
def test_a_fill_failure_before_the_copy_is_the_links_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy_began: bool
) -> None:
    # The fill's first landing fails. Before the copy into its temp file begins
    # (the directory refuses the temp file), the failure is L1's own: L1 fails
    # alone and the content goes to L2. From the copy on, it is the source's: both
    # links fail as one group.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    if copy_began:
        write = ExtractionCoordinator._write_file_atomic

        def failing_write(
            self: ExtractionCoordinator, *args: object, **kw: object
        ) -> Path:
            began = kw.get("copy_begins")
            if callable(began):
                began()
                raise OSError(errno.EIO, "read failed")
            return write(self, *args, **kw)  # type: ignore[arg-type]

        monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", failing_write)
    else:
        # The real fill runs; only its first temp file is refused. The first pass
        # makes its placeholders with temp files of its own, so the refusal waits
        # for the second pass.
        new_temp = ExtractionCoordinator._new_temp_file
        fill = ExtractionCoordinator._fill_held_sources
        refuse: list[bool] = []

        def refusing_temp(self: ExtractionCoordinator, parent: Path) -> object:
            if refuse == [True]:
                refuse.append(False)
                raise PermissionError(errno.EACCES, "temp refused", str(parent))
            return new_temp(self, parent)

        def filling(self: ExtractionCoordinator, *args: object) -> None:
            refuse.append(True)
            fill(self, *args)  # type: ignore[arg-type]

        monkeypatch.setattr(ExtractionCoordinator, "_new_temp_file", refusing_temp)
        monkeypatch.setattr(ExtractionCoordinator, "_fill_held_sources", filling)
    with open_archive(src) as r:
        results = r.extract_all(
            dest, members=["L1.txt", "L2.txt"], on_problem="continue"
        ).results
    by_name = {res.member.name: res for res in results}
    assert by_name["L1.txt"].status is ExtractionStatus.FAILED
    assert not (dest / "L1.txt").exists()
    if copy_began:
        assert by_name["L2.txt"].status is ExtractionStatus.FAILED
        assert by_name["L1.txt"].failure_group_id is not None
        assert by_name["L1.txt"].failure_group_size == 2
        assert not (dest / "L2.txt").exists()
    else:
        assert by_name["L1.txt"].failure_group_id is None
        assert by_name["L2.txt"].status is ExtractionStatus.EXTRACTED
        assert (dest / "L2.txt").read_bytes() == b"hello world"


def test_orphan_first_link_skipped_writes_to_next(tmp_path: Path) -> None:
    # Regression: with the excluded source's FIRST link skipped (OverwritePolicy.SKIP over
    # an existing destination), the coordinator crashed with a raw KeyError when linking
    # the second orphan (source_paths never got an entry). The content must instead be
    # written to the first link whose destination is writable.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "L1.txt").write_bytes(b"pre-existing")

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],  # source A.txt excluded
            overwrite=OverwritePolicy.SKIP,
            on_problem="continue",
        ).results

    statuses = {res.member.name: res.status for res in results}
    assert statuses["L1.txt"] is ExtractionStatus.NOT_OVERWRITTEN
    assert statuses["L2.txt"] is ExtractionStatus.EXTRACTED
    assert (dest / "L1.txt").read_bytes() == b"pre-existing"  # untouched under SKIP
    assert (
        dest / "L2.txt"
    ).read_bytes() == b"hello world"  # content moved to next link
    assert not (dest / "A.txt").exists()  # excluded source never materialized by name


def test_orphan_link_failing_after_the_content_was_placed_fails_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The second pass writes the excluded source's content at L1, then links L2 to
    # it. A failure linking L2 is L2's own: L1's content is on disk, so L1 stays
    # EXTRACTED and no failure group joins the two.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    calls: list[str] = []
    place = ExtractionCoordinator._place_link

    def fail_in_second_pass(
        self: ExtractionCoordinator,
        source_id: int,
        path: Path,
        *args: object,
        **kw: object,
    ) -> object:
        # L2 is linked to the placeholder at L1 in the first pass, and to the
        # filled file in the second.
        calls.append(path.name)
        if path.name == "L2.txt" and calls.count("L2.txt") == 2:
            raise OSError(errno.EIO, "injected")
        return place(self, source_id, path, *args, **kw)

    monkeypatch.setattr(ExtractionCoordinator, "_place_link", fail_in_second_pass)
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            on_problem="continue",
        ).results

    by_name = {res.member.name: res for res in results}
    assert by_name["L1.txt"].status is ExtractionStatus.EXTRACTED
    assert (dest / "L1.txt").read_bytes() == b"hello world"
    assert calls.count("L2.txt") == 2
    assert by_name["L2.txt"].status is ExtractionStatus.FAILED
    assert by_name["L2.txt"].failure_group_id is None


@pytest.mark.parametrize(
    ("overwrite", "held", "message"),
    [
        (OverwritePolicy.ERROR, "file", "Destination already exists"),
        (OverwritePolicy.REPLACE, "full-dir", "Destination is a directory"),
    ],
    ids=["error-over-file", "replace-over-full-dir"],
)
def test_orphan_link_refused_by_the_policy_fails_alone(
    tmp_path: Path, overwrite: OverwritePolicy, held: str, message: str
) -> None:
    # The excluded source's content goes to the first link the OverwritePolicy lets
    # it take. L1's destination is refused, so L1 fails on its own, nothing of the
    # source has been read, and L2 gets the content: the source did not fail, so no
    # failure group joins the two.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    if held == "file":
        (dest / "L1.txt").write_bytes(b"pre-existing")
    else:
        (dest / "L1.txt").mkdir()
        (dest / "L1.txt" / "keep").write_bytes(b"pre-existing")

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            overwrite=overwrite,
            on_problem="continue",
        ).results

    by_name = {res.member.name: res for res in results}
    first = by_name["L1.txt"]
    assert first.status is ExtractionStatus.FAILED
    assert message in str(first.error)
    assert first.failure_group_id is None
    assert first.failure_group_size is None
    assert first.requested_path == dest / "L1.txt"
    assert by_name["L2.txt"].status is ExtractionStatus.EXTRACTED
    assert by_name["L2.txt"].failure_group_id is None
    assert (dest / "L2.txt").read_bytes() == b"hello world"
    if held == "file":
        assert (dest / "L1.txt").read_bytes() == b"pre-existing"
    else:
        assert (dest / "L1.txt" / "keep").read_bytes() == b"pre-existing"
    assert not (dest / "A.txt").exists()


def test_orphan_link_refused_by_the_policy_stops_under_stop(tmp_path: Path) -> None:
    # Under OnProblem.STOP the first link's own failure ends the run, as any other
    # link's would.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "L1.txt").write_bytes(b"pre-existing")

    with (
        open_archive(src) as r,
        pytest.raises(ExtractionError, match="Destination already exists"),
    ):
        r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            overwrite=OverwritePolicy.ERROR,
            on_problem="stop",
        )
    assert not (dest / "L2.txt").exists()


def test_orphan_source_failure_keeps_earlier_link_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # L1 is skipped, then reading the source fails while it is copied into L2's temp
    # file. The source failed, so L2 and L3 fail as one group of two; L1's
    # NOT_OVERWRITTEN stands.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt", "L3.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "L1.txt").write_bytes(b"pre-existing")

    def boom(*args: object, **kwargs: object) -> None:
        raise ExtractionError("forced second-pass failure")

    monkeypatch.setattr(ExtractionCoordinator, "_copy_to_fileobj", staticmethod(boom))
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt", "L3.txt"],
            overwrite=OverwritePolicy.SKIP,
            on_problem="continue",
        ).results

    by_name = {res.member.name: res for res in results}
    assert by_name["L1.txt"].status is ExtractionStatus.NOT_OVERWRITTEN
    assert by_name["L1.txt"].failure_group_id is None
    failed = [by_name["L2.txt"], by_name["L3.txt"]]
    assert [r.status for r in failed] == [ExtractionStatus.FAILED] * 2
    assert failed[0].failure_group_id is not None
    assert failed[0].failure_group_id == failed[1].failure_group_id
    assert [r.failure_group_size for r in failed] == [2, 2]
    assert (dest / "L1.txt").read_bytes() == b"pre-existing"
    assert not (dest / "L2.txt").exists()
    assert not (dest / "L3.txt").exists()
    assert sorted(p.name for p in dest.iterdir()) == ["L1.txt"]  # no temp left


def test_orphan_source_refused_from_its_recorded_size_fails_as_a_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The recorded-size refusal is a property of the source, which every link would
    # meet: it fails the links as one group, and no link is tried after it.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"

    def refuse(self: BombTracker) -> None:
        raise ResourceLimitError("forced recorded-size refusal")

    monkeypatch.setattr(BombTracker, "check_recorded_size", refuse)
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            on_problem="continue",
        ).results

    assert [res.status for res in results] == [ExtractionStatus.FAILED] * 2
    assert results[0].failure_group_id is not None
    assert results[0].failure_group_id == results[1].failure_group_id
    assert [res.failure_group_size for res in results] == [2, 2]
    assert not (dest / "L1.txt").exists()
    assert not (dest / "L2.txt").exists()


def _orphan_tar_with_link_in_ro(tmp_path: Path) -> Path:
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("file", "A.txt", b"hello world"),
                ("hard", "ro/L1.txt", "A.txt"),
                ("hard", "L2.txt", "A.txt"),
            ]
        )
    )
    return src


def _assert_first_link_failed_alone(results, dest: Path) -> None:
    by_name = {res.member.name: res for res in results}
    first = by_name["ro/L1.txt"]
    assert first.status is ExtractionStatus.FAILED
    assert isinstance(first.error, PermissionError)
    assert first.failure_group_id is None
    assert first.failure_group_size is None
    assert first.requested_path == dest / "ro" / "L1.txt"
    assert by_name["L2.txt"].status is ExtractionStatus.EXTRACTED
    assert (dest / "L2.txt").read_bytes() == b"hello world"
    assert list((dest / "ro").iterdir()) == []


def test_orphan_link_whose_temp_file_is_refused_fails_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Creating the temp file comes before the first read of the source, so a
    # directory that refuses it fails that link alone and the next link gets the
    # content. The refusal is injected, so this runs as root too; the test below
    # makes the real one.
    src = _orphan_tar_with_link_in_ro(tmp_path)
    dest = tmp_path / "out"
    open_new_file = extraction_module._open_new_file

    def refuse_in_ro(path: Path, mode: int) -> int:
        if path.parent.name == "ro":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return open_new_file(path, mode)

    monkeypatch.setattr(extraction_module, "_open_new_file", refuse_in_ro)
    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["ro/L1.txt", "L2.txt"],
            on_problem="continue",
        ).results
    _assert_first_link_failed_alone(results, dest)


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX directory permissions")
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere"
)
def test_orphan_link_in_a_read_only_directory_fails_alone(tmp_path: Path) -> None:
    # The same, with the caller's read-only directory refusing the temp file.
    src = _orphan_tar_with_link_in_ro(tmp_path)
    dest = tmp_path / "out"
    (dest / "ro").mkdir(parents=True)
    (dest / "ro").chmod(0o500)
    try:
        with open_archive(src) as r:
            results = r.extract_all(
                dest,
                members=["ro/L1.txt", "L2.txt"],
                overwrite=OverwritePolicy.ERROR,
                on_problem="continue",
            ).results
    finally:
        (dest / "ro").chmod(0o700)
    _assert_first_link_failed_alone(results, dest)


def test_orphan_all_links_skipped_writes_nothing(tmp_path: Path) -> None:
    # Companion to the above: when EVERY selected link's destination already exists under
    # SKIP, all links are recorded NOT_OVERWRITTEN, existing files stay untouched, and no stray
    # content or temp file is written anywhere.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "L1.txt").write_bytes(b"keep-1")
    (dest / "L2.txt").write_bytes(b"keep-2")

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            overwrite=OverwritePolicy.SKIP,
            on_problem="continue",
        ).results

    assert [res.status for res in results] == [ExtractionStatus.NOT_OVERWRITTEN] * 2
    assert (dest / "L1.txt").read_bytes() == b"keep-1"
    assert (dest / "L2.txt").read_bytes() == b"keep-2"
    assert sorted(p.name for p in dest.iterdir()) == ["L1.txt", "L2.txt"]  # no strays


def test_orphan_all_links_refused_writes_nothing(tmp_path: Path) -> None:
    # The ERROR sibling of the above: every link's destination is refused, so each
    # link fails on its own (no failure group), the caller's files stay untouched,
    # and nothing else is written.
    src = _orphan_tar(tmp_path, ["L1.txt", "L2.txt"])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "L1.txt").write_bytes(b"keep-1")
    (dest / "L2.txt").write_bytes(b"keep-2")

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            members=["L1.txt", "L2.txt"],
            overwrite=OverwritePolicy.ERROR,
            on_problem="continue",
        ).results

    assert [res.status for res in results] == [ExtractionStatus.FAILED] * 2
    for res, name in zip(results, ["L1.txt", "L2.txt"], strict=True):
        assert "Destination already exists" in str(res.error)
        assert res.failure_group_id is None
        assert res.failure_group_size is None
        assert res.requested_path == dest / name
    assert (dest / "L1.txt").read_bytes() == b"keep-1"
    assert (dest / "L2.txt").read_bytes() == b"keep-2"
    assert sorted(p.name for p in dest.iterdir()) == ["L1.txt", "L2.txt"]  # no strays


def test_orphan_materialized_source_carries_link_metadata(tmp_path: Path) -> None:
    # Regression: the second-pass-materialized source was written with member=None, so no
    # chmod/utime ever ran and the file kept mkstemp's 0600 forever. The link's transformed
    # copy supplies the on-disk identity (spec: "the copy supplies ... mode, timestamps");
    # hardlinks share one inode, so it must be applied to the file carrying the content.
    import stat as stat_mod

    link_mtime = 1_600_000_000
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo("A.txt")
        info.size = 11
        info.mode = 0o644
        info.mtime = (
            1_500_000_000  # source's own mtime differs, proving we use the link's
        )
        t.addfile(info, io.BytesIO(b"hello world"))
        info = tarfile.TarInfo("L1.txt")
        info.type = tarfile.LNKTYPE
        info.linkname = "A.txt"
        info.mode = 0o644
        info.mtime = link_mtime
        t.addfile(info)
    src = tmp_path / "a.tar"
    src.write_bytes(buf.getvalue())
    dest = tmp_path / "out"

    with open_archive(src) as r:
        results = r.extract_all(dest, members=["L1.txt"], on_problem="continue").results

    assert [res.status for res in results] == [ExtractionStatus.EXTRACTED]
    st = (dest / "L1.txt").lstat()
    if os.name == "posix":  # Windows has no Unix permission bits (see _posix_perms)
        assert stat_mod.S_IMODE(st.st_mode) == 0o644  # not mkstemp's 0600
    assert int(st.st_mtime) == link_mtime  # the link member's mtime, not the source's


def test_hardlink_duplicate_name_extraction_links_first_inode(tmp_path: Path) -> None:
    src = tmp_path / "dup-hardlink.tar"
    src.write_bytes(
        _tar_bytes(
            [
                ("file", "A.txt", b"content1"),
                ("hard", "L.txt", "A.txt"),
                ("file", "A.txt", b"content2"),
            ]
        )
    )
    dest = tmp_path / "out"
    with open_archive(src) as r:
        results = r.extract_all(
            dest, overwrite=OverwritePolicy.REPLACE, on_problem="continue"
        ).results
    # First A.txt is superseded; hardlink still materializes its target bytes;
    # the live A.txt is the last entry.
    assert [res.status for res in results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "L.txt").read_bytes() == b"content1"
    assert (dest / "A.txt").read_bytes() == b"content2"
    # L was linked against the first A.txt inode; the second duplicate replaced the path.
    if os.name == "posix":
        assert not os.path.samefile(dest / "A.txt", dest / "L.txt")


# Streaming and random-access extraction of an archive holding one name more than once
# must leave the same tree on disk and report the same statuses. Random access knows the
# later copy exists before writing the earlier one, so it never writes it; a streaming
# pass writes the earlier copy, then has to take it back when the later one arrives.
_DUPLICATE_NAME_CASES: dict[str, list[tuple]] = {
    "file twice": [("file", "a.txt", b"first"), ("file", "a.txt", b"last")],
    "file three times": [
        ("file", "a.txt", b"one"),
        ("file", "b.txt", b"b"),
        ("file", "a.txt", b"two"),
        ("file", "a.txt", b"three"),
    ],
    "hardlink to the shadowed copy": [
        ("file", "A.txt", b"content1"),
        ("hard", "L.txt", "A.txt"),
        ("file", "A.txt", b"content2"),
    ],
    "hardlink to a name held once": [
        ("file", "B.txt", b"b"),
        ("hard", "L.txt", "B.txt"),
        ("file", "A.txt", b"one"),
        ("file", "A.txt", b"two"),
    ],
    "file then symlink": [
        ("file", "a", b"data"),
        ("file", "t.txt", b"target"),
        ("sym", "a", "t.txt"),
    ],
    "symlink then file": [
        ("file", "t.txt", b"target"),
        ("sym", "a", "t.txt"),
        ("file", "a", b"data"),
    ],
    "directory twice": [
        ("dir", "d", None),
        ("file", "d/x.txt", b"x"),
        ("dir", "d", None),
    ],
    "file then directory": [
        ("file", "d", b"data"),
        ("dir", "d", None),
        ("file", "d/x.txt", b"x"),
    ],
}
# Not in the table: a case variant between two copies (``A.txt``, ``a.txt``, ``A.txt``).
# Random access writes ``a.txt`` against an empty key; a streaming pass collides it with
# the first ``A.txt``, which it cannot yet know is shadowed. That needs the future.


def _tree(root: Path) -> dict[object, object]:
    """Everything under ``root``: file bytes, symlink targets, and bare directories.

    On POSIX, files that share an inode are also listed under ``("hardlinks",)`` as groups
    of paths, so a copy where the other mode made a link shows up.
    """
    tree: dict[object, object] = {}
    inodes: dict[tuple[int, int], list[str]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            tree[rel] = ("symlink", os.readlink(path))
        elif path.is_dir():
            tree[rel] = "dir"
        else:
            tree[rel] = path.read_bytes()
            st = path.stat()
            inodes.setdefault((st.st_dev, st.st_ino), []).append(rel)
    if os.name == "posix":
        # A tuple key, so no member path can land on it.
        tree[("hardlinks",)] = sorted(g for g in inodes.values() if len(g) > 1)
    return tree


@pytest.mark.parametrize("prefilled", [False, True], ids=["fresh", "prefilled"])
@pytest.mark.parametrize("case", sorted(_DUPLICATE_NAME_CASES))
@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_duplicate_names_extract_the_same_in_both_modes(
    tmp_path: Path, case: str, overwrite: OverwritePolicy, prefilled: bool
) -> None:
    """``prefilled`` puts a file of the caller's at each repeated name beforehand."""
    if prefilled and case in ("hardlink to the shadowed copy", "directory twice"):
        # A member between the copies depends on what the earlier copy did to the
        # caller's file: a known difference, see
        # test_streaming_duplicate_name_known_differences.
        pytest.skip("the earlier copy's effect on another member cannot be undone")
    specs = _DUPLICATE_NAME_CASES[case]
    names = [name.rstrip("/") for _kind, name, _payload in specs]
    repeated = {name for name in names if names.count(name) > 1}
    if os.name != "posix" and any(kind == "sym" for kind, *_ in specs):
        pytest.skip("symlinks need privileges on Windows")
    archive = _tar_bytes(specs)
    outcomes = {}
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        if prefilled:
            dest.mkdir()
            for name in repeated:
                (dest / name).write_bytes(b"OLD")
        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            results = reader.extract_all(
                dest, overwrite=overwrite, on_problem="continue"
            ).results
        outcomes[streaming] = (
            [
                (r.member.name, r.status, r.path and r.path.relative_to(dest))
                for r in results
            ],
            _tree(dest),
        )
    assert outcomes[True] == outcomes[False]


def test_streaming_duplicate_name_supersedes_the_written_copy(tmp_path: Path) -> None:
    """The default ERROR policy used to refuse the later copy of a streamed TAR member."""
    archive = _tar_bytes([("file", "a.txt", b"first"), ("file", "a.txt", b"last")])
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(dest, on_problem="continue").results
    assert [(r.status, r.path) for r in results] == [
        (ExtractionStatus.SUPERSEDED, None),
        (ExtractionStatus.EXTRACTED, dest / "a.txt"),
    ]
    assert (dest / "a.txt").read_bytes() == b"last"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_file_a_directory_landed_over_is_not_taken_back_as_the_file(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """``file c``, ``dir c``, ``file c`` under REPLACE: the directory replaces the first
    file, and the last file replaces the directory, under every policy. The take-back
    of the first ``c`` parked the entry at ``c``, by then the directory, as that file
    under TRUSTED, and the last ``c`` failed over it ("Is a directory")."""
    archive = _tar_bytes(
        [("file", "c", b"first"), ("dir", "c", None), ("file", "c", b"last")]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "c").read_bytes() == b"last"


_NFD_E, _NFC_E = (unicodedata.normalize(form, "\u00e9") for form in ("NFD", "NFC"))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(_NFD_E, _NFC_E, id="nfd-nfc"),
        pytest.param("q", "q\u200b", id="zero-width-space"),
        pytest.param("q", "q\u00ad", id="soft-hyphen"),
    ],
)
@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
def test_a_link_landing_under_another_form_keeps_its_file(
    tmp_path: Path, policy: ExtractionPolicy, first: str, second: str
) -> None:
    """On a filesystem that joins the two names into one entry (Linux casefold and
    APFS join NFC and NFD; Linux casefold also drops a zero-width space or a soft
    hyphen): ``first``, ``second``, then a hard link ``second`` to ``src``, under
    REPLACE. The link lands on ``first``'s entry and the parked copy is that entry:
    the cleanup told them apart by a fold narrower than the filesystem's and removed
    the member's file."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / first).write_bytes(b"")
    joined = (dest / second).exists()
    (dest / first).unlink()
    if not joined:
        pytest.skip("needs a filesystem that joins the two names")
    archive = _tar_bytes(
        [
            ("file", "src", b"data"),
            ("file", first, b"1"),
            ("file", second, b"2"),
            ("hard", second, "src"),
        ]
    )
    for streaming in (False, True):
        out = dest / str(streaming)
        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            results = reader.extract_all(
                out,
                overwrite=OverwritePolicy.REPLACE,
                policy=policy,
                on_problem="continue",
            ).results
        last = results[-1]
        assert last.status is ExtractionStatus.EXTRACTED, streaming
        assert last.path is not None and last.path.read_bytes() == b"data", streaming


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize(
    "specs",
    [
        pytest.param([("file", "a", b"1"), ("sym", "A", "a")], id="owner"),
        # ``B`` replaces ``b``'s file, so ``b`` is OVERWRITTEN; the symlink takes ``B``
        # back and is refused, and the taken-back copy is removed.
        pytest.param(
            [("file", "b", b"1"), ("file", "B", b"2"), ("sym", "B", "b")],
            id="file-replaced",
        ),
        # A directory this run wrote, removed by the variant as it was empty.
        pytest.param([("dir", "a", None), ("sym", "A", "a")], id="directory"),
        pytest.param(
            [("dir", "a/x", None), ("file", "a", b"1"), ("sym", "A/X", "x")],
            id="inner-directory",
        ),
        # A directory that replaced a case variant's file, whose result is then
        # OVERWRITTEN.
        pytest.param(
            [("file", "ab", b"1"), ("dir", "AB", None), ("sym", "Ab", "ab")],
            id="directory-over-file",
        ),
        pytest.param(
            [
                ("file", "ab", b"1"),
                ("file", "AB", b"2"),
                ("dir", "ab", None),
                ("sym", "Ab", "ab"),
            ],
            id="directory-over-replaced",
        ),
        pytest.param(
            [("file", "a", b"1"), ("file", "A", b"2"), ("dir", "a", None)]
            + [("sym", "A", "a")],
            id="directory-over-own-name",
        ),
        # Each copy of ``B`` replaces the one before it in the same entry.
        pytest.param(
            [("file", "b", b"1")]
            + [("file", "B", bytes([n])) for n in range(3)]
            + [("sym", "B", "b")],
            id="replaced-again",
        ),
    ],
)
def test_a_refused_link_that_cleared_a_case_variant_reports_it_overwritten(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool, specs: list[tuple]
) -> None:
    """On a case-insensitive filesystem: ``a``, then ``sym A -> a`` under REPLACE.
    Landed, the link would name itself, so it is refused as a loop. A file or symlink
    there is checked against before it is removed, and stays
    (``test_a_link_refused_over_a_case_variant_keeps_its_file``). An empty directory
    is removed first, and a copy the link takes back is removed after it, so whatever
    of an earlier member's that went with them must not stay EXTRACTED."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")
    archive = _tar_bytes(specs)
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            on_problem="continue",
        ).results
    assert results[-1].status is ExtractionStatus.BLOCKED
    for result in results:
        if result.status is ExtractionStatus.EXTRACTED:
            assert result.path is not None and os.path.lexists(result.path), result


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize(
    "target", ["a", "./a", "a/x", "a/../b", "a/..", "a/../a/../b", "./a/../c"]
)
def test_a_link_refused_as_a_loop_leaves_the_file_it_would_replace(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool, target: str
) -> None:
    """The caller's file ``a``, then ``sym a -> a`` under REPLACE. Landed, the link
    would name itself, so it is refused as a loop. The check comes before the file
    is removed, so the caller's file is still there. A walk that passes through
    ``a`` and steps back out with ``..`` reaches the link all the same."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a").write_bytes(b"caller")
    archive = _tar_bytes([("sym", "a", target)])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [ExtractionStatus.BLOCKED]
    assert not (dest / "a").is_symlink()
    assert (dest / "a").read_bytes() == b"caller"
    assert sorted(os.listdir(dest)) == ["a"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows resolves links itself, so only the check after landing sees this",
)
@pytest.mark.parametrize("streaming", [False, True])
def test_a_link_refused_through_the_symlink_it_replaces_keeps_that_symlink(
    tmp_path: Path, streaming: bool
) -> None:
    """The caller's ``d/`` and symlink ``a -> d``, then ``sym a -> a/x`` under
    REPLACE. Through the old symlink the target resolves to ``d/x``, but landed, the
    walk would follow the new link into itself: refused before the old symlink is
    replaced."""
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "a")
    archive = _tar_bytes([("sym", "a", "a/x")])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, overwrite=OverwritePolicy.REPLACE, on_problem="continue"
        ).results
    assert [r.status for r in results] == [ExtractionStatus.BLOCKED]
    assert os.readlink(dest / "a") == "d"
    assert sorted(os.listdir(dest)) == ["a", "d"]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_symlink_the_platform_refuses_leaves_the_file_it_would_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    """The caller's file ``a``, then ``sym a -> b`` under REPLACE, where the process
    may not create a symlink (Windows without Developer Mode). The link is made
    before anything is removed, so its failure leaves the file."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a").write_bytes(b"caller")

    def no_symlinks(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EPERM, "A required privilege is not held")

    monkeypatch.setattr(os, "symlink", no_symlinks)
    archive = _tar_bytes([("sym", "a", "b")])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [ExtractionStatus.FAILED]
    assert (dest / "a").read_bytes() == b"caller"
    assert sorted(os.listdir(dest)) == ["a"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_link_refused_over_a_case_variant_keeps_its_file(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """On a case-insensitive filesystem: ``a``, then ``sym A -> a`` under REPLACE.
    ``A`` names ``a``'s entry, so landed, the link would name itself: it is refused
    as a loop before ``a``'s file is removed, and ``a`` stays EXTRACTED."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")
    archive = _tar_bytes([("file", "a", b"1"), ("sym", "A", "a")])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.BLOCKED,
    ]
    assert results[0].path is not None
    assert results[0].path.read_bytes() == b"1"
    assert len(os.listdir(dest)) == 1


@pytest.mark.parametrize("streaming", [False, True])
def test_a_case_variant_copy_taken_back_leaves_the_earlier_member_overwritten(
    tmp_path: Path, streaming: bool
) -> None:
    """On a case-insensitive filesystem under REPLACE + TRUSTED: ``b``, ``B``, ``B``.
    The first ``B`` replaced ``b``'s file, and the second takes that copy back and
    lands in its place, so ``b`` has nothing on disk."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where b and B are one entry")
    archive = _tar_bytes(
        [("file", "b", b"1"), ("file", "B", b"2"), ("file", "B", b"3")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert results[2].path is not None and results[2].path.read_bytes() == b"3"


def test_taking_back_copies_of_a_shared_entry_costs_linear_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a case-insensitive filesystem under REPLACE + TRUSTED, streamed: T case
    spellings of one name share its entry, and K more copies of the last spelling
    each take the one before back. Settling the earlier spellings once per take-back
    must not look each of them up again: the lookups grow linearly with T + K."""
    probe = tmp_path / "probe"
    probe.mkdir()
    if case_sensitive(probe):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")

    def lookups(count: int) -> int:
        spellings = [
            "".join(c.upper() if n >> i & 1 else c for i, c in enumerate("abcdefgh"))
            for n in range(count)
        ]
        specs = [("file", name, b"x") for name in spellings]
        specs += [("file", spellings[-1], b"y")] * count
        dest = tmp_path / f"out{count}"
        dest.mkdir()
        calls = 0
        real_lstat = os.lstat

        def counting_lstat(*args: object, **kwargs: object) -> os.stat_result:
            nonlocal calls
            calls += 1
            return real_lstat(*args, **kwargs)  # type: ignore[arg-type]

        archive = _tar_bytes(specs)
        with open_archive(io.BytesIO(archive), streaming=True) as reader:
            monkeypatch.setattr(os, "lstat", counting_lstat)
            try:
                reader.extract_all(
                    dest,
                    overwrite=OverwritePolicy.REPLACE,
                    policy=ExtractionPolicy.TRUSTED,
                    on_problem="continue",
                )
            finally:
                monkeypatch.setattr(os, "lstat", real_lstat)
        return calls

    small, large = lookups(40), lookups(160)
    # Linear: about 4x for 4x the members; quadratic would be about 16x.
    assert large < 8 * small, (small, large)


@pytest.mark.parametrize("streaming", [False, True])
def test_a_file_whose_directory_is_taken_back_reports_it_overwritten(
    tmp_path: Path, streaming: bool
) -> None:
    """Under REPLACE + TRUSTED: ``a``, ``a/``, ``a/`` with the last one filtered out.
    The first ``a/`` lands over ``a``, which stays EXTRACTED while the directory
    holds its entry. The second ``a/`` takes the first one back, which removes it,
    and then writes nothing: ``a`` has nothing on disk."""
    archive = _tar_bytes([("file", "a", b"1"), ("dir", "a", None), ("dir", "a", None)])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            tmp_path / "out",
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            on_problem="continue",
            filter=lambda m: None if m.member_id == 2 else m,
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.SUPERSEDED,
    ]


def test_removing_directories_costs_linear_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under REPLACE + TRUSTED: n directories whose names differ only by where a soft
    hyphen sits, then a file of each name, which removes its empty directory. The
    names are separate directories on every filesystem, so each removal looks at its
    own directory only: the lookups grow linearly with n."""

    def lookups(count: int) -> int:
        names = [
            "".join(
                c + ("\u00ad" if n >> i & 1 else "") for i, c in enumerate("abcdefgh")
            )
            for n in range(count)
        ]
        specs: list[tuple] = [("dir", name, None) for name in names]
        specs += [("file", name, b"x") for name in names]
        dest = tmp_path / f"out{count}"
        calls = 0
        real_lstat = os.lstat

        def counting_lstat(*args: object, **kwargs: object) -> os.stat_result:
            nonlocal calls
            calls += 1
            return real_lstat(*args, **kwargs)  # type: ignore[arg-type]

        archive = _tar_bytes(specs)
        with open_archive(io.BytesIO(archive), streaming=True) as reader:
            monkeypatch.setattr(os, "lstat", counting_lstat)
            try:
                reader.extract_all(
                    dest,
                    overwrite=OverwritePolicy.REPLACE,
                    policy=ExtractionPolicy.TRUSTED,
                    on_problem="continue",
                )
            finally:
                monkeypatch.setattr(os, "lstat", real_lstat)
        return calls

    small, large = lookups(40), lookups(160)
    # Linear: about 4x for 4x the members; quadratic would be about 16x.
    assert large < 8 * small, (small, large)


@pytest.mark.parametrize("streaming", [False, True])
def test_a_same_key_file_replaced_under_trusted_is_settled_with_its_entry(
    tmp_path: Path, streaming: bool
) -> None:
    """Under REPLACE + TRUSTED, on any filesystem: ``/a`` is re-rooted to ``a``, the
    member ``a`` lands over it under the same key, and ``sym a -> a`` clears the
    entry and is refused as a loop. ``/a`` has nothing on disk, so it must be
    OVERWRITTEN, by the ``a`` that replaced it."""
    archive = _tar_bytes([("file", "/a", b"1"), ("file", "a", b"2"), ("sym", "a", "a")])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            tmp_path / "out",
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            on_problem="continue",
        ).results
    assert results[-1].status is ExtractionStatus.BLOCKED
    for result in results:
        if result.status is ExtractionStatus.EXTRACTED:
            assert result.path is not None and os.path.lexists(result.path), result


@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_a_later_copy_landing_under_another_spelling_keeps_its_file(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    """On a case-insensitive filesystem: ``a``, ``A``, ``hard a -> a``, ``A`` under
    REPLACE, streamed. ``A`` lands on ``a``'s entry; the link fails (its source's bytes
    streamed past) and leaves ``A`` there. The last ``A`` takes that copy back and
    lands on the same entry under its own spelling. The parked copy's cleanup told
    the two apart by spelling and removed the entry, so the last ``A`` was reported
    EXTRACTED with no file."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")
    archive = _tar_bytes(
        [
            ("file", "a", b"1"),
            ("file", "A", b"2"),
            ("hard", "a", "a"),
            ("file", "A", b"4"),
        ]
    )
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            on_problem="continue",
        ).results
    last = results[-1]
    assert last.status is ExtractionStatus.EXTRACTED
    assert last.path is not None
    assert last.path.read_bytes() == b"4"
    assert [p.read_bytes() for p in dest.iterdir()] == [b"4"]


def test_a_superseded_link_elsewhere_to_the_landed_file_is_removed(
    tmp_path: Path,
) -> None:
    """Two copies of ``a``, both hard links to ``src``, which a filter sends to ``x``
    and ``y``: streamed, the later one takes the first back and lands at ``y``. The
    parked ``x`` shares ``y``'s file but is a separate link, so it is removed as
    random access never writes it; only another spelling of ``y`` in its folder is
    ``y``'s own entry."""
    archive = _tar_bytes(
        [("file", "src", b"data"), ("hard", "a", "src"), ("hard", "a", "src")]
    )
    dest = tmp_path / "out"
    seen: list[str] = []

    def spread(member: ArchiveMember) -> ArchiveMember:
        if member.name != "a":
            return member
        seen.append(member.name)
        return member.replace(name="x" if len(seen) == 1 else "y")

    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(
            dest,
            filter=spread,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert sorted(p.name for p in dest.iterdir()) == ["src", "y"]
    assert (dest / "y").read_bytes() == b"data"


@pytest.mark.parametrize("streaming", [False, True])
def test_a_link_landing_through_a_folder_alias_keeps_its_file(
    tmp_path: Path, streaming: bool
) -> None:
    """Two hard links named ``a`` (to ``src1``, then ``src2``) that a filter sends to
    ``alias/f`` and ``real/f``, where ``alias`` is the caller's own symlink to ``real``
    in the destination: the second lands on the first's entry through another folder
    spelling. Its file stays, with ``src2``'s bytes."""
    if not hasattr(os, "symlink"):
        pytest.skip("no symlinks")
    archive = _tar_bytes(
        [
            ("file", "src1", b"one"),
            ("file", "src2", b"two"),
            ("hard", "a", "src1"),
            ("hard", "a", "src2"),
        ]
    )
    dest = tmp_path / "out"
    (dest / "real").mkdir(parents=True)
    try:
        os.symlink("real", dest / "alias", target_is_directory=True)
    except OSError:
        pytest.skip("cannot make a symlink here")
    seen: list[str] = []

    def spread(member: ArchiveMember) -> ArchiveMember:
        if member.name != "a":
            return member
        seen.append(member.name)
        return member.replace(name="alias/f" if len(seen) == 1 else "real/f")

    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            filter=spread,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        ).results
    assert results[-1].status is ExtractionStatus.EXTRACTED
    assert (dest / "real" / "f").read_bytes() == b"two"


# --- one spelling for each entry a case-insensitive filesystem keeps ---------------


def _joining_dest(tmp_path: Path) -> Path:
    """An empty destination where ``a`` and ``A`` are one entry, or a skip."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where a and A are one entry")
    return dest


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_members_in_two_spellings_of_a_folder_report_the_first(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    dest = _joining_dest(tmp_path)
    archive = _tar_bytes(
        [("dir", "Docs", None), ("file", "docs/a", b"1"), ("file", "DOCS/b", b"2")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(dest, policy=policy).results
    assert [str(r.path) for r in results] == [
        str(dest / "Docs"),
        str(dest / "Docs" / "a"),
        str(dest / "Docs" / "b"),
    ]
    # Another spelling of the folder is not a rename.
    assert [str(r.requested_path) for r in results] == [str(r.path) for r in results]
    assert os.listdir(dest) == ["Docs"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_renamed_case_variant_is_numbered_under_its_own_spelling(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    dest = _joining_dest(tmp_path)
    archive = _tar_bytes(
        [
            ("file", "README", b"1"),
            ("file", "readme", b"2"),
            ("file", "Readme (1)", b"3"),
        ]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=policy, overwrite=OverwritePolicy.RENAME
        ).results
    assert [r.path.name for r in results if r.path is not None] == [
        "README",
        "readme (1)",
        "Readme (1) (1)",
    ]
    assert str(results[1].requested_path) == str(dest / "readme")
    assert sorted(p.read_bytes() for p in dest.iterdir()) == [b"1", b"2", b"3"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_renamed_folder_is_followed_from_any_spelling_of_its_name(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """The caller has a file ``A``, so ``a/`` is written as ``a (1)/``."""
    dest = _joining_dest(tmp_path)
    (dest / "A").write_bytes(b"caller")
    archive = _tar_bytes(
        [("dir", "a", None), ("file", "a/x", b"1"), ("file", "A/y", b"2")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=policy, overwrite=OverwritePolicy.RENAME
        ).results
    assert [str(r.path) for r in results] == [
        str(dest / "a (1)"),
        str(dest / "a (1)" / "x"),
        str(dest / "a (1)" / "y"),
    ]
    assert (dest / "A").read_bytes() == b"caller"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_case_variant_in_a_renamed_folder_is_numbered_under_its_own_spelling(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """The caller has a file ``Docs``, so ``Docs/`` is written as ``Docs (1)/``."""
    dest = _joining_dest(tmp_path)
    (dest / "Docs").write_bytes(b"caller")
    archive = _tar_bytes(
        [("dir", "Docs", None)]
        + [("file", "Docs/README", b"1"), ("file", "Docs/readme", b"2")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        reader.extract_all(dest, policy=policy, overwrite=OverwritePolicy.RENAME)
    assert sorted(os.listdir(dest / "Docs (1)")) == ["README", "readme (1)"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_folder_in_a_renamed_parent_keeps_its_first_spelling(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """The caller has a file ``A``, so the parent of ``a/X/`` is written as ``a (1)/``,
    with no member for the parent itself."""
    dest = _joining_dest(tmp_path)
    (dest / "A").write_bytes(b"caller")
    archive = _tar_bytes([("dir", "a/X", None), ("dir", "A/x/f", None)])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=policy, overwrite=OverwritePolicy.RENAME
        ).results
    assert os.listdir(dest / "a (1)") == ["X"]
    assert results[1].path is not None
    assert results[1].path.relative_to(dest).as_posix() == "a (1)/X/f"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_folder_made_again_after_its_removal_has_the_spelling_that_makes_it(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """``A/`` and ``a/x`` are taken back as the filter refuses their later copies, and
    the folder goes with them. ``a/y`` then makes it again, as ``a``."""
    dest = _joining_dest(tmp_path)
    archive = _tar_bytes(
        [("dir", "A", None), ("file", "a/x", b"1")]
        + [("file", "a/x", b"2"), ("dir", "A", None), ("file", "a/y", b"3")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=policy, filter=lambda m: None if m.member_id in (2, 3) else m
        ).results
    assert results[-1].path == dest / "a" / "y"
    assert os.listdir(dest) == ["a"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("streaming", [False, True])
def test_a_folder_is_not_written_through_a_link_under_another_spelling(
    tmp_path: Path, streaming: bool
) -> None:
    """The caller has a file ``A`` and a folder ``B/``. Under RENAME the link ``A`` is
    written as ``A (1)``, and what is in ``a/`` goes to ``a (1)/``, the same entry: the
    archive's own link, which nothing is written through."""
    dest = _joining_dest(tmp_path)
    (dest / "A").write_bytes(b"caller")
    (dest / "B").mkdir()
    archive = _tar_bytes(
        [
            ("sym", "A", "b"),
            ("sym", "a/x", "."),
            ("dir", "a/x/y", None),
            ("sym", "a/x", "B/x"),
        ]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, overwrite=OverwritePolicy.RENAME, on_problem="continue"
        ).results
    by_name = {r.member.name.rstrip("/"): r for r in results}
    assert by_name["a/x/y"].status is ExtractionStatus.BLOCKED
    for result in results:
        if result.status is ExtractionStatus.EXTRACTED:
            assert result.path is not None and os.path.lexists(result.path), result


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_folder_two_members_report_is_not_taken_back_for_one(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool
) -> None:
    """``a/``, ``A/``, then ``a/`` again, which the filter refuses. A one-pass read
    takes the first ``a/`` back when it meets the last; ``A/`` still reports the
    folder, as in random access, which never writes the first one."""
    dest = _joining_dest(tmp_path)
    archive = _tar_bytes([("dir", "a", None), ("dir", "A", None), ("dir", "a", None)])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            policy=policy,
            filter=lambda m: None if m.member_id == 2 else m,
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert results[1].path is not None and results[1].path.is_dir()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize(
    "names", [["a/", "A/", "a/"], ["A/", "a/", "a/"]], ids=["kept-last", "kept-first"]
)
def test_a_folder_taken_back_for_one_member_gets_the_metadata_of_the_other(
    tmp_path: Path, policy: ExtractionPolicy, streaming: bool, names: list[str]
) -> None:
    """Two members report one folder and the filter refuses the last copy of ``a/``, so
    the folder has the times that ``A/`` stores, whichever of them wrote it last."""
    dest = _joining_dest(tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 1_200_000_000 if name == "A/" else 1_000_000_000
            tar.addfile(info)
    with open_archive(io.BytesIO(buf.getvalue()), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=policy, filter=lambda m: None if m.member_id == 2 else m
        ).results
    kept = [r for r in results if r.status is ExtractionStatus.EXTRACTED]
    assert [r.member.name for r in kept] == ["A/"]
    assert (dest / "a").stat().st_mtime == 1_200_000_000


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
@pytest.mark.parametrize(
    ("names", "refused", "kept"),
    [
        (["s/a/", "a/", "a/"], {2}, "s/a/"),
        (["a/", "s/a/", "a/"], {2}, "s/a/"),
        (["s/a/", "a/", "s/a/", "a/"], {2, 3}, None),
    ],
)
def test_a_folder_reported_through_the_callers_link_is_taken_back_for_each_member(
    tmp_path: Path,
    policy: ExtractionPolicy,
    streaming: bool,
    names: list[str],
    refused: set[int],
    kept: str | None,
) -> None:
    """The caller's ``s -> .`` makes ``s/a/`` and ``a/`` one folder. A member taken back
    leaves it to the other one, with that one's times, whichever of them made it; with
    none left the folder goes."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "s").symlink_to(".", target_is_directory=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in names:
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 1_200_000_000 if name == kept else 1_000_000_000
            tar.addfile(info)
    with open_archive(io.BytesIO(buf.getvalue()), streaming=streaming) as reader:
        results = reader.extract_all(
            dest,
            policy=policy,
            filter=lambda m: None if m.member_id in refused else m,
        ).results
    extracted = [
        r.member.name for r in results if r.status is ExtractionStatus.EXTRACTED
    ]
    if kept is None:
        assert extracted == []
        assert not (dest / "a").exists()
    else:
        assert extracted == [kept]
        assert (dest / "a").stat().st_mtime == 1_200_000_000


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_folder_taken_back_from_every_member_leaves_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's record of what it has on disk follows the folder: to the member that
    still reports it, and away with the folder, whichever member made it."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "s").symlink_to(".", target_is_directory=True)
    archive = _tar_bytes([("dir", n, None) for n in ("s/a", "a", "s/a", "a")])
    records: list[set[str]] = []
    take_back = ExtractionCoordinator._take_back_directory

    def recording(self: ExtractionCoordinator, index: int, path: Path) -> None:
        take_back(self, index, path)
        written = self._state.written_paths
        records.append({p.relative_to(self._state.dest).as_posix() for p in written})

    monkeypatch.setattr(ExtractionCoordinator, "_take_back_directory", recording)
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        reader.extract_all(dest, filter=lambda m: None if m.member_id >= 2 else m)
    assert records == [{"a"}, set()]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("streaming", [False, True])
def test_a_folder_reached_by_the_callers_link_is_the_one_the_archive_names(
    tmp_path: Path, streaming: bool
) -> None:
    """The caller's ``s`` leads to ``B/``, which the archive spells ``b/``. The folder
    ``x`` made there is replaced by a file, so its result no longer says EXTRACTED."""
    dest = _joining_dest(tmp_path)
    (dest / "B").mkdir()
    os.symlink("B", dest / "s", target_is_directory=True)
    archive = _tar_bytes([("dir", "b/x", None), ("file", "s/X", b"1")])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            dest, policy=ExtractionPolicy.TRUSTED, overwrite=OverwritePolicy.REPLACE
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "B" / "x").read_bytes() == b"1"


def test_accents_composed_and_decomposed_are_one_file_beside_a_capital(
    tmp_path: Path,
) -> None:
    """TRUSTED and REPLACE, on whatever disk this is: each file on disk has one result
    that says EXTRACTED, with its content. A Mac volume that tells case apart keeps
    the capital apart, and makes the two others one."""
    acute = "\N{LATIN CAPITAL LETTER E WITH ACUTE}"
    small = "\N{LATIN SMALL LETTER E WITH ACUTE}"
    names = [acute, small, unicodedata.normalize("NFD", small)]
    dest = tmp_path / "out"
    results = open_and_extract(
        io.BytesIO(_tar_bytes([("file", n, n.encode()) for n in names])),
        dest,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.REPLACE,
    ).results
    written = [r for r in results if r.status is ExtractionStatus.EXTRACTED]
    assert len(written) == len(list(dest.iterdir()))
    for result in written:
        assert result.path is not None
        assert result.path.read_bytes() == result.member.name.encode()


def test_the_join_probe_tells_a_case_sensitive_folder_and_leaves_nothing(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    joined = not case_sensitive(folder)
    assert spellings.folder_joins(folder, "b", "B") is joined
    assert spellings.folder_joins(folder, "b", "b") is True
    assert list(folder.iterdir()) == []


def _folder_this_deep(root: Path, length: int) -> Path:
    """A folder under ``root`` whose absolute path is ``length`` bytes long."""
    here = root.resolve()
    while len(os.fsencode(str(here))) < length:
        left = length - len(os.fsencode(str(here))) - 1
        # Never leave a remainder of 0, which a next step would overshoot by one.
        here = here / ("d" * (left if left <= 200 else min(200, left - 2)))
        here.mkdir()
    assert len(os.fsencode(str(here))) == length, here
    return here


@pytest.mark.skipif(os.name == "nt", reason="needs a POSIX PATH_MAX")
@pytest.mark.parametrize(
    ("name", "other"),
    [
        pytest.param("b", "B", id="case"),
        pytest.param(
            "q" * 50 + unicodedata.normalize("NFC", "\u00e9"),
            "q" * 50 + unicodedata.normalize("NFD", "\u00e9"),
            id="nfc-nfd",
        ),
        pytest.param("q" * 50, "q" * 50 + "\u200b", id="zero-width-space"),
    ],
)
def test_the_join_probe_answers_for_the_disk_in_a_deep_folder(
    tmp_path: Path, name: str, other: str
) -> None:
    """Near PATH_MAX the probe's own folder made ``probe/other`` too long to look up
    (``other`` is longer in bytes than ``name``): the lookup error read as "kept
    apart" on a disk that joins them, and the cleanup removed the member's file; on
    a disk that keeps them apart, a probe too long to make said "joined"."""
    shallow = tmp_path / "shallow"
    shallow.mkdir()
    (shallow / name).write_bytes(b"")
    joined = os.path.lexists(shallow / other)
    path_max = os.pathconf(tmp_path, "PC_PATH_MAX")
    # The probe folder (``/.archivey-tmp-`` and 32 hex digits) and ``/other`` pass
    # PATH_MAX by one byte.
    length = (
        path_max - len("/" + spellings.TMP_PREFIX) - 32 - 1 - len(os.fsencode(other))
    )
    (tmp_path / "deep").mkdir()
    folder = _folder_this_deep(tmp_path / "deep", length)
    assert spellings.folder_joins(folder, name, other) is joined
    assert list(folder.iterdir()) == []


def test_a_probe_whose_close_fails_answers_joined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error the probe did not expect (a deferred ``close`` error on a network or
    FUSE disk) must not leave ``is_entry_at``: its caller runs in a ``finally``, where
    it would replace the member's own result. The unanswered probe keeps the file."""
    folder = tmp_path / "f"
    folder.mkdir()
    (folder / "b").write_bytes(b"")
    try:
        os.link(folder / "b", folder / "B")
    except FileExistsError:  # One entry on a case-insensitive disk: link it elsewhere.
        os.link(folder / "b", tmp_path / "x")
    real_close = os.close
    failed: list[int] = []

    def close_then_fail(fd: int) -> None:
        real_close(fd)
        if not failed:
            failed.append(fd)
            raise OSError(errno.EIO, "deferred write error")

    monkeypatch.setattr(spellings.os, "close", close_then_fail)
    assert spellings.is_entry_at(folder / "b", folder / "B") is True
    monkeypatch.undo()
    assert failed


def test_the_join_probe_says_joined_when_it_cannot_make_its_scratch(
    tmp_path: Path,
) -> None:
    """The safe answer: a superseded file kept, never the member's own removed. A
    file where the folder should be fails the probe's ``mkdir`` even as root."""
    not_a_folder = tmp_path / "f"
    not_a_folder.write_bytes(b"")
    assert spellings.folder_joins(not_a_folder, "b", "B") is True


def test_a_probe_folder_left_behind_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A probe folder the filesystem will not remove (an antivirus holding the file
    inside on Windows) stays in the destination, so it is named in a warning."""

    def refuse(path: object, **_: object) -> None:
        raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))

    folder = tmp_path / "f"
    folder.mkdir()
    monkeypatch.setattr(spellings.os, "rmdir", refuse)
    with caplog.at_level(logging.WARNING):
        spellings.folder_joins(folder, "b", "B")
    monkeypatch.undo()
    assert any(
        "Could not remove probe folder" in r.getMessage() for r in caplog.records
    )


def test_the_path_probe_logs_its_folder_without_the_extended_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The probe by full paths (Windows) names a folder it could not remove as the
    caller would write it, not with the ``\\\\?\\`` prefix ``long_path`` adds."""

    def refuse(path: object, **_: object) -> None:
        raise OSError(errno.ENOTEMPTY, "Directory not empty", "\\\\?\\" + str(path))

    folder = tmp_path / "f"
    folder.mkdir()
    monkeypatch.setattr(spellings.os, "rmdir", refuse)
    with caplog.at_level(logging.WARNING):
        spellings._folder_joins_by_path(folder, "b", "B")
    monkeypatch.undo()
    messages = [r.getMessage() for r in caplog.records]
    assert any("Could not remove probe folder" in m for m in messages), messages
    assert not any("\\\\?\\" in m for m in messages), messages


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that bind (not root)",
)
def test_the_join_probe_says_joined_in_a_folder_it_cannot_write(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "f"
    folder.mkdir()
    folder.chmod(0o500)
    try:
        assert spellings.folder_joins(folder, "b", "B") is True
    finally:
        folder.chmod(0o700)


def test_streaming_duplicate_name_removes_the_copy_a_filter_drops(
    tmp_path: Path,
) -> None:
    """The earlier copy is superseded by the later one's presence, not by its write."""
    archive = _tar_bytes([("file", "a.txt", b"first"), ("file", "a.txt", b"last")])
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        seen: list[str] = []

        def drop_second(member: ArchiveMember) -> ArchiveMember | None:
            seen.append(member.name)  # noqa: B023 - called within this iteration
            return member if len(seen) == 1 else None  # noqa: B023 - called within this iteration

        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            results = reader.extract_all(
                dest, filter=drop_second, on_problem="continue"
            ).results
        assert [r.status for r in results] == [ExtractionStatus.SUPERSEDED]
        assert not (dest / "a.txt").exists()


def test_streaming_duplicate_name_removes_the_copy_when_the_later_one_fails(
    tmp_path: Path,
) -> None:
    archive = _tar_bytes([("file", "a.txt", b"first"), ("file", "a.txt", b"last")])
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        seen: list[str] = []

        def fail_second(member: ArchiveMember) -> ArchiveMember | None:
            seen.append(member.name)  # noqa: B023 - called within this iteration
            if len(seen) == 2:  # noqa: B023 - called within this iteration
                # A one-pass extraction keeps the earlier copy until the later one's
                # outcome is known, so a later copy that lands replaces it atomically.
                # TAR extracts in one pass in both modes: random access enforces the
                # listing limits as members arrive rather than listing first.
                assert (dest / "a.txt").exists()  # noqa: B023 - called within this iteration
                raise ExtractionError("refused", member_name=member.name)
            return member

        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            results = reader.extract_all(
                dest, filter=fail_second, on_problem="continue"
            ).results
        assert [r.status for r in results] == [
            ExtractionStatus.SUPERSEDED,
            ExtractionStatus.FAILED,
        ]
        assert not (dest / "a.txt").exists()


@pytest.mark.parametrize(
    "limits",
    [
        ExtractionLimits(max_extracted_bytes=100_000),
        ExtractionLimits(max_entries=2),
    ],
    ids=["bytes", "entries"],
)
def test_streaming_duplicate_name_is_not_counted_against_the_limits(
    tmp_path: Path, limits: ExtractionLimits
) -> None:
    """A copy taken back stops counting, as random access never counted it."""
    payload = bytes(range(256)) * 160  # 40 960 bytes, three copies exceed the cap
    archive = _tar_bytes([("file", "a.txt", payload)] * 3)
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            results = reader.extract_all(
                dest, limits=limits, on_problem="continue"
            ).results
        assert [r.status for r in results] == [
            ExtractionStatus.SUPERSEDED,
            ExtractionStatus.SUPERSEDED,
            ExtractionStatus.EXTRACTED,
        ]
        assert (dest / "a.txt").read_bytes() == payload


def test_streaming_duplicate_name_holds_a_copy_it_could_not_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused removal leaves the run's own entry, which the next copy replaces."""
    archive = _tar_bytes(
        [
            ("file", "a.txt", b"one"),
            ("file", "a.txt", b"two"),
            ("file", "a.txt", b"three"),
        ]
    )
    dest = tmp_path / "out"
    real_unlink = os.unlink

    def refusing_unlink(path: object, *args: object, **kwargs: object) -> None:
        if Path(str(path)) == dest / "a.txt":
            raise PermissionError(errno.EACCES, "refused", str(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    seen: list[str] = []

    def drop_second(member: ArchiveMember) -> ArchiveMember | None:
        seen.append(member.name)
        return None if len(seen) == 2 else member

    monkeypatch.setattr(os, "unlink", refusing_unlink)
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(
            dest, filter=drop_second, on_problem="continue"
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert (dest / "a.txt").read_bytes() == b"three"


def test_streaming_duplicate_name_holds_an_unremoved_copy_across_take_backs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held copy survives a member that takes back another copy of the name."""
    archive = _tar_bytes([("file", "a.txt", b"%d" % n) for n in range(1, 5)])
    renames = {2: "b.txt", 3: "c.txt"}
    dest = tmp_path / "out"
    real_unlink = os.unlink

    def refusing_unlink(path: object, *args: object, **kwargs: object) -> None:
        if Path(str(path)) == dest / "a.txt":
            raise PermissionError(errno.EACCES, "refused", str(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    seen: list[str] = []

    def rename_middle(member: ArchiveMember) -> ArchiveMember | None:
        seen.append(member.name)
        new_name = renames.get(len(seen))
        return member.replace(name=new_name) if new_name else member

    monkeypatch.setattr(os, "unlink", refusing_unlink)
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(
            dest, filter=rename_middle, on_problem="continue"
        ).results
    assert [r.status for r in results] == [ExtractionStatus.SUPERSEDED] * 3 + [
        ExtractionStatus.EXTRACTED
    ]
    tree = _tree(dest)
    tree.pop(("hardlinks",), None)
    assert tree == {"a.txt": b"4"}


def test_streaming_duplicate_name_unremoved_copy_still_collides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy the filesystem would not remove keeps its collision claim."""
    archive = _tar_bytes(
        [
            ("file", "a.txt", b"one"),
            ("file", "a.txt", b"two"),
            ("file", "A.TXT", b"upper"),
        ]
    )
    dest = tmp_path / "out"
    real_unlink = os.unlink

    def refusing_unlink(path: object, *args: object, **kwargs: object) -> None:
        if Path(str(path)) == dest / "a.txt":
            raise PermissionError(errno.EACCES, "refused", str(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    seen: list[str] = []

    def drop_second(member: ArchiveMember) -> ArchiveMember | None:
        seen.append(member.name)
        return None if len(seen) == 2 else member

    monkeypatch.setattr(os, "unlink", refusing_unlink)
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        results = reader.extract_all(
            dest,
            filter=drop_second,
            policy=ExtractionPolicy.STANDARD,
            on_problem="continue",
        ).results
    assert [(r.status, r.collided_with) for r in results] == [
        (ExtractionStatus.SUPERSEDED, None),
        (ExtractionStatus.FAILED, dest / "a.txt"),
    ]


def test_streaming_duplicate_name_renames_onto_an_unremoved_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parking a held copy frees its derived name for RENAME's next scan."""
    archive = _tar_bytes(
        [
            ("file", "A.txt", b"upper"),
            ("file", "a.txt", b"one"),
            ("file", "a.txt", b"two"),
            ("file", "A.TXT", b"caps"),
            ("file", "a.txt", b"three"),
        ]
    )
    dest = tmp_path / "out"
    real_unlink = os.unlink

    def refusing_unlink(path: object, *args: object, **kwargs: object) -> None:
        if Path(str(path)) == dest / "a (1).txt":
            raise PermissionError(errno.EACCES, "refused", str(path))
        real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

    seen: list[str] = []

    def drop_second_copy(member: ArchiveMember) -> ArchiveMember | None:
        seen.append(member.name)
        return None if len(seen) == 3 else member

    monkeypatch.setattr(os, "unlink", refusing_unlink)
    with open_archive(io.BytesIO(archive), streaming=True) as reader:
        reader.extract_all(
            dest,
            filter=drop_second_copy,
            policy=ExtractionPolicy.STANDARD,
            overwrite=OverwritePolicy.RENAME,
            on_problem="continue",
        )
    tree = _tree(dest)
    tree.pop(("hardlinks",), None)
    assert tree == {"A.txt": b"upper", "A (2).TXT": b"caps", "a (1).txt": b"three"}


def test_streaming_duplicate_name_kept_by_a_hardlink_still_counts(
    tmp_path: Path,
) -> None:
    """A taken-back copy that a hardlink still holds stays on disk, so it stays counted."""
    payload = bytes(range(256)) * 160  # 40 960 bytes
    specs: list[tuple] = []
    for n in range(3):
        specs += [("file", "A.txt", payload), ("hard", f"L{n}.txt", "A.txt")]
    archive = _tar_bytes(specs)
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        with (
            open_archive(io.BytesIO(archive), streaming=streaming) as reader,
            pytest.raises(ResourceLimitError, match="max_extracted_bytes"),
        ):
            reader.extract_all(
                dest,
                on_problem="continue",
                limits=ExtractionLimits(max_extracted_bytes=100_000),
            )


class _FileThenAntiReader(BaseArchiveReader):
    """``a.txt`` then an anti-item for it, with no upfront member list, so a streaming
    pass learns of the anti-item only when it arrives."""

    _MEMBER_LIST_UPFRONT = False

    def _iter_members(self) -> Iterator[ArchiveMember]:
        yield ArchiveMember(type=MemberType.FILE, name="a.txt", size=5)
        yield ArchiveMember(type=MemberType.ANTI, name="a.txt")

    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        return self._member_parts(io.BytesIO(b"first"), member.name, size=5)

    def _get_archive_info(self) -> ArchiveInfo:
        return ArchiveInfo(
            format=ArchiveFormat.SEVEN_Z,
            format_version=None,
            is_solid=False,
            member_count=None,
            comment=None,
            is_encrypted=False,
            is_multivolume=False,
            cost=CostReceipt(
                listing_cost=ListingCost.REQUIRES_SCANNING,
                access_cost=AccessCost.DIRECT,
                stream_capability=StreamCapability.SEEKABLE,
            ),
        )

    def _close_archive(self) -> None:
        pass


def test_streaming_duplicate_name_anti_item_removes_the_written_copy(
    tmp_path: Path,
) -> None:
    """An anti-item supersedes the written copy of its name; it does not land on it."""
    outcomes = {}
    for streaming in (False, True):
        dest = tmp_path / f"out-{streaming}"
        with _FileThenAntiReader(ArchiveFormat.SEVEN_Z, streaming, "x.7z") as reader:
            results = reader.extract_all(dest, on_problem="continue").results
        outcomes[streaming] = ([r.status for r in results], _tree(dest))
    assert "a.txt" not in outcomes[False][1]
    assert outcomes[True] == outcomes[False]


class _FileThenAntiInAnotherSpellingReader(_FileThenAntiReader):
    def _iter_members(self) -> Iterator[ArchiveMember]:
        yield ArchiveMember(type=MemberType.FILE, name="README", size=5)
        yield ArchiveMember(type=MemberType.ANTI, name="readme")


@pytest.mark.parametrize("streaming", [False, True])
def test_an_anti_item_under_trusted_deletes_the_file_the_disk_finds_by_its_name(
    tmp_path: Path, streaming: bool
) -> None:
    """``TRUSTED`` compares names as the disk does: anti-item ``readme`` deletes the
    ``README`` this run wrote only where the two are one file."""
    dest = tmp_path / "out"
    dest.mkdir()
    one_file = not case_sensitive(dest)
    with _FileThenAntiInAnotherSpellingReader(
        ArchiveFormat.SEVEN_Z, streaming, "x.7z"
    ) as reader:
        results = reader.extract_all(dest, policy=ExtractionPolicy.TRUSTED).results
    assert [r.status for r in results] == [ExtractionStatus.EXTRACTED] * 2
    assert os.listdir(dest) == ([] if one_file else ["README"])
    assert results[1].path == dest / ("README" if one_file else "readme")


class _RemovedThenAnotherSpellingReader(_FileThenAntiReader):
    """Yields ``names`` in order: ``-x`` is an anti-item for ``x``."""

    names: tuple[str, ...] = ()

    def _iter_members(self) -> Iterator[ArchiveMember]:
        for name in self.names:
            if name.startswith("-"):
                yield ArchiveMember(type=MemberType.ANTI, name=name[1:])
            elif name.endswith("/"):
                yield ArchiveMember(type=MemberType.DIRECTORY, name=name)
            else:
                yield ArchiveMember(type=MemberType.FILE, name=name, size=5)


@pytest.mark.parametrize(
    "names",
    [
        ("A/", "a/x", "-a/x", "-A", "a/y"),
        # ``a/x`` is refused, as ``A`` is a file; its folder was looked up by then.
        ("A", "a/x", "-A", "a/y"),
    ],
    ids=["folder", "file"],
)
def test_a_folder_named_after_an_anti_item_has_its_own_spelling(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    dest = _joining_dest(tmp_path)
    with _RemovedThenAnotherSpellingReader(
        ArchiveFormat.SEVEN_Z, True, "x.7z"
    ) as reader:
        reader.names = names
        results = reader.extract_all(
            dest, policy=ExtractionPolicy.TRUSTED, on_problem="continue"
        ).results
    assert results[-1].path == dest / "a" / "y"
    assert os.listdir(dest) == ["a"]


def test_streaming_duplicate_name_known_differences(tmp_path: Path) -> None:
    """The two cases ``dev-docs/topics/extraction.md`` §5 records as differing, pinned.

    Both need the future: a one-pass extraction never sees a later copy the selector
    excludes, and the caller's own file was replaced by the earlier copy before the
    later copy was known. "Random access" here is a reader that lists before it
    extracts, a ZIP; a random-access TAR extracts in one pass, so it answers as a
    streaming pass does (the ``tar`` rows).
    """
    tar = _tar_bytes([("file", "a.txt", b"first"), ("file", "a.txt", b"last")])
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # the duplicate is the point
        zf.writestr("a.txt", b"first")
        zf.writestr("a.txt", b"last")
    archives = {False: zip_buf.getvalue(), True: tar, "tar": tar}

    def outcome(streaming: bool | str, dest: Path, **kwargs: object) -> tuple:
        with open_archive(
            io.BytesIO(archives[streaming]), streaming=streaming is True
        ) as reader:
            results = reader.extract_all(dest, **kwargs).results  # type: ignore[arg-type]
        target = dest / "a.txt"
        return (
            [r.status for r in results],
            target.read_bytes() if target.exists() else None,
        )

    # A selection that takes the earlier copy only.
    for streaming, expected in (
        (False, ([ExtractionStatus.SUPERSEDED], None)),
        (True, ([ExtractionStatus.EXTRACTED], b"first")),
        ("tar", ([ExtractionStatus.EXTRACTED], b"first")),
    ):
        picked: list[str] = []

        def first_only(member: ArchiveMember) -> bool:
            picked.append(member.name)  # noqa: B023 - called within this iteration
            return len(picked) == 1  # noqa: B023 - called within this iteration

        dest = tmp_path / f"select-{streaming}"
        assert outcome(streaming, dest, members=first_only) == expected

    # A file of the caller's under REPLACE, and a later copy that does not land.
    for streaming, expected in (
        (False, ([ExtractionStatus.SUPERSEDED], b"OLD")),
        (True, ([ExtractionStatus.SUPERSEDED], None)),
        ("tar", ([ExtractionStatus.SUPERSEDED], None)),
    ):
        seen: list[str] = []

        def drop_second(member: ArchiveMember) -> ArchiveMember | None:
            seen.append(member.name)  # noqa: B023 - called within this iteration
            return member if len(seen) == 1 else None  # noqa: B023 - called within this iteration

        dest = tmp_path / f"replace-{streaming}"
        dest.mkdir()
        (dest / "a.txt").write_bytes(b"OLD")
        assert (
            outcome(
                streaming,
                dest,
                filter=drop_second,
                overwrite=OverwritePolicy.REPLACE,
            )
            == expected
        )


def test_hardlink_before_source_is_not_linked_forward(tmp_path: Path) -> None:
    # A TAR hardlink refers to a file archived before it (tarfile searches only the
    # members before the link; tar(1) links to what it already wrote). A hardlink that
    # PRECEDES the only member of its target's name therefore has no target: it fails
    # with LinkTargetNotFoundError, and the later file extracts on its own, read once.
    # (A hardlink whose earlier source is not selected still goes through the second
    # pass, which re-reads that source.)
    payload = b"payload bytes"
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("hard", "L1.txt", "A.txt"), ("file", "A.txt", payload)])
    )
    dest = tmp_path / "out"
    progress_bytes: list[int] = []

    with open_archive(src) as r:
        results = r.extract_all(
            dest,
            on_problem="continue",
            on_progress=lambda p: progress_bytes.append(p.bytes_written),
        ).results

    by_name = {res.member.name: res for res in results}
    assert by_name["A.txt"].status is ExtractionStatus.EXTRACTED
    assert by_name["L1.txt"].status is ExtractionStatus.FAILED
    assert isinstance(by_name["L1.txt"].error, LinkTargetNotFoundError)
    assert (dest / "A.txt").read_bytes() == payload
    assert not (dest / "L1.txt").exists()
    assert progress_bytes[-1] == len(payload)  # bytes read/counted once


def test_selector_archivemember_entry_matches_by_identity(tmp_path: Path) -> None:
    # The collection selector's ArchiveMember entries match by object identity (the
    # `MemberSelector` docstring): with duplicate names, passing one member
    # object selects only that occurrence — while a str entry matches every duplicate.
    # Non-current duplicates are reported as SUPERSEDED (no write).
    src = tmp_path / "a.tar"
    src.write_bytes(
        _tar_bytes([("file", "dup.txt", b"first"), ("file", "dup.txt", b"second")])
    )

    with open_archive(src) as r:
        first, second = r.members()
        assert first.name == second.name == "dup.txt"
        assert first.is_current is False
        assert second.is_current is True
        results = r.extract_all(
            tmp_path / "by_member", members=[first], on_problem="continue"
        ).results
    assert len(results) == 1
    assert results[0].status is ExtractionStatus.SUPERSEDED
    assert not (tmp_path / "by_member" / "dup.txt").exists()

    with open_archive(src) as r:
        results = r.extract_all(
            tmp_path / "by_name",
            members=["dup.txt"],
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        ).results
    assert len(results) == 2  # a str entry matches every same-named duplicate
    assert [res.status for res in results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]
    assert (tmp_path / "by_name" / "dup.txt").read_bytes() == b"second"


def test_opaque_seekable_compressed_source_gets_live_ratio(tmp_path: Path) -> None:
    # Regression: the live counter was only wired for NON-seekable streams, while the
    # static denominator needs a cheaply-sizable source — so a compressed archive on a
    # seekable-but-opaque stream (a custom stream type: not SEEK_END-whitelisted, no
    # `.size`, no try_get_size()) had NO archive-wide ratio guard at all, leaving only the
    # absolute byte cap. The counter must engage exactly when the static size is absent.
    from tests.streams_util import (
        CountingBytesIO,  # seekable, opaque to source_byte_size
    )

    raw = _tar_bytes([("file", "z.bin", b"\x00" * (8 * 1024 * 1024))], mode="w:gz")
    dest = tmp_path / "out"
    with open_archive(CountingBytesIO(raw), config=_LIVE_RATIO) as r:
        assert r.compressed_source_size is None  # opaque: no static denominator...
        assert (
            r.compressed_bytes_consumed is not None
        )  # ...so the live counter is wired
        with pytest.raises(ResourceLimitError):
            r.extract_all(
                dest,
                # High, so the cap is not what trips.
                limits=ExtractionLimits(max_extracted_bytes=100 * 2**20),
                on_problem="continue",
            )


# ---------------------------------------------------------------------------
# Cross-platform name safety (dev-docs/topics/extraction.md) — asserted
# deterministically on every platform, not gated on the runner OS.
# See dev-docs/decisions/0013-cross-platform-name-safety-policies.md.
# ---------------------------------------------------------------------------


def _overwritten(report) -> list:
    """Members a later REPLACE clobbered — the result-side record of a collision.

    Collisions left the diagnostics channel: ``ExtractionResult`` is now the only
    record, and a REPLACE merge shows up as the earlier member being revised to
    ``OVERWRITTEN`` rather than as a diagnostic count."""
    return [r for r in report.results if r.status is ExtractionStatus.OVERWRITTEN]


def _surrogate_tar(stored_name: str, payload: bytes = b"abc") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", encoding="utf-8", errors="surrogateescape"
    ) as tf:
        info = tarfile.TarInfo(stored_name)
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


# --- O2: casefold / normalization collisions -------------------------------


def test_o2_casefold_collision_strict_error_is_deterministic(tmp_path: Path) -> None:
    # README and readme are distinct in the archive but the same file on Windows/macOS.
    # Under STRICT the second is a deterministic collision on EVERY platform (on
    # case-sensitive Linux it would otherwise silently become a second file).
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=OverwritePolicy.ERROR,
        on_problem="continue",
    )
    statuses = [r.status for r in report.results]
    assert statuses == [ExtractionStatus.EXTRACTED, ExtractionStatus.FAILED]
    # The collision is recorded on the loser's own result: requested_path is the
    # destination it intended *before* resolution (its own spelling), and the error says
    # why it did not get it. path stays None — nothing of this member is on disk.
    assert report.results[1].requested_path == dest / "readme"
    assert report.results[1].path is None
    assert report.results[1].error is not None
    assert not _overwritten(report)  # ERROR never clobbers, so nothing is OVERWRITTEN


@pytest.mark.parametrize("overwrite", [OverwritePolicy.SKIP, OverwritePolicy.ERROR])
@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_o2_casefold_twin_of_a_member_kept_out_is_kept_out_too(
    tmp_path: Path, overwrite: OverwritePolicy, policy: ExtractionPolicy
) -> None:
    """A second run into the same folder leaves the tree of the first. In the first,
    ``readme`` collides with the ``README`` the run wrote. In the second, ``README`` is
    kept out by the file on disk, and it still holds its name against ``readme``: the
    two count as one file on every system, whichever run wrote it."""
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"

    def run() -> Any:
        return open_and_extract(
            io.BytesIO(archive),
            dest,
            policy=policy,
            overwrite=overwrite,
            on_problem="continue",
        )

    first = run()
    assert sorted(p.name for p in dest.iterdir()) == ["README"]
    second = run()
    assert sorted(p.name for p in dest.iterdir()) == ["README"]
    assert (dest / "README").read_bytes() == b"A"

    kept_out = (
        ExtractionStatus.NOT_OVERWRITTEN
        if overwrite is OverwritePolicy.SKIP
        else ExtractionStatus.FAILED
    )
    assert [r.status for r in first.results] == [ExtractionStatus.EXTRACTED, kept_out]
    assert [r.status for r in second.results] == [kept_out, kept_out]
    # The twin's result is the first run's: the same collision, with the same entry.
    assert second.results[1].collided_with == first.results[1].collided_with
    assert second.results[1].requested_path == dest / "readme"
    assert second.results[1].path is None


def test_o2_twin_of_a_member_kept_out_is_written_under_trusted(tmp_path: Path) -> None:
    """TRUSTED keys on the exact name and leaves the rest to the disk, in a second
    run too."""
    if not case_sensitive(tmp_path):
        pytest.skip("the disk folds case")
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    for _ in range(2):
        open_and_extract(
            io.BytesIO(archive),
            dest,
            policy=ExtractionPolicy.TRUSTED,
            overwrite=OverwritePolicy.SKIP,
        )
        assert sorted(p.name for p in dest.iterdir()) == ["README", "readme"]


def test_o2_casefold_collision_strict_replace_no_silent_merge(tmp_path: Path) -> None:
    # REPLACE must not silently merge into two files on a case-sensitive FS: the second
    # member deterministically overwrites the first at one path, and it is recorded.
    # This is the case that was SILENT before extraction-results-authoritative — both
    # members reported a plain EXTRACTED at the same path.
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    on_disk = sorted(p.name for p in dest.iterdir())
    assert on_disk == ["README"]  # one file, not README + readme
    assert (dest / "README").read_bytes() == b"B"  # second member won

    first, second = report.results
    assert first.status is ExtractionStatus.OVERWRITTEN
    assert first.path is None  # nothing at that path is this member's content
    assert first.requested_path == dest / "README"  # ...but it did write there
    assert second.status is ExtractionStatus.EXTRACTED
    assert second.path == first.requested_path  # the join between the pair


def test_o2_collision_trusted_defers_to_local_os(tmp_path: Path) -> None:
    # TRUSTED keys on the exact path and never raises a collision event (it defers to the
    # OS). Where the disk makes the two names one file, the second replaced the first,
    # and the first one's result says so.
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.REPLACE,
    )
    first, second = report.results
    assert [first.collided_with, second.collided_with] == [None, None]
    assert second.status is ExtractionStatus.EXTRACTED
    if case_sensitive(dest):
        assert first.status is ExtractionStatus.EXTRACTED
        assert first.path == dest / "README"
        assert second.path == dest / "readme"
    else:
        assert first.status is ExtractionStatus.OVERWRITTEN
        # One file, under the spelling the run used first. Not a rename.
        assert str(second.path) == str(second.requested_path) == str(dest / "README")
        assert (dest / "README").read_bytes() == b"B"
        assert len(list(dest.iterdir())) == 1


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("second", ["file", "sym", "dir"])
def test_a_file_replaced_at_its_exact_path_under_trusted_is_overwritten(
    tmp_path: Path, streaming: bool, second: str
) -> None:
    """``/a`` is re-rooted to ``a``, so ``a`` takes the same path. That is no case
    variant left to the OS: two results never both say ``EXTRACTED`` there. ``TRUSTED``
    still reports no collision."""
    last = {
        "file": ("file", "a", b"2"),
        "sym": ("sym", "a", "b"),
        "dir": ("dir", "a", None),
    }[second]
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", "/a", b"1"), last])),
        dest,
        streaming=streaming,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.REPLACE,
    )
    first, landed = report.results
    assert (first.status, first.path) == (ExtractionStatus.OVERWRITTEN, None)
    assert first.requested_path == dest / "a"
    assert (landed.status, landed.path) == (ExtractionStatus.EXTRACTED, dest / "a")
    assert landed.collided_with is None


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_trusted_keeps_a_backslash_name_apart_from_the_slash_name(
    tmp_path: Path, overwrite: OverwritePolicy, streaming: bool
) -> None:
    """On POSIX ``a\\x`` is one name and ``a/x`` two, so ``TRUSTED`` writes both, and
    a second copy of one replaces that one only."""
    dest = tmp_path / "out"
    specs = [("file", "a\\x", b"1"), ("file", "a/x", b"2"), ("file", "a\\x", b"3")]
    report = open_and_extract(
        io.BytesIO(_tar_bytes(specs)),
        dest,
        streaming=streaming,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=overwrite,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
    ]
    assert sorted(p.name for p in dest.iterdir()) == ["a", "a\\x"]
    assert (dest / "a\\x").read_bytes() == b"3"
    assert (dest / "a" / "x").read_bytes() == b"2"


# U+0390 has no upper-case character of its own: its upper case is three, which
# compose to two. Case-folding after composing gave the two spellings different keys.
_IOTA = "\u0390"
_IOTA_UPPER = "\u0399\u0308\u0301"


def test_o2_case_variants_of_a_letter_with_two_accents_collide(tmp_path: Path) -> None:
    archive = _tar_bytes([("file", _IOTA, b"1"), ("file", _IOTA_UPPER, b"2")])
    report = open_and_extract(
        io.BytesIO(archive), tmp_path / "out", overwrite=OverwritePolicy.SKIP
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.NOT_OVERWRITTEN,
    ]


def test_o2_nfc_nfd_collision_strict(tmp_path: Path) -> None:
    nfc = unicodedata.normalize("NFC", "café.txt")
    nfd = unicodedata.normalize("NFD", "café.txt")
    assert nfc != nfd
    archive = _tar_bytes([("file", nfc, b"A"), ("file", nfd, b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    assert len(_overwritten(report)) == 1
    assert len(list(dest.iterdir())) == 1


# --- O3/O4: reserved names, colon, trailing dot/space ----------------------


@pytest.mark.parametrize(
    "name", ["NUL", "nul", "COM1", "LPT9", "NUL.txt", "AUX.tar.gz"]
)
@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_o3_reserved_name_rejected(tmp_path: Path, name: str, policy) -> None:
    archive = _tar_bytes([("file", name, b"x")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, policy=policy, on_problem="continue"
    )
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message.startswith("Windows-reserved device name in path")


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows itself refuses the NUL device name at write time; TRUSTED defers to "
    "the OS, so the 'written' outcome is a POSIX-only assertion (spec: 'written if the "
    "OS allows').",
)
def test_o3_reserved_name_written_under_trusted(tmp_path: Path) -> None:
    archive = _tar_bytes([("file", "NUL", b"x")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, policy=ExtractionPolicy.TRUSTED
    )
    # TRUSTED does not apply the O3 name rejection — the member is not BLOCKED by policy.
    assert report.results[0].status is ExtractionStatus.EXTRACTED
    assert (dest / "NUL").read_bytes() == b"x"


@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_o4_colon_rejected_strict_and_standard(tmp_path: Path, policy) -> None:
    archive = _tar_bytes([("file", "file:hidden", b"x")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, policy=policy, on_problem="continue"
    )
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message.startswith("Colon in path segment")


@pytest.mark.parametrize("name,portable", [("foo.", "foo"), ("bar ", "bar")])
def test_o3_trailing_dot_space_stripped_strict_kept_standard(
    tmp_path: Path, name: str, portable: str
) -> None:
    archive = _tar_bytes([("file", name, b"x")])
    # STRICT rewrites the Windows-mangled shape to its portable spelling (a legitimate
    # macOS/Linux name, not an attack), extracts it, and surfaces the rename.
    strict = open_and_extract(
        io.BytesIO(archive), tmp_path / "strict", policy=ExtractionPolicy.STRICT
    )
    assert strict.results[0].status is ExtractionStatus.EXTRACTED
    assert sorted(p.name for p in (tmp_path / "strict").iterdir()) == [portable]
    # The rewrite is recorded on the result, not as a diagnostic: presented_name is the
    # spelling before the rewrite, path.name is what landed.
    assert strict.results[0].presented_name == name
    assert strict.results[0].path is not None
    assert strict.results[0].path.name == portable
    # STANDARD does NOT rewrite the name (so no presented_name) — it keeps it faithful.
    # The on-disk name is then the OS's call: POSIX writes it verbatim; Windows itself trims
    # the trailing dot/space, so we only assert the faithful on-disk name off Windows.
    standard = open_and_extract(
        io.BytesIO(archive), tmp_path / "standard", policy=ExtractionPolicy.STANDARD
    )
    assert standard.results[0].status is ExtractionStatus.EXTRACTED
    assert standard.results[0].presented_name is None
    if os.name != "nt":
        assert sorted(p.name for p in (tmp_path / "standard").iterdir()) == [name]


@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
@pytest.mark.parametrize(
    ("first", "second"), [("notes", "notes. "), ("d/x", "d./x")], ids=["file", "folder"]
)
def test_o3_trailing_dot_name_collides_with_trimmed_name(
    tmp_path: Path, policy: ExtractionPolicy, first: str, second: str
) -> None:
    # Win32 writes 'notes.' as 'notes', so the pair is one file there. STANDARD keeps the
    # name, and the collision must still be caught on every platform, as for README and
    # readme: ERROR fails the second member instead of a silent replace on Windows. The
    # trim applies to every segment, so a folder 'd.' meets 'd' too.
    archive = _tar_bytes([("file", first, b"A"), ("file", second, b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=policy,
        overwrite=OverwritePolicy.ERROR,
        on_problem="continue",
    )
    statuses = [r.status for r in report.results]
    assert statuses == [ExtractionStatus.EXTRACTED, ExtractionStatus.FAILED]
    assert (dest / first).read_bytes() == b"A"
    assert sorted(p.name for p in dest.iterdir()) == [first.split("/")[0]]
    loser = report.results[1]
    assert loser.path is None
    assert loser.requested_path is not None
    assert loser.collided_with == dest / first


def test_o3_trailing_dot_rename_skips_trimmed_claim(tmp_path: Path) -> None:
    # RENAME derives 'notes (1). ' for the second member; its trimmed key 'notes (1)' must
    # be free too, or the renamed member would merge with a third on Windows.
    archive = _tar_bytes(
        [
            ("file", "notes", b"A"),
            ("file", "notes (1)", b"B"),
            ("file", "notes. ", b"C"),
        ]
    )
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=OverwritePolicy.RENAME,
    )
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    third = report.results[2].path
    assert third is not None
    assert third.name.rstrip(". ") not in ("notes", "notes (1)")
    assert third.read_bytes() == b"C"


def test_o3_trailing_dot_directory_tree_stays_connected(tmp_path: Path) -> None:
    # The reported real-world case: a macOS folder named 'stuff_etc.' with a file inside.
    # STRICT must strip the same segment identically in the dir entry and its children, so
    # the tree stays connected (no orphaned files under a differently-named parent).
    archive = _tar_bytes(
        [
            ("dir", "codex/", None),
            ("dir", "codex/stuff_etc./", None),
            ("file", "codex/stuff_etc./owl.jpg", b"img"),
        ]
    )
    dest = tmp_path / "out"
    report = open_and_extract(io.BytesIO(archive), dest, policy=ExtractionPolicy.STRICT)
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert (dest / "codex" / "stuff_etc" / "owl.jpg").read_bytes() == b"img"


def test_o3_all_dots_segment_rejected(tmp_path: Path) -> None:
    # A segment that is ENTIRELY dots/spaces has no portable spelling (stripping would
    # collapse the path), so it is still rejected rather than rewritten.
    archive = _tar_bytes([("file", "a/.../b.txt", b"x")])
    report = open_and_extract(
        io.BytesIO(archive),
        tmp_path / "out",
        policy=ExtractionPolicy.STRICT,
        on_problem="continue",
    )
    assert report.results[0].status is ExtractionStatus.BLOCKED
    error = report.results[0].error
    assert isinstance(error, FilterRejectionError)
    assert error.message.startswith("Path segment is entirely dots/spaces")


def test_o3_strip_passes_through_bare_dot_root(tmp_path: Path) -> None:
    # A bare "." segment (the root dir; normalize_member_name maps a ZIP/TAR root "/" to
    # ".") is a path spelling, not a trailing-dot hazard — the strip must NOT collapse it to
    # empty and reject it. A "/"-rooted zip extracts cleanly under STRICT.
    archive = tmp_path / "rooted.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(zipfile.ZipInfo("/"), b"")
        zf.writestr("a.txt", b"hello")
    report = open_and_extract(archive, tmp_path / "out", policy=ExtractionPolicy.STRICT)
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"hello"


def test_o3_bare_dot_root_not_trailing_dot_under_strict() -> None:
    # normalize_member_name maps a bare ZIP/TAR root ("/") to "." — that is a path
    # segment spelling, not a Win32 trailing-dot hazard like "foo.".
    member = _member(".", type=MemberType.DIRECTORY)
    assert apply_name_policy(member, ExtractionPolicy.STRICT) is member


# --- O7: surrogateescape sanitize ------------------------------------------


def test_o7_surrogateescape_sanitized_under_standard(tmp_path: Path) -> None:
    # caf<0xe9>.txt carries a raw non-UTF-8 byte; STANDARD rewrites it to a portable
    # spelling deterministically on every OS (rather than depending on whether the FS
    # accepts it).
    stored = b"caf\xe9.txt".decode("utf-8", errors="surrogateescape")
    archive = _surrogate_tar(stored)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, policy=ExtractionPolicy.STANDARD
    )
    assert report.results[0].status is ExtractionStatus.EXTRACTED
    assert sorted(p.name for p in dest.iterdir()) == ["caf%E9.txt"]


def test_o7_percent_escaped_when_sanitizing(tmp_path: Path) -> None:
    # A literal '%' in a name that also carries a non-UTF-8 byte is escaped as %25 so the
    # spelling is unambiguously reversible.
    stored = b"a%b\xe9".decode("utf-8", errors="surrogateescape")
    archive = _surrogate_tar(stored)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, policy=ExtractionPolicy.STANDARD
    )
    assert sorted(p.name for p in dest.iterdir()) == ["a%25b%E9"]
    assert report.results[0].status is ExtractionStatus.EXTRACTED


@pytest.mark.parametrize(
    "stored,what",
    [
        (b"caf\xe9.txt".decode("utf-8", errors="surrogateescape"), "not UTF-8"),
        ("hi\ud800", "a lone surrogate"),
        ("line\nbreak", "U+000A"),
        ("bell\x01", "U+0001"),
        ("dir\\file", "a backslash"),
    ],
)
def test_strict_blocks_a_name_other_readers_take_differently(
    stored: str, what: str
) -> None:
    """STRICT refuses these names; STANDARD writes the portable spelling (O7).

    Undecodable bytes, a control character and a ``\\`` each name a different file on
    another OS or in another reader, so the safe default writes nothing for them.
    """
    member = _member(stored, raw=stored.encode("utf-8", "surrogatepass"))
    with pytest.raises(FilterRejectionError, match=re.escape(what)) as caught:
        apply_name_policy(member, ExtractionPolicy.STRICT)
    assert "STANDARD writes a portable spelling" in caught.value.message
    # The name is shown once, by ``member=``, not again in the message.
    assert caught.value.member_name == stored
    assert stored not in caught.value.message
    assert apply_name_policy(member, ExtractionPolicy.STANDARD).name != stored
    assert apply_name_policy(member, ExtractionPolicy.TRUSTED).name == stored


@pytest.mark.parametrize(
    "stored,what",
    [
        ("del\x7f", "U+007F"),
        ("pad\x80", "U+0080"),
        ("csi\x9b2Kname", "U+009B"),
        ("apc\x9f", "U+009F"),
    ],
)
def test_strict_blocks_a_name_with_del_or_a_c1_control(stored: str, what: str) -> None:
    """STRICT refuses DEL and the C1 controls as it refuses the C0 ones.

    U+009B is a one-character CSI to a terminal. STANDARD and TRUSTED keep the name:
    every file system takes these characters, so there is no spelling to rewrite to.
    """
    member = _member(stored, raw=stored.encode("utf-8"))
    with pytest.raises(FilterRejectionError, match=re.escape(what)) as caught:
        apply_name_policy(member, ExtractionPolicy.STRICT)
    assert "STANDARD keeps it" in caught.value.message
    assert "portable spelling" not in caught.value.message
    assert caught.value.member_name == stored
    assert stored not in caught.value.message
    assert apply_name_policy(member, ExtractionPolicy.STANDARD).name == stored
    assert apply_name_policy(member, ExtractionPolicy.TRUSTED).name == stored


@pytest.mark.parametrize("stored", ["nbsp\xa0x", "caf\xe9.txt", "tilde~"])
def test_strict_keeps_the_characters_beside_the_c1_controls(stored: str) -> None:
    member = _member(stored, raw=stored.encode("utf-8"))
    assert apply_name_policy(member, ExtractionPolicy.STRICT).name == stored


def test_strict_blocks_only_the_member_with_a_c1_control(tmp_path: Path) -> None:
    archive = _tar_bytes([("file", "a\x9b2K.txt", b"x"), ("file", "ok.txt", b"y")])
    for dry_run in (True, False):
        dest = tmp_path / f"out{dry_run}"
        report = open_and_extract(
            io.BytesIO(archive),
            dest,
            policy=ExtractionPolicy.STRICT,
            on_problem="continue",
            dry_run=dry_run,
        )
        assert [r.status for r in report.results] == [
            ExtractionStatus.BLOCKED,
            ExtractionStatus.EXTRACTED,
        ]
        if not dry_run:
            assert sorted(p.name for p in dest.iterdir()) == ["ok.txt"]
    standard = tmp_path / "standard"
    open_and_extract(io.BytesIO(archive), standard, policy=ExtractionPolicy.STANDARD)
    assert sorted(p.name for p in standard.iterdir()) == ["a\x9b2K.txt", "ok.txt"]


def test_strict_blocks_only_the_member_with_an_unportable_name(tmp_path: Path) -> None:
    stored = b"caf\xe9.txt".decode("utf-8", errors="surrogateescape")
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", encoding="utf-8", errors="surrogateescape"
    ) as tf:
        for nm in (stored, "ok.txt"):
            info = tarfile.TarInfo(nm)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(buf.getvalue()),
        dest,
        policy=ExtractionPolicy.STRICT,
        on_problem="continue",
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.BLOCKED,
        ExtractionStatus.EXTRACTED,
    ]
    assert sorted(p.name for p in dest.iterdir()) == ["ok.txt"]


def test_o7_plain_percent_name_untouched(tmp_path: Path) -> None:
    # A name with no non-UTF-8 bytes is never rewritten, even if it contains '%'.
    archive = _tar_bytes([("file", "50%.txt", b"x")])
    dest = tmp_path / "out"
    open_and_extract(io.BytesIO(archive), dest, policy=ExtractionPolicy.STRICT)
    assert sorted(p.name for p in dest.iterdir()) == ["50%.txt"]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("foo. /bar", "foo/bar"),
        ("foo. \\bar", "foo. /bar"),
        ("a\\b.\\c ", "a/b./c "),
        ("mixed. /x \\y.", "mixed. /x /y."),
    ],
)
def test_a_backslash_is_a_separator_under_standard(name: str, expected: str) -> None:
    """STANDARD writes each ``\\`` as ``/`` and keeps trailing dots and spaces.

    TAR keeps ``\\`` as a literal character and Windows writes it as a separator, so
    writing ``/`` gives the same tree on every OS. STRICT refuses the backslash names
    (``test_strict_blocks_a_name_other_readers_take_differently``) and strips the
    trailing dot and space of the rest.
    """
    policy = ExtractionPolicy.STANDARD if "\\" in name else ExtractionPolicy.STRICT
    out = apply_name_policy(_member(name), policy)
    assert out.name == expected


@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
@pytest.mark.parametrize("name", ["a/.../b", "a/ /b", "a\\...\\b", "a/. \\b"])
def test_o3_all_dots_segment_rejected_after_either_separator(
    name: str, policy: ExtractionPolicy
) -> None:
    # STANDARD keeps a trailing dot, but a segment of only dots or spaces has no
    # spelling Win32 keeps: 'a/.../b' would merge into 'a/b' there.
    with pytest.raises(FilterRejectionError, match="entirely dots/spaces"):
        apply_name_policy(_member(name), policy)


# --- OverwritePolicy.RENAME ------------------------------------------------


def test_rename_inserts_counter_before_suffix(tmp_path: Path) -> None:
    # RENAME applies to destination collisions, not archive duplicate names
    # (duplicates are SUPERSEDED / last-entry-wins instead).
    archive = _tar_bytes([("file", "photo.jpg", b"from-archive")])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "photo.jpg").write_bytes(b"preexisting")
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )
    assert len(report.results) == 1
    assert report.results[0].status is ExtractionStatus.EXTRACTED
    assert sorted(p.name for p in dest.iterdir()) == [
        "photo (1).jpg",
        "photo.jpg",
    ]
    assert (dest / "photo.jpg").read_bytes() == b"preexisting"
    assert (dest / "photo (1).jpg").read_bytes() == b"from-archive"
    # The rename is observable via requested_path != path.
    written = report.results[0]
    assert written.path.name == "photo (1).jpg"
    assert written.requested_path.name == "photo.jpg"
    assert written.requested_path != written.path


@pytest.mark.parametrize(
    "name,expected",
    [
        (".bashrc", ".bashrc (1)"),  # leading-dot dotfile: no suffix split
        ("archive.tar.gz", "archive.tar (1).gz"),  # single final suffix
        ("noext", "noext (1)"),  # no suffix
    ],
)
def test_rename_suffix_edge_cases(tmp_path: Path, name: str, expected: str) -> None:
    archive = _tar_bytes([("file", name, b"from-archive")])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / name).write_bytes(b"preexisting")
    open_and_extract(io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME)
    assert expected in {p.name for p in dest.iterdir()}
    assert (dest / name).read_bytes() == b"preexisting"


def _case_variants(word: str) -> list[str]:
    """Every upper/lower spelling of ``word``: distinct names, one collision key."""
    out = [""]
    for ch in word:
        out = [prefix + c for prefix in out for c in (ch.lower(), ch.upper())]
    return out


def test_rename_resumes_the_counter_instead_of_rescanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``k`` members colliding on one key cost ``k`` probes, not ``k²``.

    64 case variants of one name, under STRICT, all share a collision key. Restarting
    at ``(1)`` for each made the k-th member walk ``(1)`` … ``(k)``, computing a
    collision key per probe: about 2000 here, and hours for an archive of a few hundred
    KB. Resuming from the last ``N`` keeps it to one probe per member.
    """
    import archivey.internal.extraction as extraction_mod

    names = [f"{v}.txt" for v in _case_variants("abcdef")]
    archive = _tar_bytes([("file", n, n.encode()) for n in names])

    probes = 0
    real_collision_key = extraction_mod.collision_key

    def counting_collision_key(name: str, policy: ExtractionPolicy) -> str:
        nonlocal probes
        if " (" in name:
            probes += 1
        return real_collision_key(name, policy)

    monkeypatch.setattr(extraction_mod, "collision_key", counting_collision_key)
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )

    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    # One derived name tried per colliding member, plus the claim registered for it.
    # Rescanning from (1) made this about 2000.
    assert probes <= 2 * (len(names) - 1)
    assert report.results[0].path == dest / "abcdef.txt"
    derived = sorted(
        int(r.path.name.rsplit("(", 1)[1].split(")")[0])
        for r in report.results[1:]
        if r.path is not None
    )
    assert derived == list(range(1, len(names)))


def test_rename_resume_skips_a_name_already_on_disk(tmp_path: Path) -> None:
    """Resuming does not skip the on-disk check: a pre-existing ``(2)`` is stepped over.

    The counter only says which names this run has already taken; a name someone put in
    the destination beforehand is found by the ``lstat`` exactly as before.
    """
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "aB (2).txt").write_bytes(b"pre-existing")
    archive = _tar_bytes(
        [("file", "ab.txt", b"0"), ("file", "Ab.txt", b"1"), ("file", "aB.txt", b"2")]
    )
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )
    assert [r.path.name for r in report.results if r.path is not None] == [
        "ab.txt",
        "Ab (1).txt",
        "aB (3).txt",
    ]
    assert (dest / "aB (2).txt").read_bytes() == b"pre-existing"


@pytest.mark.parametrize("obstacle", ["file", "symlink"])
def test_rename_directory_over_a_non_directory_keeps_it(
    tmp_path: Path, obstacle: str
) -> None:
    """A directory member landing on a file or symlink is renamed, never deletes it.

    RENAME used to fall through to REPLACE's unlink for directory members, so the
    caller's file was removed and the directory reported EXTRACTED with no rename.
    The derived name appends to the whole segment, and the members inside the
    directory follow it there.
    """
    dest = tmp_path / "out"
    dest.mkdir()
    if obstacle == "file":
        (dest / "dd.d").write_bytes(b"keep")
    else:
        (dest / "target").write_bytes(b"keep")
        (dest / "dd.d").symlink_to("target")
    archive = _tar_bytes(
        [("dir", "dd.d", None), ("file", "dd.d/f", b"inner"), ("dir", "dd.d/s", None)]
    )
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )

    assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    if obstacle == "file":
        assert (dest / "dd.d").read_bytes() == b"keep"
    else:
        assert os.readlink(dest / "dd.d") == "target"
        assert (dest / "target").read_bytes() == b"keep"
    renamed = dest / "dd.d (1)"
    assert renamed.is_dir()
    assert (renamed / "f").read_bytes() == b"inner"
    assert (renamed / "s").is_dir()
    directory, inner, subdir = report.results
    assert directory.path == renamed
    assert directory.requested_path == dest / "dd.d"
    assert directory.collided_with is None  # a pre-existing obstacle, not this run's
    assert inner.path == renamed / "f"
    assert inner.requested_path == dest / "dd.d" / "f"
    assert subdir.path == renamed / "s"


def test_rename_directory_over_a_file_this_run_wrote(tmp_path: Path) -> None:
    """A directory member colliding with a file this run wrote is a collision event."""
    archive = _tar_bytes([("file", "x", b"first"), ("dir", "x", None)])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )
    first, directory = report.results
    assert first.status is ExtractionStatus.EXTRACTED
    assert (dest / "x").read_bytes() == b"first"
    assert directory.status is ExtractionStatus.EXTRACTED
    assert directory.path == dest / "x (1)"
    assert directory.path.is_dir()
    assert directory.collided_with == dest / "x"


def _zip_bytes(specs: list[tuple]) -> bytes:
    """A zip from the same (kind, name, payload) specs as ``_tar_bytes`` (files and
    directories only), read with random access rather than as a stream."""
    buf = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # duplicate names are the point
        with zipfile.ZipFile(buf, "w") as z:
            for kind, name, payload in specs:
                if kind == "dir":
                    z.writestr(name.rstrip("/") + "/", b"")
                else:
                    z.writestr(name, payload)
    return buf.getvalue()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_a_directory_taken_back_for_another_copy_keeps_the_file_it_landed_on(
    tmp_path: Path, build, streaming: bool
) -> None:
    """Under REPLACE + TRUSTED: ``a``, ``a/``, ``a/``. The last ``a/`` lands over ``a``
    in random access; a one-pass read writes the first ``a/`` and takes it back for
    the second. Both give the same results: the take-back's removal is settled after
    the second ``a/`` is written, which holds the entry again. The file at that exact
    path is gone."""
    archive = build([("file", "a", b"1"), ("dir", "a", None), ("dir", "a", None)])
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        results = reader.extract_all(
            tmp_path / "out",
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            on_problem="continue",
        ).results
    assert [r.status for r in results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
    ]


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_rename_file_named_like_a_renamed_directory_is_not_inside_it(
    tmp_path: Path, build
) -> None:
    """A file that only shares a renamed directory's name takes the next free name.

    The renamed-directory lookup used to match the member's own path, so the file was
    sent onto the directory's derived name and renamed again from there: ``dd (1) (1)``,
    a name no member asked for. ``dd`` is the caller's and ``dd (1)`` this run's
    directory, so the file belongs at ``dd (2)``.
    """
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "dd").write_bytes(b"callers")
    archive = build([("dir", "dd/", None), ("file", "dd", b"member")])
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )

    directory, member = report.results
    assert directory.path == dest / "dd (1)"
    assert member.status is ExtractionStatus.EXTRACTED
    assert member.requested_path == dest / "dd"
    assert member.path == dest / "dd (2)"
    assert (dest / "dd (2)").read_bytes() == b"member"
    assert (dest / "dd").read_bytes() == b"callers"
    assert not (dest / "dd (1) (1)").exists()


def test_rename_file_after_a_directory_that_went_around_it(tmp_path: Path) -> None:
    """``[file x, dir x/, file x]``: the later ``x`` replaces the first, not ``x (1)/``.

    The directory collided with the first ``x`` and went to ``x (1)/``. The later
    ``x`` is a second copy of the first, so it lands at ``x`` again; it used to follow
    the directory to ``x (1) (1)`` and leave nothing at ``x``.
    """
    archive = _tar_bytes(
        [("file", "x", b"1"), ("dir", "x/", None), ("file", "x", b"3")]
    )
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )

    first, directory, last = report.results
    assert first.status is ExtractionStatus.SUPERSEDED
    assert directory.path == dest / "x (1)"
    assert last.status is ExtractionStatus.EXTRACTED
    assert last.path == dest / "x"
    assert (dest / "x").read_bytes() == b"3"
    assert not (dest / "x (1) (1)").exists()


def test_rename_second_copy_of_a_renamed_directory_merges_into_it(
    tmp_path: Path,
) -> None:
    """A directory member does match its own renamed path: a second ``dd/`` merges.

    In a streaming pass the first copy is still in place, superseded, when the second
    arrives, so without the self-match the second copy would get a name of its own and
    split the tree between ``dd (1)/`` and ``dd (2)/``.
    """
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "dd").write_bytes(b"callers")
    archive = _tar_bytes(
        [
            ("dir", "dd/", None),
            ("file", "dd/f", b"1"),
            ("dir", "dd/", None),
            ("file", "dd/g", b"2"),
        ]
    )
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.RENAME
    )

    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
    ]
    assert report.results[2].path == dest / "dd (1)"
    assert (dest / "dd (1)" / "f").read_bytes() == b"1"
    assert (dest / "dd (1)" / "g").read_bytes() == b"2"
    assert sorted(p.name for p in dest.iterdir()) == ["dd", "dd (1)"]


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_replace_directory_over_a_file_this_run_wrote_revises_it(
    tmp_path: Path, build
) -> None:
    """REPLACE: a directory member that removes a file this run wrote revises that
    member to OVERWRITTEN, as any other replacement does, instead of leaving it
    reporting EXTRACTED at a path that now holds a directory."""
    archive = build([("file", "x", b"first"), ("dir", "x/", None)])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )

    first, directory = report.results
    assert first.status is ExtractionStatus.OVERWRITTEN
    assert directory.status is ExtractionStatus.EXTRACTED
    assert directory.path == dest / "x"
    assert directory.requested_path == dest / "x"
    assert directory.collided_with == dest / "x"
    assert (dest / "x").is_dir()


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_replace_file_over_an_empty_directory_this_run_wrote_revises_it(
    tmp_path: Path, build
) -> None:
    """REPLACE: a file member that removes an empty directory this run wrote revises
    that directory's result to OVERWRITTEN, instead of leaving it reporting EXTRACTED
    at a path that now holds a file. The file collided with that directory, so
    ``collided_with`` names it, which joins to the directory's ``requested_path``."""
    archive = build([("dir", "x/", None), ("file", "x", b"file")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )

    directory, member = report.results
    assert directory.status is ExtractionStatus.OVERWRITTEN
    assert directory.path is None
    assert directory.requested_path == dest / "x"
    assert member.status is ExtractionStatus.EXTRACTED
    assert member.path == dest / "x"
    assert member.collided_with == dest / "x"
    assert (dest / "x").read_bytes() == b"file"


_DIRECTORY_THEN_FILE = {
    "explicit": [("dir", "x/", None), ("file", "x/f", b"in"), ("file", "x", b"file")],
    "implicit": [("file", "x/f", b"in"), ("file", "x", b"file")],
}


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
@pytest.mark.parametrize("shape", list(_DIRECTORY_THEN_FILE))
@pytest.mark.parametrize(
    ("overwrite", "status"),
    [
        (OverwritePolicy.ERROR, ExtractionStatus.FAILED),
        (OverwritePolicy.SKIP, ExtractionStatus.NOT_OVERWRITTEN),
        # The directory holds ``x/f``, so REPLACE does not remove it.
        (OverwritePolicy.REPLACE, ExtractionStatus.FAILED),
        (OverwritePolicy.RENAME, ExtractionStatus.EXTRACTED),
    ],
)
def test_file_over_a_directory_this_run_wrote_records_the_collision(
    tmp_path: Path,
    build,
    shape: str,
    overwrite: OverwritePolicy,
    status: ExtractionStatus,
) -> None:
    """A file member landing on a directory this run made, from a directory entry or
    as the parent of an earlier member, collided with it under every policy:
    ``collided_with`` names the directory, as it names a file this run wrote. The
    directory and what it holds are kept."""
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(build(_DIRECTORY_THEN_FILE[shape])),
        dest,
        overwrite=overwrite,
        on_problem="continue",
    )

    member = report.results[-1]
    assert member.member.name == "x"
    assert member.status is status
    assert member.requested_path == dest / "x"
    assert member.collided_with == dest / "x"
    if status is ExtractionStatus.EXTRACTED:
        assert member.path == dest / "x (1)"
    assert (dest / "x" / "f").read_bytes() == b"in"


@pytest.mark.parametrize("shape", list(_DIRECTORY_THEN_FILE))
def test_file_over_a_directory_this_run_wrote_is_no_collision_under_trusted(
    tmp_path: Path, shape: str
) -> None:
    """TRUSTED reports no collision event, for a directory as for a file."""
    report = open_and_extract(
        io.BytesIO(_tar_bytes(_DIRECTORY_THEN_FILE[shape])),
        tmp_path / "out",
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.SKIP,
    )
    member = report.results[-1]
    assert member.status is ExtractionStatus.NOT_OVERWRITTEN
    assert member.collided_with is None


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
def test_file_over_a_run_directory_names_the_directory_as_its_member_spelled_it(
    tmp_path: Path,
) -> None:
    """The only directory member reached ``d/x`` as ``s/x`` through the caller's
    ``s -> d``. ``collided_with`` is that member's ``path``, so it joins to its
    result, not the spelling the file member used."""
    archive = _tar_bytes(
        [
            ("dir", "d/", None),
            ("dir", "s/x/", None),
            ("file", "d/x", b"file"),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "d")
    report = open_and_extract(io.BytesIO(archive), dest, overwrite=OverwritePolicy.SKIP)
    directory, member = report.results[1:]
    assert directory.path == dest / "s" / "x"
    assert member.status is ExtractionStatus.NOT_OVERWRITTEN
    assert member.requested_path == dest / "d" / "x"
    assert member.collided_with == directory.path


def test_file_over_a_directory_already_there_is_no_collision(tmp_path: Path) -> None:
    """A directory that was in ``dest`` before the run is not this run's: the file
    meets it under SKIP with ``collided_with`` left ``None``."""
    dest = tmp_path / "out"
    (dest / "x").mkdir(parents=True)
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", "x", b"file")])),
        dest,
        overwrite=OverwritePolicy.SKIP,
    )
    (member,) = report.results
    assert member.status is ExtractionStatus.NOT_OVERWRITTEN
    assert member.collided_with is None


def test_file_over_a_directory_already_there_is_no_collision_after_a_merge(
    tmp_path: Path,
) -> None:
    """A directory member that merges into a directory already in ``dest`` reports
    it, but the directory is still the caller's: a file landing on it afterwards
    gets ``collided_with`` ``None``."""
    dest = tmp_path / "out"
    (dest / "x").mkdir(parents=True)
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("dir", "x/", None), ("file", "x", b"file")])),
        dest,
        overwrite=OverwritePolicy.SKIP,
        on_problem="continue",
    )
    directory, member = report.results
    assert directory.status is ExtractionStatus.EXTRACTED
    assert directory.path == dest / "x"
    assert member.status is ExtractionStatus.NOT_OVERWRITTEN
    assert member.collided_with is None


def test_replace_revises_a_directory_reached_through_the_archives_symlink(
    tmp_path: Path,
) -> None:
    """``s/sub/`` and ``d/sub/`` are one directory when the caller's ``s -> d`` is in
    ``dest``: removing it revises both results, not only the one spelled the way the
    replacing member spells it."""
    archive = _tar_bytes(
        [
            ("dir", "d/", None),
            ("dir", "s/sub/", None),
            ("dir", "d/sub/", None),
            ("file", "d/sub", b"file"),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "d")
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )

    top, via_link, direct, member = report.results
    assert via_link.status is ExtractionStatus.OVERWRITTEN
    assert direct.status is ExtractionStatus.OVERWRITTEN
    assert top.status is ExtractionStatus.EXTRACTED
    assert member.status is ExtractionStatus.EXTRACTED
    assert member.collided_with == direct.requested_path == dest / "d" / "sub"
    assert (dest / "d" / "sub").read_bytes() == b"file"


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_replace_keeps_a_case_variant_directory_that_is_still_there(
    tmp_path: Path, build
) -> None:
    """The casefolded key also covers ``X/`` beside ``x/`` on a case-sensitive
    filesystem. Removing ``x/`` must not revise ``X/``, which is still on disk."""
    dest = tmp_path / "out"
    dest.mkdir()
    if not case_sensitive(dest):
        pytest.skip(
            "needs a case-sensitive filesystem, where X/ and x/ are two entries"
        )
    archive = build([("dir", "X/", None), ("dir", "x/", None), ("file", "x", b"f")])
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    upper, lower, member = report.results
    assert lower.status is ExtractionStatus.OVERWRITTEN
    assert upper.status is ExtractionStatus.EXTRACTED
    assert (dest / "X").is_dir()
    assert member.status is ExtractionStatus.EXTRACTED
    assert member.collided_with == lower.requested_path == dest / "x"


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_replace_revises_a_case_variant_directory_it_removed(
    tmp_path: Path, build
) -> None:
    """On a case-insensitive filesystem ``x`` lands on the entry ``X/`` made, so
    removing it revises ``X/``. The casefolded collision key is what finds it."""
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where X/ and x are one entry")
    archive = build([("dir", "X/", None), ("file", "x", b"f")])
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    directory, member = report.results
    assert directory.status is ExtractionStatus.OVERWRITTEN
    assert directory.path is None
    assert member.status is ExtractionStatus.EXTRACTED
    assert (dest / "x").read_bytes() == b"f"


@pytest.mark.parametrize("build", [_tar_bytes, _zip_bytes], ids=["tar", "zip"])
def test_progress_during_a_replace_follows_the_directory_it_removed(
    tmp_path: Path, build
) -> None:
    """While ``x`` replaces the empty ``x/`` this run wrote, ``members_extracted`` no
    longer counts ``x/``: the revision happens before the write, and the intra-member
    reports used to carry a tally copied before it."""
    archive = build([("dir", "x/", None), ("file", "x", b"\0" * (3 << 20))])
    reports: list[tuple[str, int, int]] = []
    open_and_extract(
        io.BytesIO(archive),
        tmp_path / "out",
        overwrite=OverwritePolicy.REPLACE,
        on_progress=lambda p: reports.append(
            (p.member.name, p.member_bytes_written, p.members_extracted)
        ),
    )
    during = [r for r in reports[:-1] if r[0] == "x"]
    assert during, reports
    assert all(extracted == 0 for _, _, extracted in during), reports
    assert reports[-1] == ("x", 3 << 20, 1)


def test_requested_path_equals_path_for_normal_write(tmp_path: Path) -> None:
    archive = _tar_bytes([("file", "a.txt", b"x")])
    dest = tmp_path / "out"
    report = open_and_extract(io.BytesIO(archive), dest)
    result = report.results[0]
    assert result.requested_path == result.path == dest / "a.txt"


# --- Additional O2 edge cases (review follow-up) ---------------------------


def test_o2_casefold_collision_standard_replace_no_silent_merge(tmp_path: Path) -> None:
    # STANDARD collision-tracks exactly like STRICT (only TRUSTED defers).
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert sorted(p.name for p in dest.iterdir()) == ["README"]
    assert (dest / "README").read_bytes() == b"B"
    assert len(_overwritten(report)) == 1


def test_o7_sanitized_name_collides_with_literal_percent_name(tmp_path: Path) -> None:
    # A surrogateescape name sanitizes to caf%E9.txt, which must collide with a member
    # literally named caf%E9.txt (the sanitized spelling feeds the collision map).
    literal = "caf%E9.txt"
    surro = b"caf\xe9.txt".decode("utf-8", errors="surrogateescape")
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", encoding="utf-8", errors="surrogateescape"
    ) as tf:
        for nm, data in [(literal, b"A"), (surro, b"B")]:
            info = tarfile.TarInfo(nm)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(buf.getvalue()),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert sorted(p.name for p in dest.iterdir()) == ["caf%E9.txt"]
    assert len(_overwritten(report)) == 1
    # The member that won carries both signals: it was rewritten (presented_name is the
    # surrogateescape spelling) and it clobbered the literal-percent member.
    assert report.results[1].presented_name == surro
    assert report.results[0].status is ExtractionStatus.OVERWRITTEN


def test_o2_orphan_hardlink_honours_collision_map(tmp_path: Path) -> None:
    # Deferred (orphaned) hardlink recovery must not bypass the collision map: a hardlink
    # whose source is excluded is orphaned before its casefold-partner file is written, so
    # the second pass has to re-check the (now-populated) map instead of silently writing a
    # second casefold-equivalent file on a case-sensitive FS.
    archive = _tar_bytes(
        [
            ("file", "src.bin", b"data"),
            ("hard", "readme", "src.bin"),
            ("file", "README", b"other"),
        ]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            members=lambda m: (
                m.name != "src.bin"
            ),  # exclude the source -> readme orphans
        )
    # One casefold-equivalent file, not README + readme. The deferred link holds its
    # name from its place in archive order, so the later README replaces it there, as
    # it would replace the link had it been made in the first pass.
    assert sorted(p.name for p in dest.iterdir()) == ["readme"]
    assert (dest / "readme").read_bytes() == b"other"
    assert len(_overwritten(report)) == 1
    assert _overwritten(report)[0].member.name == "readme"


# A link whose source lost its name to an earlier member is held back for the second
# pass. It still holds its own name from its place in archive order, so a later member
# that collides with it meets the policy as it would meet the link already made.
_HELD_BACK_LINK_THEN_LATER_NAME = [
    ("file", "S", b"first-S"),
    ("file", "s", b"lost-s"),  # same key as S under STRICT: not written
    ("hard", "h", "s"),  # held back: s is not on disk
    ("file", "H", b"later-H"),  # same key as h
]


@pytest.mark.parametrize(
    ("overwrite", "files", "statuses"),
    [
        (
            OverwritePolicy.ERROR,
            {"S": b"first-S", "h": b"lost-s"},
            ["EXTRACTED", "FAILED", "EXTRACTED", "FAILED"],
        ),
        (
            OverwritePolicy.SKIP,
            {"S": b"first-S", "h": b"lost-s"},
            ["EXTRACTED", "NOT_OVERWRITTEN", "EXTRACTED", "NOT_OVERWRITTEN"],
        ),
        (
            OverwritePolicy.RENAME,
            {"S": b"first-S", "s (1)": b"lost-s", "h": b"lost-s", "H (1)": b"later-H"},
            ["EXTRACTED", "EXTRACTED", "EXTRACTED", "EXTRACTED"],
        ),
    ],
)
def test_a_held_back_link_keeps_its_name_from_a_later_member(
    tmp_path: Path, overwrite: OverwritePolicy, files: dict, statuses: list
) -> None:
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(_tar_bytes(_HELD_BACK_LINK_THEN_LATER_NAME))) as r:
        report = r.extract_all(dest, overwrite=overwrite, on_problem="continue")
    assert [r.status.name for r in report.results] == statuses
    assert {p.name: p.read_bytes() for p in dest.iterdir()} == files


def test_a_later_member_replaces_a_held_back_link(tmp_path: Path) -> None:
    # The link is never made: the later member replaces it, and the file it would
    # have replaced, as REPLACE in archive order would.
    archive = _tar_bytes(
        [
            ("file", "src.bin", b"data"),
            ("file", "h", b"first-h"),
            ("hard", "H", "src.bin"),  # held back: src.bin excluded
            ("file", "h", b"later-h"),
        ]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            members=lambda m: m.name != "src.bin",
        )
    assert [(r.member.name, r.status.name) for r in report.results] == [
        ("h", "SUPERSEDED"),
        ("H", "OVERWRITTEN"),
        ("h", "EXTRACTED"),
    ]
    assert {p.name: p.read_bytes() for p in dest.iterdir()} == {"h": b"later-h"}


def test_a_directory_beside_a_held_back_link_is_written(tmp_path: Path) -> None:
    # Directories take no part in the collision map, so `H/` beside the held-back
    # `h` is written, as it is beside a link already made.
    dest = tmp_path / "out"
    dest.mkdir()
    if not case_sensitive(dest):
        pytest.skip("needs a case-sensitive filesystem, where H/ and h are two entries")
    archive = _tar_bytes(
        [
            ("file", "S", b"first-S"),
            ("file", "s", b"lost-s"),
            ("hard", "h", "s"),
            ("dir", "H", None),
        ]
    )
    with open_archive(io.BytesIO(archive)) as reader:
        reader.extract_all(dest, on_problem="continue")
    assert sorted(p.name for p in dest.iterdir()) == ["H", "S", "h"]
    assert (dest / "h").read_bytes() == b"lost-s"


_HELD_BACK_LINK_SHAPES = {
    # A directory at the link's name: RENAME gives the directory the new name.
    "directory-at-name": [
        ("file", "src", b"d"),
        ("hard", "h", "src"),
        ("dir", "h", None),
    ],
    # A member under the link's name: it fails, as a file is in the way.
    "member-under-name": [
        ("file", "src", b"d"),
        ("hard", "h", "src"),
        ("file", "h/x", b"x"),
    ],
    # Two links of one key, then a later file of that key: under REPLACE the later
    # file wins, as in archive order.
    "two-links-then-file": [
        ("file", "src", b"d"),
        ("hard", "ab", "src"),
        ("hard", "AB", "src"),
        ("file", "Ab", b"later"),
    ],
    # The same name twice, then a directory there: the second link supersedes the
    # first and keeps the name.
    "repeated-name": [
        ("file", "src", b"d"),
        ("hard", "h", "src"),
        ("hard", "h", "src"),
        ("dir", "h", None),
    ],
    "later-name": [
        ("file", "src", b"d"),
        ("file", "S", b"first-S"),
        ("hard", "h", "src"),
        ("file", "H", b"later-H"),
    ],
    # Two links of one key whose sources come in the other order: the second pass
    # reaches the later link first, and the earlier one still keeps the name.
    "sources-in-the-other-order": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("hard", "X", "src2"),
        ("hard", "x", "src1"),
    ],
    # A link under the name of a later link, whose source comes second: the later
    # link's held name does not stop the earlier link's parent directory.
    "under-a-later-name": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("hard", "d/x", "src1"),
        ("hard", "d", "src2"),
    ],
    # The same, with the sources in the other order: the later link `d` waits
    # until the earlier `d/x` has been attempted.
    "under-a-later-name-sources-in-the-other-order": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("hard", "d/x", "src2"),
        ("hard", "d", "src1"),
    ],
    # A later symlink at a held link's parent: the made link creates the directory
    # `d` at its place, so the symlink `d` meets a directory, and the held link must
    # not be sent through the symlink into `e/` (it would replace `e/x`).
    "symlink-at-a-parent": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("dir", "e", None),
        ("hard", "d/X", "src2"),
        ("sym", "d", "e"),
        ("hard", "e/x", "src1"),
    ],
    # A held link under an earlier held link's name, then a directory that replaces
    # that link under REPLACE: the made link `d/x` failed at its place, as `d` was a
    # file there.
    "dir-replaces-a-held-parent": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("hard", "d", "src1"),
        ("hard", "d/x", "src2"),
        ("dir", "d", None),
    ],
    # The same when a later copy of the held link's name supersedes it.
    "held-parent-superseded-by-a-later-copy": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("file", "src3", b"three"),
        ("hard", "d", "src1"),
        ("hard", "d/x", "src2"),
        ("hard", "d", "src3"),
    ],
    # A held link over an empty directory replaces it at its place under REPLACE, as
    # the made link does, so the link under it then fails against its name.
    "held-link-over-a-directory-then-a-link-under-it": [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("dir", "d", None),
        ("hard", "d", "src1"),
        ("hard", "d/x", "src2"),
        ("file", "d", b"later"),
    ],
    # A held link under one of the archive's symlinks lands where the symlink led
    # at its place in archive order: a later file at the real directory meets it as
    # not empty, and a later symlink or file at the symlink's name does not move it.
    "under-a-symlink-then-a-file-at-its-directory": [
        ("file", "src", b"d"),
        ("dir", "e", None),
        ("sym", "s", "e"),
        ("hard", "s/X", "src"),
        ("file", "e", b"later"),
    ],
    "under-a-symlink-then-the-symlink-re-pointed": [
        ("file", "src", b"d"),
        ("dir", "e", None),
        ("dir", "f", None),
        ("sym", "s", "e"),
        ("hard", "s/X", "src"),
        ("sym", "s", "f"),
    ],
    "under-a-symlink-then-the-symlink-re-pointed-and-a-link-there": [
        ("file", "src", b"d"),
        ("file", "src2", b"t"),
        ("dir", "e", None),
        ("dir", "f", None),
        ("sym", "s", "e"),
        ("hard", "s/X", "src"),
        ("sym", "s", "f"),
        ("hard", "f/X", "src2"),
    ],
    "under-a-symlink-then-a-file-at-the-symlink": [
        ("file", "src", b"d"),
        ("dir", "e", None),
        ("sym", "s", "e"),
        ("hard", "s/X", "src"),
        ("file", "s", b"later"),
    ],
    # A link spelled through a symlink holds its name where it physically is: a
    # later member spelled without the symlink meets it there, as it would the made
    # link, and does not make a directory at its name.
    "under-a-symlink-then-a-link-under-its-name": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "e", None),
        ("sym", "s", "e"),
        ("hard", "s/d", "src1"),
        ("hard", "e/d/x", "src2"),
    ],
    "under-a-symlink-then-the-symlink-re-pointed-then-a-link-under-its-name": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "e", None),
        ("dir", "f", None),
        ("sym", "s", "e"),
        ("hard", "s/d", "src1"),
        ("sym", "s", "f"),
        ("hard", "e/d/x", "src2"),
    ],
    "under-a-symlink-then-a-link-and-a-file-under-its-name": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "e", None),
        ("sym", "s", "e"),
        ("hard", "s/d", "src1"),
        ("hard", "e/d/x", "src2"),
        ("file", "e/d", b"later"),
    ],
    "dir-then-a-link-over-it-under-a-symlink-then-a-link-under-it": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "e", None),
        ("sym", "s", "e"),
        ("dir", "e/d", None),
        ("hard", "s/d", "src1"),
        ("hard", "e/d/x", "src2"),
        ("file", "e/d", b"later"),
    ],
    # A held link superseded by a later copy of its name after the symlink on its
    # way was re-pointed: the earlier copy, made where the symlink first led, is
    # taken back as the made one is.
    "under-a-symlink-superseded-after-a-re-point": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "e", None),
        ("dir", "f", None),
        ("sym", "s", "e"),
        ("hard", "s/X", "src1"),
        ("sym", "s", "f"),
        ("hard", "s/X", "src2"),
    ],
    # A held link over an empty directory, then the same directory again, then a
    # link under it.
    "over-a-directory-then-the-directory-again-then-a-link-under-it": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "d", None),
        ("hard", "d", "src1"),
        ("dir", "d", None),
        ("hard", "d/x", "src2"),
    ],
    # A held link over a directory that holds an earlier held link: the made link
    # meets a directory that is not empty, so it never gets the name, and a later
    # directory and a file under it are written.
    "over-a-directory-holding-a-held-link-then-the-directory-again": [
        ("file", "src1", b"1"),
        ("file", "src2", b"2"),
        ("dir", "d", None),
        ("hard", "d/y", "src1"),
        ("hard", "d", "src2"),
        ("dir", "d", None),
        ("hard", "d/x", "src1"),
        ("file", "d/z", b"z"),
    ],
    # A held link over one of the archive's symlinks to a directory: under REPLACE
    # the made link replaces the symlink at its place, so a later file under it is
    # not written through the symlink.
    "over-a-symlink-to-a-directory-then-a-file-under-it": [
        ("file", "src1", b"1"),
        ("dir", "e", None),
        ("dir", "b", None),
        ("sym", "b/d", "../e"),
        ("sym", "a", "b"),
        ("hard", "a/d", "src1"),
        ("file", "a/d/x", b"x"),
    ],
    # A link under a directory reached through one of the archive's symlinks, then
    # a directory at the symlink's name: under REPLACE the directory replaces the
    # symlink, and the placeholder stays where the symlink led (`b/x/y`).
    "under-a-symlink-then-a-directory-at-the-symlink": [
        ("file", "src1", b"1"),
        ("dir", "b", None),
        ("sym", "a", "b"),
        ("hard", "a/x/y", "src1"),
        ("dir", "a", None),
    ],
    # A directory under another case of a held link's name: it meets the link's
    # name as it meets the made link, whether or not the filesystem folds case.
    "a-directory-under-another-case": [
        ("file", "src", b"d"),
        ("hard", "h", "src"),
        ("dir", "H", None),
    ],
    # The same with no symlink: the held link's parent is there before the later
    # file under it, as the made link's is.
    "file-under-a-parent": [
        ("file", "src", b"d"),
        ("hard", "d/h", "src"),
        ("file", "d", b"later"),
    ],
}


@pytest.mark.parametrize("re_point", [False, True])
@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_a_file_written_through_a_symlink_is_the_runs_own(
    tmp_path: Path, overwrite: OverwritePolicy, re_point: bool
) -> None:
    # `s/f` written through the caller's `s -> e` is the file at `e/f`: a later
    # `e/f/x` fails against it as it would against `e/f` written by that name, under
    # every policy, rather than meeting it as the caller's file. It still does after
    # the archive's `s -> f` replaces the caller's link (REPLACE), when `s/f` no
    # longer leads there.
    archive = _tar_bytes(
        [
            ("dir", "e", None),
            ("dir", "f", None),
            ("file", "s/f", b"mine"),
            *([("sym", "s", "f")] if re_point else []),
            ("file", "e/f/x", b"later"),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "e")
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(dest, overwrite=overwrite, on_problem="continue")
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["s/f"] is ExtractionStatus.EXTRACTED
    assert statuses["e/f/x"] is ExtractionStatus.FAILED
    assert (dest / "e" / "f").read_bytes() == b"mine"


@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_a_held_link_over_a_callers_symlink_meets_it_at_its_place(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    # The caller's `d -> e` is at the held link's name. The made link meets it at
    # its place, so a later `d/x` is not written through it into `e/`.
    archive = _tar_bytes(
        [("file", "src1", b"1"), ("hard", "d", "src1"), ("file", "d/x", b"x")]
    )
    runs = {}
    for held in (False, True):
        dest = tmp_path / ("held" if held else "made")
        (dest / "e").mkdir(parents=True)
        (dest / "d").symlink_to("e", target_is_directory=True)
        with open_archive(io.BytesIO(archive)) as reader:
            report = reader.extract_all(
                dest,
                overwrite=overwrite,
                on_problem="continue",
                members=(lambda m: not m.name.startswith("src")) if held else None,
            )
        statuses = [
            (r.member.name, r.status.name)
            for r in report.results
            if not r.member.name.startswith("src")
        ]
        runs[held] = (statuses, sorted(os.listdir(dest / "e")))
    assert runs[True] == runs[False]


def test_a_copy_superseded_after_a_re_point_is_taken_back(tmp_path: Path) -> None:
    # The first `s/X` is written through the caller's `s -> e`. The archive's own
    # `s -> f` then replaces that link, so the second `s/X` goes through a symlink
    # this run created and is refused. It still supersedes the first copy, which is
    # removed from `e/X`, where it was written, though `s/X` now leads to `f/X`.
    archive = _tar_bytes(
        [
            ("dir", "e", None),
            ("dir", "f", None),
            ("file", "s/X", b"first"),
            ("sym", "s", "f"),
            ("file", "s/X", b"second"),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "e")
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    statuses = [(r.member.name, r.status) for r in report.results]
    assert statuses[2:] == [
        ("s/X", ExtractionStatus.SUPERSEDED),
        ("s", ExtractionStatus.EXTRACTED),
        ("s/X", ExtractionStatus.BLOCKED),
    ]
    assert not (dest / "e" / "X").exists()
    assert not (dest / "f" / "X").exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("kind", ["file", "dir"])
@pytest.mark.parametrize("outside", [False, True], ids=["inside", "outside"])
def test_taking_back_a_copy_leaves_the_directory_its_name_leads_to_now(
    tmp_path: Path, kind: str, streaming: bool, outside: bool
) -> None:
    # The first `s/X` is written to `e/X` through the caller's `s -> e`. The
    # archive's `s` then re-points the name, to `f` in the destination or, under
    # TRUSTED, to a directory outside it. There `X` is an empty directory the run
    # never wrote. Taking back the first copy removes it from `e/X` and leaves that
    # directory alone.
    if outside and sys.platform == "win32":
        pytest.skip("a link target with a drive letter is refused on every OS")
    there = tmp_path / "outside" if outside else tmp_path / "out" / "f"
    (there / "X").mkdir(parents=True)
    payload = b"first" if kind == "file" else None
    archive = _tar_bytes(
        [
            (kind, "s/X", payload),
            ("sym", "s", str(there) if outside else "f"),
            (kind, "s/X", payload),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "e")
    (dest / "e").mkdir()
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
            policy=ExtractionPolicy.TRUSTED if outside else ExtractionPolicy.STANDARD,
        )
    assert [r.status for r in report.results] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.BLOCKED,
    ]
    assert (there / "X").is_dir()
    assert not (dest / "e" / "X").exists()


@_posix_perms
@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_taking_back_a_copy_keeps_the_metadata_of_the_directory_its_name_leads_to(
    tmp_path: Path, streaming: bool
) -> None:
    # `f/X` is the archive's own directory. The first `s/X/` lands in `e/X` through
    # the caller's `s -> e`; `s` is then re-pointed to `f`, and the second `s/X/`
    # supersedes the first. Taking it back drops `e/X`'s deferred metadata, not
    # `f/X`'s, which still gets its stored mode and mtime.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, kind, target in [
            ("f/X", tarfile.DIRTYPE, ""),
            ("s/X", tarfile.DIRTYPE, ""),
            ("s", tarfile.SYMTYPE, "f"),
            ("s/X", tarfile.DIRTYPE, ""),
        ]:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = target
            info.mode = 0o700 if kind == tarfile.DIRTYPE else 0o777
            info.mtime = _DIR_MTIME
            t.addfile(info)
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "e")
    (dest / "e").mkdir()
    with open_archive(io.BytesIO(buf.getvalue()), streaming=streaming) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
            policy=ExtractionPolicy.STANDARD,
        )
    assert [r.status for r in report.results][1:] == [
        ExtractionStatus.SUPERSEDED,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.BLOCKED,
    ]
    assert not (dest / "e" / "X").exists()
    st = (dest / "f" / "X").stat()
    assert st.st_mode & 0o7777 == 0o700
    assert int(st.st_mtime) == _DIR_MTIME


@pytest.mark.parametrize(
    "shape",
    [
        [("dir", "b", None), ("file", "b", b"f"), ("hard", "b", "b")],
        [("sym", "a", "c"), ("file", "A", b"f"), ("hard", "A", "A")],
    ],
    ids=["over-a-directory", "over-another-case"],
)
def test_a_streamed_link_with_no_source_is_skipped_where_random_access_skips_it(
    tmp_path: Path, shape: list[tuple[str, str, object]]
) -> None:
    # The link's source was never written, so a forward-only stream cannot make it.
    # The name is taken, so SKIP skips the link in random access, and it does here
    # too rather than failing it for its source.
    archive = _tar_bytes(shape)
    runs = {}
    for streaming in (False, True):
        dest = tmp_path / ("stream" if streaming else "random")
        with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
            report = reader.extract_all(
                dest, overwrite=OverwritePolicy.SKIP, on_problem="continue"
            )
        runs[streaming] = [(r.member.name, r.status.name) for r in report.results]
    assert runs[True] == runs[False]
    assert runs[True][-1][1] == "NOT_OVERWRITTEN"


@pytest.mark.parametrize("held", [False, True])
def test_a_link_source_replaced_under_another_spelling_is_not_linked_to(
    tmp_path: Path, held: bool
) -> None:
    # On a case-insensitive filesystem a member `a` replaces the file at `A` without
    # naming `A`. Here the filter stands in for that member: it replaces `A` before
    # `b` is handled, with a file or a directory (the next test does it with an
    # archive member, through a symlink). `b` then gets `src1`'s bytes, not the new
    # file's, and when `A` held the only copy (a placeholder, `src1` excluded) `b` is
    # held back in its turn rather than failing.
    archive = _tar_bytes(
        [
            ("file", "src1", b"1"),
            ("hard", "A", "src1"),
            ("file", "c", b"c"),
            ("hard", "b", "src1"),
        ]
    )
    dest = tmp_path / "out"

    def replace_a(member: ArchiveMember) -> ArchiveMember:
        if member.name == "b":
            (dest / "A").unlink()
            if held:
                (dest / "A").mkdir()
            else:
                (dest / "A").write_bytes(b"other")
        return member

    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            filter=replace_a,
            members=(lambda m: m.name != "src1") if held else None,
            on_problem="continue",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["b"] is ExtractionStatus.EXTRACTED
    assert (dest / "b").read_bytes() == b"1"


@pytest.mark.parametrize("held", [False, True])
def test_a_link_onto_an_older_replaced_source_path_gets_the_source_bytes(
    tmp_path: Path, held: bool
) -> None:
    # As above, the filter replaces `A` the way a case variant would, but `B`, a
    # newer path of the same source, is still in place. The link `X`, renamed to
    # `A`, lands on the replaced path: it gets `src1`'s bytes, not the replacement's.
    archive = _tar_bytes(
        [
            ("file", "src1", b"1"),
            ("hard", "A", "src1"),
            ("hard", "B", "src1"),
            ("file", "c", b"c"),
            ("hard", "X", "src1"),
        ]
    )
    dest = tmp_path / "out"

    def replace_a(member: ArchiveMember) -> ArchiveMember:
        if member.name == "X":
            (dest / "A").unlink()
            (dest / "A").write_bytes(b"other")
            return member.replace(name="A")
        return member

    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            filter=replace_a,
            overwrite=OverwritePolicy.REPLACE,
            members=(lambda m: m.name != "src1") if held else None,
            on_problem="continue",
        )
    assert report.results[-1].status is ExtractionStatus.EXTRACTED
    assert (dest / "A").read_bytes() == b"1"
    assert (dest / "B").read_bytes() == b"1"


def test_a_link_source_replaced_by_a_folded_name_through_a_symlink_is_not_linked_to(
    tmp_path: Path,
) -> None:
    # On any filesystem: STRICT folds `s/A` and `s/a` onto one name, so `s/a` is
    # written over `d/A`, the file `s/A` was written to through the caller's symlink
    # `s -> d`. The source record keyed by `s/A` must not survive that: `s/h` gets
    # `s/A`'s bytes, not `s/a`'s.
    archive = _tar_bytes(
        [
            ("file", "s/A", b"ORIGINAL"),
            ("file", "s/a", b"OTHER"),
            ("hard", "s/h", "s/A"),
        ]
    )
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    os.symlink("d", dest / "s")
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.STRICT,
            on_problem="continue",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["s/h"] is ExtractionStatus.EXTRACTED, statuses
    assert (dest / "d" / "h").read_bytes() == b"ORIGINAL"


def test_a_placeholder_whose_spelling_stops_reaching_it_is_still_filled(
    tmp_path: Path,
) -> None:
    # `a/x` is written through the caller's symlink `a -> .`, so its placeholder is
    # `x`. A file `a` then replaces the symlink: the spelling `a/x` no longer reaches
    # `x`, but `x` is still the placeholder, and the second pass fills it. The link
    # `a` finds no path to link to and is held back in its turn.
    archive = _tar_bytes(
        [
            ("file", "src1", b"1"),
            ("hard", "a/x", "src1"),
            ("file", "a", b"f"),
            ("hard", "a", "src1"),
        ]
    )
    dest = tmp_path / "out"
    dest.mkdir()
    os.symlink(".", dest / "a")
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=ExtractionPolicy.TRUSTED,
            members=lambda m: m.name != "src1",
            on_problem="continue",
        )
    statuses = [(r.member.name, r.status) for r in report.results]
    assert statuses[-1] == ("a", ExtractionStatus.EXTRACTED), statuses
    assert (dest / "x").read_bytes() == b"1"
    assert (dest / "a").read_bytes() == b"1"


@pytest.mark.parametrize("held", [False, True])
def test_a_link_fan_out_checks_one_source_path_per_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    # n links to one source record n paths. Checking every recorded path for a
    # replaced file before each link would make n² checks; the newest path links, so
    # each link checks one, and the held run's second pass the same.
    n = 200
    archive = _tar_bytes(
        [("file", "src1", b"1")] + [("hard", f"l{i}", "src1") for i in range(n)]
    )
    calls = 0
    original = ExtractionCoordinator._source_path_current

    def counting(self: ExtractionCoordinator, path: Path) -> bool:
        nonlocal calls
        calls += 1
        return original(self, path)

    monkeypatch.setattr(ExtractionCoordinator, "_source_path_current", counting)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest, members=(lambda m: m.name != "src1") if held else None
        )
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert (dest / f"l{n - 1}").read_bytes() == b"1"
    assert calls <= 4 * n


@pytest.mark.parametrize(
    ("specs", "excluded"),
    [
        ([("file", "A", b"f0"), ("file", "a/x", b"x")], None),
        ([("file", "A", b"f0"), ("hard", "a/x", "A")], None),
        (
            [
                ("file", "src1", b"1"),
                ("file", "A", b"f0"),
                ("hard", "a", "src1"),
                ("hard", "a/x", "src1"),
            ],
            None,
        ),
        (
            [
                ("file", "src1", b"1"),
                ("file", "A", b"f0"),
                ("hard", "a", "src1"),
                ("hard", "a/x", "src1"),
            ],
            "src1",
        ),
    ],
    ids=["file", "link", "made", "held"],
)
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_case_variant_parent_of_a_file_the_run_wrote_is_not_replaced(
    tmp_path: Path,
    specs: list[tuple],
    excluded: str | None,
    policy: ExtractionPolicy,
) -> None:
    # On a case-insensitive filesystem only. `a` reaches the file the run wrote at
    # `A`, so `a/x` meets it as a file this archive extracted, as it would meet `a`
    # on a case-sensitive one: the member fails and the file stays, rather than
    # REPLACE removing it as if the caller had put it there.
    if case_sensitive(tmp_path):
        pytest.skip("needs a case-insensitive filesystem")
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(_tar_bytes(specs))) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            policy=policy,
            members=(lambda m: m.name != excluded) if excluded else None,
            on_problem="continue",
        )
    last = report.results[-1]
    assert (last.member.name, last.status) == ("a/x", ExtractionStatus.FAILED)
    assert "already extracted from this archive" in str(last.error)
    assert (dest / "A").is_file()
    assert all(r.status is not ExtractionStatus.FAILED for r in report.results[:-1]), (
        report.results
    )


def test_a_held_link_is_filled_where_it_was_made_not_in_a_callers_empty_file(
    tmp_path: Path,
) -> None:
    # The placeholder for `s/X` is made at `e/X`, through the caller's `s -> e`. The
    # archive's `s -> f` then replaces that link, and the caller has an empty `X` of
    # their own in `f`: the second pass fills `e/X` and leaves the caller's file
    # alone, though both are empty files at `s/X`.
    archive = _tar_bytes(
        [
            ("file", "src", b"data"),
            ("dir", "e", None),
            ("dir", "f", None),
            ("hard", "s/X", "src"),
            ("sym", "s", "f"),
        ]
    )
    dest = tmp_path / "out"
    _callers_symlink(dest, "s", "e")
    (dest / "f").mkdir(parents=True)
    (dest / "f" / "X").write_bytes(b"")
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
            members=lambda m: m.name != "src",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["s/X"] is ExtractionStatus.EXTRACTED
    assert (dest / "e" / "X").read_bytes() == b"data"
    assert (dest / "f" / "X").read_bytes() == b""


@pytest.mark.parametrize("stopped_first", [False, True], ids=["fill", "after-a-stop"])
def test_a_fill_that_meets_an_always_stop_limit_leaves_no_empty_link(
    tmp_path: Path, stopped_first: bool
) -> None:
    # The byte cap stops the run while the second pass fills `h` and `h2`. Their
    # empty placeholders are removed: no empty file stands for a link not made.
    # With `big` after `h`, the first pass stops there and the fill meets the cap.
    specs = [("file", "s", b"s" * 1000), ("file", "a", b"a" * 1000)]
    specs.append(("hard", "h", "s"))
    if stopped_first:
        specs.append(("file", "big", b"b" * 1000))
    else:
        specs.append(("hard", "h2", "s"))
    dest = tmp_path / "out"
    with (
        open_archive(io.BytesIO(_tar_bytes(specs))) as reader,
        pytest.raises(AlwaysStopResourceLimitError),
    ):
        reader.extract_all(
            dest,
            limits=ExtractionLimits(max_extracted_bytes=1500),
            members=lambda m: m.name != "s",
        )
    assert sorted(p.name for p in dest.iterdir()) == ["a"]


def test_a_held_link_counts_as_one_entry(tmp_path: Path) -> None:
    # The link is counted as an entry when its placeholder is placed. The fill
    # that reads its excluded source writes no entry of its own, so one selected
    # link finishes under max_entries=1, as one selected file does.
    archive = _tar_bytes([("file", "src", b"hello-entries"), ("hard", "lnk", "src")])
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            members=lambda m: m.name != "src",
            limits=ExtractionLimits(max_entries=1),
        )
    assert [(r.member.name, r.status) for r in report.results] == [
        ("lnk", ExtractionStatus.EXTRACTED)
    ]
    assert (dest / "lnk").read_bytes() == b"hello-entries"


def test_a_placeholder_whose_stat_fails_fails_its_link_and_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The stat of `h`'s fresh placeholder fails (injected). `h` fails, its empty
    # file is removed, and `h2` is not linked to it: `h2` gets the placeholder that
    # the second pass fills.
    archive = _tar_bytes(
        [("file", "s", b"0123456789"), ("hard", "h", "s"), ("hard", "h2", "s")]
    )
    hold = ExtractionCoordinator._hold

    def failing_hold(self: ExtractionCoordinator, *args: object) -> None:
        if cast(Path, args[-1]).name != "h":
            return hold(self, *args)  # type: ignore[arg-type]

        def lstat(path: object, *a: object, **kw: object) -> os.stat_result:
            raise OSError(errno.EIO, "injected")

        with monkeypatch.context() as m:
            m.setattr(extraction_module.os, "lstat", lstat)
            return hold(self, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(ExtractionCoordinator, "_hold", failing_hold)
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest, on_problem="continue", members=lambda m: m.name != "s"
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses == {
        "h": ExtractionStatus.FAILED,
        "h2": ExtractionStatus.EXTRACTED,
    }
    assert sorted(p.name for p in dest.iterdir()) == ["h2"]
    assert (dest / "h2").read_bytes() == b"0123456789"


def test_a_held_link_over_a_callers_symlink_is_filled_when_the_run_stops(
    tmp_path: Path,
) -> None:
    # Under REPLACE the held link `d` replaces the caller's `d -> e` at its place. A
    # later failure stops the run, and the placeholder is still filled at `d`, not
    # written through a symlink into `e/`.
    archive = _tar_bytes(
        [("file", "src", b"data"), ("hard", "d", "src"), ("hard", "z", "missing")]
    )
    dest = tmp_path / "out"
    (dest / "e").mkdir(parents=True)
    (dest / "d").symlink_to("e", target_is_directory=True)
    with (
        open_archive(io.BytesIO(archive)) as reader,
        pytest.raises(LinkTargetNotFoundError),
    ):
        reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="stop",
            members=lambda m: m.name != "src",
        )
    assert not (dest / "d").is_symlink()
    assert (dest / "d").read_bytes() == b"data"
    assert list((dest / "e").iterdir()) == []


def _extracted(dest: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(dest).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in sorted(dest.rglob("*"))
        if not p.name.startswith("src")
    }


@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
@pytest.mark.parametrize("shape", list(_HELD_BACK_LINK_SHAPES))
def test_a_held_back_link_extracts_as_a_made_one(
    tmp_path: Path, shape: str, overwrite: OverwritePolicy
) -> None:
    # A link whose source is excluded is made in a second pass, but the members
    # after it meet it as they would the link made at its place in archive order.
    archive = _tar_bytes(_HELD_BACK_LINK_SHAPES[shape])
    runs = {}
    for held in (False, True):
        dest = tmp_path / ("held" if held else "made")
        with open_archive(io.BytesIO(archive)) as reader:
            report = reader.extract_all(
                dest,
                overwrite=overwrite,
                on_problem="continue",
                members=(lambda m: not m.name.startswith("src")) if held else None,
            )
        statuses = [
            (
                r.member.name,
                r.status.name,
                None if r.path is None else r.path.relative_to(dest).as_posix(),
            )
            for r in report.results
            if not r.member.name.startswith("src")
        ]
        runs[held] = (statuses, _extracted(dest))
    assert runs[True] == runs[False]


def _held_and_made(
    tmp_path: Path,
    entries: list,
    *,
    on_problem: str,
    existing: dict[str, bytes] | None = None,
) -> dict[bool, tuple[object, dict[str, bytes | None]]]:
    """Extract ``entries`` with every ``src*`` member excluded (held) and selected
    (made), each into a destination that holds ``existing``, under ``ERROR``. Each
    run gives its statuses, or the error and the member it names, and what is on
    disk."""
    archive = _tar_bytes(entries)
    runs: dict[bool, tuple[object, dict[str, bytes | None]]] = {}
    for held in (False, True):
        dest = tmp_path / ("held" if held else "made")
        dest.mkdir()
        for name, data in (existing or {}).items():
            (dest / name).write_bytes(data)
        outcome: object
        with open_archive(io.BytesIO(archive)) as reader:
            try:
                report = reader.extract_all(
                    dest,
                    overwrite=OverwritePolicy.ERROR,
                    on_problem=on_problem,  # type: ignore[arg-type]
                    members=(
                        (lambda m: not m.name.startswith("src")) if held else None
                    ),
                )
            except ExtractionError as exc:
                outcome = ("raised", exc.member_name)
            else:
                outcome = [
                    (r.member.name, r.status.name)
                    for r in report.results
                    if not r.member.name.startswith("src")
                ]
        runs[held] = (outcome, _extracted(dest))
    return runs


@pytest.mark.parametrize(
    "entries",
    [
        [
            ("file", "src1", b"one"),
            ("file", "src2", b"two"),
            ("hard", "X", "src2"),
            ("hard", "x", "src1"),
        ],
        [
            ("file", "src1", b"one"),
            ("file", "src2", b"two"),
            ("hard", "d", "src2"),
            ("hard", "d/x", "src1"),
        ],
        [
            ("file", "src1", b"one"),
            ("file", "src2", b"two"),
            ("hard", "d/x", "src1"),
            ("hard", "d", "src2"),
        ],
    ],
    ids=["same-key", "under-the-name", "under-a-later-name"],
)
def test_a_held_back_link_stops_where_a_made_one_does(
    tmp_path: Path, entries: list
) -> None:
    # Under OnProblem.STOP the run stops at the same member as the made run, and the
    # links that interact with it are made as in archive order, whatever order
    # their sources come in. A later link that does not interact with that member
    # can already be made when the run stops, so each shape here holds only links
    # that interact.
    runs = _held_and_made(tmp_path, entries, on_problem="stop")
    assert runs[True] == runs[False]
    assert runs[True][0][0] == "raised"


def test_a_superseded_held_back_link_frees_its_renamed_name(tmp_path: Path) -> None:
    # Under RENAME the first copy of `a` is given `a (1)`, then a later copy of `a`
    # supersedes it. The name it took is free again, so the later copy gets
    # `a (1)` too, as when the first copy was made.
    archive = _tar_bytes(
        [
            ("file", "src1", b"one"),
            ("file", "src2", b"two"),
            ("file", "A", b"A"),
            ("hard", "a", "src2"),
            ("hard", "a", "src1"),
        ]
    )
    runs = {}
    for held in (False, True):
        dest = tmp_path / ("held" if held else "made")
        with open_archive(io.BytesIO(archive)) as reader:
            report = reader.extract_all(
                dest,
                overwrite=OverwritePolicy.RENAME,
                members=(lambda m: not m.name.startswith("src")) if held else None,
            )
        paths = [
            (r.member.name, r.status.name, r.path and r.path.name)
            for r in report.results
            if not r.member.name.startswith("src")
        ]
        runs[held] = (paths, _extracted(dest))
    assert runs[True] == runs[False]
    assert runs[True][1] == {"A": b"A", "a (1)": b"one"}


def test_a_held_back_link_that_fails_gives_its_name_back(tmp_path: Path) -> None:
    # The earliest link of a name fails on a file already there. The later
    # spellings of the name are then tried as they are after a made link fails.
    entries = [
        ("file", "src1", b"one"),
        ("file", "src2", b"two"),
        ("file", "src3", b"three"),
        ("hard", "Readme", "src3"),
        ("hard", "readme", "src2"),
        ("hard", "README", "src1"),
    ]
    runs = _held_and_made(
        tmp_path, entries, on_problem="continue", existing={"Readme": b"mine"}
    )
    assert runs[True] == runs[False]


def test_o2_orphan_hardlink_collision_split_under_trusted(tmp_path: Path) -> None:
    # TRUSTED defers: readme and README are distinct on a case-sensitive FS, so the orphan
    # recovery writes both. Elsewhere README replaced the link. No collision event
    # either way.
    archive = _tar_bytes(
        [
            ("file", "src.bin", b"data"),
            ("hard", "readme", "src.bin"),
            ("file", "README", b"other"),
        ]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            policy=ExtractionPolicy.TRUSTED,
            overwrite=OverwritePolicy.REPLACE,
            members=lambda m: m.name != "src.bin",
            on_problem="continue",
        )
    assert [r.collided_with for r in report.results] == [None, None]
    assert [r.member.name for r in _overwritten(report)] == (
        [] if case_sensitive(dest) else ["readme"]
    )


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
def test_o2_hardlink_folded_onto_its_own_source(
    tmp_path: Path, streaming: bool
) -> None:
    # `A` folds onto `a` under STRICT and STANDARD, so REPLACE routes the link onto the
    # path its own source was written to. The link wins that path as any later member
    # would: the source is revised to OVERWRITTEN, and the file keeps its content.
    archive = _tar_bytes([("file", "a", b"data"), ("hard", "A", "a")])
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    assert [(r.member.name, r.status) for r in report.results] == [
        ("a", ExtractionStatus.OVERWRITTEN),
        ("A", ExtractionStatus.EXTRACTED),
    ]
    assert report.results[1].path == dest / "a"
    assert sorted(p.name for p in dest.iterdir()) == ["a"]
    assert (dest / "a").read_bytes() == b"data"


@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_duplicate_hardlink_name_under_replace_leaves_no_temp(
    tmp_path: Path, streaming: bool, policy: ExtractionPolicy
) -> None:
    # The first `b` is superseded and parked at its name, which keeps the source's
    # inode but is no longer a recorded source path. The second `b` is then linked
    # onto another name of the same file, where rename(2) does nothing; the temp
    # name was left behind.
    archive = _tar_bytes(
        [("file", "a", b"data"), ("hard", "b", "a"), ("hard", "b", "a")]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        report = reader.extract_all(
            dest,
            policy=policy,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    assert [(r.member.name, r.status) for r in report.results] == [
        ("a", ExtractionStatus.EXTRACTED),
        ("b", ExtractionStatus.SUPERSEDED),
        ("b", ExtractionStatus.EXTRACTED),
    ]
    assert sorted(p.name for p in dest.iterdir()) == ["a", "b"]
    assert os.path.samefile(dest / "a", dest / "b")


def test_o2_orphan_hardlinks_folded_onto_each_other(tmp_path: Path) -> None:
    # The second pass writes the excluded source's content at `L`; `l` folds onto it.
    # Under REPLACE `l` takes that path, and `L` is revised to OVERWRITTEN.
    archive = _tar_bytes(
        [("file", "src", b"data"), ("hard", "L", "src"), ("hard", "l", "src")]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            members=["L", "l"],
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    assert [(r.member.name, r.status) for r in report.results] == [
        ("L", ExtractionStatus.OVERWRITTEN),
        ("l", ExtractionStatus.EXTRACTED),
    ]
    assert report.results[1].path == dest / "L"
    assert sorted(p.name for p in dest.iterdir()) == ["L"]
    assert (dest / "L").read_bytes() == b"data"


# ---------------------------------------------------------------------------
# Bidi override/isolate names are refused; directional marks are not
# ---------------------------------------------------------------------------


def _tar_with_member(path: Path, name: str, *, link_target: str | None = None) -> Path:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        if link_target is None:
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"abc"))
        else:
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = link_target
            tar.addfile(info)
    path.write_bytes(buf.getvalue())
    return path


@pytest.mark.parametrize(
    "name",
    ["invoice\u202ecod.exe", "a\u2066b.txt", "x\u202ay", "z\u202c.bin"],
    ids=["rlo", "lri", "lre", "pdf"],
)
@pytest.mark.parametrize("policy", [ExtractionPolicy.STRICT, ExtractionPolicy.STANDARD])
def test_bidi_override_name_is_refused_by_default(
    name: str, policy: ExtractionPolicy, tmp_path: Path
) -> None:
    """The reordering controls make a name display as something it is not.

    Refused at the default policy and at `STANDARD`. Like every other name rejection it
    is a `BLOCKED` result in the report, which `open_and_extract` returns because it runs
    with `OnProblem.CONTINUE`.
    """
    src = _tar_with_member(tmp_path / "a.tar", name)
    dest = tmp_path / "out"
    report = open_and_extract(src, dest, policy=policy)
    (result,) = report.results
    assert result.status is ExtractionStatus.BLOCKED
    assert not list(dest.rglob("*"))


@pytest.mark.parametrize(
    "name",
    ["invoice\u202ecod.exe", "a\u2066b.txt", "x\u202ay", "z\u202c.bin"],
    ids=["rlo", "lri", "lre", "pdf"],
)
def test_bidi_override_name_extracts_under_trusted(name: str, tmp_path: Path) -> None:
    """`TRUSTED` lets a deceptive name through, deliberately (ADR 0017).

    The rejection is **policy-keyed**, not universal, and this is the half that says so.
    Unlike everything in `check_universal` — traversal, absolute paths, NUL, a device
    node — the write itself is completely safe here: the file lands inside `dest` under
    exactly its stored bytes, and only a human reading the directory afterwards is
    misled. `ExtractionPolicy` is the axis that owns name rejection, and `TRUSTED`
    already means "faithful bytes, no name rejection or rewrite".

    Without this, a caller who genuinely wants the bytes — a mirroring tool, a format
    converter, a forensic extract — has no route at any policy, which is what ADR 0013
    rejected for unrepresentable names ("extracting beats refusing").
    """
    src = _tar_with_member(tmp_path / "a.tar", name)
    dest = tmp_path / "out"
    report = open_and_extract(src, dest, policy=ExtractionPolicy.TRUSTED)
    (result,) = report.results
    assert result.status is ExtractionStatus.EXTRACTED
    assert (dest / name).is_file()  # faithful bytes: stored name, unmodified


@pytest.mark.parametrize(
    "name", ["invoice\u202ecod.exe", "a\u2066b.txt"], ids=["rlo", "lri"]
)
def test_apply_name_policy_rejects_bidi_override(name: str, tmp_path: Path) -> None:
    """The typed error itself, at the boundary that produces it.

    `apply_name_policy`, not `check_universal`: the check is policy-keyed (ADR 0017), so
    it lives with the other name-safety rules rather than with the path-escape ones.
    Pinned at this boundary so a move back to `check_universal` — which would silently
    re-break `TRUSTED` — fails here.
    """
    from archivey.exceptions import FilterRejectionError
    from archivey.internal.filters import apply_name_policy

    check_universal(_member(name), tmp_path)  # not a universal violation
    with pytest.raises(FilterRejectionError, match="^Bidirectional override"):
        apply_name_policy(_member(name), ExtractionPolicy.STRICT)
    assert (
        apply_name_policy(_member(name), ExtractionPolicy.TRUSTED).name == name
    )  # unchanged


def test_bidi_override_in_a_symlink_target_is_refused(tmp_path: Path) -> None:
    """The same disguise with an extra hop: a plausible-looking target on disk."""
    from archivey.exceptions import FilterRejectionError
    from archivey.internal.filters import apply_name_policy

    member = _member("link", type=MemberType.SYMLINK, link_target="rea\u202edm.txt")
    check_universal(member, tmp_path)  # not a universal violation
    with pytest.raises(FilterRejectionError):
        apply_name_policy(member, ExtractionPolicy.STRICT)

    src = _tar_with_member(tmp_path / "a.tar", "link", link_target="rea\u202edm.txt")
    dest = tmp_path / "out"
    report = open_and_extract(src, dest)
    assert report.results[0].status is ExtractionStatus.BLOCKED
    assert not list(dest.rglob("*"))


@pytest.mark.parametrize(
    "name",
    ["\u200fdoc.pdf", "\u200etotal-2024.txt", "\u061cفهرس.txt"],
    ids=["rlm", "lrm", "alm"],
)
def test_bidi_directional_marks_still_extract(name: str, tmp_path: Path) -> None:
    """The regression this change is most at risk of causing.

    The library's advisory set contains all twelve bidi codepoints, marks included.
    Rejecting *that* set would break legitimate Arabic and Hebrew filenames, which is
    why the reject set is the two override/isolate ranges written out explicitly.
    Marks reorder nothing; they only set the direction of one neutral character.
    """
    src = _tar_with_member(tmp_path / "a.tar", name)
    dest = tmp_path / "out"
    open_and_extract(src, dest)
    assert [p.name for p in dest.iterdir()] == [name]


def test_rtl_script_without_controls_extracts_silently(tmp_path: Path) -> None:
    """RTL *script* is not a bidi control: the direction comes from the letters."""
    name = "فهرس.txt"  # فهرس.txt
    src = _tar_with_member(tmp_path / "a.tar", name)
    dest = tmp_path / "out"
    with open_archive(src) as reader:
        reader.members()
        assert DiagnosticCode.MEMBER_NAME_BIDI_CONTROL not in reader.diagnostics.counts
    open_and_extract(src, dest)
    assert [p.name for p in dest.iterdir()] == [name]


def test_bidi_override_is_a_blocked_result_under_continue(tmp_path: Path) -> None:
    """It inherits the whole `FilterRejectionError` lifecycle, which is what a batch wants."""
    src = _tar_with_member(tmp_path / "a.tar", "invoice\u202ecod.exe")
    report = open_and_extract(src, tmp_path / "out", on_problem="continue")
    (result,) = report.results
    assert result.status is ExtractionStatus.BLOCKED
    assert result.path is None


# ---------------------------------------------------------------------------
# extraction-results-authoritative: results are the sole record.
# ---------------------------------------------------------------------------


def test_three_spellings_filter_rename_then_portable_rewrite(tmp_path: Path) -> None:
    """A caller filter rename followed by a portable rewrite produces three names.

    ``member.name`` is the archive's, ``presented_name`` is the filter's output, and
    ``path.name`` is what landed. Only ``presented_name`` records the middle one, which
    is why the rewrite could not be expressed as ``requested_path != path``.
    """
    archive = _tar_bytes([("file", "orig.txt", b"x")])
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            policy=ExtractionPolicy.STRICT,
            filter=lambda m: m.replace(name="renamed."),  # trailing dot -> rewritten
        )
    (result,) = report.results
    assert result.member.name == "orig.txt"
    assert result.presented_name == "renamed."
    assert result.path is not None
    assert result.path.name == "renamed"
    # The rewrite is independent of the rename marker: this member was not renamed by a
    # collision, so requested_path still equals path.
    assert result.requested_path == result.path


def test_trusted_records_no_collision_for_a_directory(
    tmp_path: Path,
) -> None:
    """TRUSTED has no collision events, for a directory member as for a file."""
    archive = _tar_bytes([("file", "x", b"A"), ("dir", "x/", None)])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.RENAME,
        on_problem="continue",
    )
    directory = report.results[1]
    assert directory.path == dest / "x (1)"
    assert directory.collided_with is None


def test_trusted_records_no_collision_for_a_file(tmp_path: Path) -> None:
    """TRUSTED keys on the exact path, so there is no collision event to abort on, not
    even where the filesystem makes both names one file."""
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert report.results[-1].status is ExtractionStatus.EXTRACTED
    assert [r.collided_with for r in report.results] == [None, None]


def test_name_sanitized_without_opt_in_is_a_success(tmp_path: Path) -> None:
    archive = _tar_bytes([("file", "foo.", b"x")])
    dest = tmp_path / "out"
    report = open_and_extract(io.BytesIO(archive), dest, policy=ExtractionPolicy.STRICT)
    assert report.results[0].status is ExtractionStatus.EXTRACTED
    assert report.results[0].presented_name == "foo."


def test_only_stop_ends_the_run_at_a_refused_member(tmp_path: Path) -> None:
    """A refused member ends the run at once under ``on_problem="stop"`` only; every
    other value writes the members after it."""
    archive = _tar_bytes([("file", "NUL", b"x"), ("file", "ok.txt", b"y")])
    dest = tmp_path / "stop"
    with pytest.raises(FilterRejectionError):
        open_and_extract(io.BytesIO(archive), dest, on_problem="stop")
    assert not (dest / "ok.txt").exists()
    dest = tmp_path / "finish"
    with pytest.raises(FilterRejectionError) as caught:
        open_and_extract(io.BytesIO(archive), dest, on_problem="finish")
    assert caught.value.report is not None
    assert (dest / "ok.txt").read_bytes() == b"y"
    for value in ("continue", "keep_partial"):
        dest = tmp_path / value
        report = open_and_extract(io.BytesIO(archive), dest, on_problem=value)
        assert report.results[0].status is ExtractionStatus.BLOCKED
        assert (dest / "ok.txt").read_bytes() == b"y"


def test_hardlink_failure_group_is_recorded_on_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One failed source, N failed links: the fan-out correlation lives on the results.

    Previously carried by ``ExtractionOutcomeContext``; after the move, results are the
    only place a caller can tell "N separate failures" from "one failure seen N times".
    ``requested_path`` must survive the second-pass rebuild too — the first pass set it.
    """
    archive = _tar_bytes(
        [
            ("file", "src.bin", b"data"),
            ("hard", "link1", "src.bin"),
            ("hard", "link2", "src.bin"),
        ]
    )
    dest = tmp_path / "out"

    def boom(*args: object, **kwargs: object) -> None:
        raise ExtractionError("forced second-pass failure")

    # Failing the copy, after the temp file exists: a failure of the source's data.
    monkeypatch.setattr(ExtractionCoordinator, "_copy_to_fileobj", staticmethod(boom))
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(
            dest,
            on_problem="continue",
            members=lambda m: m.name != "src.bin",  # orphan both links
        )
    failed = [r for r in report.results if r.status is ExtractionStatus.FAILED]
    assert len(failed) == 2
    assert failed[0].failure_group_id is not None
    assert failed[0].failure_group_id == failed[1].failure_group_id
    assert [r.failure_group_size for r in failed] == [2, 2]
    # The destination each link intended survives the rebuild.
    assert [r.requested_path for r in failed] == [dest / "link1", dest / "link2"]


def test_failure_group_fields_are_both_or_neither(tmp_path: Path) -> None:
    """An ordinary failure is not a group of one."""
    archive = _tar_bytes([("file", "a.txt", b"x")])
    report = open_and_extract(io.BytesIO(archive), tmp_path / "out")
    (result,) = report.results
    assert result.failure_group_id is None
    assert result.failure_group_size is None


def test_failed_replace_does_not_mark_earlier_member_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OVERWRITTEN means "written, then lost to a later REPLACE that landed".

    If the replacing write fails, the earlier member keeps its content and its
    EXTRACTED result — the revision is gated on the new write succeeding.
    """
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"

    original = ExtractionCoordinator._write_file_atomic
    calls = {"n": 0}

    def fail_second(self, *args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise ExtractionError("forced failure on the replacing write")
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ExtractionCoordinator, "_write_file_atomic", fail_second)
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    first, second = report.results
    assert first.status is ExtractionStatus.EXTRACTED  # not OVERWRITTEN
    assert second.status is ExtractionStatus.FAILED
    # The atomic write means the first member's bytes were never at risk.
    assert (dest / "README").read_bytes() == b"A"


def test_progress_extracted_tally_follows_a_retroactive_overwrite(
    tmp_path: Path,
) -> None:
    """``members_extracted`` is a tally of EXTRACTED *results*, so it has to follow a
    result that is revised to OVERWRITTEN — otherwise the final progress report claims
    more extracted members than the report contains."""
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    seen: list[tuple[int, int]] = []
    report = open_and_extract(
        io.BytesIO(archive),
        tmp_path / "out",
        overwrite=OverwritePolicy.REPLACE,
        on_progress=lambda p: seen.append((p.members_done, p.members_extracted)),
    )
    extracted_rows = sum(
        1 for r in report.results if r.status is ExtractionStatus.EXTRACTED
    )
    assert extracted_rows == 1
    assert seen[-1] == (2, 1)


def test_failed_replace_that_destroyed_content_marks_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A REPLACE that cleared the destination and *then* failed still loses the earlier
    member's content, so that member must stop advertising a live path.

    Only reachable where the landing removes the entry up front: an empty directory,
    here under a symlink. A FILE, HARDLINK or SYMLINK landing over a file moves the new
    entry over it, and never destroys it before it has been made
    (``test_a_failed_symlink_replace_keeps_the_earlier_member``).
    """
    archive = _tar_bytes([("dir", "d", None), ("sym", "d", "elsewhere.txt")])
    dest = tmp_path / "out"

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("forced failure after the destination was cleared")

    monkeypatch.setattr("archivey.internal.extraction.os.symlink", boom)
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    first, second = report.results
    assert second.status is ExtractionStatus.FAILED
    # The first member's directory was removed to make room for a link that never
    # landed.
    assert not os.path.lexists(dest / "d")
    assert first.status is ExtractionStatus.OVERWRITTEN
    assert first.path is None
    assert first.requested_path == dest / "d"


def test_a_failed_symlink_replace_keeps_the_earlier_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``README``, then ``readme``, a symlink the collision sends onto ``README``,
    under REPLACE. The link is made before ``README`` is touched, so when making it
    fails, ``README`` keeps its content and stays EXTRACTED."""
    archive = _tar_bytes([("file", "README", b"A"), ("sym", "readme", "elsewhere.txt")])
    dest = tmp_path / "out"

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("forced failure while making the link")

    monkeypatch.setattr("archivey.internal.extraction.os.symlink", boom)
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    first, second = report.results
    assert second.status is ExtractionStatus.FAILED
    assert first.status is ExtractionStatus.EXTRACTED
    assert first.path == dest / "README"
    assert (dest / "README").read_bytes() == b"A"
    assert sorted(os.listdir(dest)) == ["README"]


def test_hardlink_write_is_atomic_over_an_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed hardlink write must not have already destroyed the destination.

    The link is built at a temp sibling and os.replace'd in, so a failure leaves the
    previous entry intact — the same guarantee FILE writes have always had.
    """
    archive = _tar_bytes([("file", "src.bin", b"data"), ("hard", "README", "src.bin")])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "README").write_bytes(b"pre-existing")

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError("forced failure while placing the link")

    monkeypatch.setattr("archivey.internal.extraction.os.replace", boom)
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=OverwritePolicy.REPLACE,
        on_problem="continue",
    )
    assert report.results[-1].status is ExtractionStatus.FAILED
    # The destination survived the failed replacement...
    assert (dest / "README").read_bytes() == b"pre-existing"
    # ...and no staging file was left behind.
    assert not [p for p in dest.iterdir() if p.name.startswith(".archivey-tmp-")]


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
@pytest.mark.parametrize("kind", ["file", "hardlink"])
def test_a_failed_replace_keeps_the_junction_it_would_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    dest = tmp_path / "out"
    (dest / "full").mkdir(parents=True)
    (dest / "full" / "keep.txt").write_bytes(b"mine")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dest / "ln"), str(dest / "full")],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    buf = io.BytesIO()
    if kind == "file":
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ln", b"PAYLOAD")
        buf = io.BytesIO(buf.getvalue().replace(b"PAYLOAD", b"PAYLOAX", 1))
    else:
        with tarfile.open(fileobj=buf, mode="w") as tf:
            tf.addfile(tarfile.TarInfo("f"))
            link = tarfile.TarInfo("ln")
            link.type, link.linkname = tarfile.LNKTYPE, "f"
            tf.addfile(link)
        buf.seek(0)

        def no_space(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(os, "link", no_space)
    with open_archive(buf) as reader:
        report = reader.extract_all(dest, overwrite="replace", on_problem="continue")
    assert report.results[-1].status is ExtractionStatus.FAILED
    assert (dest / "ln" / "keep.txt").read_bytes() == b"mine"
    assert os.readlink(dest / "ln").endswith("full")


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
@pytest.mark.parametrize("target", ["full", "empty"])
@pytest.mark.parametrize("kind", ["file", "dir", "symlink", "hardlink"])
def test_replace_removes_a_junction_and_keeps_what_it_points_to(
    tmp_path: Path, kind: str, target: str
) -> None:
    # ``lstat`` calls a junction a directory. A member that lands on one replaced it
    # only when its target was empty, and a directory member merged into the target.
    dest = tmp_path / "out"
    (dest / "full").mkdir(parents=True)
    (dest / "full" / "keep.txt").write_bytes(b"mine")
    (dest / "empty").mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dest / "ln"), str(dest / target)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        source = tarfile.TarInfo("f")
        source.size = 1
        tf.addfile(source, io.BytesIO(b"f"))
        link = tarfile.TarInfo("ln")
        if kind == "file":
            link.size = 1
            tf.addfile(link, io.BytesIO(b"f"))
        else:
            link.type, link.linkname = {
                "dir": (tarfile.DIRTYPE, ""),
                "symlink": (tarfile.SYMTYPE, "f"),
                "hardlink": (tarfile.LNKTYPE, "f"),
            }[kind]
            tf.addfile(link)
        if kind == "dir":
            inside = tarfile.TarInfo("ln/new")
            inside.size = 1
            tf.addfile(inside, io.BytesIO(b"n"))
    buf.seek(0)
    with open_archive(buf) as reader:
        report = reader.extract_all(dest, overwrite="replace")
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    if kind == "dir":
        assert (dest / "ln" / "new").read_bytes() == b"n"
    else:
        assert (dest / "ln").read_bytes() == b"f"
    # What the junction led to is as it was, with nothing written into it.
    assert (dest / "full" / "keep.txt").read_bytes() == b"mine"
    assert os.listdir(dest / "full") == ["keep.txt"]
    assert os.listdir(dest / "empty") == []


def test_hardlink_replaces_a_destination_symlink_without_following_it(
    tmp_path: Path,
) -> None:
    """os.replace moves the link itself, so the atomic swap keeps the never-write-through
    guarantee that the previous unlink-then-link had."""
    dest = tmp_path / "out"
    dest.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"must not be touched")
    (dest / "README").symlink_to(outside)

    archive = _tar_bytes([("file", "src.bin", b"data"), ("hard", "README", "src.bin")])
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    assert all(r.status is ExtractionStatus.EXTRACTED for r in report.results)
    assert not (dest / "README").is_symlink()
    assert (dest / "README").read_bytes() == b"data"
    assert outside.read_bytes() == b"must not be touched"


def test_anti_delete_releases_the_collision_claim(tmp_path: Path) -> None:
    """An anti-item delete must clear the collision map, not just ``written_paths``.

    Both track what this run put on disk. Leaving a claim behind means a later member
    resolving to the same key collides against content that no longer exists — a
    spurious collision, or an ``OVERWRITTEN`` revision
    of a member that was already deleted.

    Exercised at the coordinator level: reaching it through a backend needs two members
    with the same collision key both marked current, which last-entry-wins prevents.
    """
    from archivey.internal.extraction import _Claim, _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    dest.mkdir()
    written = dest / "README"
    written.write_bytes(b"A")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STRICT)
    written_paths = {written}
    # The claim the earlier FILE member left behind, keyed casefold(NFC(...)).
    collision_map = {"readme": _Claim(written, 0, written, "readme")}
    anti = ArchiveMember(type=MemberType.ANTI, name="README")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader. It writes to the link watch only
        # when it removes a symlink, and these remove none, so a fresh one is enough.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=written_paths,
        placements=Placements(by_key=collision_map),
    )
    result = coordinator._apply_anti_item(anti, written)

    assert result.status is ExtractionStatus.EXTRACTED
    assert not written.exists()
    assert written_paths == set()
    assert collision_map == {}  # the claim went with the content


def test_an_anti_item_removing_a_directory_forgets_its_results(
    tmp_path: Path,
) -> None:
    """An anti-item that removes a run directory forgets which results reported it,
    unrevised: a directory written there later must not inherit them (``d/``,
    anti-item ``d``, ``d/``, file ``d`` would otherwise revise the first ``d/``)."""
    from archivey.internal.extraction import _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.TRUSTED)
    member = ArchiveMember(type=MemberType.DIRECTORY, name="d")
    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths={dest / "d"},
        placements=Placements(),
    )
    coordinator._state.results.append(
        ExtractionResult(member, dest / "d", ExtractionStatus.EXTRACTED, None)
    )
    coordinator._state.written_dirs[str(dest / "d")] = {0: None}
    anti = ArchiveMember(type=MemberType.ANTI, name="d")

    coordinator._apply_anti_item(anti, dest / "d")

    assert not (dest / "d").exists()
    assert coordinator._state.written_dirs == {}
    assert coordinator._state.results[0].status is ExtractionStatus.EXTRACTED


def test_anti_no_op_leaves_an_unrelated_claim_alone(tmp_path: Path) -> None:
    """A no-op anti (nothing written this run at that path) releases nothing."""
    from archivey.internal.extraction import _Claim, _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    dest.mkdir()
    pre_existing = dest / "README"
    pre_existing.write_bytes(b"not ours")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STRICT)
    other = dest / "other.txt"
    collision_map = {"other.txt": _Claim(other, 0, other, "other.txt")}
    anti = ArchiveMember(type=MemberType.ANTI, name="README")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader. It writes to the link watch only
        # when it removes a symlink, and these remove none, so a fresh one is enough.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=set(),
        placements=Placements(by_key=collision_map),
    )
    coordinator._apply_anti_item(anti, pre_existing)

    assert pre_existing.read_bytes() == b"not ours"  # never ours to delete
    assert collision_map == {"other.txt": _Claim(other, 0, other, "other.txt")}


def test_anti_item_finds_a_case_variant_through_the_collision_map(
    tmp_path: Path,
) -> None:
    """Under STRICT an anti-item ``readme`` deletes the ``README`` this run wrote.

    The collision map already treats the two as one name, on every platform; the
    anti-item used to compare exact paths instead, so on a case-insensitive filesystem
    the file it names survived.
    """
    from archivey.internal.extraction import _Claim, _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    dest.mkdir()
    written = dest / "README"
    written.write_bytes(b"A")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STRICT)
    written_paths = {written}
    collision_map = {"readme": _Claim(written, 0, written, "readme")}
    anti = ArchiveMember(type=MemberType.ANTI, name="readme")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader. It writes to the link watch only
        # when it removes a symlink, and these remove none, so a fresh one is enough.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=written_paths,
        placements=Placements(by_key=collision_map),
    )
    result = coordinator._apply_anti_item(anti, dest / "readme")

    assert result.status is ExtractionStatus.EXTRACTED
    assert result.path == written
    assert not written.exists()
    assert written_paths == set()
    assert collision_map == {}


def test_anti_item_is_exact_under_trusted(tmp_path: Path) -> None:
    """TRUSTED keys on the exact name, so ``readme`` leaves ``README`` alone where the
    disk keeps the two apart."""
    from archivey.internal.extraction import _Claim, _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    dest.mkdir()
    if not case_sensitive(dest):
        pytest.skip("case-insensitive filesystem: readme and README are one file")
    written = dest / "README"
    written.write_bytes(b"A")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.TRUSTED)
    written_paths = {written}
    collision_map = {"README": _Claim(written, 0, written, "README")}
    anti = ArchiveMember(type=MemberType.ANTI, name="readme")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader. It writes to the link watch only
        # when it removes a symlink, and these remove none, so a fresh one is enough.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=written_paths,
        placements=Placements(by_key=collision_map),
    )
    coordinator._apply_anti_item(anti, coordinator._settle_spelling(dest / "readme"))

    assert written.read_bytes() == b"A"
    assert written_paths == {written}
    assert collision_map == {"README": _Claim(written, 0, written, "README")}


def test_anti_item_under_trusted_releases_the_claim_of_the_first_spelling(
    tmp_path: Path,
) -> None:
    """Where the disk makes ``readme`` the ``README`` this run wrote, the anti-item
    deletes it under TRUSTED too, and its claim, made under the exact key ``README``,
    goes with it."""
    from archivey.internal.extraction import _RunState
    from archivey.internal.placements import Placements

    dest = _joining_dest(tmp_path)
    written = dest / "README"
    written.write_bytes(b"A")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.TRUSTED)
    written_paths = {written}
    placements = Placements()
    placements.claim(written, "README", written, 0)
    anti = ArchiveMember(type=MemberType.ANTI, name="readme")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=written_paths,
        placements=placements,
    )
    # As a run does: each member's path is settled before anything looks it up.
    assert coordinator._settle_spelling(written) == written
    settled = coordinator._settle_spelling(dest / "readme")
    coordinator._apply_anti_item(anti, settled)

    assert not written.exists()
    assert written_paths == set()
    assert not placements


def test_anti_item_prefers_the_exact_directory_it_names(tmp_path: Path) -> None:
    """An exact path this run wrote wins over a case-variant claim in the map.

    Directories are not in the collision map, so a run can write directory ``x`` and
    file ``X`` (claimed under key ``x``). An anti-item ``x`` names the directory.
    """
    from archivey.internal.extraction import _Claim, _RunState
    from archivey.internal.placements import Placements

    dest = tmp_path / "out"
    dest.mkdir()
    directory = dest / "x"
    directory.mkdir()
    file_ = dest / "X"
    if file_.exists():
        pytest.skip("case-insensitive filesystem: x and X are one entry")
    file_.write_bytes(b"F")

    coordinator = ExtractionCoordinator(policy=ExtractionPolicy.STRICT)
    written_paths = {directory, file_}
    collision_map = {"x": _Claim(file_, 1, file_, "x")}
    anti = ArchiveMember(type=MemberType.ANTI, name="x")

    coordinator._state = _RunState(
        dest=dest,
        dest_root=dest.resolve(),
        tracker=BombTracker(None, None),
        # An anti-item does not read the reader. It writes to the link watch only
        # when it removes a symlink, and these remove none, so a fresh one is enough.
        reader=cast("BaseArchiveReader", SimpleNamespace()),
        links=LinkWatch(dest.resolve(), None),
        written_paths=written_paths,
        placements=Placements(by_key=collision_map),
    )
    result = coordinator._apply_anti_item(anti, directory)

    assert result.path == directory
    assert not directory.exists()
    assert file_.read_bytes() == b"F"
    assert collision_map == {"x": _Claim(file_, 1, file_, "x")}


@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_collided_with_names_the_blocking_path_for_a_this_run_collision(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """Under every resolution, a member blocked by a member of THIS run says so.

    This is the fact the removed EXTRACTION_NAME_COLLISION diagnostic carried
    (``prior_path``). It is set for all four resolutions because the collision, not its
    outcome, is what happened.
    """
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        overwrite=overwrite,
        on_problem="continue",
    )
    blocked = report.results[-1]
    assert blocked.collided_with == dest / "README"
    # The member that got there first collided with nothing.
    assert report.results[0].collided_with is None


@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_collided_with_names_the_file_a_directory_member_landed_on(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """The same holds for a directory member over a file this run wrote: the field
    means the same under every policy, not only under RENAME."""
    archive = _tar_bytes([("file", "x", b"A"), ("dir", "x/", None)])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=overwrite, on_problem="continue"
    )
    first, directory = report.results
    assert directory.collided_with == dest / "x"
    assert first.collided_with is None


@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_collided_with_is_none_for_a_pre_existing_destination(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """An obstacle that was on disk before extraction is not a collision event.

    Same statuses as the this-run cases above under every policy, so without this field
    the two are indistinguishable from a single result. The diagnostic was silent here
    too, so ``None`` is parity rather than lost information.
    """
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "a.txt").write_bytes(b"already here")
    report = open_and_extract(
        io.BytesIO(_tar_bytes([("file", "a.txt", b"X")])),
        dest,
        overwrite=overwrite,
        on_problem="continue",
    )
    assert report.results[-1].collided_with is None
    assert report.results[-1].requested_path == dest / "a.txt"


def test_collided_with_is_not_set_under_trusted(tmp_path: Path) -> None:
    """TRUSTED defers to the local OS: no collision *event*, so nothing to record.

    Mirrors the condition the removed diagnostic fired under, which excluded TRUSTED.
    """
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.TRUSTED,
        overwrite=OverwritePolicy.REPLACE,
    )
    assert all(r.collided_with is None for r in report.results)


def test_collided_with_joins_to_the_blocking_member_by_path_equality(
    tmp_path: Path,
) -> None:
    """The point of carrying a path: finding *who* blocked you needs no collision keys.

    Under REPLACE the blocking member is revised to OVERWRITTEN and no longer holds a
    live ``path``, so the join falls back to its ``requested_path`` — the one wrinkle,
    and far smaller than re-deriving NFC+casefold collision keys across the report.
    """
    archive = _tar_bytes([("file", "README", b"A"), ("file", "readme", b"B")])
    dest = tmp_path / "out"
    report = open_and_extract(
        io.BytesIO(archive), dest, overwrite=OverwritePolicy.REPLACE
    )
    blocked = report.results[-1]
    assert blocked.collided_with is not None

    blocker = next(
        r
        for r in report.results
        if r is not blocked and (r.path or r.requested_path) == blocked.collided_with
    )
    assert blocker.member.name == "README"
    assert blocker.status is ExtractionStatus.OVERWRITTEN


@pytest.mark.parametrize("atomic", [False, True])
def test_unknown_overwrite_policy_raises_instead_of_unlinking(
    tmp_path: Path, atomic: bool
) -> None:
    """A policy the chain does not name must not fall through to the REPLACE arm.

    Stands in for an ``OverwritePolicy`` member added without updating the chain: the
    existing entry survives and the gap surfaces as an internal error.
    """
    existing = tmp_path / "keep.txt"
    existing.write_bytes(b"keep me")
    future = cast(OverwritePolicy, SimpleNamespace(name="FUTURE"))
    coordinator = ExtractionCoordinator(overwrite=future)
    member = ArchiveMember(type=MemberType.FILE, name="keep.txt")

    with pytest.raises(AssertionError, match="unreachable"):
        coordinator._prepare_destination(member, existing, atomic=atomic)
    assert existing.read_bytes() == b"keep me"


def test_unknown_on_problem_raises_instead_of_continuing() -> None:
    """An ``OnProblem`` member the coordinator does not name is not run as CONTINUE."""
    future = cast(OnProblem, SimpleNamespace(name="FUTURE"))
    with pytest.raises(AssertionError, match="unreachable"):
        ExtractionCoordinator(on_problem=future)


# ---------------------------------------------------------------------------
# A parent the archive implies, where the caller has a non-directory
# ---------------------------------------------------------------------------


def _implied_parent_archive(fmt: str, names: list[str]) -> bytes:
    """A TAR or ZIP of ``names``: a name ending in ``/`` is a directory entry, any
    other a file holding its own name."""
    if fmt == "tar":
        return _tar_bytes(
            [
                ("dir", name, None)
                if name.endswith("/")
                else ("file", name, name.encode())
                for name in names
            ]
        )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, b"" if name.endswith("/") else name.encode())
    return buf.getvalue()


def _extract_over_callers_file(
    data: bytes,
    dest: Path,
    *,
    streaming: bool,
    overwrite: OverwritePolicy,
    obstacle: str = "file",
) -> tuple[list[tuple[str, ExtractionStatus, str | None, str | None]], list[str]]:
    """Extract ``data`` with ``on_problem=CONTINUE`` into ``dest``, where the caller
    has ``foo`` (a file holding ``MINE``, or a dangling symlink); return each result
    as ``(name, status, path, requested_path)`` with errors checked to be typed, and
    the tree."""
    dest.mkdir()
    if obstacle == "file":
        (dest / "foo").write_bytes(b"MINE")
    else:
        (dest / "foo").symlink_to("nowhere")
    report = open_and_extract(
        io.BytesIO(data),
        dest,
        streaming=streaming,
        overwrite=overwrite,
        on_problem="continue",
    )
    results = []
    for r in report.results:
        if r.error is not None:
            # Never a raw OSError: the policy's own error, naming the caller's entry.
            assert isinstance(r.error, ExtractionError), r.error
            assert "Destination already exists" in str(r.error)
            assert (dest / "foo").as_posix() in str(r.error)
        assert r.collided_with is None  # the caller's entry is no collision event
        results.append(
            (
                r.member.name.rstrip("/"),
                r.status,
                None if r.path is None else r.path.relative_to(dest).as_posix(),
                None
                if r.requested_path is None
                else r.requested_path.relative_to(dest).as_posix(),
            )
        )
    tree = sorted(
        p.relative_to(dest).as_posix()
        + ("/" if p.is_dir() and not p.is_symlink() else "")
        for p in dest.rglob("*")
    )
    return results, tree


_IMPLIED = ["foo/x.txt", "foo/a/y.txt", "foo/z.txt"]


@pytest.mark.parametrize("fmt", ["tar", "zip"])
@pytest.mark.parametrize("streaming", [False, True], ids=["random", "streaming"])
@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_implied_parent_over_callers_file_follows_overwrite_policy(
    tmp_path: Path, fmt: str, streaming: bool, overwrite: OverwritePolicy
) -> None:
    """``foo/x.txt`` with no ``foo/`` entry, where the caller has a file ``foo``:
    the implied directory meets ``OverwritePolicy`` as an explicit ``foo/`` entry
    would, and no raw ``OSError`` comes out of the library. The tree ends as it does
    with the explicit entry, and the file members get the same results."""
    implied, tree = _extract_over_callers_file(
        _implied_parent_archive(fmt, _IMPLIED),
        tmp_path / "implied",
        streaming=streaming,
        overwrite=overwrite,
    )
    explicit, explicit_tree = _extract_over_callers_file(
        _implied_parent_archive(fmt, ["foo/", *_IMPLIED]),
        tmp_path / "explicit",
        streaming=streaming,
        overwrite=overwrite,
    )
    assert tree == explicit_tree
    assert implied == [r for r in explicit if r[0] != "foo"]

    statuses = {name: status for name, status, _, _ in implied}
    if overwrite is OverwritePolicy.ERROR:
        assert set(statuses.values()) == {ExtractionStatus.FAILED}
        assert tree == ["foo"]
    elif overwrite is OverwritePolicy.SKIP:
        assert set(statuses.values()) == {ExtractionStatus.NOT_OVERWRITTEN}
        assert tree == ["foo"]
    elif overwrite is OverwritePolicy.REPLACE:
        assert set(statuses.values()) == {ExtractionStatus.EXTRACTED}
        assert tree == ["foo/", "foo/a/", "foo/a/y.txt", "foo/x.txt", "foo/z.txt"]
        assert (tmp_path / "implied/foo/x.txt").read_bytes() == b"foo/x.txt"
    else:
        assert overwrite is OverwritePolicy.RENAME
        assert implied == [
            (name, ExtractionStatus.EXTRACTED, name.replace("foo/", "foo (1)/"), name)
            for name in _IMPLIED
        ]
        assert tree == [
            "foo",
            "foo (1)/",
            "foo (1)/a/",
            "foo (1)/a/y.txt",
            "foo (1)/x.txt",
            "foo (1)/z.txt",
        ]
    if overwrite is not OverwritePolicy.REPLACE:
        assert (tmp_path / "implied/foo").read_bytes() == b"MINE"


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_implied_parent_over_callers_dangling_symlink(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """A dangling symlink of the caller's is an entry that is not a directory too.
    The symlink is never written through."""
    implied, tree = _extract_over_callers_file(
        _implied_parent_archive("tar", ["foo/x.txt"]),
        tmp_path / "implied",
        streaming=False,
        overwrite=overwrite,
        obstacle="symlink",
    )
    explicit, explicit_tree = _extract_over_callers_file(
        _implied_parent_archive("tar", ["foo/", "foo/x.txt"]),
        tmp_path / "explicit",
        streaming=False,
        overwrite=overwrite,
        obstacle="symlink",
    )
    assert tree == explicit_tree
    assert implied == [r for r in explicit if r[0] != "foo"]
    assert not (tmp_path / "nowhere").exists()
    assert not (tmp_path / "implied/nowhere").exists()


@pytest.mark.parametrize("overwrite", list(OverwritePolicy))
def test_implied_parent_over_callers_file_under_stop(
    tmp_path: Path, overwrite: OverwritePolicy
) -> None:
    """Under ``OnProblem.STOP``, ``ERROR`` raises its ``ExtractionError``,
    not the ``FileExistsError`` ``mkdir`` gives; the other policies finish."""
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "foo").write_bytes(b"MINE")
    data = _implied_parent_archive("tar", ["foo/x.txt"])
    if overwrite is OverwritePolicy.ERROR:
        with pytest.raises(ExtractionError, match="Destination already exists"):
            open_and_extract(
                io.BytesIO(data), dest, overwrite=overwrite, on_problem="stop"
            )
        assert (dest / "foo").read_bytes() == b"MINE"
    else:
        report = open_and_extract(
            io.BytesIO(data), dest, overwrite=overwrite, on_problem="stop"
        )
        assert len(report.results) == 1


def test_implied_parent_renamed_once_for_later_members(tmp_path: Path) -> None:
    """Under ``RENAME`` the first member that implies ``foo`` picks ``foo (1)``; the
    later ones, and a later ``foo/`` entry, follow it there rather than each picking
    a name of its own."""
    data = _implied_parent_archive("tar", ["foo/x.txt", "foo/", "foo/y.txt"])
    results, tree = _extract_over_callers_file(
        data, tmp_path / "out", streaming=False, overwrite=OverwritePolicy.RENAME
    )
    assert [path for _, _, path, _ in results] == [
        "foo (1)/x.txt",
        "foo (1)",
        "foo (1)/y.txt",
    ]
    assert tree == ["foo", "foo (1)/", "foo (1)/x.txt", "foo (1)/y.txt"]


def test_a_staging_file_the_filesystem_keeps_is_logged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A write that fails after staging removes its temp file; a removal the
    filesystem refuses leaves it, and says so."""
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("f.txt", b"data")

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError(5, "simulated metadata failure")

    real_unlink = os.unlink

    def refuse_temp(path: str | os.PathLike[str], *args: object, **kw: object) -> None:
        if os.path.basename(path).startswith(".archivey-tmp-"):
            raise PermissionError(13, "Permission denied", str(path))
        real_unlink(path, *args, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(ExtractionCoordinator, "_apply_metadata", fail)
    monkeypatch.setattr(os, "unlink", refuse_temp)
    with open_archive(archive) as reader:
        reader.extract_all(tmp_path / "out", on_problem="continue")
    assert "staged for 'f.txt'" in caplog.text


def test_a_taken_temp_name_moves_on_to_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run's temp names are a token and a count; one that is taken (O_EXCL) is
    # skipped, the file lands, and no temp file is left.
    src = tmp_path / "a.tar"
    src.write_bytes(_tar_bytes([("file", "d/f.txt", b"x")]))
    open_new_file = extraction_module._open_new_file
    tried: list[str] = []

    def first_name_taken(path: Path, mode: int) -> int:
        tried.append(path.name)
        if len(tried) == 1:
            raise FileExistsError(errno.EEXIST, "File exists", str(path))
        return open_new_file(path, mode)

    monkeypatch.setattr(extraction_module, "_open_new_file", first_name_taken)
    dest = tmp_path / "out"
    with open_archive(src) as r:
        r.extract_all(dest, on_problem="continue")
    assert (dest / "d" / "f.txt").read_bytes() == b"x"
    assert len(tried) == 2
    assert len(set(tried)) == 2
    assert all(name.startswith(".archivey-tmp-") for name in tried)
    assert sorted(p.name for p in (dest / "d").iterdir()) == ["f.txt"]


_THROUGH_RUN_LINK_SHAPES = {
    # A member under a symlink this run made is refused; nothing lands in `e`.
    "under-a-run-link": (
        [("dir", "e", None), ("sym", "s", "e"), ("file", "s/x", b"x")],
        {},
        None,
        ["EXTRACTED", "EXTRACTED", "BLOCKED"],
    ),
    # The same file by its own name is written.
    "by-its-own-name": (
        [("dir", "e", None), ("sym", "s", "e"), ("file", "e/x", b"x")],
        {},
        None,
        ["EXTRACTED", "EXTRACTED", "EXTRACTED"],
    ),
    # Only a member's path is checked, not a symlink's target.
    "a-target-through-a-run-link": (
        [
            ("dir", "d", None),
            ("file", "d/x", b"x"),
            ("sym", "s", "d"),
            ("sym", "t", "s/x"),
        ],
        {},
        None,
        ["EXTRACTED"] * 4,
    ),
    # TRUSTED too, and a target from `/` that leads anywhere.
    "trusted-rooted": (
        [("sym", "etc", "/etc"), ("file", "etc/passwd", b"x")],
        {"policy": ExtractionPolicy.TRUSTED},
        None,
        ["EXTRACTED", "BLOCKED"],
    ),
    # A held-back hard link is refused before its placeholder is made.
    "held-link": (
        [
            ("file", "src", b"S"),
            ("dir", "e", None),
            ("sym", "s", "e"),
            ("hard", "s/h", "src"),
        ],
        {"members": lambda m: m.name != "src"},
        None,
        ["EXTRACTED", "EXTRACTED", "BLOCKED"],
    ),
    # The caller's `s -> e` is followed until the archive's `s -> f` replaces it.
    "caller-link-replaced": (
        [
            ("dir", "e", None),
            ("dir", "f", None),
            ("sym", "s", "f"),
            ("file", "s/x", b"x"),
        ],
        {"overwrite": OverwritePolicy.REPLACE},
        ("s", "e"),
        ["EXTRACTED", "EXTRACTED", "EXTRACTED", "BLOCKED"],
    ),
    # The caller's `c -> s/sub` resolves through the run's `s -> e`: refused, as
    # `s/sub/x` would be.
    "a-callers-link-through-a-run-link": (
        [("dir", "e/sub", None), ("sym", "s", "e"), ("file", "c/x", b"x")],
        {},
        ("c", "s/sub"),
        ["EXTRACTED", "EXTRACTED", "BLOCKED"],
    ),
    # `c/x` fails while `s` is missing (the caller's `c` dangles), and the answer
    # kept for `c` is dropped when the run's `s -> e` is made at a name its
    # resolution looked up.
    "a-callers-link-checked-before-the-run-link": (
        [
            ("dir", "e/sub", None),
            ("sym", "q", "e"),
            ("file", "c/x", b"x"),
            ("sym", "s", "e"),
            ("file", "c/y", b"y"),
        ],
        {},
        ("c", "s/sub"),
        ["EXTRACTED", "EXTRACTED", "FAILED", "EXTRACTED", "BLOCKED"],
    ),
    # A caller's link that resolves past the run's links is followed.
    "a-callers-link-beside-a-run-link": (
        [("dir", "e/sub", None), ("sym", "s", "e"), ("file", "c/x", b"x")],
        {},
        ("c", "e/sub"),
        ["EXTRACTED", "EXTRACTED", "EXTRACTED"],
    ),
    # A directory that replaces the run's link is a directory: written into.
    "a-directory-replaces-the-link": (
        [
            ("dir", "e", None),
            ("sym", "s", "e"),
            ("dir", "s/", None),
            ("file", "s/x", b"x"),
        ],
        {"overwrite": OverwritePolicy.REPLACE},
        None,
        ["EXTRACTED", "OVERWRITTEN", "EXTRACTED", "EXTRACTED"],
    ),
}


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("spelling", ["out", "."])
@pytest.mark.parametrize("mode", ["random", "streaming", "dry-run"])
@pytest.mark.parametrize("shape", list(_THROUGH_RUN_LINK_SHAPES))
def test_no_member_is_written_through_a_symlink_the_run_created(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    mode: str,
    spelling: str,
) -> None:
    # `.` as the destination too: the walk up from a member's parent once stopped
    # on the length of the destination's spelling, which `.` made one character.
    specs, kwargs, callers, expected = _THROUGH_RUN_LINK_SHAPES[shape]
    dest = tmp_path / "out"
    dest.mkdir()
    if callers is not None:
        _callers_symlink(dest, *callers)
    if spelling == ".":
        monkeypatch.chdir(dest)
    with open_archive(
        io.BytesIO(_tar_bytes(specs)), streaming=mode == "streaming"
    ) as reader:
        report = reader.extract_all(
            dest if spelling == "out" else ".",
            on_problem="continue",
            dry_run=mode == "dry-run",
            **kwargs,
        )
    assert [r.status.name for r in report.results] == expected
    blocked = [r for r in report.results if r.status is ExtractionStatus.BLOCKED]
    for result in blocked:
        # A link out of the destination is refused for that first.
        reason = "outside" if shape == "trusted-rooted" else "this extraction created"
        assert reason in str(result.error)
    if blocked and mode != "dry-run":
        assert not any(p.is_file() for p in (tmp_path / "out").rglob("*"))


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("dest", [".", "./"])
@pytest.mark.parametrize("name", ["s/x", "s/sub/x"])
def test_a_run_link_is_refused_when_dest_is_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dest: str, name: str
) -> None:
    # A destination spelled `.` is one character long, as is the run's link `s`:
    # the walk up from `s/x` must still reach `s`.
    archive = _tar_bytes([("dir", "e", None), ("sym", "s", "e"), ("file", name, b"x")])
    monkeypatch.chdir(tmp_path)
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(dest, on_problem="continue")
    assert report.results[-1].status is ExtractionStatus.BLOCKED
    assert "this extraction created" in str(report.results[-1].error)
    assert not any(p.is_file() for p in (tmp_path / "e").rglob("*"))


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
def test_a_deep_name_after_a_run_link_is_checked_without_recursion(
    tmp_path: Path,
) -> None:
    # The check that no parent is a symlink the run created walks up the name in a
    # loop: 300 components, with the recursion limit lowered to 150 frames above the
    # test's own, which a walk of one frame per component would pass. The name stays
    # short of macOS's 1024-byte path limit.
    deep = "a/" * 300 + "x"
    archive = _tar_bytes([("dir", "e", None), ("sym", "s", "e"), ("file", deep, b"x")])
    from archivey.internal.dry_run import remove_scratch

    depth = 0
    frame = sys._getframe()
    while frame is not None:
        depth += 1
        frame = frame.f_back
    limit = sys.getrecursionlimit()
    try:
        with open_archive(io.BytesIO(archive)) as reader:
            sys.setrecursionlimit(depth + 150)
            try:
                report = reader.extract_all(tmp_path / "out")
            finally:
                sys.setrecursionlimit(limit)
        assert [r.status for r in report.results] == [ExtractionStatus.EXTRACTED] * 3
    finally:
        # pytest removes its temp directories recursively, which a tree this deep
        # would break.
        remove_scratch(tmp_path / "out")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("policy", list(ExtractionPolicy))
def test_a_case_variant_of_a_run_link_is_refused_too(
    tmp_path: Path, policy: ExtractionPolicy
) -> None:
    # `S/x` reaches the run's `s -> e` on a filesystem that folds case: the link is
    # found by what is on disk, not by how the member spells it.
    dest = tmp_path / "out"
    dest.mkdir()
    if case_sensitive(dest):
        pytest.skip("needs a case-insensitive filesystem, where S and s are one entry")
    archive = _tar_bytes([("dir", "e", None), ("sym", "s", "e"), ("file", "S/x", b"x")])
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(dest, policy=policy, on_problem="continue")
    assert [r.status for r in report.results][-1] is ExtractionStatus.BLOCKED
    assert list((dest / "e").iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
def test_a_run_link_is_refused_where_the_filesystem_reports_inode_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With no inode to go by, the link is found by its folded physical key.
    lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda *a, **k: _NoInode(lstat(*a, **k)))
    archive = _tar_bytes(
        [
            ("dir", "e", None),
            ("sym", "s", "e"),
            ("file", "s/x", b"x"),
            ("file", "e/y", b"y"),
        ]
    )
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(archive)) as reader:
        report = reader.extract_all(dest, on_problem="continue")
    monkeypatch.undo()
    assert [r.status.name for r in report.results] == [
        "EXTRACTED",
        "EXTRACTED",
        "BLOCKED",
        "EXTRACTED",
    ]
    assert sorted(os.listdir(dest / "e")) == ["y"]


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("streaming", [False, True])
def test_a_callers_link_through_a_symlink_outside_dest_where_inode_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    # The caller's `c` leaves dest through `o/back`, a symlink outside it, and comes
    # back to the run's `s`. The symlink outside is never taken for a run link, and
    # the member is refused for the run's `s`.
    dest = tmp_path / "out"
    dest.mkdir()
    (tmp_path / "o").mkdir()
    os.symlink(dest / "s", tmp_path / "o" / "back")
    os.symlink(tmp_path / "o" / "back" / "sub", dest / "c")
    lstat = os.lstat
    monkeypatch.setattr(os, "lstat", lambda *a, **k: _NoInode(lstat(*a, **k)))
    archive = _tar_bytes(
        [("dir", "e/sub", None), ("sym", "s", "e"), ("file", "c/x", b"x")]
    )
    with open_archive(io.BytesIO(archive), streaming=streaming) as reader:
        report = reader.extract_all(dest, on_problem="continue")
    monkeypatch.undo()
    assert [r.status.name for r in report.results] == [
        "EXTRACTED",
        "EXTRACTED",
        "BLOCKED",
    ]
    assert "this extraction created" in str(report.results[-1].error)
    assert list((dest / "e" / "sub").iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
@pytest.mark.parametrize("streaming", [False, True])
def test_a_run_link_made_where_a_taken_back_directory_was_is_refused(
    tmp_path: Path, streaming: bool
) -> None:
    # `d/x` looks `d` up while `d` is the run's directory. The second `d/` is
    # filtered out, which takes the first one back and removes it; the link made at
    # `d` next is still found: removing the directory forgot the answer about `d`.
    specs = [
        ("dir", "e", None),
        ("sym", "q", "e"),
        ("dir", "d", None),
        ("hard", "d/x", "nope"),
        ("dir", "d", None),
        ("sym", "d", "e"),
        ("file", "d/y", b"y"),
    ]
    seen_dirs: list[str] = []

    def drop_second_d(m: ArchiveMember) -> ArchiveMember | None:
        if m.name.rstrip("/") == "d" and m.type is MemberType.DIRECTORY:
            seen_dirs.append(m.name)
            if len(seen_dirs) == 2:
                return None
        return m

    dest = tmp_path / "out"
    raw = _tar_bytes(specs)
    source = NonSeekableBytesIO(raw) if streaming else io.BytesIO(raw)
    with open_archive(source, pipe=streaming) as reader:
        report = reader.extract_all(
            dest,
            filter=drop_second_d,
            on_problem="continue",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["d/y"] is ExtractionStatus.BLOCKED
    assert not (dest / "e" / "y").exists()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX")
def test_a_run_link_made_where_a_parent_was_looked_up_before_is_refused(
    tmp_path: Path,
) -> None:
    # `p/y` looks `p` up while `p` is a file (`q` makes the run have a link, so the
    # look happens). The link that replaces that file is still found: no answer
    # about a file's name is kept.
    specs = [
        ("dir", "e", None),
        ("sym", "q", "e"),
        ("file", "p", b"p"),
        ("file", "p/y", b"y"),
        ("sym", "p", "e"),
        ("file", "p/x", b"x"),
    ]
    dest = tmp_path / "out"
    with open_archive(io.BytesIO(_tar_bytes(specs))) as reader:
        report = reader.extract_all(
            dest,
            overwrite=OverwritePolicy.REPLACE,
            on_problem="continue",
        )
    statuses = {r.member.name: r.status for r in report.results}
    assert statuses["p/x"] is ExtractionStatus.BLOCKED
    assert not (dest / "e" / "x").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks and hard links of one file")
@pytest.mark.parametrize("overwrite", [OverwritePolicy.REPLACE, OverwritePolicy.ERROR])
# ``e/A`` has the name ``s/A`` has, so only the key tells them apart.
@pytest.mark.parametrize("link", ["b", "e/A"])
def test_a_hard_link_does_not_take_the_claim_of_its_target(
    tmp_path: Path, overwrite: OverwritePolicy, link: str
) -> None:
    # The link is a hard link of ``d/A``, so two claims share one inode. ``s/A``
    # reaches ``d/A`` through the caller's symlink: it collides with ``d/A``, whose
    # claim is under its own key, and not with the link, whatever the identity
    # index would answer for the file.
    dest = tmp_path / "out"
    (dest / "d").mkdir(parents=True)
    (dest / "e").mkdir()
    (dest / "s").symlink_to("d")
    archive = _tar_bytes(
        [("file", "d/A", b"one"), ("hard", link, "d/A"), ("file", "s/A", b"two")]
    )
    if overwrite is OverwritePolicy.ERROR:
        with pytest.raises(ExtractionError) as info:
            open_and_extract(
                io.BytesIO(archive),
                dest,
                policy=ExtractionPolicy.STANDARD,
                overwrite=overwrite,
            )
        assert os.fspath(dest / "d" / "A") in str(info.value)
        return
    report = open_and_extract(
        io.BytesIO(archive),
        dest,
        policy=ExtractionPolicy.STANDARD,
        overwrite=overwrite,
    )
    assert [r.status for r in report.results] == [
        ExtractionStatus.OVERWRITTEN,
        ExtractionStatus.EXTRACTED,
        ExtractionStatus.EXTRACTED,
    ]
    assert report.results[2].path == dest / "d" / "A"
    assert (dest / "d" / "A").read_bytes() == b"two"
    assert (dest / link).read_bytes() == b"one"


@pytest.mark.parametrize(
    "policy", [ExtractionPolicy.STANDARD, ExtractionPolicy.TRUSTED]
)
@pytest.mark.parametrize("mkdir_fails", [False, True])
def test_a_directory_that_replaces_a_file_retires_the_file_s_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: ExtractionPolicy,
    mkdir_fails: bool,
) -> None:
    # The file's claim goes once the file is gone: when the directory landed over
    # it, and when its removal succeeded and the directory then could not be made.
    coordinators: list[ExtractionCoordinator] = []
    run = ExtractionCoordinator.run

    def spy(
        self: ExtractionCoordinator, reader: BaseArchiveReader, dest: str | Path
    ) -> list[ExtractionResult]:
        coordinators.append(self)
        return run(self, reader, dest)

    monkeypatch.setattr(ExtractionCoordinator, "run", spy)
    dest = tmp_path / "out"
    if mkdir_fails:
        real_mkdir = extraction_module.os.mkdir

        def mkdir(path: object, *args: object, **kwargs: object) -> None:
            if os.fspath(cast("str", path)).endswith("x"):
                raise OSError(errno.EACCES, "denied")
            real_mkdir(cast("str", path), *args, **kwargs)

        monkeypatch.setattr(extraction_module.os, "mkdir", mkdir)
    archive = _tar_bytes([("file", "x", b"one"), ("dir", "x", None)])
    with contextlib.suppress(ExtractionError, OSError):
        open_and_extract(
            io.BytesIO(archive),
            dest,
            policy=policy,
            overwrite=OverwritePolicy.REPLACE,
        )
    assert not (dest / "x").is_file()
    assert not coordinators[0]._state.placements


def _extraction_lstats(
    archive: bytes, dest: Path, monkeypatch: pytest.MonkeyPatch
) -> int:
    calls = 0
    real_lstat = os.lstat

    def counting_lstat(*args: object, **kwargs: object) -> os.stat_result:
        nonlocal calls
        calls += 1
        return real_lstat(*args, **kwargs)  # type: ignore[arg-type]

    with open_archive(io.BytesIO(archive)) as reader, monkeypatch.context() as m:
        m.setattr(os, "lstat", counting_lstat)
        reader.extract_all(dest)
    return calls


@pytest.mark.skipif(os.name == "nt", reason="Windows resolves each directory itself")
def test_a_new_directory_costs_the_same_lookups_at_any_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file in each of 40 new sibling directories, with no member at the top of
    the archive. Resolving a new directory's place and looking for an entry of the
    caller's in its way start from the directory above it, not from the destination,
    so what is left per level is the path-safety check of the member's own parent
    (one ``lstat`` a level, never cached)."""

    def lstats(depth: int) -> int:
        above = "/".join("abcdefghijklmnop"[:depth])
        names = [f"{above}/d{n}/f" for n in range(40)]
        archive = _tar_bytes([("file", name, b"x") for name in names])
        return _extraction_lstats(archive, tmp_path / f"out{depth}", monkeypatch)

    shallow, deep = lstats(2), lstats(12)
    # 40 members, 10 more levels each, one check a level, and the levels themselves.
    assert deep - shallow <= 40 * 10 + 60, (shallow, deep)


@pytest.mark.parametrize("missing", [0, 1, 2])
@pytest.mark.parametrize("above", [0, 1])
@pytest.mark.parametrize(
    "kind", ["file", "dangling", "link-to-file", "link-to-dir", "dir"]
)
@pytest.mark.parametrize(
    "overwrite",
    [
        OverwritePolicy.ERROR,
        OverwritePolicy.SKIP,
        OverwritePolicy.REPLACE,
        OverwritePolicy.RENAME,
    ],
)
def test_a_callers_entry_on_the_way_is_found_under_missing_directories(
    tmp_path: Path, overwrite: OverwritePolicy, kind: str, above: int, missing: int
) -> None:
    """The caller holds an entry where the archive needs a directory, ``missing``
    levels above the member's own parent and ``above`` real directories deep. A
    non-directory meets the overwrite policy; a directory, or a symlink to one inside
    the destination, is used."""
    dest = tmp_path / "out"
    base = dest.joinpath(*["up"] * above)
    base.mkdir(parents=True)
    real = dest / "real"
    real.mkdir()
    (dest / "kept").write_bytes(b"kept")
    entry = base / "e"
    if kind == "file":
        entry.write_bytes(b"old")
    elif kind == "dir":
        entry.mkdir()
    else:
        if os.name == "nt":
            pytest.skip("needs POSIX symlinks")
        target = {"dangling": "gone", "link-to-file": "kept", "link-to-dir": "real"}
        entry.symlink_to(dest / target[kind], target_is_directory=kind == "link-to-dir")
    name = "/".join([*["up"] * above, "e", *["m"] * missing, "f"])
    with open_archive(io.BytesIO(_tar_bytes([("file", name, b"new")]))) as reader:
        (result,) = reader.extract_all(
            dest, overwrite=overwrite, on_problem="continue"
        ).results
    assert (dest / "kept").read_bytes() == b"kept"
    inside = ["m"] * missing + ["f"]
    if kind in ("dir", "link-to-dir"):
        assert result.status is ExtractionStatus.EXTRACTED
        holder = real if kind == "link-to-dir" else entry
        assert holder.joinpath(*inside).read_bytes() == b"new"
        assert entry.is_symlink() == (kind == "link-to-dir")
    elif overwrite is OverwritePolicy.ERROR:
        assert result.status is ExtractionStatus.FAILED
        assert "already exists" in str(result.error)
        assert os.path.lexists(entry)
        assert not entry.is_dir()
    elif overwrite is OverwritePolicy.SKIP:
        assert result.status is ExtractionStatus.NOT_OVERWRITTEN
        assert os.path.lexists(entry)
        assert not entry.is_dir()
    else:
        assert result.status is ExtractionStatus.EXTRACTED
        renamed = overwrite is OverwritePolicy.RENAME
        folder = base / "e (1)" if renamed else entry
        assert folder.joinpath(*inside).read_bytes() == b"new"
        assert os.path.lexists(entry)
        assert entry.is_dir() is not renamed


@pytest.mark.skipif(os.name == "nt", reason="Windows drops '..' from a path by text")
def test_a_destination_spelled_through_an_entry_it_replaces_stays_usable(
    tmp_path: Path,
) -> None:
    """The destination is spelled through a directory inside it (``out/a/..``), and the
    member ``a`` replaces that directory under REPLACE. The next member still reaches
    the destination."""
    out = tmp_path / "out"
    (out / "a").mkdir(parents=True)
    (out / "b").write_bytes(b"old")
    archive = _tar_bytes([("file", "a", b"1"), ("file", "b/c", b"2")])
    with open_archive(io.BytesIO(archive)) as reader:
        results = reader.extract_all(
            out / "a" / "..", overwrite=OverwritePolicy.REPLACE, on_problem="continue"
        ).results
    assert results[1].status is ExtractionStatus.EXTRACTED
    assert (out / "b" / "c").read_bytes() == b"2"


def _files_and_links(root: Path) -> dict[str, str]:
    """Each file and symlink under ``root``: its text, or ``-> target``."""
    return {
        p.relative_to(root).as_posix(): (
            f"-> {os.readlink(p)}" if p.is_symlink() else p.read_text()
        )
        for p in root.rglob("*")
        if p.is_symlink() or p.is_file()
    }


@pytest.mark.skipif(os.name == "nt", reason="Windows drops '..' from a path by text")
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("spelling", ["dotdot", "symlink"])
@pytest.mark.parametrize(
    "names", [("x", "L", "X"), ("L", "y", "Y"), ("L", "y", "N/y"), ("x", "L", "N/x")]
)
def test_a_link_member_cannot_move_the_destination(
    tmp_path: Path, names: tuple[str, ...], spelling: str, streaming: bool
) -> None:
    """The destination is spelled through the caller's symlink ``out/L``, which the
    member ``L`` replaces with a link elsewhere. Every member still lands in ``out``, as
    it does for the plain spelling, and the caller's files in the directories the old
    spelling would reach stay as they were. ``N`` is the caller's link to ``out``."""

    def make(base: Path) -> Path:
        out = base / "out"
        for folder in ("initial", "sub/deep", "sub/sub"):
            (out / folder).mkdir(parents=True)
        (out / "L").symlink_to("initial")
        (out / "N").symlink_to(".")
        for place in ("sub", "sub/sub"):
            for name in ("x", "y"):
                (out / place / name).write_text("caller")
        return out

    entries = [
        ("sym", name, "sub/deep") if name == "L" else ("file", name, name.encode())
        for name in names
    ]
    trees = []
    statuses = []
    for spelled in (False, True):
        out = make(tmp_path / str(spelled))
        dest = out
        if spelled:
            dest = out / "L" / ".."
            if spelling == "symlink":
                dest = tmp_path / "link"
                dest.symlink_to(out / "L" / "..")
        previews = []
        for dry_run in (True, False):
            with open_archive(
                io.BytesIO(_tar_bytes(entries)), streaming=streaming
            ) as reader:
                results = reader.extract_all(
                    dest, overwrite=OverwritePolicy.REPLACE, dry_run=dry_run
                ).results
            previews.append([(r.status, r.path) for r in results])
        assert previews[0] == previews[1]
        statuses.append([r.status for r in results])
        trees.append(_files_and_links(out))
    assert trees[0] == trees[1]
    assert statuses[0] == statuses[1]
    assert trees[1]["L"] == "-> sub/deep"
    assert trees[1]["sub/x"] == trees[1]["sub/sub/y"] == "caller"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("chained", [False, True])
def test_a_destination_that_is_its_own_link_inside_itself_stays_put(
    tmp_path: Path, chained: bool
) -> None:
    """The destination is given as ``out/L``, a link back to ``out``, or as a link
    outside ``out`` to that one, and the member ``L`` replaces it."""
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    (out / "sub" / "x").write_bytes(b"caller")
    (out / "L").symlink_to(".", target_is_directory=True)
    dest = out / "L"
    if chained:
        dest = tmp_path / "link"
        dest.symlink_to(out / "L", target_is_directory=True)
    archive = _tar_bytes([("sym", "L", "sub"), ("file", "x", b"1")])
    with open_archive(io.BytesIO(archive)) as reader:
        reader.extract_all(dest, overwrite=OverwritePolicy.REPLACE)
    assert (out / "x").read_bytes() == b"1"
    assert (out / "sub" / "x").read_bytes() == b"caller"


@pytest.mark.parametrize("given", ["plain", "link", "relative", "dotdot"])
def test_a_destination_not_spelled_through_itself_keeps_its_spelling(
    tmp_path: Path, given: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (tmp_path / "other").mkdir()
    out.mkdir()
    dest = {"plain": out, "relative": Path("out"), "link": tmp_path / "link"}.get(
        given, tmp_path / "other" / ".." / "out"
    )
    if given == "link":
        dest.symlink_to("out", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    with open_archive(io.BytesIO(_tar_bytes([("file", "x", b"1")]))) as reader:
        (result,) = reader.extract_all(dest).results
    assert str(result.path) == str(dest / "x")


@pytest.mark.parametrize("spelled", ["o2/a/..", "o2/../o3", "o2", "O2/a/../../o2"])
def test_a_dry_run_spells_a_missing_destination_as_the_real_run_does(
    tmp_path: Path, spelled: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both runs settle the spelling before the real one creates the destination."""
    monkeypatch.chdir(tmp_path)
    archive = _tar_bytes([("file", "x", b"1")])
    paths = []
    for dry_run in (True, False):
        with open_archive(io.BytesIO(archive)) as reader:
            (result,) = reader.extract_all(spelled, dry_run=dry_run).results
        paths.append(str(result.path))
    assert paths[0] == paths[1]


@pytest.mark.skipif(os.name == "nt", reason="Windows drops '..' from a path by text")
@pytest.mark.parametrize("kind", ["file", "dangling", "loop", "file-above"])
def test_a_dry_run_refuses_a_destination_spelled_through_an_unusable_entry(
    tmp_path: Path, kind: str
) -> None:
    """``out/a/..`` where ``a`` cannot be entered: the real run cannot reach ``out``
    that way, so the dry run must not report that it can."""
    entry = tmp_path / "out" / "a"
    entry.parent.mkdir()
    if kind.startswith("file"):
        entry.write_bytes(b"")
    else:
        entry.symlink_to("missing" if kind == "dangling" else "a")
    dest = entry / "n" / ".." / ".." if kind == "file-above" else entry / ".."
    raised = []
    for dry_run in (True, False):
        with (
            open_archive(io.BytesIO(_tar_bytes([("file", "x", b"1")]))) as reader,
            pytest.raises(OSError) as info,
        ):
            reader.extract_all(dest, dry_run=dry_run)
        raised.append(info.value.errno)
    if kind == "dangling":
        # Refused by both; the dry run's prediction names it as an existing entry.
        assert raised == [errno.EEXIST, errno.ENOENT]
    else:
        assert raised[0] == raised[1]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_the_windows_walk_sees_the_names_inside_link_targets(tmp_path: Path) -> None:
    """The walk used on Windows, run here for spellings that both systems read alike."""
    root = tmp_path.resolve()
    out = root / "out"
    out.mkdir()
    (out / "L").symlink_to(".", target_is_directory=True)
    (root / "one").symlink_to(out / "L", target_is_directory=True)
    (root / "two").symlink_to("one", target_is_directory=True)
    (root / "plain").symlink_to("out", target_is_directory=True)
    walk = _names_passed_on_windows
    inside = os.fspath(out / "L")
    assert inside in walk(root / "two")
    assert inside in walk(out / "L")
    assert inside not in walk(root / "plain")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("dotdot", [False, True])
def test_a_destination_spelled_in_another_case_stays_put(
    tmp_path: Path, dotdot: bool
) -> None:
    """On a case-insensitive volume ``OUT/L`` passes through ``out``, so the member
    ``L`` must not move the destination."""
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    if not (tmp_path / "OUT").exists():
        pytest.skip("the filesystem is case-sensitive")
    (out / "sub" / "x").write_bytes(b"caller")
    (out / "L").symlink_to(out, target_is_directory=True)
    dest = tmp_path / "OUT" / "L"
    if dotdot:
        dest = dest / "sub" / ".."
    archive = _tar_bytes([("sym", "L", "sub"), ("file", "x", b"1")])
    with open_archive(io.BytesIO(archive)) as reader:
        reader.extract_all(dest, overwrite=OverwritePolicy.REPLACE)
    assert (out / "x").read_bytes() == b"1"
    assert (out / "sub" / "x").read_bytes() == b"caller"


def _model_case_folding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every lookup of ``OUT`` finds ``out``, as on a case-insensitive volume."""
    for name in ("lstat", "stat", "readlink", "mkdir", "open"):
        real = getattr(os, name)

        def folded(path: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            if isinstance(path, (str, os.PathLike)):
                path = os.fspath(path).replace("OUT", "out")
            return _real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, folded)


@pytest.mark.skipif(os.name == "nt", reason="Windows drops '..' from a path by text")
def test_a_dry_run_spells_a_missing_destination_as_the_real_run_does_in_another_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only once ``out`` exists can the disk say that ``OUT`` is the same folder."""
    monkeypatch.chdir(tmp_path)
    _model_case_folding(monkeypatch)
    archive = _tar_bytes([("file", "x", b"1")])
    paths = []
    for dry_run in (True, False):
        with open_archive(io.BytesIO(archive)) as reader:
            (result,) = reader.extract_all("OUT/a/../../out", dry_run=dry_run).results
        paths.append(str(result.path))
    assert paths == [str(tmp_path.resolve() / "out" / "x")] * 2


@pytest.mark.skipif(os.name == "nt", reason="the walk is the POSIX one")
def test_the_destination_check_costs_the_same_per_folder_on_a_deep_path(
    tmp_path: Path,
) -> None:
    deep = tmp_path.resolve().joinpath(*"d" * 200)
    deep.mkdir(parents=True)
    calls = 0

    def count(_frame: Any, event: str, _arg: Any) -> None:
        nonlocal calls
        calls += event in ("call", "c_call")

    with collector_paused():
        profiler = sys.getprofile()
        sys.setprofile(count)
        try:
            assert not resolves_through_itself(deep)
        finally:
            sys.setprofile(profiler)
    assert calls < 60 * len(deep.parts)


@pytest.mark.skipif(os.name == "nt", reason="the walk is the POSIX one")
@pytest.mark.parametrize("folds", [False, True])
def test_the_destination_check_compares_directories_not_spellings(
    tmp_path: Path, folds: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``OUT/L`` is a link to ``out``. Where the volume folds case, ``OUT`` is ``out``
    and the link is inside the destination; elsewhere they are two directories. The
    folding is modeled, so both run on any system."""
    root = tmp_path.resolve() / "case"
    (root / "out").mkdir(parents=True)
    holder = root / "out"
    if not folds:
        if (root / "OUT").exists():
            pytest.skip("the filesystem folds case")
        holder = root / "OUT"
        holder.mkdir()
    (holder / "L").symlink_to(root / "out", target_is_directory=True)
    if folds:
        _model_case_folding(monkeypatch)
    assert resolves_through_itself(root / "OUT" / "L") is folds
