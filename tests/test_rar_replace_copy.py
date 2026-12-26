"""A ``replace()`` copy of a RAR member reads like the member it was made from.

The RAR reader keeps per-member state for its program reads (``unrar``, ``unar``)
keyed by the reader's own member objects, so a read of a copy goes through the
reader's own member. A late size the read fills goes on that member, never on the
copy, which keeps the ``member_state_final`` it was copied with
(``dev-docs/topics/member-model.md``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from archivey import open_archive
from tests.conftest import requires_binary
from tests.rar_util import flag_size_unknown

_RAR = Path(__file__).parent / "fixtures" / "rar"

pytestmark = requires_binary("unrar")


@pytest.mark.parametrize("fixture", ["basic_solid__.rar", "basic_solid__rar4.rar"])
def test_a_copy_of_a_compressed_member_reads_its_bytes(fixture: str) -> None:
    with open_archive(_RAR / fixture) as reader:
        members = [m for m in reader.members() if m.is_file]
        assert members
        for member in members:
            assert reader.read(member.replace(name="renamed")) == reader.read(member)


def test_a_full_read_of_a_copy_fills_the_size_of_the_listed_member(
    tmp_path: Path,
) -> None:
    path = tmp_path / "unknown.rar"
    path.write_bytes(flag_size_unknown((_RAR / "basic_solid__.rar").read_bytes()))
    with open_archive(path) as reader:
        member = next(m for m in reader.members() if m.is_file and m.size is None)
        assert not member.member_state_final
        copy = member.replace(name="renamed")
        data = reader.read(copy)
        assert member.size == len(data)
        assert member.member_state_final
        assert copy.size is None
        assert not copy.member_state_final
