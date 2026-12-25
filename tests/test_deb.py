"""The Debian package reader against packages written by dpkg-deb
(``fixtures/deb/make-archives.sh``), and against packages this file builds, read from a
file and from a pipe."""

from __future__ import annotations

import bz2
import hashlib
import io
import lzma
import random
import tarfile
import time
from pathlib import Path

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    CorruptionError,
    MemberType,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
)
from archivey.diagnostics import DiagnosticCode, DigestContext
from archivey.types import ExtractionStatus, HashAlgorithm, Verification
from tests.conftest import requires_zstd
from tests.memory_util import traced_peak
from tests.streams_util import NonSeekableBytesIO

DEB = ArchiveFormat.DEB
DATA = Path(__file__).parent / "fixtures" / "deb"
SCRIPT = b"#!/bin/sh\necho hello\n"
BLOB = __import__("random").Random(1).randbytes(5001)

# What dpkg-deb -R unpacks: the data tar at the root, the control tar under DEBIAN/.
LISTED = {
    "DEBIAN/": MemberType.DIRECTORY,
    "DEBIAN/control": MemberType.FILE,
    "DEBIAN/md5sums": MemberType.FILE,
    "DEBIAN/postinst": MemberType.FILE,
    ".": MemberType.DIRECTORY,
    "usr/": MemberType.DIRECTORY,
    "usr/bin/": MemberType.DIRECTORY,
    "usr/bin/hello": MemberType.FILE,
    "usr/bin/hello-hard": MemberType.HARDLINK,
    "usr/share/": MemberType.DIRECTORY,
    "usr/share/doc/": MemberType.DIRECTORY,
    "usr/share/doc/hello/": MemberType.DIRECTORY,
    "usr/share/doc/hello/data.bin": MemberType.FILE,
    "usr/share/doc/hello/link": MemberType.SYMLINK,
}
FIXTURES = [
    pytest.param("xz", id="xz"),
    pytest.param("gzip", id="gzip"),
    pytest.param("zstd", id="zstd", marks=requires_zstd()),
]


def _tar(members: list[tuple[str, bytes | None]], compress: str = "") -> bytes:
    """A tar of (name, data) pairs, ``data`` None for a directory, compressed with
    ``compress`` (``""``, ``gz``, ``xz``, ``bz2`` or ``lzma``). A name ending in
    ``@link`` is a hard link and one ending in ``@symlink`` a symlink, ``data`` its
    target."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.mtime = 1_700_000_000
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif name.endswith("@link"):
                info.name = name.removesuffix("@link")
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode()
                tar.addfile(info)
            elif name.endswith("@symlink"):
                info.name = name.removesuffix("@symlink")
                info.type = tarfile.SYMTYPE
                info.linkname = data.decode()
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    raw = out.getvalue()
    if compress == "gz":
        import gzip

        return gzip.compress(raw, mtime=0)
    if compress == "xz":
        return lzma.compress(raw)
    if compress == "bz2":
        return bz2.compress(raw)
    if compress == "lzma":
        return lzma.compress(raw, format=lzma.FORMAT_ALONE)
    return raw


def _ar(*members: tuple[bytes, bytes]) -> bytes:
    out = bytearray(b"!<arch>\n")
    for name, data in members:
        out += name.ljust(16) + b"0".ljust(12) + b"0".ljust(6) + b"0".ljust(6)
        out += b"100644".ljust(8) + str(len(data)).encode().ljust(10) + b"`\n" + data
        out += b"\n" * (len(data) & 1)
    return bytes(out)


CONTROL = b"Package: tiny\nVersion: 2:1.0-3\nArchitecture: amd64\n"


def _md5sums(files: dict[str, bytes]) -> bytes:
    return b"".join(
        hashlib.md5(data).hexdigest().encode() + b"  " + name.encode() + b"\n"
        for name, data in files.items()
    )


FILES = {"usr/a": b"alpha", "usr/b": b"beta" * 1000}


def _deb(
    *,
    version: bytes = b"2.0\n",
    control: list[tuple[str, bytes | None]] | None = None,
    data: list[tuple[str, bytes | None]] | None = None,
    control_kind: str = "",
    data_kind: str = "xz",
    before: tuple[tuple[bytes, bytes], ...] = (),
    between: tuple[tuple[bytes, bytes], ...] = (),
    after: tuple[tuple[bytes, bytes], ...] = (),
    version_name: bytes = b"debian-binary",
) -> bytes:
    if control is None:
        control = [
            ("./", None),
            ("./control", CONTROL),
            ("./md5sums", _md5sums(FILES)),
        ]
    if data is None:
        data = [("./", None), ("./usr/", None)]
        data += [(f"./{name}", content) for name, content in FILES.items()]
    control_name = b"control.tar" + (
        b"." + control_kind.encode() if control_kind else b""
    )
    data_name = b"data.tar" + (b"." + data_kind.encode() if data_kind else b"")
    return _ar(
        *before,
        (version_name, version),
        (control_name, _tar(control, control_kind)),
        *between,
        (data_name, _tar(data, data_kind)),
        *after,
    )


def _source(data: bytes, pipe: bool) -> io.BytesIO:
    return NonSeekableBytesIO(data) if pipe else io.BytesIO(data)


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("kind", FIXTURES)
def test_dpkg_deb_packages_list_as_dpkg_deb_unpacks_them(kind: str, pipe: bool) -> None:
    raw = (DATA / f"hello-{kind}.deb").read_bytes()
    with open_archive(_source(raw, pipe), pipe=pipe) as reader:
        listed = {}
        for member, stream in reader.stream_members():
            listed[member.name] = (member.type, stream.read() if stream else None)
            if member.name == "usr/share/doc/hello/data.bin":
                assert member.verified == Verification.CHECKSUM
                assert member.hashes[HashAlgorithm.MD5] == hashlib.md5(BLOB).digest()
        info = reader.info
        assert not reader.diagnostics.retained
    assert {name: kind for name, (kind, _) in listed.items()} == LISTED
    assert list(listed) == list(LISTED)
    assert listed["usr/bin/hello"][1] == SCRIPT
    assert listed["usr/share/doc/hello/data.bin"][1] == BLOB
    assert listed["DEBIAN/control"][1].startswith(b"Package: hello\n")
    assert info.format == DEB
    assert info.format_version == "2.0"
    assert info.is_solid
    assert dict(info.extra) == {
        "deb.package": "hello",
        "deb.version": "1.0-1",
        "deb.architecture": "all",
    }


def test_members_open_in_any_order() -> None:
    with open_archive(DATA / "hello-xz.deb") as reader:
        members = {m.name: m for m in reader.members()}
        assert reader.read("usr/share/doc/hello/data.bin") == BLOB
        assert reader.read("DEBIAN/postinst") == b"#!/bin/sh\nexit 0\n"
        assert reader.read("usr/bin/hello") == SCRIPT
    assert members["usr/bin/hello-hard"].link_target == "usr/bin/hello"
    assert members["usr/share/doc/hello/link"].link_target == "../../../bin/hello"
    assert members["DEBIAN/postinst"].mode == 0o755
    # Only the data files md5sums lists carry a digest.
    with_md5 = {n for n, m in members.items() if HashAlgorithm.MD5 in m.hashes}
    assert with_md5 == {"usr/bin/hello", "usr/share/doc/hello/data.bin"}


def test_a_member_seeks_back_and_forth() -> None:
    """With ``seekable_members=True`` (the shared seek matrix has no deb row)."""
    with (
        open_archive(DATA / "hello-xz.deb", seekable_members=True) as reader,
        reader.open("usr/share/doc/hello/data.bin") as stream,
    ):
        assert stream.seekable()
        stream.seek(4000)
        assert stream.read(10) == BLOB[4000:4010]
        stream.seek(5)
        assert stream.read(10) == BLOB[5:15]
        stream.seek(0)
        assert stream.read() == BLOB


def test_detection_and_the_raw_ar_view() -> None:
    path = DATA / "hello-xz.deb"
    assert detect_format(path).format == DEB
    with open_archive(path, format=ArchiveFormat.AR) as reader:
        names = [m.name for m in reader.members()]
    assert names == ["debian-binary", "control.tar.xz", "data.tar.xz"]


def test_a_gnu_ar_name_with_a_slash_is_a_deb() -> None:
    raw = _deb(version_name=b"debian-binary/")
    assert detect_format(io.BytesIO(raw)).format == DEB


@pytest.mark.parametrize(
    ("control_kind", "data_kind"),
    [("", ""), ("gz", "bz2"), ("xz", "lzma")],
    ids=["plain", "gz-bz2", "xz-lzma"],
)
def test_every_compression_dpkg_deb_reads(control_kind: str, data_kind: str) -> None:
    raw = _deb(control_kind=control_kind, data_kind=data_kind)
    with open_archive(NonSeekableBytesIO(raw), pipe=True) as reader:
        read = {m.name: s.read() for m, s in reader.stream_members() if s}
        extra = dict(reader.info.extra)
    assert read["usr/a"] == b"alpha"
    assert read["usr/b"] == b"beta" * 1000
    assert extra["deb.version"] == "2:1.0-3"


def test_a_wrong_md5_fails_the_read() -> None:
    sums = _md5sums({"usr/a": b"other", "usr/b": FILES["usr/b"]})
    raw = _deb(control=[("./control", CONTROL), ("./md5sums", sums)])
    with open_archive(io.BytesIO(raw)) as reader:
        assert reader.read("usr/b") == FILES["usr/b"]
        with pytest.raises(CorruptionError):
            reader.read("usr/a")


@pytest.mark.parametrize("fallback", [None, "cp932", "auto"])
def test_md5sums_match_names_that_are_not_utf8(fallback: str | None) -> None:
    # The data tar guesses its names' encoding after md5sums is read.
    raw_names = [n.encode("cp932") for n in ("usr/呆", "usr/日本語の資料フォルダ.txt")]
    names = [raw.decode("utf-8", "surrogateescape") for raw in raw_names]
    good = hashlib.md5(b"good").hexdigest().encode()
    lines = [good + b"  " + raw_names[0], b"z" * 32 + b"  " + raw_names[1]]
    package = _deb(
        control=[("./control", CONTROL), ("./md5sums", b"\n".join(lines))],
        data=[(f"./{name}", b"bad") for name in names],
    )
    config = ArchiveyConfig(fallback_encoding=fallback)
    with open_archive(io.BytesIO(package), config=config) as archive:
        checked, unreadable = archive.members()[-2:]
        assert checked.hashes[HashAlgorithm.MD5] == hashlib.md5(b"good").digest()
        assert any(
            d.code is DiagnosticCode.DIGEST_UNVERIFIABLE for d in unreadable.diagnostics
        )
        with pytest.raises(CorruptionError):
            archive.read(checked)


def test_blank_lines_before_the_control_fields_are_skipped() -> None:
    """dpkg-deb builds and shows such a package. The paragraph still ends at the first
    blank line after a field."""
    control = b"\n \n" + CONTROL + b"\nPackage: other\n"
    raw = _deb(control=[("./", None), ("./control", control)])
    with open_archive(io.BytesIO(raw)) as reader:
        reader.members()
        assert dict(reader.info.extra) == {
            "deb.package": "tiny",
            "deb.version": "2:1.0-3",
            "deb.architecture": "amd64",
        }


def _md5sums_package(*lines: bytes) -> bytes:
    return _deb(control=[("./control", CONTROL), ("./md5sums", b"\n".join(lines))])


def test_a_file_whose_md5sums_line_has_no_md5_reports_its_data_as_unchecked() -> None:
    """A vendor build wrote SHA-256 digests in ``md5sums``: the file lists with no
    digest, and says so, where a file ``md5sums`` never names says nothing."""
    sha = hashlib.sha256(FILES["usr/b"]).hexdigest().encode()
    raw = _md5sums_package(
        hashlib.md5(FILES["usr/a"]).hexdigest().encode() + b"  usr/a",
        sha + b"  usr/b",
    )
    with open_archive(io.BytesIO(raw)) as reader:
        members = {m.name: m for m in reader.members()}
        assert reader.read("usr/b") == FILES["usr/b"]
        assert reader.diagnostics.counts == {DiagnosticCode.DIGEST_UNVERIFIABLE: 1}
    (diagnostic,) = members["usr/b"].diagnostics
    assert diagnostic.code is DiagnosticCode.DIGEST_UNVERIFIABLE
    context = diagnostic.context
    assert isinstance(context, DigestContext)
    assert (context.member_name, context.algorithm, context.reason) == (
        "usr/b",
        "md5",
        "stored_digest_malformed",
    )
    assert not members["usr/b"].hashes
    assert not members["usr/a"].diagnostics
    assert not members["DEBIAN/control"].diagnostics


@pytest.mark.parametrize("valid_first", [True, False])
def test_a_valid_md5sums_line_beside_an_unreadable_one_reports_nothing(
    valid_first: bool,
) -> None:
    good = hashlib.md5(FILES["usr/b"]).hexdigest().encode() + b"  usr/b"
    lines = [good, b"z" * 32 + b"  usr/b"]
    raw = _md5sums_package(*(lines if valid_first else lines[::-1]))
    with open_archive(io.BytesIO(raw)) as reader:
        members = {m.name: m for m in reader.members()}
        assert not reader.diagnostics.counts
    assert members["usr/b"].hashes == {
        HashAlgorithm.MD5: hashlib.md5(FILES["usr/b"]).digest()
    }


def test_an_unreadable_md5sums_line_for_no_listed_file_reports_nothing() -> None:
    raw = _md5sums_package(b"not-a-digest  usr/missing", b"no-name-here", b"")
    with open_archive(io.BytesIO(raw)) as reader:
        reader.members()
        assert not reader.diagnostics.counts


def test_each_copy_of_a_duplicated_file_with_an_unreadable_line_is_reported() -> None:
    """The later copy is the one a read by name gets, so it must not look like a file
    ``md5sums`` never names."""
    raw = _deb(
        control=[("./control", CONTROL), ("./md5sums", b"z" * 32 + b"  usr/b")],
        data=[("./usr/b", b"one"), ("./usr/a", b"alpha"), ("./usr/b", b"two")],
    )
    with open_archive(io.BytesIO(raw)) as reader:
        copies = [m for m in reader.members() if m.name == "usr/b"]
        assert reader.read("usr/b") == b"two"
        assert reader.diagnostics.counts[DiagnosticCode.DIGEST_UNVERIFIABLE] == 2
    assert len(copies) == 2
    for copy in copies:
        assert DiagnosticCode.DIGEST_UNVERIFIABLE in [d.code for d in copy.diagnostics]


def test_unreadable_md5sums_lines_are_charged_for_each_name() -> None:
    """The names kept to report on are held for the reader's life: a crafted
    ``md5sums`` of bad lines stops at ``max_metadata_bytes`` as one of good lines
    does, and a name on two bad lines is charged once."""
    sums = b"".join(b"z" * 32 + b"  usr/f%d\n" % i for i in range(20_000))

    def members(sums: bytes, limit: int) -> None:
        raw = _deb(control=[("./control", CONTROL), ("./md5sums", sums)])
        limits = archivey.config.ListingLimits(max_metadata_bytes=limit)
        config = archivey.ArchiveyConfig(listing_limits=limits)
        with open_archive(io.BytesIO(raw), config=config) as reader:
            reader.members()

    with pytest.raises(ResourceLimitError, match="md5sums entries"):
        members(sums, 2 * len(sums))
    repeated = (b"z" * 32 + b"  usr/same\n") * 20_000
    members(repeated, 2 * len(repeated))


def test_md5sums_lines_that_name_nothing_are_skipped() -> None:
    sums = b"\n".join(
        [
            b"not-a-digest  usr/a",
            hashlib.md5(b"alpha").hexdigest().encode() + b" *./usr/a",
            b"0" * 32 + b"  usr/missing",
            b"",
            b"z" * 32 + b"  usr/b",
        ]
    )
    raw = _deb(control=[("./control", CONTROL), ("./md5sums", sums)])
    with open_archive(io.BytesIO(raw)) as reader:
        members = {m.name: m for m in reader.members()}
        assert reader.read("usr/a") == b"alpha"
        assert reader.read("usr/b") == FILES["usr/b"]
    assert members["usr/a"].hashes == {
        HashAlgorithm.MD5: hashlib.md5(b"alpha").digest()
    }
    assert not members["usr/b"].hashes


def test_another_major_version_is_refused() -> None:
    with pytest.raises(UnsupportedFeatureError, match="version 3"):
        open_archive(io.BytesIO(_deb(version=b"3.0\n")), format=DEB)


def test_a_major_version_too_long_for_int_is_refused() -> None:
    # int() raises ValueError on more than 4300 digits; the digits are compared as
    # bytes, so the refusal is the one any other major version gets.
    version = b"1" * 5000 + b".0\n"
    with pytest.raises(UnsupportedFeatureError, match=r"version 1{20}\.\.\. \(5000"):
        open_archive(io.BytesIO(_deb(version=version)), format=DEB)
    # Leading zeros do not change the version.
    with open_archive(io.BytesIO(_deb(version=b"0" * 5000 + b"2.0\n"))) as reader:
        assert reader.read("usr/a") == b"alpha"


@pytest.mark.parametrize(
    "version", [b"", b"two\n", b"2\n"], ids=["empty", "word", "no-minor"]
)
def test_a_version_that_is_not_one_is_damage(version: bytes) -> None:
    with pytest.raises(CorruptionError, match="format version"):
        open_archive(io.BytesIO(_deb(version=version)), format=DEB)


def test_underscore_members_are_skipped_and_others_refused() -> None:
    skipped = _deb(between=((b"_gpgorigin", b"signature"),))
    with open_archive(io.BytesIO(skipped)) as reader:
        assert reader.read("usr/a") == b"alpha"
    stray = _deb(between=((b"extra", b"x"),))
    with (
        pytest.raises(CorruptionError, match="unexpected member"),
        open_archive(io.BytesIO(stray), format=DEB) as reader,
    ):
        reader.members()


def test_members_after_the_data_tar_are_not_read() -> None:
    raw = _deb(after=((b"trailing", b"anything"),)) + b"not even ar"
    with open_archive(io.BytesIO(raw)) as reader:
        assert "usr/a" in [m.name for m in reader.members()]


def test_the_version_member_must_come_first() -> None:
    raw = _deb(version_name=b"debian-binary", before=((b"_first", b"x"),))
    with pytest.raises(CorruptionError, match="debian-binary"):
        open_archive(io.BytesIO(raw), format=DEB)


@pytest.mark.parametrize(
    "raw",
    [_deb(before=((b"x", b"y"),)), _deb(version_name=b"other")],
    ids=["a-member-first", "another-first-name"],
)
def test_without_format_a_file_not_starting_with_the_version_member_reads_as_ar(
    raw: bytes,
) -> None:
    """Detection knows a package by its first member's name, so the refusal in
    test_the_version_member_must_come_first needs ``format=``."""
    assert detect_format(io.BytesIO(raw)).format == ArchiveFormat.AR
    with open_archive(io.BytesIO(raw)) as reader:
        assert reader.info.format == ArchiveFormat.AR
        assert "data.tar.xz" in [m.name for m in reader.members()]
    with pytest.raises(CorruptionError, match="debian-binary"):
        open_archive(io.BytesIO(raw), format=DEB)


def test_the_raw_ar_view_lists_every_ar_member() -> None:
    raw = _deb(between=((b"_gpgorigin", b"sig"),), after=((b"trailing", b"t"),))
    with open_archive(io.BytesIO(raw), format=ArchiveFormat.AR) as reader:
        names = [m.name for m in reader.members()]
    assert names == [
        "debian-binary",
        "control.tar",
        "_gpgorigin",
        "data.tar.xz",
        "trailing",
    ]


def test_the_control_tar_must_come_before_the_data_tar() -> None:
    raw = _ar((b"debian-binary", b"2.0\n"), (b"data.tar", _tar([("a", b"a")])))
    with pytest.raises(CorruptionError, match="no control.tar"):
        open_archive(io.BytesIO(raw), format=DEB)


# Data-tar members that make the DEBIAN path, each of which dpkg-deb -R 1.22 refuses
# with "unexpected pre-existing pathname .../DEBIAN" (GNU tar drops the root and refuses
# a ".." name first). The listed name each refusal reports is the second item.
_DATA_IN_DEBIAN = [
    pytest.param("./DEBIAN/control", "DEBIAN/control", b"Package: fake\n", id="dot"),
    pytest.param("DEBIAN/postinst", "DEBIAN/postinst", b"echo evil\n", id="plain"),
    pytest.param("/DEBIAN/control", "/DEBIAN/control", b"x", id="rooted"),
    pytest.param(".//DEBIAN/control", "DEBIAN/control", b"x", id="double-slash"),
    pytest.param("./usr/../DEBIAN/x", "usr/../DEBIAN/x", b"x", id="dotdot"),
    pytest.param("./DEBIAN/", "DEBIAN/", None, id="directory"),
    pytest.param("./DEBIAN", "DEBIAN", b"x", id="file"),
    pytest.param("./DEBIAN@symlink", "DEBIAN", b"usr", id="symlink"),
    # Stricter than dpkg-deb -R, which writes a literal "usr\..\DEBIAN" directory on
    # POSIX: sanitize_names, and Windows, read the backslashes as separators.
    pytest.param(
        "usr\\..\\DEBIAN/postinst", "usr\\..\\DEBIAN/postinst", b"x", id="backslash"
    ),
    # Stricter too: GNU tar writes a literal "C:" directory, but extraction drops a
    # drive root on every OS.
    pytest.param("C:/DEBIAN/control", "C:/DEBIAN/control", b"x", id="drive"),
    # Stricter too: STRICT and Win32 trim a trailing dot or space, and a
    # case-insensitive filesystem makes debian/ and DEBIAN/ one directory.
    pytest.param("DEBIAN./postinst", "DEBIAN./postinst", b"x", id="trailing-dot"),
    pytest.param("DEBIAN /postinst", "DEBIAN /postinst", b"x", id="trailing-space"),
    pytest.param("./debian/postinst", "debian/postinst", b"x", id="lower-case"),
    pytest.param("./Debian./x", "Debian./x", b"x", id="mixed"),
]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(("stored", "listed", "content"), _DATA_IN_DEBIAN)
def test_a_data_member_in_debian_is_refused(
    stored: str, listed: str, content: bytes | None, pipe: bool
) -> None:
    """dpkg-deb -R unpacks the data tar, then refuses to unpack the control tar into the
    DEBIAN it finds there. Listing the data copy would replace the real control file."""
    data = [("./", None), ("./usr/", None), ("./usr/a", b"alpha"), (stored, content)]
    raw = _deb(data=data)
    seen = []
    with (
        pytest.raises(CorruptionError, match="DEBIAN/") as caught,
        open_archive(_source(raw, pipe), pipe=pipe) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member.name)
    assert caught.value.member_name == listed
    assert repr(listed) in str(caught.value)
    # The members before it are delivered, the real control file among them.
    assert seen[:3] == ["DEBIAN/", "DEBIAN/control", "DEBIAN/md5sums"]
    assert seen[-1] == "usr/a"


def test_extracting_a_package_with_data_in_debian_raises(tmp_path: Path) -> None:
    data = [("./usr/", None), ("./usr/a", b"alpha"), ("./DEBIAN/control", b"fake\n")]
    with (
        pytest.raises(CorruptionError, match="DEBIAN/"),
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.extract_all(tmp_path)
    assert (tmp_path / "DEBIAN" / "control").read_bytes() == CONTROL


@pytest.mark.parametrize(
    "name", ["usr\\..\\DEBIAN/postinst", "usr/../DEBIAN/postinst", "/DEBIAN/postinst"]
)
def test_sanitize_names_cannot_move_a_data_member_into_debian(
    name: str, tmp_path: Path
) -> None:
    data = [("./usr/", None), ("./usr/a", b"alpha"), (name, b"echo evil\n")]
    with (
        pytest.raises(CorruptionError, match="DEBIAN/"),
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.extract_all(tmp_path, filter=archivey.paths.sanitize_names)
    assert sorted(p.name for p in (tmp_path / "DEBIAN").iterdir()) == [
        "control",
        "md5sums",
    ]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    ("stored", "listed"),
    [
        pytest.param("./../usr/a", "DEBIAN/../usr/a", id="dotdot"),
        pytest.param("../../x", "DEBIAN/../../x", id="above"),
        pytest.param("..\\usr\\a", "DEBIAN/..\\usr\\a", id="backslash"),
    ],
)
def test_a_control_member_outside_debian_is_refused(
    stored: str, listed: str, pipe: bool
) -> None:
    """GNU tar under dpkg-deb -R refuses a ".." name; sanitize_names would write this
    member into the data tree."""
    control = [("./", None), ("./control", CONTROL), (stored, b"from control")]
    seen = []
    with (
        pytest.raises(CorruptionError, match="outside DEBIAN/") as caught,
        open_archive(_source(_deb(control=control), pipe), pipe=pipe) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member.name)
    assert caught.value.member_name == listed
    assert seen == ["DEBIAN/", "DEBIAN/control"]


def test_a_control_member_under_a_control_symlink_is_refused() -> None:
    """The control tar is held to the symlink rules too (``open_nested(under=)``):
    ``s -> .`` then ``s/control`` writes through the symlink on extraction."""
    control = [
        ("./", None),
        ("./control", CONTROL),
        ("./s@symlink", b"."),
        ("./s/control", CONTROL),
    ]
    with (
        pytest.raises(CorruptionError, match="under a symlink") as caught,
        open_archive(io.BytesIO(_deb(control=control))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == "DEBIAN/s/control"


def test_a_control_directory_at_a_control_symlinks_path_is_refused() -> None:
    control = [
        ("./", None),
        ("./control", CONTROL),
        ("./s@symlink", b"x"),
        ("./s/", None),
    ]
    with (
        pytest.raises(
            CorruptionError, match="symlink at the path of a directory"
        ) as caught,
        open_archive(io.BytesIO(_deb(control=control))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == "DEBIAN/s/"


@pytest.mark.parametrize(
    ("first", "delivered"),
    [
        pytest.param(("./s/", None), "DEBIAN/s/", id="over-a-directory"),
        pytest.param(("./s@symlink", b"x"), "DEBIAN/s", id="over-a-symlink"),
    ],
)
def test_a_control_symlink_sharing_its_path_is_refused(
    first: tuple[str, bytes | None], delivered: str
) -> None:
    """The control tar's side of test_a_data_symlink_sharing_its_path_is_refused: which
    of two entries at one path extraction keeps depends on the overwrite policy."""
    control = [("./", None), ("./control", CONTROL), first, ("./s@symlink", b"y")]
    seen = []
    with (
        pytest.raises(
            CorruptionError,
            match="symlink at the path of a directory or of another symlink",
        ) as caught,
        open_archive(io.BytesIO(_deb(control=control))) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member.name)
    assert caught.value.member_name == "DEBIAN/s"
    # The earlier entry is delivered; the symlink that shares its path is not.
    assert seen[-1] == delivered
    assert seen.count("DEBIAN/s") <= 1


def test_a_control_member_with_dotdot_inside_debian_is_listed() -> None:
    control = [
        ("./", None),
        ("./control", CONTROL),
        ("./a/../postinst", b"#!/bin/sh\n"),
    ]
    with open_archive(io.BytesIO(_deb(control=control))) as reader:
        assert reader.read("DEBIAN/a/../postinst") == b"#!/bin/sh\n"


def test_a_control_hard_link_out_of_debian_is_refused() -> None:
    control = [("./", None), ("./control", CONTROL), ("./x@link", b"../usr/a")]
    with (
        pytest.raises(CorruptionError, match="hard link") as caught,
        open_archive(io.BytesIO(_deb(control=control))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == "DEBIAN/x"
    assert caught.value.link_target == "DEBIAN/../usr/a"


@pytest.mark.parametrize("name", ["DEBIAN./postinst", "DEBIAN /postinst"])
def test_default_extraction_cannot_trim_a_data_member_into_debian(
    name: str, tmp_path: Path
) -> None:
    data = [("./usr/", None), ("./usr/a", b"alpha"), (name, b"echo evil\n")]
    with (
        pytest.raises(CorruptionError, match="DEBIAN/"),
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.extract_all(tmp_path)
    assert sorted(p.name for p in (tmp_path / "DEBIAN").iterdir()) == [
        "control",
        "md5sums",
    ]


@pytest.mark.parametrize(
    "stored", ["../debian/x", "../DEBIAN./x"], ids=["lower-case", "trailing-dot"]
)
def test_the_control_side_is_not_folded(stored: str) -> None:
    """A control member must stay under DEBIAN/ exactly: "debian/x" is data on Linux."""
    control = [("./", None), ("./control", CONTROL), (stored, b"x")]
    with (
        pytest.raises(CorruptionError, match="outside DEBIAN/"),
        open_archive(io.BytesIO(_deb(control=control))) as reader,
    ):
        reader.members()


def test_a_data_hard_link_to_a_control_file_is_refused() -> None:
    """GNU tar under dpkg-deb -R finds no DEBIAN/control in the data tar to link to."""
    data = [("./usr/", None), ("./usr/a@link", b"DEBIAN/control")]
    with (
        pytest.raises(CorruptionError, match="hard link") as caught,
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == "usr/a"
    assert caught.value.link_target == "DEBIAN/control"


def test_debian_elsewhere_in_the_data_tar_is_an_ordinary_name() -> None:
    """dpkg-deb -R accepts each of these, and so does archivey: a longer first segment
    is another directory, only the first segment counts, and a symlink whose target
    lands elsewhere is an ordinary symlink."""
    data = [
        ("./debianx/", None),
        ("./debianx/x", b"longer"),
        ("./usr/", None),
        ("./usr/DEBIAN/", None),
        ("./usr/DEBIAN/x", b"nested"),
        ("./usr/c@symlink", b"DEBIAN/x"),
    ]
    with open_archive(io.BytesIO(_deb(data=data))) as reader:
        assert reader.read("debianx/x") == b"longer"
        assert reader.read("usr/DEBIAN/x") == b"nested"
        assert reader.get("usr/c").link_target == "DEBIAN/x"
        assert reader.read("DEBIAN/control") == CONTROL


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    ("name", "target"),
    [
        pytest.param("foo", "DEBIAN", id="directory"),
        pytest.param("x", "DEBIAN/control", id="file"),
        pytest.param("usr/l", "../DEBIAN", id="dotdot"),
        pytest.param("usr/c", "../DEBIAN/control", id="dotdot-file"),
        pytest.param("x", "/DEBIAN/control", id="rooted"),
        pytest.param("x", "debian", id="lower-case"),
        # Through an earlier symlink: up is the package root.
        pytest.param("x", "up/DEBIAN", id="through-a-symlink"),
    ],
)
def test_a_data_symlink_into_debian_is_refused(
    name: str, target: str, pipe: bool
) -> None:
    """Extraction writes through such a symlink into DEBIAN/, and a read of it returns
    a control file. dpkg-deb -R unpacks the data tar first, where the symlink names
    nothing; refusing it is stricter, as for the spellings above."""
    data = [
        ("./usr/", None),
        ("./usr/a", b"alpha"),
        ("./up@symlink", b"."),
        (f"./{name}@symlink", target.encode()),
    ]
    seen = []
    with (
        pytest.raises(CorruptionError, match="symlink to a path in DEBIAN/") as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member.name)
    assert caught.value.member_name == name
    assert caught.value.link_target == target
    assert seen[-2:] == ["usr/a", "up"]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    ("data", "culprit"),
    [
        pytest.param(
            [("./x@symlink", b"y/DEBIAN/control"), ("./y@symlink", b".")],
            ("y", "."),
            id="root",
        ),
        pytest.param(
            [
                ("./usr/", None),
                ("./x@symlink", b"usr/y/DEBIAN/control"),
                ("./usr/y@symlink", b".."),
            ],
            ("usr/y", ".."),
            id="nested",
        ),
        pytest.param(
            [
                ("./x@symlink", b"a/DEBIAN"),
                ("./a@symlink", b"b/c"),
                ("./b@symlink", b"."),
                ("./c@symlink", b"."),
            ],
            ("c", "."),
            id="chain",
        ),
    ],
)
def test_a_later_data_symlink_that_sends_an_earlier_one_into_debian_is_refused(
    data: list[tuple[str, bytes | None]], culprit: tuple[str, str], pipe: bool
) -> None:
    """``x -> y/DEBIAN/control`` names a data path until ``y -> .`` arrives; then
    extraction would leave a data symlink to the control file. The symlink that
    completes the crossing is refused, before it is listed or extracted."""
    seen = []
    with (
        pytest.raises(CorruptionError, match="symlink to a path in DEBIAN/") as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for member, _stream in reader.stream_members():
            seen.append(member.name)
    assert (caught.value.member_name, caught.value.link_target) == culprit
    assert "x" in seen
    earlier = [n.removeprefix("./").removesuffix("@symlink") for n, _ in data[:-1]]
    assert seen.count(culprit[0]) == earlier.count(culprit[0])


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_data_symlink_into_debian_by_its_lexical_target_is_refused(
    pipe: bool,
) -> None:
    """A read of ``x`` resolves ``y/../DEBIAN/control`` lexically, to the control
    file, while the filesystem follows ``y`` to ``a/DEBIAN/control``. Both readings
    are checked."""
    data = [("./y@symlink", b"a/b"), ("./x@symlink", b"y/../DEBIAN/control")]
    with (
        pytest.raises(CorruptionError, match="symlink to a path in DEBIAN/") as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass
    assert (caught.value.member_name, caught.value.link_target) == (
        "x",
        "y/../DEBIAN/control",
    )


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("replacement", [("./y", b"f"), ("./y@link", b"t")])
def test_a_file_over_a_data_symlink_keeps_it_in_the_tree(
    replacement: tuple[str, bytes], pipe: bool
) -> None:
    """A file or hard link ``y`` replaces ``y -> .`` when both are extracted, but
    not when the file is left out of the selection. So ``w -> y/DEBIAN`` is
    checked through the symlink, and refused."""
    data = [
        ("./t", b"t"),
        ("./y@symlink", b"."),
        replacement,
        ("./w@symlink", b"y/DEBIAN"),
    ]
    with (
        pytest.raises(CorruptionError, match="symlink to a path in DEBIAN/") as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass
    assert caught.value.member_name == "w"


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(
    ("data", "culprit", "message"),
    [
        pytest.param(
            [
                ("./y@symlink", b"a/b"),
                ("./y/", None),
                ("./y/z@symlink", b"../DEBIAN"),
                ("./y/z/control", b"EVIL\n"),
            ],
            "y/",
            "a symlink at the path of a directory",
            id="directory-replaces-symlink",
        ),
        pytest.param(
            [
                ("./y@symlink", b"a/b"),
                ("./y", b"f"),
                ("./y/", None),
                ("./y/z@symlink", b"../DEBIAN"),
                ("./y/z/control", b"EVIL\n"),
            ],
            "y/",
            "a symlink at the path of a directory",
            id="file-then-directory",
        ),
        pytest.param(
            [("./y@symlink", b"."), ("./y/", None), ("./y/c@symlink", b"DEBIAN")],
            "y/",
            "a symlink at the path of a directory",
            id="directory-over-dot",
        ),
        pytest.param(
            [("./y/", None), ("./y@symlink", b"a/b"), ("./y/z@symlink", b"../DEBIAN")],
            "y",
            "a symlink at the path of a directory",
            id="symlink-over-directory",
        ),
        pytest.param(
            [("./y/f", b"f"), ("./y@symlink", b"a/b"), ("./y/z@symlink", b"../DEBIAN")],
            "y",
            "a symlink at the path of a directory",
            id="symlink-over-parent",
        ),
        pytest.param(
            [
                ("./y@symlink", b"."),
                ("./y@symlink", b"a/b"),
                ("./w@symlink", b"y/DEBIAN"),
            ],
            "y",
            "of another symlink",
            id="symlink-over-symlink",
        ),
    ],
)
def test_a_data_symlink_sharing_its_path_is_refused(
    data: list[tuple[str, bytes | None]], culprit: str, message: str, pipe: bool
) -> None:
    """Which of a symlink and a directory at one path extraction keeps depends on
    the overwrite policy: ``replace`` keeps the second, ``skip`` and ``rename`` the
    first. Of two symlinks, the second wins, unless the selection leaves it out.
    The later members land through whichever is kept, so ``y/z -> ../DEBIAN``
    reaches ``DEBIAN`` one way or the other. The second of the two is refused. A
    file between a symlink and a directory leaves the symlink in the tree, so the
    directory is refused there too."""
    with (
        pytest.raises(CorruptionError, match=message) as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass
    assert caught.value.member_name == culprit


@pytest.mark.parametrize("overwrite", ["replace", "skip", "rename"])
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            [
                ("./y@symlink", b"a/b"),
                ("./y/", None),
                ("./y/z@symlink", b"../DEBIAN"),
                ("./y/z/control", b"EVIL\n"),
            ],
            id="directory-replaces-symlink",
        ),
        pytest.param(
            [("./y@symlink", b"."), ("./y/", None), ("./y/c@symlink", b"DEBIAN")],
            id="directory-over-dot",
        ),
        pytest.param(
            [("./y/", None), ("./y@symlink", b"a/b"), ("./y/z@symlink", b"../DEBIAN")],
            id="symlink-over-directory",
        ),
    ],
)
def test_extraction_leaves_nothing_into_debian_under_any_overwrite_policy(
    data: list[tuple[str, bytes | None]], overwrite: str, tmp_path: Path
) -> None:
    """The extraction side of the cases above: the package is refused, the control
    file keeps its bytes, and no data symlink leads into ``DEBIAN``."""
    with (
        pytest.raises(CorruptionError),
        open_archive(io.BytesIO(_deb(data=[("./", None), *data]))) as reader,
    ):
        reader.extract_all(tmp_path, overwrite=overwrite)
    assert (tmp_path / "DEBIAN" / "control").read_bytes() == CONTROL
    debian = (tmp_path / "DEBIAN").resolve()
    for path in tmp_path.rglob("*"):
        if path.is_symlink():
            resolved = path.resolve()
            assert resolved != debian and debian not in resolved.parents, path


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("overwrite", ["error", "skip", "rename", "replace"])
def test_a_data_member_under_a_data_symlink_is_refused_whatever_is_selected(
    overwrite: str, pipe: bool, tmp_path: Path
) -> None:
    """``y/z`` is checked at ``a/b/z``, where it lands through ``y -> a/b``. A
    selection that leaves ``y`` out makes ``y`` a directory instead, and then
    ``y/z -> ../DEBIAN`` names ``DEBIAN``, and ``y/z/control`` overwrote the
    control file under ``replace``. A member under a symlink of the same tar is
    refused, so where every member lands does not depend on the selection."""
    data = [
        ("./", None),
        ("./y@symlink", b"a/b"),
        ("./y/z@symlink", b"../DEBIAN"),
        ("./y/z/control", b"EVIL\n"),
    ]
    raw = _deb(data=data)
    with (
        pytest.raises(CorruptionError, match="under a symlink") as caught,
        open_archive(_source(raw, pipe), pipe=pipe) as reader,
    ):
        reader.extract_all(
            tmp_path, members=lambda m: m.name != "y", overwrite=overwrite
        )
    assert caught.value.member_name == "y/z"
    assert (tmp_path / "DEBIAN" / "control").read_bytes() == CONTROL
    assert not (tmp_path / "y" / "z").is_symlink()


_HARD_LINKS_TO_SYMLINKS = [
    pytest.param(
        [("./s@symlink", b"."), ("./h@link", b"./s"), ("./h/DEBIAN/postinst", b"x")],
        "h/DEBIAN/postinst",
        id="dot",
    ),
    pytest.param(
        [
            ("./a/", None),
            ("./a/b/", None),
            ("./a/b/x@symlink", b"../DEBIAN"),
            ("./q/", None),
            ("./q/h@link", b"./a/b/x"),
        ],
        "q/h",
        id="shallower",
    ),
    pytest.param(
        [
            ("./a/", None),
            ("./a/b/", None),
            ("./a/b/x@symlink", b"../DEBIAN"),
            ("./a/b/g@link", b"./a/b/x"),
            ("./q/", None),
            ("./q/h@link", b"./a/b/g"),
        ],
        "q/h",
        id="chain",
    ),
]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize(("data", "culprit"), _HARD_LINKS_TO_SYMLINKS)
def test_a_hard_link_to_a_data_symlink_is_checked_as_a_symlink(
    data: list[tuple[str, bytes | None]], culprit: str, pipe: bool
) -> None:
    """Extraction writes a hard link to a symlink, through any number of hard
    links, as a symlink with the same target text, read from the hard link's own
    directory: ``q/h -> ../DEBIAN`` names ``DEBIAN`` where ``a/b/x`` did not, and
    ``h/DEBIAN/postinst`` lands in ``DEBIAN`` through ``h -> .``."""
    with (
        pytest.raises(CorruptionError, match="DEBIAN/") as caught,
        open_archive(_source(_deb(data=data), pipe), pipe=pipe) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass
    assert caught.value.member_name == culprit


@pytest.mark.parametrize("overwrite", ["error", "replace"])
@pytest.mark.parametrize(("data", "culprit"), _HARD_LINKS_TO_SYMLINKS)
def test_extraction_of_a_hard_link_to_a_symlink_leaves_debian_alone(
    data: list[tuple[str, bytes | None]],
    culprit: str,
    overwrite: str,
    tmp_path: Path,
) -> None:
    with (
        pytest.raises(CorruptionError) as caught,
        open_archive(io.BytesIO(_deb(data=[("./", None), *data]))) as reader,
    ):
        reader.extract_all(tmp_path, overwrite=overwrite)
    assert caught.value.member_name == culprit
    assert sorted(p.name for p in (tmp_path / "DEBIAN").iterdir()) == [
        "control",
        "md5sums",
    ]
    debian = (tmp_path / "DEBIAN").resolve()
    for path in tmp_path.rglob("*"):
        if path.is_symlink():
            assert path.resolve() != debian, path


def _redirected(links: int, redirects: int) -> list[tuple[str, bytes | None]]:
    """``links`` symlinks through ``a1/a2/.../aN``, then ``a1 -> .``, ``a2 -> .``
    and so on, ``redirects`` of them: each new symlink moves every one of the
    earlier ones, so each is rechecked."""
    route = "/".join(f"a{j}" for j in range(redirects))
    return [(f"./x{i}@symlink", f"{route}/{i}".encode()) for i in range(links)] + [
        (f"./a{j}@symlink", b".") for j in range(redirects)
    ]


@pytest.mark.parametrize(
    ("max_members", "links"),
    [pytest.param(300, 40, id="small-limit"), pytest.param(None, 600, id="default")],
)
def test_symlink_rechecks_count_against_max_members(
    max_members: int | None, links: int
) -> None:
    """Rechecking costs up to links x redirects resolutions; their path steps count
    against max_members, so a crafted data tar stops at the limit, in about a second
    at the default, rather than running for minutes."""
    raw = _deb(data=_redirected(links, links))
    limits = archivey.config.ListingLimits()
    if max_members is not None:
        limits = archivey.config.ListingLimits(max_members=max_members)
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with (
        pytest.raises(
            ResourceLimitError,
            match=f"Symlink resolution limit reached: max_members={limits.max_members}",
        ),
        open_archive(io.BytesIO(raw), config=config) as reader,
    ):
        reader.members()


def _long_routes(width: int, links: int) -> list[tuple[str, bytes | None]]:
    """40 symlinks ``r{i} -> d/.../d/../.../../r{i+1}``, each ``width`` deep and
    back, added last first so nothing is rechecked, then ``links`` symlinks
    ``l{j} -> r0/x`` that each follow all 40. A few kilobytes of xz cost
    ``links`` x 40 x ``width`` steps."""
    hops = 40
    route = [
        (
            f"./r{i}@symlink",
            ("d/" * width + "../" * width + f"r{i + 1}").encode(),
        )
        for i in reversed(range(hops))
    ]
    return route + [(f"./l{j}@symlink", b"r0/x") for j in range(links)]


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_steps_inside_followed_targets_count_against_max_members(pipe: bool) -> None:
    """Without the charge, the first resolution of each symlink was free, and an
    11 KB package listed for 49 s."""
    limits = archivey.config.ListingLimits(max_members=2_000)
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with (
        pytest.raises(
            ResourceLimitError,
            match="Symlink resolution limit reached: max_members=2000",
        ),
        open_archive(
            _source(_deb(data=_long_routes(20, 20)), pipe),
            pipe=pipe,
            config=config,
        ) as reader,
    ):
        for _member, _stream in reader.stream_members():
            pass


def test_a_long_symlink_target_lists_in_linear_time() -> None:
    """The lexical check of a symlink target copied its path once per segment, so
    one 200,000-segment target (an 11 KB package) took about 30 s to list."""
    data = [("./s@symlink", ("d/" * 200_000).encode())]
    start = time.perf_counter()
    with open_archive(io.BytesIO(_deb(data=data))) as reader:
        assert [m.name for m in reader.members()][-1] == "s"
    # Linear work takes well under a second; the bound only has to catch the
    # quadratic walk.
    assert time.perf_counter() - start < 10


def test_symlinks_that_follow_short_ones_stay_within_max_members() -> None:
    """A usrmerge-style package: 10,000 symlinks that each follow ``lib ->
    usr/lib`` list at the default limits."""
    data = [("./usr/", None), ("./usr/lib/", None), ("./lib@symlink", b"usr/lib")]
    data += [
        (f"./usr/share/l{i}@symlink", f"../../lib/l{i}.so".encode())
        for i in range(10_000)
    ]
    with open_archive(io.BytesIO(_deb(data=data, data_kind=""))) as reader:
        assert len(reader.members()) > 10_000


def test_symlink_rechecks_within_max_members_list_the_package() -> None:
    raw = _deb(data=_redirected(4, 4))
    limits = archivey.config.ListingLimits(max_members=300)
    with open_archive(
        io.BytesIO(raw), config=archivey.ArchiveyConfig(listing_limits=limits)
    ) as reader:
        names = [member.name for member in reader.members()]
    assert {"a0", "a3", "x0", "x3"} <= set(names)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            [("./d@symlink", b"."), ("./d/DEBIAN/control", b"EVIL")], id="dot"
        ),
        pytest.param(
            [("./usr/", None), ("./d@symlink", b"usr/.."), ("./d/debian/x", b"x")],
            id="dotdot-folded",
        ),
        pytest.param(
            [("./a@symlink", b"b"), ("./b@symlink", b"/"), ("./a/DEBIAN/x", b"x")],
            id="chain",
        ),
        pytest.param(
            [("./usr/", None), ("./usr/d@symlink", b".."), ("./usr/d/DEBIAN/x", b"x")],
            id="nested",
        ),
    ],
)
def test_a_data_member_in_debian_through_a_symlink_is_refused(
    data: list[tuple[str, bytes | None]],
) -> None:
    with (
        pytest.raises(CorruptionError, match="extracts into DEBIAN/") as caught,
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == data[-1][0].removeprefix("./")


def test_a_data_hard_link_into_debian_through_a_symlink_is_refused() -> None:
    data = [
        ("./d@symlink", b"."),
        ("./usr/", None),
        ("./usr/h@link", b"d/DEBIAN/md5sums"),
    ]
    with (
        pytest.raises(CorruptionError, match="hard link") as caught,
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.members()
    assert caught.value.member_name == "usr/h"


@pytest.mark.parametrize("overwrite", ["replace", "error"])
def test_extraction_cannot_write_a_control_file_through_a_symlink(
    overwrite: str, tmp_path: Path
) -> None:
    data = [("./usr/", None), ("./foo@symlink", b"DEBIAN"), ("./foo/control", b"EVIL")]
    with (
        pytest.raises(CorruptionError, match="symlink to a path in DEBIAN/"),
        open_archive(io.BytesIO(_deb(data=data))) as reader,
    ):
        reader.extract_all(tmp_path, overwrite=overwrite)
    assert (tmp_path / "DEBIAN" / "control").read_bytes() == CONTROL


def test_data_symlinks_that_stay_out_of_debian_are_listed() -> None:
    """A symlink into the data tree, a loop, a symlink to a DEBIAN directory below
    the root, and one whose target passes through another symlink are ordinary."""
    data = [
        ("./usr/", None),
        ("./usr/lib/", None),
        ("./usr/lib/DEBIAN/", None),
        ("./usr/lib/self@symlink", b"."),
        ("./usr/d@symlink", b"lib/self/DEBIAN"),
        ("./a@symlink", b"b"),
        ("./b@symlink", b"a"),
        ("./bin@symlink", b"usr/lib"),
        ("./x@symlink", b"bin/../usr/lib"),
    ]
    with open_archive(io.BytesIO(_deb(data=data))) as reader:
        names = [m.name for m in reader.members()]
    assert {"usr/d", "a", "b", "x"} <= set(names)


def test_held_control_files_count_against_max_metadata_bytes() -> None:
    raw = _deb()

    def config(limit: int | None) -> archivey.ArchiveyConfig:
        limits = archivey.config.ListingLimits(max_metadata_bytes=limit)
        return archivey.ArchiveyConfig(listing_limits=limits)

    with (
        pytest.raises(ResourceLimitError, match="max_metadata_bytes=40"),
        open_archive(io.BytesIO(raw), config=config(40)) as reader,
    ):
        reader.members()
    # The sum counts, with the members listed so far: control and md5sums each
    # fit, together they do not.
    held = 4 + len(CONTROL) + len(_md5sums(FILES))
    with (
        pytest.raises(
            ResourceLimitError, match="for the Debian package control file md5sums"
        ),
        open_archive(io.BytesIO(raw), config=config(held - 1)) as reader,
    ):
        reader.members()
    with open_archive(io.BytesIO(raw), config=config(4096)) as reader:
        assert reader.read("usr/a") == b"alpha"


def test_the_md5sums_map_is_charged_for_each_entry() -> None:
    """For short ASCII names the digest map holds about three times the bytes of
    md5sums itself: a name
    and a digest object per line, and the dict's slot. Each entry is charged, so a
    limit twice the file's size refuses a file of short lines."""
    count = 20_000
    sums = b"".join(b"%032x  usr/f%d\n" % (i, i) for i in range(count))
    raw = _deb(control=[("./control", CONTROL), ("./md5sums", sums)])
    limits = archivey.config.ListingLimits(max_metadata_bytes=2 * len(sums))
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with (
        pytest.raises(ResourceLimitError, match="md5sums entries"),
        open_archive(io.BytesIO(raw), config=config) as reader,
    ):
        reader.members()
    limits = archivey.config.ListingLimits(max_metadata_bytes=5 * len(sums))
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with open_archive(io.BytesIO(raw), config=config) as reader:
        assert reader.read("usr/a") == b"alpha"


@pytest.mark.parametrize(
    "tail", ["\U0001f600".encode(), b"\xff"], ids=["astral", "undecodable"]
)
def test_md5sums_names_are_charged_at_their_str_width(tail: bytes) -> None:
    """CPython stores a str at 1, 2 or 4 bytes a character, as its widest character
    needs. An emoji makes a long name 4 bytes a character, and an undecodable byte
    (a lone surrogate after decoding) 2: about 4 or 2 times the name's UTF-8 bytes.
    The charge follows the width, so 2.5 times the file's size is refused."""
    sums = b"".join(
        b"%032x  usr/%s%d%s\n" % (i, b"a" * 1000, i, tail) for i in range(2000)
    )
    raw = _deb(control=[("./control", CONTROL), ("./md5sums", sums)])
    limits = archivey.config.ListingLimits(max_metadata_bytes=int(2.5 * len(sums)))
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with (
        pytest.raises(ResourceLimitError, match="md5sums entries"),
        open_archive(io.BytesIO(raw), config=config) as reader,
    ):
        reader.members()


def test_reads_out_of_order_charge_the_control_files_once() -> None:
    """Each out-of-order read walks the package again; the control files it holds
    again were charged by the listing. Before, every walk added them to a total of
    its own, so a few reads crossed a limit the listing met."""
    raw = _deb()
    with open_archive(io.BytesIO(raw)) as reader:
        reader.members()
        # The figure the limit checks.
        listed = reader._resource_usage().listing_metadata_bytes
    # The digest map's entries, charged as the walk adds them.
    from archivey.internal.backends.deb_reader import _MD5_ENTRY

    entries = sum(len(name) + _MD5_ENTRY for name in FILES)  # ASCII names
    held = 4 + len(CONTROL) + len(_md5sums(FILES)) + entries
    limits = archivey.config.ListingLimits(max_metadata_bytes=listed + held)
    config = archivey.ArchiveyConfig(listing_limits=limits)
    with open_archive(io.BytesIO(raw), config=config) as reader:
        files = [m.name for m in reader.members() if m.type is MemberType.FILE]
        for name in reversed(files):
            reader.read(name)


def test_a_hard_link_in_the_control_tar_names_its_target_under_debian() -> None:
    control = [
        ("./", None),
        ("./control", CONTROL),
        ("./postinst", b"#!/bin/sh\n"),
        ("./preinst@link", b"./postinst"),
    ]
    with open_archive(io.BytesIO(_deb(control=control))) as reader:
        link = reader.get("DEBIAN/preinst")
        assert link.type is MemberType.HARDLINK
        assert link.link_target == "DEBIAN/postinst"
        assert reader.read(link) == b"#!/bin/sh\n"


def test_a_huge_version_member_is_refused_before_it_is_read() -> None:
    # A header that declares 10 GB over a few bytes of body: the size is checked
    # against max_metadata_bytes before any of it is read.
    raw = bytearray(_deb())
    raw[8 + 48 : 8 + 58] = b"9999999999"

    def refuse() -> None:
        with (
            pytest.raises(ResourceLimitError, match="debian-binary member"),
            open_archive(NonSeekableBytesIO(bytes(raw)), pipe=True) as reader,
        ):
            reader.members()

    refuse()
    assert traced_peak(refuse) < 4 * 2**20


def test_the_package_fields_appear_once_the_control_tar_is_read() -> None:
    with open_archive(io.BytesIO(_deb())) as reader:
        assert dict(reader.info.extra) == {}
        assert reader.info.format_version == "2.0"
        reader.members()
        assert reader.info.extra["deb.package"] == "tiny"


def test_a_package_field_the_control_file_lacks_gets_no_key() -> None:
    raw = _deb(control=[("./control", b"Package: test\n")])
    with open_archive(_source(raw, True), pipe=True) as reader:
        reader.members_report()
        assert dict(reader.info.extra) == {"deb.package": "test"}


def test_md5_is_checked_where_fips_refuses_it_for_security(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new = hashlib.new

    def fips_new(name: str, *args: object, **kwargs: object) -> object:
        if name == "md5" and kwargs.get("usedforsecurity", True):
            raise ValueError("[digital envelope routines] unsupported")
        return new(name, *args, **kwargs)  # pyrefly: ignore[bad-argument-type]

    monkeypatch.setattr(hashlib, "new", fips_new)
    with open_archive(io.BytesIO(_deb())) as reader:
        for member, stream in reader.stream_members():
            if member.name == "usr/a":
                assert stream is not None
                assert stream.read() == b"alpha"
                assert member.verified is Verification.CHECKSUM
                break
        else:
            pytest.fail("usr/a is not listed")


def test_a_cut_package_raises() -> None:
    raw = (DATA / "hello-xz.deb").read_bytes()
    for cut in (4, 70, len(raw) - 100):
        with (
            pytest.raises((TruncatedError, CorruptionError)),
            open_archive(io.BytesIO(raw[:cut]), format=DEB) as reader,
        ):
            for _member, stream in reader.stream_members():
                if stream is not None:
                    stream.read()


def _texts(count: int) -> list[tuple[str, bytes | None]]:
    """Files whose compressed data is spread over the whole of a small stream."""
    rnd = random.Random(82)
    words = [b"alpha", b"beta", b"gamma", b"delta", b"epsilon", b"zeta"]
    return [
        (f"m{i}", b" ".join(rnd.choice(words) for _ in range(500)))
        for i in range(count)
    ]


def _files_read(
    raw: bytes, *, pipe: bool = False, streaming: bool = False
) -> list[str]:
    """The ``m…`` files a pass reads whole before damage ends it."""
    names: list[str] = []
    with (
        pytest.raises((TruncatedError, CorruptionError)),
        open_archive(_source(raw, pipe), pipe=pipe, streaming=streaming) as reader,
    ):
        for member, stream in reader.stream_members():
            if stream is not None and member.name.startswith("m"):
                stream.read()
                names.append(member.name)
    return names


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("kind", ["gz", "xz"])
def test_a_cut_package_gives_the_members_before_the_cut(kind: str, pipe: bool) -> None:
    """As its data tar on its own does, cut at the same byte."""
    inner = _tar(_texts(40), kind)
    package = _deb(data=_texts(40), data_kind=kind)
    cut = len(inner) // 2
    alone = _files_read(inner[:cut])
    assert len(alone) > 5
    assert _files_read(package[: package.index(inner) + cut], pipe=pipe) == alone


def test_streaming_a_damaged_package_from_a_file_gives_what_random_access_does() -> (
    None
):
    inner = _tar(_texts(40), "xz")
    package = _deb(data=_texts(40))
    start = package.index(inner)
    for tenth in range(2, 10):
        damaged = bytearray(package)
        damaged[start + len(inner) * tenth // 10] ^= 0xFF
        expected = _files_read(bytes(damaged))
        assert _files_read(bytes(damaged), streaming=True) == expected, tenth


@pytest.mark.parametrize("pipe", [False, True], ids=["file", "pipe"])
def test_a_symlink_with_no_target_does_not_stop_extraction(
    tmp_path: Path, pipe: bool
) -> None:
    raw = _deb(data=[("sym@symlink", b""), ("after.txt", b"after")], data_kind="")
    with open_archive(_source(raw, pipe), pipe=pipe) as reader:
        report = reader.extract_all(tmp_path)
    statuses = {result.member.name: result.status for result in report.results}
    assert statuses["sym"] is ExtractionStatus.LINK_TARGET_UNAVAILABLE
    assert statuses["after.txt"] is ExtractionStatus.EXTRACTED
