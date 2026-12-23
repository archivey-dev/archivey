"""``ArchiveyConfig(fallback_encoding=)``: one name-encoding fallback for every format.

The maintainer ruled on 2026-11-27 that the fallback lives in the config, for every
format, replacing both ``open_archive(encoding=)`` and the ZIP-only
``zip_unflagged_fallback_encoding``, which keep working through 0.6 with a
``DeprecationWarning``.
"""

from __future__ import annotations

import dataclasses
import io
import tarfile
import warnings
import zipfile

import pytest

import archivey
from archivey import ArchiveyConfig, ArchiveyUsageError
from archivey.exceptions import DiagnosticRaisedError
from archivey.types import ContainerFormat
from tests.conftest import requires, requires_for, requires_unrar_cli


def _zip_with_name(raw: bytes) -> bytes:
    """A one-member ZIP whose name is ``raw``, stored without the UTF-8 flag."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("X" * len(raw), b"data")
    return buf.getvalue().replace(b"X" * len(raw), raw)


def _flagged_zip_with_name(raw: bytes) -> bytes:
    """A one-member ZIP whose name is ``raw``, stored with the UTF-8 flag set."""
    # A non-ASCII placeholder of the same byte length makes zipfile set the flag.
    placeholder = "X" * (len(raw) - 2) + "\u00e9"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(placeholder, b"data")
    return buf.getvalue().replace(placeholder.encode(), raw)


def _tar_with_name(raw: bytes) -> bytes:
    """A one-member ustar TAR whose name is ``raw``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo("X" * len(raw))
        info.size = 4
        tf.addfile(info, io.BytesIO(b"data"))
    data = bytearray(buf.getvalue())
    data[: len(raw)] = raw
    # The header checksum covers the name: recompute it.
    data[148:156] = b" " * 8
    data[148:156] = b"%06o\0 " % sum(data[:512])
    return bytes(data)


_CP1252_NAME = "café.txt"
_RAW = _CP1252_NAME.encode("cp1252")  # 0xE9 alone: not valid UTF-8


def _names(data: bytes, **kwargs: object) -> list[str]:
    with archivey.open_archive(io.BytesIO(data), **kwargs) as reader:  # type: ignore[arg-type]
        return [m.name for m in reader.members()]


@pytest.mark.parametrize("build", [_zip_with_name, _tar_with_name], ids=["zip", "tar"])
def test_the_config_fallback_decodes_an_undeclared_name(build) -> None:
    config = ArchiveyConfig(fallback_encoding="cp1252")
    assert _names(build(_RAW), config=config) == [_CP1252_NAME]


def test_valid_utf8_wins_over_the_fallback() -> None:
    raw = _CP1252_NAME.encode("utf-8")
    config = ArchiveyConfig(fallback_encoding="cp1252")
    assert _names(_zip_with_name(raw), config=config) == [_CP1252_NAME]


def test_none_keeps_each_formats_own_fallback() -> None:
    assert _names(_zip_with_name(_RAW)) == [_RAW.decode("cp437")]
    assert _names(_tar_with_name(_RAW)) == [
        _RAW.decode("utf-8", errors="surrogateescape")
    ]


def test_a_nested_open_inherits_the_parents_fallback() -> None:
    inner = _tar_with_name(_RAW)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("inner.tar", inner)
    config = ArchiveyConfig(fallback_encoding="cp1252")
    source = io.BytesIO(buf.getvalue())
    with (
        archivey.open_archive(source, config=config, seekable_members=True) as outer,
        outer.open("inner.tar") as stream,
        archivey.open_archive(stream, parent=outer) as child,
    ):
        assert [m.name for m in child.members()] == [_CP1252_NAME]


def test_the_encoding_argument_warns_and_still_decides() -> None:
    with pytest.warns(DeprecationWarning, match="fallback_encoding") as caught:
        names = _names(_zip_with_name(_RAW), encoding="cp1252")
    assert names == [_CP1252_NAME]
    assert caught[0].filename == __file__


def test_the_encoding_argument_replaces_the_config_fallback() -> None:
    config = ArchiveyConfig(fallback_encoding="cp866")
    with pytest.warns(DeprecationWarning):
        names = _names(_zip_with_name(_RAW), encoding="cp1252", config=config)
    assert names == [_CP1252_NAME]


def test_the_zip_field_warns_and_moves_into_fallback_encoding() -> None:
    with pytest.warns(DeprecationWarning, match="fallback_encoding") as caught:
        config = ArchiveyConfig(zip_unflagged_fallback_encoding="cp1252")
    assert caught[0].filename == __file__
    assert config.fallback_encoding == "cp1252"
    assert config.zip_unflagged_fallback_encoding is None
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        copy = dataclasses.replace(config, fallback_encoding="cp866")
    assert copy.fallback_encoding == "cp866"


def test_the_zip_field_beside_a_different_fallback_is_refused() -> None:
    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(ArchiveyUsageError, match="fallback_encoding"),
    ):
        ArchiveyConfig(
            zip_unflagged_fallback_encoding="cp1252", fallback_encoding="cp866"
        )


def test_an_unknown_codec_is_refused() -> None:
    with pytest.raises(ArchiveyUsageError, match="fallback_encoding"):
        ArchiveyConfig(fallback_encoding="no-such-codec")


def test_the_file_system_encoding_argument_warns(tmp_path) -> None:
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    path = tmp_path / "a.zip"
    path.write_bytes(_zip_with_name(_RAW))
    with pytest.warns(DeprecationWarning, match="fallback_encoding") as caught:
        fs = ArchiveyFileSystem(str(path), encoding="cp1252")
    try:
        assert caught[0].filename == __file__
        assert [m.name for m in fs.reader.members()] == [_CP1252_NAME]
    finally:
        fs.close()


class _FalseyConfig(ArchiveyConfig):
    """A valid config that tests false, so a truth test would drop it."""

    def __bool__(self) -> bool:
        return False


def test_the_file_system_encoding_argument_keeps_the_callers_config(tmp_path) -> None:
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    path = tmp_path / "a.zip"
    path.write_bytes(_zip_with_name(_RAW))
    config = _FalseyConfig(max_retained_diagnostic_references=7)
    with pytest.warns(DeprecationWarning, match="fallback_encoding"):
        fs = ArchiveyFileSystem(str(path), encoding="cp1252", config=config)
    try:
        used = fs.reader._config  # pyright: ignore[reportAttributeAccessIssue]
        assert used.max_retained_diagnostic_references == 7
        assert used.fallback_encoding == "cp1252"
    finally:
        fs.close()


def test_the_file_system_encoding_argument_does_not_skip_the_config_check(
    tmp_path,
) -> None:
    pytest.importorskip("fsspec")
    from archivey.fsspec import ArchiveyFileSystem

    path = tmp_path / "a.zip"
    path.write_bytes(_zip_with_name(_RAW))
    with pytest.raises(ArchiveyUsageError, match="config"):
        ArchiveyFileSystem(str(path), encoding="cp1252", config={})  # type: ignore[arg-type]


def _ar_with_name(raw: bytes) -> bytes:
    """A one-member ``ar`` archive (System V names, ``/``-terminated) named ``raw``."""
    data = b"data"
    header = (
        (raw + b"/").ljust(16)
        + b"0".ljust(12)
        + b"0".ljust(6)
        + b"0".ljust(6)
        + b"100644".ljust(8)
        + str(len(data)).encode().ljust(10)
        + b"`\n"
    )
    return b"!<arch>\n" + header + data


def _rpm_with_name(raw: bytes) -> bytes:
    """An RPM whose one file is ``/opt/`` + ``raw``: its member name is ``./`` + the
    text the stored bytes decode to."""
    from tests.rpm_builder import RpmFile, RpmPackage, build_rpm

    return build_rpm(RpmPackage([RpmFile(b"/opt/" + raw, data=b"data")]))


def _xar_with_nested_name(raw: bytes) -> bytes:
    """A XAR with ``raw`` as a base64 name inside the directory ``d``: its reader
    decodes one component and stores the joined path."""
    import base64

    from tests.xar_util import XarFile, write_xar

    name = f'<name enctype="base64">{base64.b64encode(raw).decode()}</name>'
    inner = XarFile("", b"data", name_xml=name)
    return write_xar([XarFile("d", type="directory", children=[inner])])


_FALLBACK = archivey.DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING


def _fallbacks(data: bytes, **kwargs: object) -> list[str]:
    """The ``fallback_encoding`` each member's fallback report names, in order."""
    with archivey.open_archive(io.BytesIO(data), **kwargs) as reader:  # type: ignore[arg-type]
        return [
            d.context.fallback_encoding
            for m in reader.members()
            for d in m.diagnostics
            if d.code is _FALLBACK
        ]


@requires_for("archivey_package_formats", "ar")
@pytest.mark.parametrize(
    ("build", "own"),
    [
        (_zip_with_name, "cp437"),
        (_tar_with_name, "surrogateescape"),
        (_ar_with_name, "surrogateescape"),
        pytest.param(
            _rpm_with_name,
            "surrogateescape",
            marks=requires("archivey_package_formats"),
        ),
        pytest.param(
            _xar_with_nested_name,
            "surrogateescape",
            marks=requires("archivey_package_formats"),
        ),
    ],
    ids=["zip", "tar", "ar-through-decode_name", "rpm-prefixed", "xar-nested"],
)
def test_a_name_through_the_fallback_is_reported_with_its_codec(build, own) -> None:
    """Whichever fallback decoded it, the format's own or the caller's, the report is
    on the member and names the codec, since another setting could change the name."""
    assert _fallbacks(build(_RAW)) == [own]
    config = ArchiveyConfig(fallback_encoding="cp1252")
    assert _fallbacks(build(_RAW), config=config) == ["cp1252"]
    assert _name_encodings(build(_RAW), config=config) == ["cp1252"]
    assert _name_encodings(build("caf\u00e9".encode()), config=config) == [None]


@requires("archivey_disk_images")
@pytest.mark.parametrize("config", [None, ArchiveyConfig(fallback_encoding="cp1252")])
def test_an_iso_name_carries_the_codec_it_reports(
    config: ArchiveyConfig | None,
) -> None:
    """ISO reports its own fallback names; the member carries the same codec."""
    from tests.iso_minimal import minimal_iso

    data = minimal_iso(name=b"\xe9A.TXT;1")
    reported = _fallbacks(data, config=config)
    assert reported == ["surrogateescape" if config is None else "cp1252"]
    assert _name_encodings(data, config=config) == reported


def test_name_encoding_keeps_the_positional_parameters_in_place() -> None:
    """``size`` keeps its 0.5 position: the new field comes after every 0.5 one."""
    member = archivey.ArchiveMember(archivey.MemberType.FILE, "a", b"a", 10)
    assert member.size == 10
    assert member.name_encoding is None


def _name_encodings(data: bytes, **kwargs: object) -> list[str | None]:
    """Each file member's ``name_encoding``, in order."""
    with archivey.open_archive(io.BytesIO(data), **kwargs) as reader:  # type: ignore[arg-type]
        return [m.name_encoding for m in reader.members() if m.is_file]


def _b64_name(raw: bytes) -> str:
    import base64

    return f'<name enctype="base64">{base64.b64encode(raw).decode()}</name>'


def _xar(*files: object) -> bytes:
    from tests.xar_util import write_xar

    return write_xar(list(files))  # type: ignore[arg-type]


def _xar_cases() -> list[object]:
    from tests.xar_util import XarFile

    leaf = XarFile("", b"data", name_xml=_b64_name(b"\xe9a"))
    # The leaf decodes as UTF-16; ``ab/`` + it does not (three bytes shift it).
    in_ab = _xar(XarFile("ab", type="directory", children=[leaf]))
    # A UTF-16 directory over an escaped leaf: the leaf's own codec is reported.
    mixed = _xar(
        XarFile(
            "",
            type="directory",
            name_xml=_b64_name(b"\xe9a"),
            children=[XarFile("", b"data", name_xml=_b64_name(b"A\xdc"))],
        )
    )
    # Another member's name decodes as UTF-16 to the text of this one's directory:
    # nothing of that decode is this member's.
    collide = _xar(
        XarFile("", b"x", name_xml=_b64_name(b"\xe9a")),
        XarFile(
            "\u6669",
            type="directory",
            children=[XarFile("", b"data", name_xml=_b64_name(b"A\xdc"))],
        ),
    )
    # A UTF-16 directory over a plain leaf: the deepest decoded part is reported.
    plain_leaf = _xar(
        XarFile(
            "",
            type="directory",
            name_xml=_b64_name(b"\xe9a"),
            children=[XarFile("xy", b"data")],
        )
    )
    # Another member's one component is this member's whole stored path: its codec is
    # not this member's.
    whole_path = _xar(
        XarFile(
            "",
            type="directory",
            name_xml=_b64_name(b"\xe9a"),
            children=[XarFile("xy", b"data")],
        ),
        XarFile("", b"other", name_xml=_b64_name(b"\xe9a/xy")),
    )
    # One component holds a ``/``: splitting the stored path at ``/`` misses it.
    slash = _xar(
        XarFile(
            "ab",
            type="directory",
            children=[XarFile("", b"data", name_xml=_b64_name(b"xy/\xe9a"))],
        )
    )
    return [
        pytest.param(
            whole_path,
            ["utf-16-le", "utf-16-le", "surrogateescape"],
            id="another-members-component-is-the-path",
        ),
        pytest.param(slash, ["surrogateescape"], id="slash-in-a-component"),
        pytest.param(in_ab, ["utf-16-le"], id="leaf-in-ab"),
        pytest.param(plain_leaf, ["utf-16-le", "utf-16-le"], id="plain-leaf"),
        pytest.param(mixed, ["utf-16-le", "surrogateescape"], id="mixed-path"),
        pytest.param(collide, ["utf-16-le", "surrogateescape"], id="other-member"),
    ]


@requires("archivey_package_formats")
@pytest.mark.parametrize(("data", "expected"), _xar_cases())
def test_a_xar_name_reports_the_codec_of_its_deepest_decoded_component(
    data: bytes, expected: list[str]
) -> None:
    """XAR decodes a path one component at a time: the report names the codec that
    decoded the deepest component of the member's name the fallback decoded."""
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    assert _fallbacks(data, config=config) == expected


@requires("archivey_legacy_formats")
def test_an_lha_symlink_reports_the_codec_of_its_name_and_target() -> None:
    """LHA stores a symlink as ``name|target`` and decodes the two together: the report
    names the codec that decoded them, not one that the name's bytes alone take."""
    from tests.lha_util import Member, archive

    data = archive([Member(b"\xe9a|xy", method="-lhd-", level=1, mode=0o120777)])
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    assert _fallbacks(data, config=config) == ["surrogateescape"]


def _cpio_with_name(name: bytes) -> bytes:
    """A newc archive holding one file named ``name``, then the trailer."""

    def entry(entry_name: bytes, data: bytes, mode: int, ino: int) -> bytes:
        fields = [ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(entry_name) + 1, 0]
        head = b"070701" + b"".join(b"%08X" % v for v in fields) + entry_name + b"\0"
        head += b"\0" * (-len(head) % 4)
        return head + data + b"\0" * (-len(data) % 4)

    return entry(name, b"data", 0o100644, 1) + entry(b"TRAILER!!!", b"", 0, 0)


def _name_and_codec(data: bytes, raw_name: bytes, config: ArchiveyConfig):
    with archivey.open_archive(io.BytesIO(data), config=config) as r:
        (member,) = [m for m in r.members() if m.raw_name == raw_name]
    reported = [
        d.context.fallback_encoding for d in member.diagnostics if d.code is _FALLBACK
    ]
    return member.name, member.name_encoding, reported


@requires("archivey_legacy_formats")
@pytest.mark.parametrize(
    ("stored", "codec", "raw_name", "target"),
    [
        (b"link|caf\xe9", "cp1252", b"link", "caf\u00e9"),
        # The target's second byte is 0x7C, so raw_name keeps the whole stored
        # bytes; the name still reads the same alone.
        (b"link|\x81\x7c", "cp932", b"link|\x81\x7c", "\uff0d"),
    ],
)
def test_an_lha_symlink_whose_target_alone_needs_the_fallback(
    stored: bytes, codec: str, raw_name: bytes, target: str
) -> None:
    """``link|<target>``: the name ``link`` is valid UTF-8 and reads the same alone, so
    it carries no codec and no name report, though the target went through the
    fallback."""
    from tests.lha_util import Member, archive

    data = archive([Member(stored, method="-lhd-", level=1, mode=0o120777)])
    config = ArchiveyConfig(fallback_encoding=codec)
    with archivey.open_archive(io.BytesIO(data), config=config) as r:
        (member,) = r.members()
    assert (member.name, member.raw_name, member.link_target) == (
        "link",
        raw_name,
        target,
    )
    assert member.name_encoding is None
    assert [d for d in member.diagnostics if d.code is _FALLBACK] == []


@requires("archivey_package_formats")
@pytest.mark.parametrize("raw", [b"\xe9a", b"\xe9\xe9a"])
def test_an_rpm_name_matches_its_own_payload(raw: bytes) -> None:
    """The RPM presents the name its payload stores (``./`` in front of the header's
    absolute name), decoded as a CPIO archive decodes it: the same text and the same
    codec under the same config. ``raw_name`` stays the header's bytes. UTF-16 reads
    ``./opt/`` + ``\xe9a`` and not ``/opt/`` + it, and the other way round for
    ``\xe9\xe9a``, so the codec comes from decoding the payload's spelling."""
    stored = b"/opt/" + raw
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    rpm = _name_and_codec(_rpm_with_name(raw), stored, config)
    cpio = _name_and_codec(_cpio_with_name(b"." + stored), b"." + stored, config)
    assert rpm == cpio
    assert rpm[1] == rpm[2][0]


@requires_for("archivey_package_formats", "ar")
@pytest.mark.parametrize(
    "build", [_zip_with_name, _tar_with_name, _ar_with_name], ids=["zip", "tar", "ar"]
)
def test_a_utf8_or_ascii_name_is_not_reported(build) -> None:
    config = ArchiveyConfig(fallback_encoding="cp1252")
    assert _fallbacks(build(_CP1252_NAME.encode("utf-8")), config=config) == []
    assert _fallbacks(build(b"plain.txt"), config=config) == []


def test_strict_does_not_refuse_a_legacy_name() -> None:
    """A code-page name is how DOS and Windows tools wrote archives, not damage."""
    strict = ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    assert _fallbacks(_zip_with_name(_RAW), config=strict) == ["cp437"]


@requires("archivey_package_formats")
def test_a_tar_inside_a_makeself_reports_a_name_once() -> None:
    """The nested TAR reader reports the name; the makeself listing adds no second
    report for the same member."""
    import gzip

    from tests.makeself_samples import with_payloads

    data = with_payloads([gzip.compress(_tar_with_name(_RAW), mtime=0)])
    assert _fallbacks(data) == ["surrogateescape"]


@requires("archivey_package_formats")
def test_a_tar_inside_a_makeself_reports_a_name_once_without_retention() -> None:
    """The listing tells the nested reader's report apart without reading the
    member's retained diagnostics, which a zero retention cap leaves empty."""
    import gzip

    from tests.makeself_samples import with_payloads

    data = with_payloads([gzip.compress(_tar_with_name(_RAW), mtime=0)])
    seen: list[archivey.Diagnostic] = []
    config = ArchiveyConfig(max_retained_diagnostic_references=0)
    with archivey.open_archive(
        io.BytesIO(data), config=config, on_diagnostic=seen.append
    ) as reader:
        reader.members()
    assert [d.code for d in seen].count(_FALLBACK) == 1


_MISMATCH = archivey.DiagnosticCode.MEMBER_NAME_ENCODING_MISMATCH


def _codes(data: bytes, **kwargs: object) -> list[archivey.DiagnosticCode]:
    with archivey.open_archive(io.BytesIO(data), **kwargs) as reader:  # type: ignore[arg-type]
        return [d.code for m in reader.members() for d in m.diagnostics]


def test_a_utf8_flag_the_bytes_contradict_is_reported_and_strict_refuses() -> None:
    """The header claims UTF-8 and its bytes disprove it: damage, not a legacy
    code page, so STRICT refuses it, while the name still lists by default."""
    data = _flagged_zip_with_name(_RAW)
    codes = _codes(data)
    assert _MISMATCH in codes
    assert _FALLBACK in codes
    strict = ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    with pytest.raises(DiagnosticRaisedError) as excinfo:
        _codes(data, config=strict)
    assert excinfo.value.diagnostic.code is _MISMATCH


@pytest.mark.parametrize(
    "build", [_zip_with_name, _flagged_zip_with_name], ids=["unflagged", "flagged"]
)
def test_a_utf8_name_is_not_a_wrong_flag(build) -> None:
    """A UTF-8 name, flagged or not (macOS writes it unflagged), is not reported."""
    assert _MISMATCH not in _codes(build(_CP1252_NAME.encode("utf-8")))


def test_a_legacy_name_without_the_flag_is_not_a_wrong_flag() -> None:
    assert _MISMATCH not in _codes(_zip_with_name(_RAW))


@pytest.mark.parametrize("damage_directory", [False, True], ids=["healthy", "no-cd"])
def test_a_zip_member_read_from_a_pipe_carries_its_codec_on_first_yield(
    damage_directory: bool,
) -> None:
    """A pipe yields each ZIP member from its local header, before the central
    directory: its name was decoded there, so ``name_encoding`` names that codec at
    once, and still does after the directory reconciles the member. Without a
    directory the local-header member is the only one there is."""
    data = _zip_with_name(_RAW)
    if damage_directory:
        data = data[: data.rfind(b"PK\x01\x02")]
    first: list[str | None] = []
    reported: list[archivey.DiagnosticCode] = []
    with archivey.open_archive(io.BytesIO(data), streaming=True, pipe=True) as r:
        try:
            for member, _stream in r.stream_members():
                first.append(member.name_encoding)
                reported += [d.code for d in member.diagnostics if d.code is _FALLBACK]
        except archivey.ArchiveyError:
            assert damage_directory
        if not damage_directory:
            report = r.members_report()
            assert report.error is None
            assert [m.name_encoding for m in report.members] == ["cp437"]
            codes = [d.code for m in report.members for d in m.diagnostics]
            assert codes.count(_FALLBACK) == 1
    assert first == ["cp437"]
    if damage_directory:
        # The report comes with the directory entry; a member with none carries the
        # field alone (dev-docs/formats/zip.md §5).
        assert reported == []


def _rock_ridge_image_with_nested_name(raw: bytes) -> bytes:
    """A Rock Ridge image (no Joliet tree) holding ``dd/`` + ``raw``. ``#`` stands in
    for ``raw`` while pycdlib writes the image, then the bytes are swapped in."""
    pycdlib = pytest.importorskip("pycdlib")

    placeholder = b"#" * len(raw)
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    iso.add_directory("/DD", rr_name="dd")
    iso.add_fp(io.BytesIO(b"x"), 1, "/DD/F.TXT;1", rr_name=placeholder.decode())
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    return out.getvalue().replace(placeholder, raw)


def _iso_names(data: bytes, config: ArchiveyConfig | None = None):
    """Each member's name, ``name_encoding`` and reported fallback codecs."""
    with archivey.open_archive(io.BytesIO(data), config=config) as r:
        return {
            m.name: (
                m.name_encoding,
                [
                    d.context.fallback_encoding
                    for d in m.diagnostics
                    if d.code is _FALLBACK
                ],
            )
            for m in r.members()
        }


@requires("archivey_disk_images")
def test_an_iso_name_in_a_directory_carries_its_own_components_codec() -> None:
    """The codec is the one that decoded the component, not one that the joined path's
    bytes take: UTF-16 reads ``\\xe9a`` alone, and not ``dd/\\xe9a``."""
    data = _rock_ridge_image_with_nested_name(b"\xe9a")
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    names = _iso_names(data, config)
    assert names["dd/懩"] == ("utf-16-le", ["utf-16-le"])
    assert names["dd/"] == (None, [])


@requires("archivey_disk_images")
def test_an_iso_name_under_a_directory_taken_from_joliet_claims_no_codec() -> None:
    """A Rock Ridge directory name that is not UTF-8 takes its Joliet name, which no
    fallback decoded. Its UTF-8 descendants keep that provenance: reported, since a
    ``fallback_encoding`` would change the directory's name, but with no codec."""
    pytest.importorskip("pycdlib")
    from tests.iso_util import (
        latin1_names_with_joliet_image as _latin1_names_with_joliet_image,
    )

    names = _iso_names(_latin1_names_with_joliet_image())
    for name in ("onlyé/", "onlyé/inner/", "onlyé/inner/f.txt"):
        assert names[name] == (None, [""]), name
    assert names["long\udce9name.txt"] == ("surrogateescape", ["surrogateescape"])


def test_name_encoding_does_not_depend_on_keeping_the_report() -> None:
    """The field records the decode; the report follows the retention budget."""
    config = ArchiveyConfig(max_retained_diagnostic_references=0)
    with archivey.open_archive(io.BytesIO(_zip_with_name(_RAW)), config=config) as r:
        (member,) = r.members()
    assert member.name_encoding == "cp437"
    assert member.diagnostics == ()


def test_a_name_breaking_its_declared_utf8_carries_the_fallback_codec() -> None:
    """A ZIP name whose UTF-8 flag its bytes refute goes through the fallback too."""
    assert _name_encodings(_flagged_zip_with_name(_RAW)) == ["cp437"]


@requires("archivey_disk_images")
def test_an_iso_file_taking_joliet_under_an_escaped_dir_keeps_its_codec() -> None:
    """A Rock Ridge directory with no Joliet match keeps its escapes; a file under it
    that borrows its own Joliet name still has that escaped component in its path, so
    the path carries ``surrogateescape``: a borrowed name does not hide a codec."""
    pycdlib = pytest.importorskip("pycdlib")

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", joliet=3)
    iso.add_directory("/ONLY", rr_name="only#", joliet_path="/zzzz")
    iso.add_fp(
        io.BytesIO(b"x"),
        1,
        "/ONLY/NAIVE.TXT;1",
        rr_name="na#ve.txt",
        joliet_path="/zzzz/naïve.txt",
    )
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    data = out.getvalue().replace(b"only#", b"only\xe9")
    data = data.replace(b"na#ve.txt", b"na\xefve.txt")
    names = _iso_names(data)
    assert names["only\udce9/"] == ("surrogateescape", ["surrogateescape"])
    assert names["only\udce9/naïve.txt"] == ("surrogateescape", ["surrogateescape"])


@requires("archivey_disk_images")
def test_two_iso_placeholders_of_one_directory_keep_their_own_codecs() -> None:
    """Two sibling Rock Ridge ``CL`` placeholders that point at one relocated
    directory list it twice, once under each placeholder's name. Each listing keeps
    the codec of its own name: the escaped one carries ``surrogateescape``, the
    UTF-8 one none, whichever of the two the walk reaches last."""
    pycdlib = pytest.importorskip("pycdlib")

    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09")
    path = ""
    for depth in range(1, 8):
        path += f"/L{depth}"
        iso.add_directory(path, rr_name=f"l{depth}")
    iso.add_directory(path + "/X", rr_name="x#")
    iso.add_directory(path + "/Y", rr_name="yy")
    out = io.BytesIO()
    iso.write_fp(out)
    iso.close()
    data = bytearray(out.getvalue().replace(b"x#", b"x\xe9"))
    # Point the second placeholder's CL at the first one's relocated directory.
    first = data.index(b"CL\x0c\x01")
    second = data.index(b"CL\x0c\x01", first + 1)
    data[second + 4 : second + 12] = data[first + 4 : first + 12]
    names = _iso_names(bytes(data))
    prefix = "/".join(f"l{depth}" for depth in range(1, 8))
    assert names[f"{prefix}/x\udce9/"] == ("surrogateescape", ["surrogateescape"])
    assert names[f"{prefix}/yy/"] == (None, [])


def _rar5_with_name(raw: bytes) -> bytes:
    """A one-member RAR5 archive whose stored member is named ``raw``."""
    from tests.test_rar_parser import _rar5_block, _rar5_stored, _vint

    return (
        b"Rar!\x1a\x07\x01\x00"
        + _rar5_block(1, _vint(0))  # MAIN
        + _rar5_stored(2, raw, 4)
        + b"data"
        + _rar5_block(5, _vint(0))  # ENDARC
    )


def _rar5_member(raw: bytes, *, pipe: bool, **kwargs: object) -> archivey.ArchiveMember:
    from tests.streams_util import NonSeekableBytesIO

    data = _rar5_with_name(raw)
    source = NonSeekableBytesIO(data) if pipe else io.BytesIO(data)
    with archivey.open_archive(source, pipe=pipe, **kwargs) as reader:  # type: ignore[arg-type]
        report = reader.members_report()
        if report.error is not None:
            raise report.error
        (member,) = report.members
    return member


@pytest.mark.parametrize(
    "pipe",
    [
        pytest.param(False, id="file"),
        # A RAR from a pipe is read through RARLAB unrar 7.00 or later.
        pytest.param(True, id="pipe", marks=requires_unrar_cli()),
    ],
)
def test_a_rar5_name_that_is_not_utf8_breaks_its_declared_encoding(pipe: bool) -> None:
    """RAR5 declares every name UTF-8, and no RARLAB writer stores these bytes (RAR
    for Unix maps bytes its locale refuses to U+E080..U+E0FF), so such a name is reported as a
    mismatch. The name keeps its surrogate escapes: no writer means no code page to
    guess, so ``fallback_encoding`` does not apply."""
    config = ArchiveyConfig(fallback_encoding="cp1252")
    member = _rar5_member(_RAW, pipe=pipe, config=config)
    assert member.name == "caf\udce9.txt"
    assert member.name_encoding == "surrogateescape"
    (mismatch,) = [d for d in member.diagnostics if d.code is _MISMATCH]
    assert mismatch.context.declared_encoding == "utf-8"
    assert mismatch.context.fallback_encoding == "surrogateescape"
    assert "RAR5" in mismatch.message
    assert _FALLBACK not in {d.code for d in member.diagnostics}


@pytest.mark.parametrize(
    ("raw", "name_encoding"),
    [
        pytest.param("café.txt".encode(), None, id="utf-8"),
        # WinRAR's WideToUtf writes an NTFS name's lone surrogate as three bytes.
        # The name still holds escapes, so name_encoding says so.
        pytest.param(
            b"a\xed\xa0\x80.txt", "surrogateescape", id="encoded-lone-surrogate"
        ),
        # RAR for Linux keeps a name's bytes when the locale (glibc, UTF-8) decodes
        # them to a value above U+10FFFF, and WideToUtf writes any value below
        # 0x200000 in four bytes: F4 90 80 80 is 0x110000, F7 BF BF BF is 0x1FFFFF.
        pytest.param(
            b"caf\xf4\x90\x80\x80.txt", "surrogateescape", id="above-U+10FFFF"
        ),
        pytest.param(b"\xf7\xbf\xbf\xbf", "surrogateescape", id="top-of-4-bytes"),
    ],
)
def test_a_rar5_name_a_writer_makes_is_not_a_mismatch(
    raw: bytes, name_encoding: str | None
) -> None:
    strict = ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    member = _rar5_member(raw, pipe=False, config=strict)
    assert _MISMATCH not in {d.code for d in member.diagnostics}
    assert member.name_encoding == name_encoding


@pytest.mark.parametrize(
    "raw",
    [
        # CESU-8: WinRAR's WideToUtf joins a valid pair into one 4-byte sequence, so
        # no RAR writer stores a pair as two 3-byte ones.
        pytest.param(b"a\xed\xa0\x80\xed\xb0\x80.txt", id="surrogate-pair-in-six"),
        # WideToUtf writes no value of 0x200000 or more, and no overlong form.
        pytest.param(b"a\xf8\x88\x80\x80\x80", id="five-bytes"),
        pytest.param(b"a\xf0\x8f\xbf\xbf", id="overlong-four"),
        pytest.param(b"a\xc0\xaf", id="overlong-two"),
    ],
)
def test_a_rar5_name_no_writer_makes_is_a_mismatch(raw: bytes) -> None:
    member = _rar5_member(raw, pipe=False)
    assert _MISMATCH in {d.code for d in member.diagnostics}
    assert member.name_encoding == "surrogateescape"


def test_strict_refuses_a_rar5_name_that_is_not_utf8() -> None:
    strict = ArchiveyConfig(diagnostic_policy=archivey.DiagnosticPolicy.STRICT)
    with pytest.raises(DiagnosticRaisedError) as excinfo:
        _rar5_member(_RAW, pipe=False, config=strict)
    assert excinfo.value.diagnostic.code is _MISMATCH


@requires_unrar_cli()
@pytest.mark.parametrize(
    ("raw", "codes"),
    [
        pytest.param(_RAW, [_MISMATCH], id="not-utf-8"),
        pytest.param(b"a\xed\xa0\x80.txt", [], id="encoded-lone-surrogate"),
    ],
)
def test_a_rar5_name_inside_a_plugin_archive_is_reported_once(
    raw: bytes, codes: list[archivey.DiagnosticCode]
) -> None:
    """A plugin that lists a RAR through ``open_nested`` adds no fallback report of
    its own: the RAR reader already settled what to report about the name."""
    from collections.abc import Iterator

    from archivey import ArchiveFormat, StreamFormat
    from archivey.formats import (
        ForwardStream,
        Magic,
        MemberSpan,
        ReaderContext,
        SequentialFormatHandler,
        SequentialReader,
        register_format,
    )
    from archivey.internal.format_adapter import registration_scope

    class BoxReader(SequentialReader):
        def __init__(self, context: ReaderContext) -> None:
            self._context = context

        def walk(self, stream: ForwardStream) -> Iterator[MemberSpan]:
            stream.read_exact(6)
            yield from self._context.open_nested(stream, ArchiveFormat.RAR)

    class BoxHandler(SequentialFormatHandler):
        format = ArchiveFormat(ContainerFormat("rarbox"), StreamFormat.UNCOMPRESSED)
        magic = (Magic(0, b"RARBOX"),)

        def open_sequential(self, context: ReaderContext) -> BoxReader:
            return BoxReader(context)

    data = b"RARBOX" + _rar5_with_name(raw)
    with registration_scope():
        register_format(BoxHandler)
        with archivey.open_archive(io.BytesIO(data)) as reader:
            report = reader.members_report()
            if report.error is not None:
                raise report.error
            (member,) = report.members
    assert member.name_encoding == "surrogateescape"
    names = (_MISMATCH, _FALLBACK)
    assert [d.code for d in member.diagnostics if d.code in names] == codes
