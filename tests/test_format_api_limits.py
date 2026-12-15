"""The limit calls ``ReaderContext`` gives a reader that decodes or keeps data outside
the walk and the member streams: a declared decoder allocation, a table kept for as
long as the reader is open, bytes decoded to skip, and a listing-time checksum
claim. CAB's reader is the first to use them; ``tests/test_cab.py`` runs them through
real cabinets. ``require_library`` and ``spanning_check`` came with makeself's port;
``tests/test_makeself.py`` runs them through real installers."""

from __future__ import annotations

import pytest

from archivey import (
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyUsageError,
    FormatPolicy,
    MemberType,
    PackageNotInstalledError,
    ResourceLimitError,
)
from archivey.config import DecoderLimits, ListingLimits
from archivey.formats import CodecCall, ReaderContext
from archivey.internal import registry
from archivey.internal.callback_scope import is_own_refusal
from archivey.internal.nesting import NestAccount, NestDraws
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.types import BackendUse, OptionalLibrary, Verification


def _unused(*args: object) -> object:
    raise AssertionError("not used by these calls")


def _context(
    config: ArchiveyConfig | None = None, usage: ResourceUsageRecorder | None = None
) -> ReaderContext:
    return ReaderContext(
        encoding=None,
        archive_name="t",
        config=config or ArchiveyConfig(),
        decompress=_unused,
        report=_unused,
        link_target_unavailable=_unused,
        hold=_unused,
        charge_metadata=_unused,
        usage=usage,
    )


def _nested(context: ReaderContext, config: ArchiveyConfig) -> NestDraws:
    """Give ``context`` a nest budget, as the reader that builds it does."""
    nest = NestDraws(
        NestAccount(lambda: None), root=config, own=config, judges_ratio=False
    )
    context._nest = nest
    return nest


# --- check_decoder_memory -----------------------------------------------------------


def test_a_declared_allocation_within_the_limit_passes_and_is_noted() -> None:
    usage = ResourceUsageRecorder()
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1 << 16))
    context = _context(config, usage)
    context.check_decoder_memory(1 << 16, what="the window")
    assert usage._decoder_memory == 1 << 16
    assert usage._decoder_memory_what == "the window"


def test_a_declared_allocation_past_the_limit_is_refused_and_noted() -> None:
    usage = ResourceUsageRecorder()
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=1 << 16))
    context = _context(config, usage)
    with pytest.raises(ResourceLimitError, match="folder 0's LZX window"):
        context.check_decoder_memory(1 << 17, what="folder 0's LZX window")
    # Noted at its full size, refused or not.
    assert usage._decoder_memory == 1 << 17


def test_no_decoder_memory_limit_passes_any_declaration() -> None:
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=None))
    _context(config).check_decoder_memory(1 << 40, what="the window")


def test_a_counted_allocation_says_what_it_is_counted_from() -> None:
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_decoder_memory=10))
    with pytest.raises(ResourceLimitError, match="counted from twice the size"):
        _context(config).check_decoder_memory(
            12, what="a decode", counted_from="twice the size"
        )


@pytest.mark.parametrize("declared", [-1, 1.5, True])
def test_a_declared_allocation_must_be_a_count(declared: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="check_decoder_memory"):
        _context().check_decoder_memory(declared, what="x")  # type: ignore[arg-type]
    with pytest.raises(ArchiveyUsageError, match="check_decoder_memory"):
        CodecCall().check_decoder_memory(declared, what="x")  # type: ignore[arg-type]


def test_a_codec_call_checks_its_limits_and_notes_the_reader_usage() -> None:
    """A codec's check uses the call's limits and notes in the reader's usage, which
    archivey hands the call."""
    from archivey.internal.kernels import CallSpeedups

    usage = ResourceUsageRecorder()
    call = CodecCall(
        limits=DecoderLimits(max_decoder_memory=1 << 16),
        _speedups=CallSpeedups(frozenset(), isolated=False, usage=usage),
    )
    call.check_decoder_memory(1 << 16, what="the block")
    assert (usage._decoder_memory, usage._decoder_memory_what) == (1 << 16, "the block")
    with pytest.raises(ResourceLimitError, match="the block"):
        call.check_decoder_memory(1 << 17, what="the block")
    assert usage._decoder_memory == 1 << 17
    # A call built by hand, as a codec's own tests build one, notes nowhere.
    CodecCall().check_decoder_memory(1 << 20, what="the block")


# --- metadata_limit_error -----------------------------------------------------------


def test_the_kept_metadata_error_names_the_limit_and_the_detail() -> None:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=100))
    error = _context(config).metadata_limit_error("the tables weigh 120 bytes")
    assert isinstance(error, ResourceLimitError)
    assert str(error) == (
        "Listing limit reached: max_metadata_bytes=100 (the tables weigh 120 bytes)"
    )


def test_the_kept_metadata_error_carries_the_readers_refusal_stamp() -> None:
    # A salvage walk or a nested open tells its own reader's refusals from others'
    # by this stamp; an unstamped error would read as someone else's.
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=100))
    context = _context(config)
    nest = _nested(context, config)
    error = context.metadata_limit_error("detail")
    assert is_own_refusal(error, nest.refusal_stamp)
    assert not is_own_refusal(error, object())


def test_the_kept_metadata_error_needs_a_limit() -> None:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=None))
    with pytest.raises(ArchiveyUsageError, match="max_metadata_bytes"):
        _context(config).metadata_limit_error("detail")


# --- skip_decoded -------------------------------------------------------------------


class _Decoder:
    """Hands out ``total`` zero bytes, at most ``step`` a call, noting each ask."""

    def __init__(self, total: int, step: int) -> None:
        self.left = total
        self.step = step
        self.asks: list[int] = []

    def read(self, n: int) -> bytes:
        self.asks.append(n)
        got = min(n, self.step, self.left)
        self.left -= got
        return bytes(got)


def test_skipping_without_a_nest_reads_every_byte() -> None:
    decoder = _Decoder(100, 30)
    assert _context().skip_decoded(decoder.read, 70) == 70
    assert decoder.asks == [70, 40, 10]


def test_skipping_stops_where_the_data_ends() -> None:
    decoder = _Decoder(50, 30)
    assert _context().skip_decoded(decoder.read, 70) == 50


def test_skipped_bytes_are_drawn_from_the_nest() -> None:
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_nest_decoded_bytes=1000))
    context = _context(config)
    nest = _nested(context, config)
    assert context.skip_decoded(_Decoder(100, 30).read, 70) == 70
    assert nest.account._decoded_bytes == 70


def test_a_skip_past_the_nest_cap_asks_one_byte_past_it_then_raises() -> None:
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_nest_decoded_bytes=50))
    context = _context(config)
    nest = _nested(context, config)
    decoder = _Decoder(1000, 1000)
    with pytest.raises(ResourceLimitError, match="max_nest_decoded_bytes=50"):
        context.skip_decoded(decoder.read, 200)
    assert decoder.asks == [51]
    assert nest.account._decoded_bytes == 51


# --- mark_checked -------------------------------------------------------------------


def test_a_marked_member_is_verifiable_to_its_checksum() -> None:
    marked = ArchiveMember(type=MemberType.FILE, name="a", size=3)
    plain = ArchiveMember(type=MemberType.FILE, name="b", size=3)
    _context().mark_checked(marked)
    assert marked.verifiable is Verification.CHECKSUM
    assert plain.verifiable is Verification.LENGTH


# --- argument checks ----------------------------------------------------------------


@pytest.mark.parametrize("declared", [-1, True, 1.5])
def test_a_declared_allocation_must_be_an_int_of_0_or_more(declared: object) -> None:
    usage = ResourceUsageRecorder()
    with pytest.raises(ArchiveyUsageError, match="check_decoder_memory"):
        _context(usage=usage).check_decoder_memory(declared, what="x")  # type: ignore[arg-type]
    assert usage._decoder_memory == 0


@pytest.mark.parametrize("n", [-1, True, 1.5])
def test_a_skip_count_must_be_an_int_of_0_or_more(n: object) -> None:
    decoder = _Decoder(100, 30)
    with pytest.raises(ArchiveyUsageError, match="skip_decoded"):
        _context().skip_decoded(decoder.read, n)  # type: ignore[arg-type]
    assert decoder.asks == []


# --- require_library ----------------------------------------------------------------


def test_an_installed_library_passes_and_is_recorded() -> None:
    usage = ResourceUsageRecorder()
    _context(usage=usage).require_library("json", purpose="the index")
    assert usage.backends() == (BackendUse("library", "json", "the index"),)


def test_a_sub_module_is_recorded_as_its_package() -> None:
    usage = ResourceUsageRecorder()
    _context(usage=usage).require_library("json.decoder", purpose="the index")
    assert usage.backends() == (BackendUse("library", "json", "the index"),)


def test_a_missing_library_is_refused_with_the_install_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "_optional", lambda name: None)
    usage = ResourceUsageRecorder()
    with pytest.raises(PackageNotInstalledError) as raised:
        _context(usage=usage).require_library(
            OptionalLibrary.CRYPTOGRAPHY, purpose="AES decryption"
        )
    assert str(raised.value).startswith(
        "The 'cryptography' package is required for AES decryption "
        "(pip install archivey[recommended])."
    )
    (missing,) = raised.value.missing
    assert missing.name == "cryptography"
    assert raised.value.archive_name == "t"
    assert usage.backends() == ()


def test_a_sub_module_of_a_known_library_gets_its_packages_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "_optional", lambda name: None)
    with pytest.raises(PackageNotInstalledError) as raised:
        _context().require_library(
            "cryptography.hazmat.primitives.ciphers", purpose="AES decryption"
        )
    (missing,) = raised.value.missing
    assert missing.name == OptionalLibrary.CRYPTOGRAPHY
    assert "pip install archivey[recommended]" in str(raised.value)


def test_a_library_outside_archiveys_list_gets_a_plain_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "_optional", lambda name: None)
    with pytest.raises(PackageNotInstalledError, match=r"\(install somelib\)"):
        _context().require_library("somelib", purpose="its blocks")


def test_a_library_the_policy_turns_off_is_refused_without_an_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_import(name: str) -> None:
        raise AssertionError(f"imported {name}")

    monkeypatch.setattr(registry, "_optional", no_import)
    config = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"cryptography"}))
    with pytest.raises(PackageNotInstalledError, match="turns it off") as raised:
        _context(config).require_library("cryptography", purpose="AES decryption")
    (missing,) = raised.value.missing
    assert missing.reason


@pytest.mark.parametrize("name", ["", "a b", ".x", 3])
def test_a_library_name_must_be_an_import_name(name: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="require_library"):
        _context().require_library(name, purpose="x")  # type: ignore[arg-type]


# --- spanning_check -----------------------------------------------------------------


def test_a_spanning_check_needs_a_reader_archivey_opened() -> None:
    with pytest.raises(ArchiveyUsageError, match="spanning_check"):
        _context().spanning_check(("payload", 0))
