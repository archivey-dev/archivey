"""Property test of INV-20 (dev-docs/invariants.md): a member's data fields describe
its own data, whatever the archive holds and however it is read.

Random small TARs and ZIPs of files, directories, symlinks, hard links, FIFOs and
devices are listed by random access, by a forward pass and (TAR) from a pipe. Every
member must follow the rule of ``tests/data_fields_util.py``, list the exact size the
rule gives it, and no size may be ``None``: the sizes of an archive add up to the bytes
of its files plus its symlink targets.

``test_member_data_fields.py`` holds every format to the same rule on fixtures.
"""

from __future__ import annotations

import io
import stat
import tarfile
import zipfile
from dataclasses import dataclass

import pytest

try:
    from hypothesis import given, strategies as st
except ImportError:  # pragma: no cover - [core-only] leg
    pytest.skip("hypothesis not installed (dev group)", allow_module_level=True)

from archivey import ArchiveMember, open_archive, open_pipe
from tests.data_fields_util import assert_data_fields
from tests.streams_util import NonSeekableBytesIO


@dataclass(frozen=True)
class Entry:
    kind: str  # "file" | "dir" | "symlink" | "hardlink" | "fifo" | "device"
    data: bytes = b""
    target: str = ""

    def size(self) -> int:
        """The size the rule gives the entry."""
        if self.kind == "file":
            return len(self.data)
        if self.kind == "symlink":
            return len(self.target.encode())
        return 0


_target = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs", "Cc"), blacklist_characters="\\"
    ),
    min_size=1,
    max_size=140,
).filter(lambda text: text.strip("/. ") != "" and not text.startswith("/"))

_entry = st.one_of(
    st.builds(Entry, st.just("file"), data=st.binary(max_size=300)),
    st.builds(Entry, st.just("dir")),
    st.builds(Entry, st.just("symlink"), target=_target),
    st.builds(Entry, st.just("hardlink")),
    st.builds(Entry, st.just("fifo")),
    st.builds(Entry, st.just("device")),
)
_entries = st.lists(_entry, min_size=1, max_size=8)

_TAR_TYPES = {
    "dir": tarfile.DIRTYPE,
    "symlink": tarfile.SYMTYPE,
    "hardlink": tarfile.LNKTYPE,
    "fifo": tarfile.FIFOTYPE,
    "device": tarfile.CHRTYPE,
}


def _tar(entries: list[Entry], fmt: int) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=fmt) as tar:
        # A file first, so that every hard link has an earlier member to name.
        first = tarfile.TarInfo("first.bin")
        first.size = 3
        tar.addfile(first, io.BytesIO(b"abc"))
        for number, entry in enumerate(entries):
            info = tarfile.TarInfo(f"m{number}")
            if entry.kind == "file":
                info.size = len(entry.data)
                tar.addfile(info, io.BytesIO(entry.data))
                continue
            info.type = _TAR_TYPES[entry.kind]
            if entry.kind == "symlink":
                info.linkname = entry.target
            elif entry.kind == "hardlink":
                info.linkname = "first.bin"
            tar.addfile(info)
    return out.getvalue()


def _zip(entries: list[Entry], method: int) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", method) as zf:
        for number, entry in enumerate(entries):
            if entry.kind == "dir":
                zf.writestr(zipfile.ZipInfo(f"m{number}/"), b"")
            elif entry.kind == "symlink":
                info = zipfile.ZipInfo(f"m{number}")
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, entry.target.encode())
            else:
                zf.writestr(f"m{number}", entry.data)
    return out.getvalue()


def _check(members: list[ArchiveMember], expected: dict[str, Entry], how: str) -> None:
    assert {m.name.rstrip("/") for m in members} == set(expected), how
    for member in members:
        assert_data_fields(member)
        entry = expected[member.name.rstrip("/")]
        assert member.size == entry.size(), f"{how}: {entry.kind} {member.name!r}"
    assert sum(m.size or 0 for m in members) == sum(
        entry.size() for entry in expected.values()
    )


@given(
    entries=_entries,
    fmt=st.sampled_from([tarfile.GNU_FORMAT, tarfile.PAX_FORMAT]),
)
def test_tar_data_fields_describe_the_members_own_data(
    entries: list[Entry], fmt: int
) -> None:
    data = _tar(entries, fmt)
    expected = {f"m{n}": entry for n, entry in enumerate(entries)}
    expected["first.bin"] = Entry("file", data=b"abc")
    with open_archive(io.BytesIO(data), format="tar") as reader:
        _check(reader.members(), expected, "random access")
    with open_archive(io.BytesIO(data), format="tar", streaming=True) as reader:
        _check([m for m, _ in reader.stream_members()], expected, "forward pass")
    with open_pipe(NonSeekableBytesIO(data), format="tar") as reader:
        _check([m for m, _ in reader.stream_members()], expected, "pipe")


@given(
    entries=_entries,
    method=st.sampled_from([zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED]),
)
def test_zip_data_fields_describe_the_members_own_data(
    entries: list[Entry], method: int
) -> None:
    # A ZIP stores no hard link, FIFO or device: those entries are written as files.
    entries = [
        e if e.kind in ("file", "dir", "symlink") else Entry("file", data=e.data)
        for e in entries
    ]
    data = _zip(entries, method)
    expected = {f"m{n}": entry for n, entry in enumerate(entries)}
    with open_archive(io.BytesIO(data), format="zip") as reader:
        _check(reader.members(), expected, "random access")
    with open_archive(io.BytesIO(data), format="zip", streaming=True) as reader:
        _check([m for m, _ in reader.stream_members()], expected, "forward pass")
    with open_pipe(NonSeekableBytesIO(data), format="zip") as reader:
        for _member, _stream in reader.stream_members():
            pass
        # A ZIP's index comes last: the fields are known once the loop has ended.
        _check(reader.members_report().members, expected, "pipe")
