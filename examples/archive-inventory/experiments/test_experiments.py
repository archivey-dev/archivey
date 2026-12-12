import hashlib
import io
import stat
import struct
import zipfile

import archivey
import pytest
from integrity_api import assess
from pipe_api import current_digests, open_pipe

from archive_inventory.scan import scan


def zip_case(link: bool) -> io.BytesIO:
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as writer:
        item = zipfile.ZipInfo("alias" if link else "file")
        if link:
            item.create_system = 3
            item.external_attr = (stat.S_IFLNK | 0o777) << 16
        writer.writestr(item, b"target")
    source.seek(0)
    return source


def test_type_error_on_ordinary_zip() -> None:
    with (
        open_pipe(zip_case(False)) as reader,
        reader.stream_provisional_members() as entries,
    ):
        item, stream = next(entries)
        assert stream is not None
        with pytest.raises(AttributeError, match="is_file"):
            _ = item.is_file  # type: ignore[attr-defined]


def test_original_silently_hashes_symlink() -> None:
    with (
        archivey.open_archive(zip_case(True), pipe=True) as reader,
        reader.stream_members() as entries,
    ):
        assert [
            hashlib.sha256(stream.read()).hexdigest()
            for member, stream in entries
            if member.is_file and stream is not None
        ]
    rows, listed = current_digests(zip_case(True))
    assert listed
    assert len(rows) == 1 and rows[0].sha256 is None


def test_asynchronous_finality_on_failed_pipe() -> None:
    raw = zip_case(False).getvalue()
    offset = struct.unpack_from("<I", raw, len(raw) - 6)[0]
    rows, listed = current_digests(io.BytesIO(raw[:offset]))
    assert not listed
    assert rows[0].state == "unconfirmed"
    assert rows[0].sha256 is None


def test_integrity_assessment_distinguishes_suspicion() -> None:
    import tarfile

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        item = tarfile.TarInfo("payload")
        item.size = 1
        archive.addfile(item, io.BytesIO(b"a"))
    full = assess(scan(io.BytesIO(data.getvalue())))
    cut = assess(scan(io.BytesIO(data.getvalue()[:1024])))
    assert full.status == "clean"
    assert cut.status == "suspect"
    assert cut.evidence == ("archive_eof_marker_missing",)


def test_nested_reader_releases_parent_on_exception() -> None:
    from nested_api import open_nested

    def wrap(name: str, payload: bytes) -> bytes:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as writer:
            writer.writestr(name, payload)
        return data.getvalue()

    source = io.BytesIO(wrap("inner.zip", wrap("deep.zip", wrap("leaf", b"payload"))))
    with archivey.open_archive(source, seekable_members=True) as reader:
        member = reader.members()[0]
        with (
            pytest.raises(LookupError),
            open_nested(reader, member) as child,
            open_nested(child, child.members()[0]) as grandchild,
        ):
            assert grandchild.read(grandchild.members()[0]) == b"payload"
            raise LookupError("consumer stopped early")
        assert reader.read(member).startswith(b"PK")
