"""Correctness bug hunt tests for sweep S88, Area 2 (writing, converting, pipes).

Each test asserts promised behaviour and is marked ``xfail(strict=True)`` against the
current ``main`` commit (98ad9acd11daca120833d914ec950cb0f5d4a8fe).
"""

from __future__ import annotations

import io
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from archivey.exceptions import ArchiveyUsageError
from archivey.writing import create_archive

_WHEN = datetime(2024, 5, 6, 7, 8, 10, tzinfo=UTC)


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs time.tzset")
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "ZipWriteBackend._dos_time converts timezone-aware datetimes to the machine's "
        "local timezone when reproducible=False, so the same call produces different "
        "ZIP bytes across timezones"
    ),
)
def test_s88_2_zip_aware_modified_depends_on_local_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Severity: high.

    Promise broken: ``dev-docs/topics/writing.md`` (§Guarantees, row 5) and
    ``src/archivey/writing.py`` (module docstring) state that the same calls give the
    same bytes with no machine-local time getting in, with the sole exception of a
    naive datetime without a zone when ``reproducible=False``.

    Bug location: ``src/archivey/internal/writing/zip.py:183`` — ``_dos_time`` uses
    ``zone = UTC if self._naive_as_utc else None`` and calls ``moment.astimezone(zone)``
    even when ``moment`` already carries a timezone, leaking the host's local timezone
    into the ZIP DOS date/time fields whenever ``reproducible=False``.
    """
    outputs: set[bytes] = set()
    for zone in ("UTC", "<-03>3"):
        with monkeypatch.context() as patched:
            patched.setenv("TZ", zone)
            time.tzset()
            out = io.BytesIO()
            with create_archive(out, "zip") as archive:
                archive.add_bytes("a.txt", b"hello", modified=_WHEN)
            outputs.add(out.getvalue())
    time.tzset()

    assert len(outputs) == 1


@pytest.mark.xfail(
    strict=True,
    raises=AttributeError,
    reason=(
        "add_path() calls name.rstrip('/') before checked_name() validates that name "
        "is a str, raising AttributeError instead of ArchiveyUsageError"
    ),
)
def test_s88_2_add_path_non_str_name_raises_attribute_error(tmp_path: Path) -> None:
    """Severity: medium.

    Promise broken: ``docs/gotchas.md`` (§Errors) promises that a mistake in calling
    code raises ``ArchiveyUsageError``, and ``src/archivey/internal/writing/names.py``
    (``checked_name``) checks that ``name`` is a ``str`` and raises
    ``ArchiveyUsageError``.

    Bug location: ``src/archivey/writing.py:637`` — ``name.rstrip("/")`` runs before
    ``checked_name`` checks the type of ``name``, raising ``AttributeError``.
    """
    sample = tmp_path / "hello.txt"
    sample.write_bytes(b"hello")
    bad_name: Any = 123

    out = io.BytesIO()
    with create_archive(out, "tar") as archive, pytest.raises(ArchiveyUsageError):
        archive.add_path(sample, name=bad_name)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "add_path() strips trailing '/' from name= even for a regular file, accepting "
        "a folder-shaped name that add_bytes() and add_member() refuse"
    ),
)
def test_s88_2_add_path_file_trailing_slash_name_not_refused(tmp_path: Path) -> None:
    """Severity: low.

    Promise broken: ``dev-docs/topics/writing.md`` (§Guarantees, row 7) promises that
    names given by the caller follow one rule in every format, and
    ``src/archivey/internal/writing/names.py:42`` enforces that only a folder's name
    ends in ``/``.

    Bug location: ``src/archivey/writing.py:637`` — ``name.rstrip("/")`` strips
    trailing slashes unconditionally, even when ``member is not None`` (a regular file
    or symlink), so ``add_path(file, name="notes.txt/")`` succeeds instead of raising
    ``ArchiveyUsageError``.
    """
    sample = tmp_path / "notes.txt"
    sample.write_bytes(b"hello")

    out = io.BytesIO()
    with create_archive(out, "tar") as archive:
        try:
            archive.add_path(sample, name="notes.txt/")
        except ArchiveyUsageError:
            return
        raise AssertionError(
            "add_path() accepted trailing '/' in name= for a regular file"
        )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "ArchiveWriter._add() skips resolve_level() when compression= is omitted, and "
        "ZipWriteBackend.begin() resets level to 'default' for empty files before "
        "validating it, so an invalid level= is silently ignored"
    ),
)
def test_s88_2_zip_invalid_level_without_compression_ignored_on_empty_file() -> None:
    """Severity: medium.

    Promise broken: ``src/archivey/writing.py`` (``create_archive`` and
    ``ArchiveWriter.add_bytes`` docstrings) promises that ``level`` must be
    ``"fast"``, ``"default"``, ``"max"`` or a number the compression method knows, and
    invalid values raise ``ArchiveyUsageError`` (as they do when ``compression=`` is
    also passed).

    Bug location: ``src/archivey/writing.py:495`` — ``resolve_level`` is only called
    when ``compression=`` is explicitly given (``method is not None``). When omitted,
    ``src/archivey/internal/writing/zip.py:230-231`` overwrites ``level = "default"``
    for empty files (and non-file entries) before ``resolve_level`` runs at line 254,
    silently ignoring an invalid ``level=``.
    """
    out = io.BytesIO()
    with create_archive(out, "zip") as archive:
        bad_level: Any = "bogus"
        try:
            archive.add_bytes("empty.txt", b"", level=bad_level)
        except ArchiveyUsageError:
            return
        raise AssertionError(
            "add_bytes() silently accepted level='bogus' on an empty ZIP member"
        )
