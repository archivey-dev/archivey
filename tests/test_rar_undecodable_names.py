"""RAR names whose bytes do not decode stay distinct, as TAR names do.

A RAR5 name that is not valid UTF-8, and a RAR 1.5-4 8-bit name with a byte
windows-1252 leaves undefined, decode with ``surrogateescape``: each such byte is one
U+DC80-U+DCFF character, ``raw_name`` keeps the stored bytes, and extraction escapes
it the shared way (``%FF`` under ``STRICT``/``STANDARD``, the raw byte under
``TRUSTED``). They used to decode with ``replace``, so ``a\\xffq.txt`` and
``a\\xfeq.txt`` both listed as ``a\\ufffdq.txt`` and the first was superseded.

``unrar`` 7.00 reads a RAR5 name only up to its first invalid byte, so both of those
names are ``a`` to it. A read through ``unrar`` must still return each member's own
bytes; each reads through a synthetic archive, under a placeholder name.

``rar`` run under the C locale (a cron job, a container) decodes no byte above 0x7F and
stores each as a private-use character behind a U+FFFE mark. The ``c_locale_names``
fixtures hold such names, and both ``unrar`` and archivey put the bytes back.
"""

from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from archivey import ArchiveyConfig, ExtractionPolicy, MemberType, open_archive
from archivey.config import RarOptions
from archivey.internal.backends.rar.headers import (
    locale_mapped_escapes,
    restore_locale_mapped,
)
from archivey.internal.backends.rar.parser import parse_rar_archive
from tests.conftest import requires_binary
from tests.test_audit_rar_iso_dir import (
    _fixture,
    _hostile_argv_payloads,
    _rar3_build,
    _rar3_parse,
    _rar3_rename,
    _rar5_build,
    _rar5_file_blocks,
    _rar5_parse,
)

_UNRAR_ONLY = ArchiveyConfig(format_options=[RarOptions(decompressor="unrar")])
_NAMES = [b"a\xffq.txt", b"a\xfeq.txt"]


def _rar5_with_undecodable_names(tmp_path: Path, *, solid: bool) -> Path:
    """``hostile_argv__.rar`` with its first two members renamed, digests dropped.

    With no stored digest nothing downstream would notice a read that returned the
    sibling's bytes, so only the comparison below can.
    """
    blocks = _rar5_parse(_fixture("hostile_argv__.rar").read_bytes())
    files = _rar5_file_blocks(blocks)
    for block, name in zip(files, _NAMES):
        block["name"] = name
    for block in files:
        block["crc"] = None
    if solid:
        main = next(block for block in blocks if block["type"] == 1)
        main["body"] = bytes([main["body"][0] | 0x04]) + main["body"][1:]
        for block in files[1:]:
            block["cinfo"] |= 0x40
    path = tmp_path / "undecodable.rar"
    path.write_bytes(_rar5_build(blocks))
    return path


def _original_payloads() -> list[bytes]:
    payloads = _hostile_argv_payloads()
    return [payloads["canary.txt"], payloads["-inul"], payloads["@atfile"]]


def test_rar5_undecodable_names_list_as_distinct_members(tmp_path: Path) -> None:
    path = _rar5_with_undecodable_names(tmp_path, solid=False)
    with open_archive(path) as archive:
        members = archive.members()
    assert [m.name for m in members[:2]] == ["a\udcffq.txt", "a\udcfeq.txt"]
    assert [m.raw_name for m in members[:2]] == _NAMES
    assert all(m.is_current for m in members)


@requires_binary("unrar")
@pytest.mark.parametrize("solid", [False, True], ids=["nonsolid", "solid"])
def test_rar5_undecodable_names_each_read_their_own_bytes(
    tmp_path: Path, solid: bool
) -> None:
    """``unrar`` reads both names as ``a``; each read still returns its own member."""
    expected = _original_payloads()
    path = _rar5_with_undecodable_names(tmp_path, solid=solid)
    with open_archive(path, config=_UNRAR_ONLY) as archive:
        members = archive.members()
        # Reversed, so the second read has to skip what the shared mask selects first.
        got = [archive.read(member) for member in reversed(members)]
    assert got == list(reversed(expected))


@requires_binary("unrar")
@pytest.mark.parametrize(
    ("policy", "written"),
    [
        # STRICT refuses a name that is not UTF-8 instead of writing it.
        (ExtractionPolicy.STANDARD, ["a%FFq.txt", "a%FEq.txt"]),
        (ExtractionPolicy.TRUSTED, ["a\udcffq.txt", "a\udcfeq.txt"]),
    ],
    ids=lambda value: value.name if isinstance(value, ExtractionPolicy) else None,
)
def test_rar5_undecodable_names_extract_as_two_files(
    tmp_path: Path, policy: ExtractionPolicy, written: list[str]
) -> None:
    if policy is ExtractionPolicy.TRUSTED and sys.platform in ("win32", "darwin"):
        pytest.skip("the filesystem refuses a name that is not valid UTF-8")
    expected = _original_payloads()
    path = _rar5_with_undecodable_names(tmp_path, solid=False)
    dest = tmp_path / "out"
    with open_archive(path, config=_UNRAR_ONLY) as archive:
        archive.extract_all(dest, policy=policy)
    for name, payload in zip(written, expected):
        assert (dest / name).read_bytes() == payload
    assert os.fsencode(written[0]) != os.fsencode(written[1])


def _rar3_with_undefined_cp1252_bytes(tmp_path: Path) -> Path:
    blocks = _rar3_parse(_fixture("hostile_argv__rar4.rar").read_bytes())
    files = [block for block in blocks if block["type"] == 0x74]
    _rar3_rename(files[0], b"b\x81.txt")
    _rar3_rename(files[1], b"b\x8d.txt")
    path = tmp_path / "cp1252.rar"
    path.write_bytes(_rar3_build(blocks))
    return path


def test_rar3_bytes_undefined_in_windows_1252_stay_distinct(tmp_path: Path) -> None:
    """0x81 and 0x8D are undefined in windows-1252, the fallback for a Unix host."""
    with open_archive(_rar3_with_undefined_cp1252_bytes(tmp_path)) as archive:
        members = archive.members()
    assert [m.name for m in members[:2]] == ["b\udc81.txt", "b\udc8d.txt"]
    assert [m.raw_name for m in members[:2]] == [b"b\x81.txt", b"b\x8d.txt"]


@requires_binary("unrar")
def test_rar3_undefined_bytes_extract_escaped(tmp_path: Path) -> None:
    """A synthetic archive names no member, so no OS's reading of the name matters:
    macOS ``unrar`` would read both names as ``b``, and both still extract."""
    expected = _original_payloads()
    dest = tmp_path / "out"
    source = _rar3_with_undefined_cp1252_bytes(tmp_path)
    with open_archive(source, config=_UNRAR_ONLY) as archive:
        archive.extract_all(dest, policy=ExtractionPolicy.STANDARD)
    assert (dest / "b%81.txt").read_bytes() == expected[0]
    assert (dest / "b%8D.txt").read_bytes() == expected[1]


_LONG_NAME = "\u00fcn\u00efc\u00f6d\u00e9 \u65e5\u672c.txt"
_C_LOCALE_FIXTURES = ["c_locale_names__.rar", "c_locale_names__rar4.rar"]


@pytest.mark.parametrize("fixture", _C_LOCALE_FIXTURES)
def test_names_stored_under_the_c_locale_are_restored(fixture: str) -> None:
    with open_archive(_fixture(fixture)) as archive:
        members = {m.name: m for m in archive.members()}
        report = archive.diagnostics
    assert set(members) == {
        "d\u00efr/",
        "d\u00efr/l\u00efnk",
        "d\u00efr/h\u00e4rd.txt",
        f"d\u00efr/{_LONG_NAME}",
        "latin_\udce9.txt",
    }
    assert members["d\u00efr/l\u00efnk"].link_target == _LONG_NAME
    # One byte is not UTF-8: it is an escape, as in any name, and nothing is reported,
    # because RAR itself writes names this way.
    escaped = members.pop("latin_\udce9.txt")
    assert escaped.name_encoding == "surrogateescape"
    assert all(m.name_encoding is None for m in members.values())
    assert report.counts == {}


def test_a_hard_link_stored_under_the_c_locale_finds_its_target() -> None:
    with open_archive(_fixture("c_locale_names__.rar")) as archive:
        (link,) = [m for m in archive.members() if m.type is MemberType.HARDLINK]
        assert link.link_target in ("d\u00efr/h\u00e4rd.txt", f"d\u00efr/{_LONG_NAME}")
        assert archive.read(link) == b"hello\n"


def test_a_rar5_comment_stored_under_the_c_locale_is_restored() -> None:
    with open_archive(_fixture("c_locale_names__.rar")) as archive:
        assert archive.info.comment == "caf\u00e9 \u65e5\u672c"


@pytest.mark.parametrize("fixture", _C_LOCALE_FIXTURES)
def test_names_stored_under_the_c_locale_extract_by_their_own_name(
    tmp_path: Path, fixture: str
) -> None:
    with open_archive(_fixture(fixture)) as archive:
        archive.extract_all(
            tmp_path,
            # Not the symlink (Windows may refuse one) or the name that is not UTF-8
            # (STRICT refuses it).
            members=lambda m: m.type is not MemberType.SYMLINK and m.name.isprintable(),
        )
    assert (tmp_path / "d\u00efr" / _LONG_NAME).read_bytes() == b"hello\n"


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        # Without the mark, a private-use character is itself: unrar maps nothing.
        ("a\ue0c3\ue0a9.txt", "a\ue0c3\ue0a9.txt"),
        # U+E000 to U+E07F never go back to ASCII, so no "/" or control is hidden.
        ("a\ufffe\ue0c3\ue0a9\ue02f\ue000b", "a\u00e9\ue02f\ue000b"),
        # The mark stands once, before the first mapped byte; later runs need none.
        ("\ufffe\ue0c3\ue0a9x\ue0c3\ue0a9", "\u00e9x\u00e9"),
        # An overlong "/" is not UTF-8, so it stays two escapes.
        ("a\ufffe\ue0c0\ue0afb", "a\udcc0\udcafb"),
    ],
)
def test_only_marked_high_bytes_are_restored(
    tmp_path: Path, stored: str, shown: str
) -> None:
    blocks = _rar5_parse(_fixture("hostile_argv__.rar").read_bytes())
    _rar5_file_blocks(blocks)[0]["name"] = stored.encode()
    path = tmp_path / "mapped.rar"
    path.write_bytes(_rar5_build(blocks))
    with open_archive(path) as archive:
        first = archive.members()[0]
    assert (first.name, first.raw_name) == (shown, stored.encode())


@pytest.mark.parametrize(
    ("stored", "escaped"),
    [
        # The surrogate is a UTF-16 unit of the name, as WinRAR stores for an NTFS name.
        ("\ufffe\ue0c3\ue0a9\udce9", False),
        ("\ufffe\ue0e9", True),
        ("\ufffe\ue0e9x\udce9", True),
    ],
)
def test_only_a_restored_byte_counts_as_an_escape(stored: str, escaped: bool) -> None:
    with _fixture("c_locale_names__rar4.rar").open("rb") as f:
        info = parse_rar_archive(f).members[0]
    name = restore_locale_mapped(stored)
    info = replace(info, rar3_unicode_name=stored, filename=name)
    assert locale_mapped_escapes(info) is escaped
