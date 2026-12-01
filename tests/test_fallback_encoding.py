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
    from tests.test_rpm import _F, _build, _Package

    return _build(_Package([_F(b"/opt/" + raw, data=b"data")]))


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


@pytest.mark.parametrize(
    ("build", "own"),
    [
        (_zip_with_name, "cp437"),
        (_tar_with_name, "surrogateescape"),
        (_ar_with_name, "surrogateescape"),
        (_rpm_with_name, "surrogateescape"),
        (_xar_with_nested_name, "surrogateescape"),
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


@pytest.mark.parametrize(("data", "expected"), _xar_cases())
def test_a_xar_name_reports_the_codec_of_its_deepest_decoded_component(
    data: bytes, expected: list[str]
) -> None:
    """XAR decodes a path one component at a time: the report names the codec that
    decoded the deepest component of the member's name the fallback decoded."""
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    assert _fallbacks(data, config=config) == expected


def test_an_lha_symlink_reports_the_codec_of_its_name_and_target() -> None:
    """LHA stores a symlink as ``name|target`` and decodes the two together: the report
    names the codec that decoded them, not one that the name's bytes alone take."""
    from tests.lha_util import Member, archive

    data = archive([Member(b"\xe9a|xy", method="-lhd-", level=1, mode=0o120777)])
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    assert _fallbacks(data, config=config) == ["surrogateescape"]


@pytest.mark.parametrize("raw", [b"\xe9a", b"\xe9\xe9a"])
def test_an_rpm_name_is_its_stored_bytes_decoded(raw: bytes) -> None:
    """The payload's ``.`` goes in front of the decoded text, so the codec that
    decodes the stored bytes is the one the report names. UTF-16 reads ``./opt/`` +
    ``\xe9a`` and not ``/opt/`` + it, and the other way round for ``\xe9\xe9a``."""
    stored = b"/opt/" + raw
    config = ArchiveyConfig(fallback_encoding="utf-16-le")
    with archivey.open_archive(io.BytesIO(_rpm_with_name(raw)), config=config) as r:
        (member,) = [m for m in r.members() if m.raw_name == stored]
    try:
        stored.decode("utf-16-le", errors="surrogateescape")
    except UnicodeError:
        codec, text = "surrogateescape", stored.decode("utf-8", "surrogateescape")
    else:
        codec, text = "utf-16-le", stored.decode("utf-16-le", "surrogateescape")
    # Normalization drops a leading ``./``, which only a name with a ``/`` keeps.
    expected = "." + text
    assert member.name == expected.removeprefix("./")
    reported = [
        d.context.fallback_encoding for d in member.diagnostics if d.code is _FALLBACK
    ]
    assert reported == [codec]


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


def test_a_tar_inside_a_makeself_reports_a_name_once() -> None:
    """The nested TAR reader reports the name; the makeself listing adds no second
    report for the same member."""
    import gzip

    from tests.test_makeself import _with_payloads

    data = _with_payloads([gzip.compress(_tar_with_name(_RAW), mtime=0)])
    assert _fallbacks(data) == ["surrogateescape"]


def test_a_tar_inside_a_makeself_reports_a_name_once_without_retention() -> None:
    """The listing tells the nested reader's report apart without reading the
    member's retained diagnostics, which a zero retention cap leaves empty."""
    import gzip

    from tests.test_makeself import _with_payloads

    data = _with_payloads([gzip.compress(_tar_with_name(_RAW), mtime=0)])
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
