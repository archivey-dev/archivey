"""An indexed reader owns the child archive and the seekable member it uses."""

from collections.abc import Iterator
from contextlib import contextmanager

import archivey


@contextmanager
def open_nested(
    parent: archivey.ArchiveReader,
    member: archivey.ArchiveMember,
) -> Iterator[archivey.ArchiveReader]:
    with (
        parent.open(member) as stream,
        archivey.open_archive(stream, parent=parent, seekable_members=True) as reader,
    ):
        yield reader
