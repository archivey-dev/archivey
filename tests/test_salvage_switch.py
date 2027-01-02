"""``ArchiveyConfig(salvage=SalvageLimits())``: the switch.

Salvage needs a seekable file, so ``streaming=True`` is refused before the source is
read, also when the salvage comes from a ``parent=`` reader's config. A format without a
salvage search (a ``.lzma`` file here) reads exactly as the default and records
``SALVAGE_UNAVAILABLE`` once at open; one with a search (TAR, ZIP, CPIO, ar, deb, RAR)
records none on an intact archive. ``salvage=False`` records none of the salvage codes.
The searches themselves are tested in ``tests/test_tar_salvage.py``,
``tests/test_zip_salvage.py``, ``tests/test_rar_salvage.py`` and, in the
package-formats package, ``test_salvage_cpio_ar.py``.
"""

from __future__ import annotations

import bz2
import dataclasses
import gzip
import io
import json
import lzma
import shutil
import tarfile
import zipfile
from pathlib import Path

import pytest

from archivey import ArchiveyConfig, DiagnosticCode, DiagnosticPolicy, open_archive
from archivey.config import SalvageLimits
from archivey.diagnostics import ARCHIVE_INTEGRITY_CODES, _validate_code_context
from archivey.exceptions import ArchiveyUsageError
from archivey.internal.base_reader import BaseArchiveReader
from archivey.internal.diagnostic_contexts import (
    RegionSkippedContext,
    SalvageScanContext,
    SalvageUnavailableContext,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.salvage import SalvageState, emit_salvage_unavailable
from tests.conftest import requires, requires_for
from tests.salvage_util import SALVAGE, salvage_kwargs, with_salvage
from tests.streams_util import open_archive_or_pipe

_RAR_FIXTURE = Path(__file__).parent / "fixtures" / "rar" / "basic_nonsolid__.rar"

SALVAGE_CODES = {
    DiagnosticCode.MEMBER_FOUND_BY_SCAN,
    DiagnosticCode.MEMBER_NAME_UNKNOWN,
    DiagnosticCode.MEMBER_HIDDEN,
    DiagnosticCode.ARCHIVE_REGION_SKIPPED,
    DiagnosticCode.SALVAGE_UNAVAILABLE,
}


def _lzma(path: Path) -> Path:
    path.write_bytes(lzma.compress(b"alpha" * 1000, format=lzma.FORMAT_ALONE))
    return path


def _zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("a.txt", b"alpha")
        z.writestr("dir/b.txt", b"beta" * 100)
    return path


def _tar(path: Path) -> Path:
    with tarfile.open(path, "w") as t:
        for name, data in (("a.txt", b"alpha"), ("b.txt", b"beta" * 100)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return path


def _rar(path: Path) -> Path:
    shutil.copyfile(_RAR_FIXTURE, path)
    return path


def _cpio(path: Path) -> Path:
    from tests.cpio_samples import cpio as build

    path.write_bytes(build("newc")[0])
    return path


def _ar(path: Path) -> Path:
    from tests.ar_samples import gnu_ar as _gnu_ar

    path.write_bytes(_gnu_ar()[0])
    return path


def _deb(path: Path) -> Path:
    from tests.deb_samples import deb as build

    path.write_bytes(build())
    return path


def _bz2(path: Path) -> Path:
    path.write_bytes(bz2.compress(b"alpha" * 1000))
    return path


def _xz(path: Path) -> Path:
    path.write_bytes(lzma.compress(b"alpha" * 1000))
    return path


def _gz(path: Path) -> Path:
    path.write_bytes(gzip.compress(b"alpha" * 1000))
    return path


# The formats with a salvage search, and the suffix each one's file takes.
_SALVAGING = [
    (_tar, "tar"),
    (_zip, "zip"),
    (_cpio, "cpio"),
    (_ar, "a"),
    (_deb, "deb"),
    (_rar, "rar"),
    (_bz2, "bz2"),
    (_xz, "xz"),
    (_gz, "gz"),
]
_SALVAGING_IDS = [make.__name__.strip("_") for make, _ in _SALVAGING]


def _listing(path: Path, **kwargs: object) -> list[tuple[object, ...]]:
    with open_archive(path, **salvage_kwargs(kwargs)) as reader:  # type: ignore[call-overload]
        return [
            (m.name, m.type, m.size, m.member_id, reader.read(m) if m.is_file else None)
            for m in reader.members()
        ]


class _Unread(io.RawIOBase):
    """A stream that fails the test if anything reads or seeks it."""

    def readable(self) -> bool:
        return True

    def readinto(self, b: object) -> int:  # pragma: no cover - the test fails here
        raise AssertionError("the source was read")

    def seekable(self) -> bool:
        raise AssertionError("the source was asked to seek")


def test_salvage_with_streaming_is_refused_before_the_source_is_read() -> None:
    with pytest.raises(ArchiveyUsageError, match="seekable file") as caught:
        open_archive(_Unread(), streaming=True, config=SALVAGE)  # type: ignore[arg-type]
    assert isinstance(caught.value, ValueError)
    assert "Save the stream to a file first" in str(caught.value)


def test_open_archive_has_no_salvage_keyword(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="salvage"):
        open_archive(_zip(tmp_path / "a.zip"), salvage=True)  # type: ignore[call-overload]


@pytest.mark.parametrize("value", [True, "yes", {}])
def test_config_salvage_takes_salvage_limits_or_none(value: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="salvage"):
        ArchiveyConfig(salvage=value)  # type: ignore[arg-type]


@requires_for("archivey_package_formats", "deb", "cpio", "ar")
@pytest.mark.parametrize(
    ("make", "suffix"), [(_lzma, "lzma"), *_SALVAGING], ids=["lzma", *_SALVAGING_IDS]
)
def test_an_intact_archive_reads_the_same_with_salvage(
    make, suffix: str, tmp_path: Path
) -> None:
    path = make(tmp_path / f"a.{suffix}")
    assert _listing(path, salvage=True) == _listing(path)


@pytest.mark.parametrize(("make", "fmt"), [(_lzma, "LZMA_ALONE")], ids=["lzma"])
def test_a_format_without_salvage_records_unavailable_once(
    make, fmt: str, tmp_path: Path
) -> None:
    path = make(tmp_path / ("a." + make.__name__.strip("_")))
    with open_archive(path, config=SALVAGE) as reader:
        reader.members()
        list(reader.stream_members())
        counts = reader.diagnostics.counts
        assert counts.get(DiagnosticCode.SALVAGE_UNAVAILABLE) == 1
        assert not counts.get(DiagnosticCode.MEMBER_FOUND_BY_SCAN)
        assert not counts.get(DiagnosticCode.ARCHIVE_REGION_SKIPPED)
        [record] = [
            d
            for d in reader.diagnostics.retained
            if d.code is DiagnosticCode.SALVAGE_UNAVAILABLE
        ]
        assert record.context == SalvageUnavailableContext(
            archive_name=str(path), format=fmt, reason="no_salvage_search"
        )
        assert "no salvage search for this format" in record.message
        assert isinstance(reader, BaseArchiveReader)
        assert reader._salvage_mode.requested
        assert not reader._salvage_mode.enabled


@requires_for("archivey_package_formats", "deb", "cpio", "ar")
@pytest.mark.parametrize(("make", "suffix"), _SALVAGING, ids=_SALVAGING_IDS)
def test_a_salvage_format_salvages_and_records_no_unavailable(
    make, suffix: str, tmp_path: Path
) -> None:
    with open_archive(make(tmp_path / f"a.{suffix}"), config=SALVAGE) as reader:
        reader.members()
        list(reader.stream_members())
        assert not SALVAGE_CODES & set(reader.diagnostics.counts)
        assert isinstance(reader, BaseArchiveReader)
        assert reader._salvage_mode.requested
        assert reader._salvage_mode.enabled


@requires_for("archivey_package_formats", "deb", "cpio", "ar")
@pytest.mark.parametrize(
    ("make", "suffix"), [(_lzma, "lzma"), *_SALVAGING], ids=["lzma", *_SALVAGING_IDS]
)
def test_without_salvage_no_salvage_code_is_recorded(
    make, suffix: str, tmp_path: Path
) -> None:
    path = make(tmp_path / f"a.{suffix}")
    with open_archive(path) as reader:
        reader.members()
        assert not SALVAGE_CODES & set(reader.diagnostics.counts)
        assert isinstance(reader, BaseArchiveReader)
        assert not reader._salvage_mode.requested
        assert not reader._salvage_mode.enabled


def test_strict_does_not_raise_on_salvage_unavailable(tmp_path: Path) -> None:
    config = ArchiveyConfig(diagnostic_policy=DiagnosticPolicy.STRICT)
    path = _lzma(tmp_path / "a.lzma")
    with open_archive(path, config=with_salvage(config)) as reader:
        assert reader.members()
        assert DiagnosticCode.SALVAGE_UNAVAILABLE in reader.diagnostics.counts
    assert not SALVAGE_CODES & ARCHIVE_INTEGRITY_CODES


def test_a_reader_opened_with_parent_salvages_as_its_config_says(
    tmp_path: Path,
) -> None:
    """With no ``config=``, a ``parent=`` reader uses its parent's config, salvage
    included; a config of its own decides for it."""
    outer_path = _tar(tmp_path / "outer.tar")
    inner_path = _zip(tmp_path / "inner.zip")
    with open_archive(outer_path, config=SALVAGE) as outer:
        with open_archive(inner_path, parent=outer) as inner:
            assert isinstance(inner, BaseArchiveReader)
            assert inner._salvage_mode.requested
        with open_archive(inner_path, parent=outer, config=ArchiveyConfig()) as inner:
            assert isinstance(inner, BaseArchiveReader)
            assert not inner._salvage_mode.requested
    with (
        open_archive(outer_path) as outer,
        open_archive(inner_path, parent=outer, config=SALVAGE) as inner,
    ):
        assert isinstance(inner, BaseArchiveReader)
        assert inner._salvage_mode.requested


@pytest.mark.parametrize("mode", ["streaming", "pipe"])
def test_a_forward_parent_reader_is_refused_under_inherited_salvage(
    tmp_path: Path, mode: str
) -> None:
    """Salvage needs a seekable source (salvage design Q9), so a forward-only open
    is refused when the config it inherits from ``parent=`` turns salvage on, before the
    source is read. The caller's config with salvage off,
    ``dataclasses.replace(config, salvage=None)``,
    opens it and keeps the parent's other settings."""
    with open_archive(_tar(tmp_path / "outer.tar"), config=SALVAGE) as outer:
        with pytest.raises(ArchiveyUsageError, match="parent= reader") as caught:
            open_archive_or_pipe(_Unread(), parent=outer, **{mode: True})
        assert "dataclasses.replace(config, salvage=None)" in str(caught.value)
        with open_archive_or_pipe(
            io.BytesIO(_tar(tmp_path / "inner.tar").read_bytes()),
            parent=outer,
            config=dataclasses.replace(SALVAGE, salvage=None),
            **{mode: True},
        ) as inner:
            assert [m.name for m, _ in inner.stream_members()] == ["a.txt", "b.txt"]


def test_a_forward_parent_reader_with_its_own_salvage_config_is_refused(
    tmp_path: Path,
) -> None:
    with (
        open_archive(_tar(tmp_path / "outer.tar")) as outer,
        pytest.raises(ArchiveyUsageError, match="seekable file"),
    ):
        open_archive(_Unread(), streaming=True, parent=outer, config=SALVAGE)  # type: ignore[arg-type]


def test_the_reader_reads_its_salvage_limits_from_the_config(tmp_path: Path) -> None:
    limits = SalvageLimits(max_search_bytes=4096, max_reported_regions=3)
    config = ArchiveyConfig(salvage=limits)
    with open_archive(_zip(tmp_path / "a.zip"), config=config) as r:
        assert isinstance(r, BaseArchiveReader)
        state = r._salvage_mode
        assert isinstance(state, SalvageState)
        assert state.limits is limits


def test_salvage_limits_defaults_and_frozen() -> None:
    limits = SalvageLimits()
    assert limits.max_search_bytes is None
    assert limits.max_reported_regions == 1000
    assert ArchiveyConfig().salvage is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        limits.max_reported_regions = 5  # type: ignore[misc]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_search_bytes": -1},
        {"max_search_bytes": "1"},
        {"max_search_bytes": True},
        {"max_reported_regions": None},
        {"max_reported_regions": -1},
        {"max_reported_regions": 1.5},
    ],
)
def test_salvage_limits_refuse_bad_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ArchiveyUsageError, match="SalvageLimits"):
        SalvageLimits(**kwargs)  # type: ignore[arg-type]


def test_config_salvage_none_is_off(tmp_path: Path) -> None:
    with open_archive(_tar(tmp_path / "a.tar"), config=ArchiveyConfig()) as reader:
        assert isinstance(reader, BaseArchiveReader)
        assert not reader._salvage_mode.requested


@pytest.mark.parametrize(
    ("code", "context"),
    [
        (
            DiagnosticCode.MEMBER_FOUND_BY_SCAN,
            SalvageScanContext(
                archive_name="x.tar",
                member_name="a",
                member_id=3,
                format="TAR",
                offset=1024,
                confirmed=True,
                unchecked=("position", "name"),
            ),
        ),
        (
            DiagnosticCode.ARCHIVE_REGION_SKIPPED,
            RegionSkippedContext(
                archive_name="x.tar",
                format="TAR",
                layer="gzip",
                offset=512,
                length=None,
                reason="search_limit",
            ),
        ),
        (
            DiagnosticCode.MEMBER_FOUND_BY_SCAN,
            SalvageScanContext(
                archive_name="x.part1.rar",
                member_name="a",
                member_id=0,
                format="RAR",
                method="next_volume",
                offset=20,
                confirmed=True,
                unchecked=(),
                volume_index=2,
            ),
        ),
        (
            DiagnosticCode.ARCHIVE_REGION_SKIPPED,
            RegionSkippedContext(
                archive_name="x.part1.rar",
                format="RAR",
                layer="archive",
                offset=7,
                length=100,
                reason="no_header",
                volume_index=1,
            ),
        ),
        (
            DiagnosticCode.SALVAGE_UNAVAILABLE,
            SalvageUnavailableContext(archive_name="x.zip", format="ZIP"),
        ),
        (
            DiagnosticCode.SALVAGE_UNAVAILABLE,
            SalvageUnavailableContext(
                archive_name="x.cpio", format="CPIO", reason="forward_only_reader"
            ),
        ),
        (
            DiagnosticCode.MEMBER_HIDDEN,
            SalvageScanContext(
                archive_name="x.zip",
                member_name="a.txt",
                member_id=1,
                format="ZIP",
                method="unlisted_header",
                offset=80,
                confirmed=True,
            ),
        ),
        (
            DiagnosticCode.MEMBER_NAME_UNKNOWN,
            SalvageScanContext(
                archive_name="x.7z",
                member_name="__salvaged__/7z-stream-0001.bin",
                member_id=0,
                format="7z",
                method="content",
                offset=32,
                confirmed=True,
                unchecked=("name", "filters"),
            ),
        ),
    ],
)
def test_salvage_contexts_pair_with_their_codes_and_are_json_safe(
    code: DiagnosticCode, context: object
) -> None:
    _validate_code_context(code, context)  # type: ignore[arg-type]
    payload = context.to_dict()  # type: ignore[attr-defined]
    assert json.loads(json.dumps(payload)) == payload


@pytest.mark.parametrize(
    ("reason", "cause"),
    [
        ("no_salvage_search", "archivey has no salvage search for this format"),
        ("forward_only_reader", "cannot run on an archive inside another one"),
    ],
)
def test_the_unavailable_message_names_its_reason(reason: str, cause: str) -> None:
    collector = DiagnosticCollector()
    emit_salvage_unavailable(
        collector,
        archive_name="x.cpio",
        format_name="CPIO",
        reason=reason,  # type: ignore[arg-type]
    )
    [record] = collector.snapshot().retained
    assert record.code is DiagnosticCode.SALVAGE_UNAVAILABLE
    assert record.context == SalvageUnavailableContext(
        archive_name="x.cpio",
        format="CPIO",
        reason=reason,  # type: ignore[arg-type]
    )
    assert cause in record.message


def test_scan_context_defaults_hold_position_unchecked() -> None:
    context = SalvageScanContext()
    assert context.method == "header_search"
    assert context.unchecked == ("position",)
    assert context.to_dict()["unchecked"] == ["position"]


@requires("archivey_package_formats")
def test_a_nested_reader_archivey_opens_inherits_the_flag() -> None:
    """A ``.deb``'s control and data tars are read by readers archivey opens itself
    (``ReaderContext.open_nested``): they are asked to salvage when the package is.
    The package's own format (ar) and the tars all have a salvage search, so none
    records ``SALVAGE_UNAVAILABLE``, and a walk that builds them again to read
    member data records none either.
    ``test_a_deb_with_a_damaged_data_tar_lists_past_the_damage``
    (``tests/test_tar_salvage.py``) shows the inner search runs."""
    from tests.deb_samples import deb as _deb

    seen: list[DiagnosticCode] = []

    def unavailable(reader: BaseArchiveReader) -> list[str]:
        return [
            d.context.format
            for d in reader.diagnostics.retained
            if isinstance(d.context, SalvageUnavailableContext)
        ]

    with open_archive(
        io.BytesIO(_deb()),
        config=with_salvage(ArchiveyConfig()),
        on_diagnostic=lambda d: seen.append(d.code),
    ) as reader:
        members = reader.members()
        assert unavailable(reader) == []
        files = [m for m in members if m.is_file]
        assert any(m.name.startswith("DEBIAN/") for m in files)
        assert any(not m.name.startswith("DEBIAN/") for m in files)
        for member in files:
            reader.read(member)
        assert unavailable(reader) == []
    assert seen.count(DiagnosticCode.SALVAGE_UNAVAILABLE) == 0
    with open_archive(io.BytesIO(_deb())) as reader:
        reader.members()
        assert not SALVAGE_CODES & set(reader.diagnostics.counts)


def test_7z_salvages_and_records_no_unavailable(tmp_path: Path) -> None:
    """7z has a salvage search (``dev-docs/formats/7z.md`` §2.6): an intact archive
    reads as without salvage and records none of the salvage codes. Its repairs are
    tested in ``tests/test_sevenzip_salvage.py``."""
    from tests.sevenzip_salvage_util import source_files, write_7z

    path = tmp_path / "a.7z"
    path.write_bytes(write_7z(source_files(3)))
    assert _listing(path, salvage=True) == _listing(path)
    with open_archive(path, config=SALVAGE) as reader:
        reader.members()
        list(reader.stream_members())
        assert not SALVAGE_CODES & set(reader.diagnostics.counts)
        assert isinstance(reader, BaseArchiveReader)
        assert reader._salvage_mode.enabled


def test_a_reader_built_again_opens_its_own_inner_readers_as_repeats() -> None:
    """A tar inside two BOXES layers: reading a listed member walks the outer BOXES
    again, which builds the middle one again, whose own listing walk builds the
    tar again. Neither BOXES layer records ``SALVAGE_UNAVAILABLE`` a second time,
    and the tar, which salvages, records none."""
    from tests.test_format_api_nested import (
        _KINDS,
        BoxesHandler,
        _nest,
        register_format,
        registration_scope,
    )

    seen: list[DiagnosticCode] = []
    _KINDS[b"B"] = BoxesHandler.format
    try:
        with registration_scope():
            register_format(BoxesHandler)
            with open_archive(
                io.BytesIO(_nest(2)),
                config=with_salvage(ArchiveyConfig()),
                on_diagnostic=lambda d: seen.append(d.code),
            ) as reader:
                [member] = reader.members()
                assert member.name == "0/0/a"
                assert reader.read(member) == b"a"
                formats = [
                    d.context.format
                    for d in reader.diagnostics.retained
                    if isinstance(d.context, SalvageUnavailableContext)
                ]
    finally:
        del _KINDS[b"B"]
    assert formats == ["BOXES", "BOXES"]
    assert seen.count(DiagnosticCode.SALVAGE_UNAVAILABLE) == 2
