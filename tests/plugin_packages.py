"""Small distributions installed in a directory, for the tests of installed plugins.

Every module made here adds its name to a list when it runs (:data:`RECORD_RUN`), so a
test sees which code of a package ran."""

from __future__ import annotations

import csv
import importlib
import io
from collections.abc import Mapping
from pathlib import Path

RAN = "_archivey_test_ran"
RECORD_RUN = (
    f"import builtins\nbuiltins.__dict__.setdefault({RAN!r}, []).append(__name__)\n"
)

ACE_MAGIC = b"ACEP\0\1"

ACE_MANIFEST = """
api = "1.0"

[[format]]
name = "ace"
extensions = [".ace"]
signatures = [{ offset = 0, hex = "414345500001" }]
handler = "ace_plugin.reader:AceHandler"
"""

ACE_READER = """
from archivey.formats import IndexedFormatHandler, IndexedReader, Magic, MemberData
from archivey.formats import MemberRecord
from archivey.types import ArchiveFormat, ArchiveMember, MemberType


class AceReader(IndexedReader):
    def __init__(self, source):
        self._source = source

    def iter_members(self):
        size = self._source.size - 6
        yield MemberRecord(ArchiveMember(type=MemberType.FILE, name="a", size=size), 6)

    def open_member(self, member, locator):
        return MemberData(self._source.view(locator, member.size))


class AceHandler(IndexedFormatHandler):
    format = ArchiveFormat("ace")
    extensions = (".ace",)
    magic = (Magic(0, b"ACEP\\0\\1"),)

    def open(self, source, context):
        return AceReader(source)
"""


def ace_package(
    manifest: str | None = ACE_MANIFEST, more: Mapping[str, str] = {}
) -> dict[str, str]:
    """The files of ``ace_plugin``, which reads a file of :data:`ACE_MAGIC` and data as an
    archive of one member ``a``. ``more`` adds modules or replaces them."""
    files = {
        "ace_plugin/__init__.py": RECORD_RUN,
        "ace_plugin/reader.py": RECORD_RUN + ACE_READER,
    }
    if manifest is not None:
        files["ace_plugin/archivey-manifest.toml"] = manifest
    return {**files, **{name: RECORD_RUN + text for name, text in more.items()}}


def install(
    site: Path,
    dist: str,
    files: Mapping[str, str],
    *,
    points: str | None = None,
    unlisted: tuple[str, ...] = (),
    metadata: Mapping[str, str] = {},
) -> None:
    """``files`` as the distribution ``dist``, as an installer leaves them: the entry
    points ``points``, and a ``RECORD`` of every file that is not in ``unlisted``."""
    info = f"{dist.replace('-', '_')}-1.2.dist-info"
    everything = dict(files)
    everything[f"{info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.2\n"
    )
    if points is not None:
        everything[f"{info}/entry_points.txt"] = f"[archivey.plugins]\n{points}\n"
    for name, text in metadata.items():
        everything[f"{info}/{name}"] = text
    listed = [name for name in everything if name not in unlisted]
    record = io.StringIO()
    # As installers write it: a name with a comma in it goes in quotes.
    csv.writer(record, lineterminator="\n").writerows(
        (name, "", "") for name in (*listed, f"{info}/RECORD")
    )
    everything[f"{info}/RECORD"] = record.getvalue()
    for name, text in everything.items():
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    importlib.invalidate_caches()
