"""The ``ReaderContext`` calls a reader uses when it decodes, keeps or checks data with
its own code (DMG's runs, APFS's trees, the partition checksums):
``charge_retained_metadata``, ``charge_listing_decoded``,
``check_compression_allowed``, ``check_archive_ratio``, ``register_spanning_pass`` and
``is_callback_error``, each on a context built by hand.
``packages/archivey-dmg/tests/test_dmg.py`` runs them through the DMG reader (the ratio,
``max_metadata_bytes`` and close-during-pass tests)."""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import nullcontext

import pytest

from archivey import (
    ArchiveyConfig,
    ArchiveyUsageError,
    FormatPolicy,
    ResourceLimitError,
    UnsupportedFeatureError,
    open_archive,
)
from archivey.config import DecoderLimits, ListingLimits
from archivey.formats import (
    MemberData,
    MemberRecord,
    ReaderContext,
    ReaderSource,
    SequentialReader,
    is_callback_error,
    register_format,
)
from archivey.internal.callback_scope import is_own_refusal
from archivey.internal.format_adapter import registration_scope
from archivey.internal.nesting import NestAccount, NestDraws
from archivey.internal.streams.callers_source import mark_source_callback
from archivey.types import ArchiveMember, CompressionAlgorithm, MemberType
from tests.conftest import requires
from tests.test_format_api import ToyHandler, ToyReader, build_toya
from tests.test_format_api_sequential import ToysHandler, build_toys


def _unused(*args: object) -> object:
    raise AssertionError("not used by these calls")


def _context(config: ArchiveyConfig | None = None) -> ReaderContext:
    return ReaderContext(
        encoding=None,
        archive_name="t",
        config=config or ArchiveyConfig(),
        decompress=_unused,
        report=_unused,
        link_target_unavailable=_unused,
        hold=_unused,
        charge_metadata=_unused,
    )


# --- charge_retained_metadata ---------------------------------------------------------


def test_kept_bytes_count_until_the_limit_alone_on_a_hand_built_context() -> None:
    context = _context(
        ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=100))
    )
    context.charge_retained_metadata(60, what="the first tree")
    context.charge_retained_metadata(40, what="the second tree")
    with pytest.raises(ResourceLimitError, match=r"max_metadata_bytes=100 \(the third"):
        context.charge_retained_metadata(1, what="the third tree")


def test_kept_bytes_go_to_the_readers_hook_when_archivey_built_the_context() -> None:
    context = _context(
        ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=1))
    )
    kept: list[tuple[int, str]] = []
    context._keep_metadata = lambda n, what: kept.append((n, what))
    context.charge_retained_metadata(500, what="a tree")
    assert kept == [(500, "a tree")]


def test_no_metadata_limit_keeps_any_amount() -> None:
    context = _context(
        ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=None))
    )
    context.charge_retained_metadata(1 << 40, what="a tree")


@pytest.mark.parametrize("n", [-1, 1.5, True, "3"])
def test_a_kept_count_must_be_an_int_of_0_or_more(n: object) -> None:
    with pytest.raises(
        ArchiveyUsageError, match=r"charge_retained_metadata\(\) takes an int"
    ):
        _context().charge_retained_metadata(n, what="x")  # type: ignore[arg-type]


# --- charge_listing_decoded -----------------------------------------------------------


def test_decoded_bytes_go_to_the_listing_draw() -> None:
    context = _context()
    drawn: list[int] = []
    context._listing_draw = drawn.append
    context.charge_listing_decoded(10)
    context.charge_listing_decoded(0)
    assert drawn == [10, 0]


def test_decoded_bytes_are_not_counted_on_a_hand_built_context() -> None:
    _context().charge_listing_decoded(1 << 40)


@pytest.mark.parametrize(
    ("at_open", "in_listing", "fails"),
    [(1001, 0, "open"), (600, 600, "list"), (500, 500, None)],
)
def test_what_the_open_decodes_counts_with_the_first_listing(
    at_open: int, in_listing: int, fails: str | None
) -> None:
    class Reader(ToyReader):
        def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
            super().__init__(source, context)
            context.charge_listing_decoded(at_open)

        def iter_members(self) -> Iterator[MemberRecord[tuple[int, int]]]:
            self._context.charge_listing_decoded(in_listing)
            return super().iter_members()

        def open_member(
            self, member: ArchiveMember, locator: tuple[int, int]
        ) -> MemberData:
            self._context.charge_listing_decoded(1 << 40)  # not listing work
            return super().open_member(member, locator)

    class Handler(ToyHandler):
        def open(self, source: ReaderSource, context: ReaderContext) -> ToyReader:
            return Reader(source, context)

    data = io.BytesIO(build_toya([("a", MemberType.FILE, b"hello")]))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=1000))
    refused = pytest.raises(ResourceLimitError, match="max_decoded_bytes=1000")
    with registration_scope():
        register_format(Handler)
        with (
            refused if fails == "open" else nullcontext(),
            open_archive(data, format="toya", config=config) as archive,
            refused if fails == "list" else nullcontext(),
        ):
            assert archive.read("a") == b"hello"


def test_what_a_one_pass_open_decodes_counts_too() -> None:
    class Handler(ToysHandler):
        def open_sequential(self, context: ReaderContext) -> SequentialReader:
            context.charge_listing_decoded(1001)
            return super().open_sequential(context)

    data = io.BytesIO(build_toys([("a", MemberType.FILE, b"hello")]))
    config = ArchiveyConfig(listing_limits=ListingLimits(max_decoded_bytes=1000))
    with registration_scope():
        register_format(Handler)
        with pytest.raises(ResourceLimitError, match="max_decoded_bytes=1000"):
            open_archive(data, format="toys", config=config)


@pytest.mark.parametrize("n", [-1, 1.5, False])
def test_a_decoded_count_must_be_an_int_of_0_or_more(n: object) -> None:
    with pytest.raises(
        ArchiveyUsageError, match=r"charge_listing_decoded\(\) takes an int"
    ):
        _context().charge_listing_decoded(n)  # type: ignore[arg-type]


# --- check_compression_allowed --------------------------------------------------------


def test_a_method_the_policy_allows_passes() -> None:
    _context().check_compression_allowed(CompressionAlgorithm("lzfse"))


def test_a_method_the_policy_excludes_is_refused() -> None:
    config = ArchiveyConfig(
        formats=FormatPolicy(exclude={CompressionAlgorithm("lzfse")})
    )
    with pytest.raises(UnsupportedFeatureError, match=r"'lzfse'.*\.$"):
        _context(config).check_compression_allowed(CompressionAlgorithm("lzfse"))


def test_a_method_decoded_by_an_excluded_one_is_refused() -> None:
    # LZFSE data holds LZVN blocks, so excluding LZVN turns LZFSE off too.
    config = ArchiveyConfig(
        formats=FormatPolicy(exclude={CompressionAlgorithm("lzvn")})
    )
    with pytest.raises(UnsupportedFeatureError, match="decodes with"):
        _context(config).check_compression_allowed(CompressionAlgorithm("lzfse"))


# --- check_archive_ratio --------------------------------------------------------------

_RATIO = DecoderLimits(max_ratio=10, ratio_activation_threshold=1000)


def test_a_total_within_the_ratio_passes() -> None:
    context = _context(ArchiveyConfig(decoder_limits=_RATIO))
    context.check_archive_ratio(1000, archive_size=100, what="blocks decoded again")


def test_a_total_under_the_activation_threshold_passes_any_ratio() -> None:
    context = _context(ArchiveyConfig(decoder_limits=_RATIO))
    context.check_archive_ratio(999, archive_size=1, what="blocks decoded again")


def test_a_total_past_the_ratio_is_refused_with_what_it_counts() -> None:
    context = _context(ArchiveyConfig(decoder_limits=_RATIO))
    with pytest.raises(ResourceLimitError, match=r"1001 bytes of blocks decoded again"):
        context.check_archive_ratio(1001, archive_size=100, what="blocks decoded again")


@pytest.mark.parametrize("size", [None, 0], ids=["unknown", "zero"])
def test_an_unknown_or_zero_archive_size_checks_no_ratio(size: int | None) -> None:
    context = _context(ArchiveyConfig(decoder_limits=_RATIO))
    context.check_archive_ratio(1 << 40, archive_size=size, what="blocks")


def test_the_ratio_refusal_carries_the_readers_refusal_stamp() -> None:
    config = ArchiveyConfig(decoder_limits=_RATIO)
    context = _context(config)
    nest = NestDraws(
        NestAccount(lambda: None), root=config, own=config, judges_ratio=False
    )
    context._nest = nest
    with pytest.raises(ResourceLimitError) as caught:
        context.check_archive_ratio(5000, archive_size=1, what="blocks")
    assert is_own_refusal(caught.value, nest.refusal_stamp)


@pytest.mark.parametrize("n", [-1, 2.0, True])
def test_a_ratio_total_must_be_an_int_of_0_or_more(n: object) -> None:
    with pytest.raises(ArchiveyUsageError, match=r"check_archive_ratio\(\) takes"):
        _context().check_archive_ratio(n, archive_size=1, what="x")  # type: ignore[arg-type]


# --- register_spanning_pass -----------------------------------------------------------


def test_a_pass_registered_on_a_hand_built_context_never_runs() -> None:
    _context().register_spanning_pass(_unused)


def test_a_registered_pass_is_run_with_the_readers_open_check() -> None:
    context = _context()
    registered: list[object] = []
    context._spanning_pass = registered.append
    opened: list[str] = []
    context._checkpoint = lambda: opened.append("checked")
    ran: list[str] = []

    def run(check_open: object) -> None:
        assert callable(check_open)
        check_open()
        ran.append("ran")

    context.register_spanning_pass(run)
    assert len(registered) == 1
    registered[0]()  # type: ignore[operator]
    assert (ran, opened) == (["ran"], ["checked"])


def test_register_spanning_pass_says_whether_archivey_will_run_the_pass() -> None:
    assert _context().register_spanning_pass(_unused) is False
    context = _context()
    context._spanning_pass = lambda run: None
    context._checkpoint = lambda: None
    assert context.register_spanning_pass(_unused) is True


@requires("archivey_dmg")
def test_a_dmg_reader_lists_a_checked_image_on_a_hand_built_context() -> None:
    """Its partition checks are made only when archivey runs the pass: a context built
    by hand runs no ``verify_all()``, and ``spanning_check`` refuses there."""
    import io
    from pathlib import Path

    from archivey_dmg.dmg import DmgHandler, DmgReader

    from archivey.formats import ReaderSource

    path = Path(__file__).parent / "fixtures/external/dmg_hdiutil/apfs-UDRO.dmg"
    data = path.read_bytes()

    def view(start: int, length: int | None) -> io.BytesIO:
        end = len(data) if length is None else start + length
        return io.BytesIO(data[start:end])

    context = ReaderContext(
        encoding=None,
        archive_name="t",
        config=ArchiveyConfig(),
        decompress=_unused,
        report=lambda *args, **kwargs: None,
        link_target_unavailable=_unused,
        hold=lambda *args, **kwargs: None,
        charge_metadata=lambda *args, **kwargs: None,
    )
    source = ReaderSource(view, len(data), None, lambda o, n: data[o : o + n])
    reader = DmgHandler().open(source, context)
    assert isinstance(reader, DmgReader)  # the fixture is not encrypted
    assert list(reader.iter_members())


# --- is_callback_error ----------------------------------------------------------------


def test_an_exception_from_the_callers_callback_is_its_stop() -> None:
    exc = RuntimeError("stop")
    assert not is_callback_error(exc)
    mark_source_callback(exc)
    assert is_callback_error(exc)
