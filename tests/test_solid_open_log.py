"""``SOLID_OPEN_REDECOMPRESSES``: an ``open()`` that decodes a solid block again.

A solid RAR decodes a member's block from its start on each ``open()``, so an open
whose member sits past bytes an earlier open decoded decodes them again. A 7z reader
keeps the last decoder, so only an open it cannot serve starts the folder over. The
first open that decodes again records the diagnostic once per reader, logged at INFO on
``archivey.backends``; a policy that raises on it stops every such open. A compressed
TAR keeps one decoder position across opens, so it never logs (its backward seeks are
``STREAM_REWIND_REDECOMPRESSES``), and neither does a ``DIRECT`` reader.
"""

from __future__ import annotations

import io
import logging
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

from archivey import ArchiveyConfig, DiagnosticCode, DiagnosticPolicy, open_archive
from archivey.cli.logging_config import cli_logging, cli_opens_members
from archivey.config import RarDecompressor, RarOptions
from archivey.cost import AccessCost
from archivey.exceptions import CorruptionError, DiagnosticRaisedError
from archivey.internal.diagnostic_contexts import SolidReopenContext
from tests.conftest import binary_refusal

_LOGGER = "archivey.backends"
_NAMES = ("a.txt", "b.txt", "c.txt")
_FIXTURES = Path(__file__).parent / "fixtures"
_SOLID_7Z = _FIXTURES / "sevenzip" / "solid_three_members.7z"
_NONSOLID_7Z = _FIXTURES / "sevenzip" / "links_mid_folder_nonsolid.7z"
_RAR_SOLID = _FIXTURES / "rar" / "basic_solid__.rar"
_RAR_GROUPS = _FIXTURES / "rar" / "solid_groups__.rar"
_UNRAR_REFUSAL = binary_refusal("unrar")
_UNAR_REFUSAL = binary_refusal("unar")


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == _LOGGER and "is solid" in r.getMessage()
    ]


def _data(name: str) -> bytes:
    return name.encode() * 10


def _tar_gz(tmp_path: Path) -> Path:
    path = tmp_path / "a.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for name in _NAMES:
            info = tarfile.TarInfo(name)
            info.size = len(_data(name))
            tar.addfile(info, io.BytesIO(_data(name)))
    return path


def _zip(tmp_path: Path) -> Path:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name in _NAMES:
            z.writestr(name, _data(name))
    return path


def test_an_open_that_decodes_a_7z_folder_again_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z) as reader:
        assert reader.cost.access_cost is AccessCost.SOLID
        assert reader.read("b.txt") == _data("b.txt")
        assert _records(caplog) == []
        # b's decoder stands past it: reading b again starts the folder over.
        assert reader.read("b.txt") == _data("b.txt")
        (record,) = _records(caplog)
        assert record.levelno == logging.INFO
        message = record.getMessage()
        assert "solid_three_members.7z" in message
        assert "'b.txt' decoded again 50 bytes" in message
        assert "stream_members()" in message
        reader.read("a.txt")
        with reader.open("b.txt") as stream:
            stream.read()
        assert len(_records(caplog)) == 1


def test_reading_the_first_member_again_does_not_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z) as reader:
        # a starts the folder: reading it again decodes only itself, which a
        # non-solid archive would pay too.
        reader.read("a.txt")
        reader.read("a.txt")
        assert _records(caplog) == []
        reader.read("c.txt")
        reader.read("b.txt")
        assert len(_records(caplog)) == 1


@pytest.mark.parametrize("names", [_NAMES, ("a.txt", "c.txt"), ("b.txt", "c.txt")])
def test_reading_a_7z_folder_forward_does_not_log(names: tuple[str, ...]) -> None:
    """Each open goes on from where the last one left the decoder."""
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES})
    with open_archive(
        _SOLID_7Z, config=ArchiveyConfig(diagnostic_policy=policy)
    ) as reader:
        for name in names:
            assert reader.read(name) == _data(name)
        assert reader.diagnostics.counts == {}


def test_bytes_a_forward_open_returned_do_not_count_as_skipped() -> None:
    """a and b were read, each by its own open, and c after them. Reading b again
    decodes a again; b's own bytes were returned to the caller, not skipped."""
    with open_archive(_SOLID_7Z) as reader:
        for name in (*_NAMES, "b.txt"):
            reader.read(name)
        (diagnostic,) = reader.diagnostics.retained
        assert isinstance(diagnostic.context, SolidReopenContext)
        assert diagnostic.context.bytes_again == 50


def test_bytes_a_forward_open_skipped_count() -> None:
    """a was read, then c, which skipped b. Reading b decodes a and b again."""
    with open_archive(_SOLID_7Z) as reader:
        for name in ("a.txt", "c.txt", "b.txt"):
            reader.read(name)
        (diagnostic,) = reader.diagnostics.retained
        assert isinstance(diagnostic.context, SolidReopenContext)
        assert diagnostic.context.bytes_again == 100


@pytest.mark.parametrize(
    ("first", "second", "again"),
    [
        # b decoded a as its prefix; opening a decodes a again.
        ("b.txt", "a.txt", 50),
        # c decoded a and b; b decodes a and itself again.
        ("c.txt", "b.txt", 100),
        # A member's own bytes do not count when it is read again; its prefix does.
        ("b.txt", "b.txt", 50),
    ],
)
def test_an_earlier_member_counts_the_bytes_decoded_again(
    caplog: pytest.LogCaptureFixture, first: str, second: str, again: int
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z) as reader:
        reader.read(first)
        assert _records(caplog) == []
        reader.read(second)
        (record,) = _records(caplog)
        assert f"{second!r} decoded again {again} bytes" in record.getMessage()


def test_a_non_solid_7z_keeps_no_runs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_NONSOLID_7Z) as reader:
        assert reader.cost.access_cost is AccessCost.DIRECT
        for member in reader.members():
            if member.is_file:
                reader.read(member.name)
        assert reader._solid_opens._decoded == {}
    assert _records(caplog) == []


def test_a_tar_gz_read_in_archive_order_does_not_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_tar_gz(tmp_path)) as reader:
        assert reader.cost.access_cost is AccessCost.SOLID
        for member in reader.members():
            assert reader.read(member.name) == _data(member.name)
    assert _records(caplog) == []


def test_each_reader_logs_its_own_record(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    path = _SOLID_7Z
    for _ in range(2):
        with open_archive(path) as reader:
            reader.read("b.txt")
            reader.read("a.txt")
    assert len(_records(caplog)) == 2


def test_stream_members_does_not_count(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z) as reader:
        for _member, stream in reader.stream_members():
            if stream is not None:
                stream.read()
        reader.read("b.txt")
    assert _records(caplog) == []


def test_a_direct_archive_never_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_zip(tmp_path)) as reader:
        assert reader.cost.access_cost is AccessCost.DIRECT
        for name in ("c.txt", "a.txt", "b.txt", "a.txt"):
            reader.read(name)
    assert _records(caplog) == []


def test_a_failed_open_does_not_count(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z) as reader:
        reader.read("b.txt")
        with pytest.raises(KeyError):
            reader.open("missing.txt")
        assert _records(caplog) == []
        reader.read("a.txt")
        assert len(_records(caplog)) == 1


def test_concurrent_opens_log_one_record(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_SOLID_7Z, concurrent_operations=True) as reader:
        reader.read("c.txt")
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def read(name: str) -> None:
            try:
                barrier.wait()
                reader.read(name)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
                errors.append(exc)

        # Neither can go on from the other's decoder, whichever is first.
        threads = [threading.Thread(target=read, args=(n,)) for n in ("b.txt", "b.txt")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
    assert len(_records(caplog)) == 1


@pytest.mark.skipif(_UNRAR_REFUSAL is not None, reason=f"needs unrar: {_UNRAR_REFUSAL}")
def test_a_solid_rar_logs_on_the_second_member(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=_LOGGER)
    with open_archive(_RAR_SOLID) as reader:
        assert reader.cost.access_cost is AccessCost.SOLID
        reader.read("file1.txt")
        assert _records(caplog) == []
        reader.read("subdir/file2.txt")
        assert len(_records(caplog)) == 1


@pytest.mark.skipif(_UNAR_REFUSAL is not None, reason=f"needs unar: {_UNAR_REFUSAL}")
def test_unar_counts_each_solid_stream_on_its_own(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Two solid streams: a, b and then c, d. unar decodes only the member's stream.
    caplog.set_level(logging.INFO, logger=_LOGGER)
    config = ArchiveyConfig(
        format_options=[RarOptions(decompressor=RarDecompressor.UNAR)]
    )
    with open_archive(_RAR_GROUPS, config=config) as reader:
        reader.read("b.txt")
        reader.read("c.txt")
        assert _records(caplog) == []
        reader.read("d.txt")
        (record,) = _records(caplog)
        assert "'d.txt' decoded again 840 bytes" in record.getMessage()


def test_the_cli_drops_the_advice_for_its_own_opens() -> None:
    path = _SOLID_7Z
    err = io.StringIO()
    with cli_logging(verbose=True, err=err):
        with open_archive(path) as reader, cli_opens_members():
            reader.read("b.txt")
            reader.read("a.txt")
        assert "is solid" not in err.getvalue()
        with open_archive(path) as reader:
            reader.read("b.txt")
            reader.read("a.txt")
    assert "INFO: Archive" in err.getvalue()
    assert "is solid" in err.getvalue()


def test_the_first_redecode_is_one_recorded_diagnostic() -> None:
    with open_archive(_SOLID_7Z) as reader:
        reader.read("c.txt")
        # b decodes a and itself again: the first, and only, record.
        reader.read("b.txt")
        reader.read("a.txt")
        reader.read("b.txt")
        assert reader.diagnostics.counts == {
            DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: 1
        }
        (diagnostic,) = reader.diagnostics.retained
        assert diagnostic.context == SolidReopenContext(
            archive_name=diagnostic.context.archive_name,
            member_name="b.txt",
            member_id=reader.get("b.txt").member_id,
            bytes_again=100,
        )


def test_raise_on_stops_every_redecoding_open_and_closes_its_stream() -> None:
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES})
    config = ArchiveyConfig(diagnostic_policy=policy)
    with open_archive(_SOLID_7Z, config=config) as reader:
        assert reader.read("c.txt") == _data("c.txt")
        # b decodes a and itself again: refused.
        with pytest.raises(DiagnosticRaisedError):
            reader.read("b.txt")
        # The guard does not disarm after the first raise. That this open gets as far
        # as the policy, rather than an ArchiveyUsageError for a second live stream,
        # shows the refused open released its slot.
        with pytest.raises(DiagnosticRaisedError):
            reader.read("a.txt")


def test_a_refused_open_decodes_nothing_and_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES})
    config = ArchiveyConfig(diagnostic_policy=policy)
    with open_archive(_SOLID_7Z, config=config) as reader:
        assert reader.read("b.txt") == _data("b.txt")
        opened: list[str] = []
        real = type(reader)._open_member_handle

        def spy(self, member):
            opened.append(member.name)
            return real(self, member)

        monkeypatch.setattr(type(reader), "_open_member_handle", spy)
        with pytest.raises(DiagnosticRaisedError):
            reader.read("a.txt")
        # Refused before the member's open, which starts the folder over.
        assert opened == []
        # The refused open left the kept decoder where it was: c goes on from it.
        assert reader.read("c.txt") == _data("c.txt")
        assert opened == ["c.txt"]


def test_an_open_that_fails_is_not_recorded_as_decoded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member open the backend refuses decoded nothing, so the next open of the
    run is not reported, or refused under ``raise_on``, for bytes never decoded."""
    policy = DiagnosticPolicy(raise_on={DiagnosticCode.SOLID_OPEN_REDECOMPRESSES})
    config = ArchiveyConfig(diagnostic_policy=policy)
    with open_archive(_SOLID_7Z, config=config) as reader:
        real = type(reader)._open_member_handle
        failed: list[str] = []

        def refuse(self, member):
            failed.append(member.name)
            raise CorruptionError("refused for the test")

        monkeypatch.setattr(type(reader), "_open_member_handle", refuse)
        with pytest.raises(CorruptionError):
            reader.read("c.txt")
        monkeypatch.setattr(type(reader), "_open_member_handle", real)
        assert failed == ["c.txt"]
        # Nothing was decoded, so b decodes nothing again.
        assert reader.read("b.txt") == _data("b.txt")
        assert reader.diagnostics.counts == {}
        # b is recorded: a starts the folder over, and is refused.
        with pytest.raises(DiagnosticRaisedError):
            reader.read("a.txt")


def _concurrent_first_opens(reader) -> None:
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def read(name: str) -> None:
        try:
            barrier.wait()
            reader.read(name)
        except BaseException as exc:  # noqa: BLE001 - re-raised in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=read, args=(n,)) for n in ("c.txt", "c.txt")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


def test_concurrent_first_opens_of_a_run_report_each_other() -> None:
    """Two opens of one run judged while neither has finished both decode the run's
    prefix, so one of them reports, as it would had the other finished first."""
    for _ in range(20):
        with open_archive(_SOLID_7Z, concurrent_operations=True) as reader:
            _concurrent_first_opens(reader)
            assert reader.diagnostics.counts == {
                DiagnosticCode.SOLID_OPEN_REDECOMPRESSES: 1
            }
            assert reader._solid_opens._inflight == {}
