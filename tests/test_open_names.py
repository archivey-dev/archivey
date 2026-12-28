"""``ContainerFormat``, ``StreamFormat``, ``OptionalLibrary`` and
``CompressionAlgorithm``: constants for archivey's own names, open to any other
(``openspec/changes/archive/2026-12-26-plugin-platform`` design.md §2)."""

from __future__ import annotations

import copy
import io
import json
import pickle
import re
from collections.abc import Callable
from typing import Any

import pytest

import archivey
from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ContainerFormat,
    FormatPolicy,
    StreamFormat,
    detect_format,
    format_availability,
    open_archive,
    open_stream,
)
from archivey.exceptions import ArchiveyUsageError
from archivey.formats import register_codec, register_format
from archivey.internal.enum_args import normalize_spelling
from archivey.internal.format_adapter import registration_scope
from archivey.internal.open_names import core_names, is_core_name
from archivey.types import CompressionAlgorithm, HashAlgorithm, OptionalLibrary
from tests.test_codec_api import ToyHandler as ToyCodec
from tests.test_format_api_sequential import ToysHandler

_FORMAT_TYPES = (ContainerFormat, StreamFormat)
_TYPES = (*_FORMAT_TYPES, OptionalLibrary, CompressionAlgorithm)
_CONSTANTS = [(cls, name) for cls in _TYPES for name in core_names(cls)]


@pytest.mark.parametrize(
    ("cls", "name"),
    _CONSTANTS,
    ids=lambda v: v.__name__ if isinstance(v, type) else v.value,
)
def test_a_constant_is_the_one_object_of_its_value(cls: type, name: Any) -> None:
    """The code tests constants with ``is``, so every way to one gives that object."""
    text = name.value
    assert type(text) is str
    assert getattr(cls, name.name) is name
    assert cls(text) is name
    assert cls(name) is name
    assert copy.copy(name) is name
    assert copy.deepcopy(name) is name
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        assert pickle.loads(pickle.dumps(name, protocol)) is name
    assert repr(name) == f"{cls.__name__}.{name.name}"


@pytest.mark.parametrize(
    ("cls", "constant"),
    [(cls, constant) for cls in _TYPES for constant in cls._moved],
    ids=lambda v: v.__name__ if isinstance(v, type) else v,
)
def test_a_moved_constant_is_the_one_object_of_its_value_too(
    cls: type, constant: str
) -> None:
    """Callers compare with ``is`` while archivey keeps the constant, and detection
    builds the name from its text. It is a plugin's name all the same."""
    with pytest.warns(DeprecationWarning, match=f"{cls.__name__}.{constant} moved to"):
        name = getattr(cls, constant)
    assert cls(name.value) is name
    assert copy.deepcopy(name) is name
    assert pickle.loads(pickle.dumps(name)) is name
    assert not is_core_name(name)
    if cls is ContainerFormat:
        assert ArchiveFormat(name.value).container is name


@pytest.mark.parametrize(
    "name",
    [
        ContainerFormat.ZIP,
        StreamFormat("Z"),
        ContainerFormat("a.b-c"),
        OptionalLibrary.BACKPORTS_ZSTD,
        OptionalLibrary("PIL"),
    ],
)
def test_a_name_is_its_string(
    name: ContainerFormat | StreamFormat | OptionalLibrary,
) -> None:
    text = name.value
    assert type(text) is str
    assert name == text
    assert hash(name) == hash(text)
    assert f"{name}" == format(name) == str(name) == text
    assert json.dumps({name: name}) == json.dumps({text: text})


def test_any_other_name_is_a_value() -> None:
    ace = ContainerFormat("ace")
    assert ace == "ace" == ContainerFormat("ace")
    assert ace.name == "ACE"
    assert repr(ace) == "ContainerFormat('ace')"
    assert type(pickle.loads(pickle.dumps(ace))) is ContainerFormat
    # As written: a name is not folded, so this is no constant.
    assert ContainerFormat("ZIP") != ContainerFormat.ZIP
    assert not hasattr(ace, "__dict__")


@pytest.mark.parametrize("cls", _TYPES)
@pytest.mark.parametrize("text", ["", " ", "a b", "a/b", "zöo", "zip\n", "\x1b[1m"])
def test_the_constructor_checks_the_spelling(cls: type, text: str) -> None:
    with pytest.raises(ArchiveyUsageError, match="not a well-formed name") as exc_info:
        cls(text)
    assert isinstance(exc_info.value, ValueError)


@pytest.mark.parametrize("value", [None, 3, b"zip", StreamFormat.GZIP])
def test_the_constructor_refuses_another_type(value: object) -> None:
    with pytest.raises(ArchiveyUsageError, match="takes a name as a string") as info:
        ContainerFormat(value)  # type: ignore[arg-type]
    assert isinstance(info.value, TypeError)


def test_containers_and_streams_share_one_namespace() -> None:
    """``FormatPolicy`` holds both in one set, and ``format=`` ignores case, so no two
    of the names may be equal but for case."""
    lowered = [n.lower() for cls in _FORMAT_TYPES for n in core_names(cls)]
    assert len(set(lowered)) == len(lowered)


@pytest.mark.parametrize("cls", _TYPES)
def test_no_two_constants_share_a_spelling(cls: type) -> None:
    seen: dict[str, object] = {}
    for name in core_names(cls):
        for spelling in {normalize_spelling(name.name), normalize_spelling(name.value)}:
            assert seen.setdefault(spelling, name) is name


def test_what_the_enums_did_still_works_and_warns() -> None:
    """One minor release of notice (DR-12a), from the caller's own line."""
    uses: dict[str, tuple[Callable[[], object], object]] = {
        "iterating over": (
            lambda: list(ContainerFormat),
            # The constants that moved to a package too, for the same one release.
            [
                *core_names(ContainerFormat),
                *(
                    ContainerFormat(name)
                    for name in (
                        "iso",
                        "ar",
                        "deb",
                        "cpio",
                        "rpm",
                        "makeself",
                        "squashfs",
                        "xar",
                        "pkg",
                        "cab",
                        "lha",
                        "arj",
                        "dmg",
                    )
                ),
            ],
        ),
        "len(StreamFormat)": (
            lambda: len(StreamFormat),
            # The constants of the eight that moved to a package count too, for the same
            # release.
            len(core_names(StreamFormat)) + 8,
        ),
        "ContainerFormat['SEVEN_Z']": (
            lambda: ContainerFormat["SEVEN_Z"],
            ContainerFormat.SEVEN_Z,
        ),
        "StreamFormat.__members__": (
            lambda: StreamFormat.__members__["GZIP"],
            StreamFormat.GZIP,
        ),
        "iterating over OptionalLibrary": (
            lambda: list(OptionalLibrary),
            list(core_names(OptionalLibrary)),
        ),
        "CompressionAlgorithm['LZMA2']": (
            lambda: CompressionAlgorithm["LZMA2"],
            CompressionAlgorithm.LZMA2,
        ),
    }
    for message, (use, expected) in uses.items():
        with pytest.warns(DeprecationWarning, match=re.escape(message)) as caught:
            assert use() == expected
        # A file an earlier test left open can add its ResourceWarning here.
        ours = [w for w in caught if w.category is DeprecationWarning]
        assert {w.filename for w in ours} == {__file__}
    with pytest.warns(DeprecationWarning), pytest.raises(KeyError):
        ContainerFormat["ACE"]
    assert ContainerFormat  # true without counting the constants


def test_a_method_is_no_string() -> None:
    """``FormatPolicy.exclude`` holds a method and a stream of one name apart."""
    xz = CompressionAlgorithm.XZ
    assert not isinstance(xz, str)
    assert xz != "xz"
    assert xz != StreamFormat.XZ
    assert len({xz, StreamFormat.XZ, CompressionAlgorithm("xz")}) == 2
    assert str(xz) == "CompressionAlgorithm.XZ"  # as the enum's member gave
    oodle = CompressionAlgorithm("oodle")
    assert oodle == CompressionAlgorithm("oodle") != CompressionAlgorithm("lzna")
    assert hash(oodle) == hash(pickle.loads(pickle.dumps(oodle)))
    assert (oodle.name, oodle.value) == ("OODLE", "oodle")
    assert repr(oodle) == "CompressionAlgorithm('oodle')"
    assert not hasattr(oodle, "__dict__")


# --- the pair ----------------------------------------------------------------------


def test_a_pair_takes_plain_strings() -> None:
    assert ArchiveFormat("zip") == ArchiveFormat.ZIP
    # A constant's spelling in any case, as before; another name as it is written.
    assert ArchiveFormat("SEVEN-Z").container is ContainerFormat.SEVEN_Z
    assert ArchiveFormat("tar", "GZIP") == ArchiveFormat.TAR_GZ
    assert ArchiveFormat("Ace", "gz").container == "Ace"
    fmt = ArchiveFormat("ace")
    assert type(fmt.container) is ContainerFormat
    assert fmt.stream is StreamFormat.UNCOMPRESSED
    assert pickle.loads(pickle.dumps(fmt)) == fmt


def test_a_string_of_a_subclass_is_its_text() -> None:
    class Text(str):
        def __str__(self) -> str:
            return "other"

    assert ArchiveFormat(Text("ZIP"), Text("gz")) == ArchiveFormat("zip", "gz")
    assert ArchiveFormat(Text("zip")).container is ContainerFormat.ZIP
    assert ArchiveFormat(Text("ace")).container.value == "ace"
    assert type(ArchiveFormat(Text("ace")).container) is ContainerFormat


@pytest.mark.parametrize(
    "halves",
    [
        (StreamFormat.GZIP,),
        (StreamFormat("ace"),),
        (ContainerFormat.TAR, ContainerFormat.TAR),
        (HashAlgorithm.CRC32,),
        (None,),
    ],
)
def test_a_pair_refuses_a_name_in_the_wrong_place(halves: tuple[object, ...]) -> None:
    with pytest.raises(ArchiveyUsageError) as exc_info:
        ArchiveFormat(*halves)  # type: ignore[arg-type]
    assert isinstance(exc_info.value, TypeError)


def test_every_pair_of_constants_keeps_its_display_name() -> None:
    for container in core_names(ContainerFormat):
        for stream in core_names(StreamFormat):
            fmt = ArchiveFormat(container, stream)
            named = [
                name
                for name, value in vars(ArchiveFormat).items()
                if isinstance(value, ArchiveFormat) and value == fmt
            ]
            if named:
                assert fmt.display_name == named[0]
            elif stream is StreamFormat.UNCOMPRESSED:
                assert fmt.display_name == container.name
            else:
                assert fmt.display_name == f"{container.name}_{stream.name}"
    # Two by value: these come from the constant's name, not the value.
    assert ArchiveFormat("tar", "lz").display_name == "TAR_LZIP"
    assert ArchiveFormat("cpio", "Z").display_name == "CPIO_Z"


def test_a_plugins_display_name_is_capitals_once_registered() -> None:
    fmt = ArchiveFormat("toys", "gz")
    assert fmt.display_name == "toys_GZIP"
    with registration_scope():
        register_format(ToysHandler)
        assert fmt.display_name == "TOYS_GZIP"
        assert ArchiveFormat("toys").display_name == "TOYS"


# --- a call asks whether the name is a format's --------------------------------------


class _Unread(io.BytesIO):
    """A source that must be refused before any of it is read."""

    def read(self, *args: object) -> bytes:  # type: ignore[override]
        raise AssertionError("read before the name was checked")

    readinto = read  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("fmt", "message"),
    [
        (ArchiveFormat("ace"), "ContainerFormat('ace'), which is no container"),
        (ArchiveFormat("tar", "ace"), "StreamFormat('ace'), which is no compression"),
        # The other half's name: the message gives the pair that was meant.
        (ArchiveFormat("gz"), "'gz' is a compression, not a container: use Archive"),
        (ArchiveFormat("tar", "zip"), "'zip' is a container, not a compression"),
        (ArchiveFormat(ContainerFormat("ZIP")), "did you mean ContainerFormat.ZIP?"),
    ],
)
def test_a_call_refuses_a_name_nothing_goes_by(
    fmt: ArchiveFormat, message: str
) -> None:
    for call in (
        lambda: open_archive(_Unread(), format=fmt),
        lambda: open_stream(_Unread(), format=fmt),
        lambda: format_availability(fmt),
    ):
        with pytest.raises(ArchiveyUsageError, match=re.escape(message)) as exc_info:
            call()
        assert isinstance(exc_info.value, ValueError)


def test_a_registered_name_in_another_case_is_suggested() -> None:
    with registration_scope():
        register_format(ToysHandler)
        with pytest.raises(ArchiveyUsageError, match="did you mean .*'toys'") as info:
            open_archive(_Unread(), format=ArchiveFormat("TOYS"))
        assert "ContainerFormat('TOYS')" in str(info.value)


def test_open_stream_refuses_a_stream_name_nothing_goes_by() -> None:
    with pytest.raises(ArchiveyUsageError, match="'ace'"):
        open_stream(_Unread(), format=StreamFormat("ace"))


@pytest.mark.parametrize(
    ("policy", "message"),
    [
        (FormatPolicy(exclude={ContainerFormat("xz")}), "use ArchiveFormat.XZ or Str"),
        (FormatPolicy(exclude={StreamFormat("rar")}), "use ContainerFormat.RAR"),
        (FormatPolicy(only={ContainerFormat("zpi")}), "ContainerFormat('zpi')"),
        (FormatPolicy(exclude={StreamFormat("ace")}), "StreamFormat('ace')"),
        (FormatPolicy(exclude={CompressionAlgorithm("lzma3")}), "Algorithm('lzma3')"),
        (
            FormatPolicy(exclude={CompressionAlgorithm("LZMA")}),
            "did you mean CompressionAlgorithm.LZMA?",
        ),
        (FormatPolicy(exclude_libraries={"pyppm"}), "archivey's own: 'pyppmd', "),
        (FormatPolicy(only_libraries={"pyppm"}), "OptionalLibrary('pyppm')"),
        (FormatPolicy(exclude_libraries={"unrar"}), "OptionalLibrary('unrar')"),
        (FormatPolicy(exclude_libraries={"json"}), "a standard library module"),
        (FormatPolicy(exclude_libraries={"lz4.block"}), "inside OptionalLibrary.LZ4"),
        (FormatPolicy(exclude_libraries={"compression"}), "a standard library module"),
        (FormatPolicy(only_libraries={"compression"}), "a standard library module"),
        (FormatPolicy(only_libraries={"_pytest.config"}), "a module inside '_pytest'"),
        (FormatPolicy(exclude_libraries={"_pytest.config"}), "would turn nothing off"),
        (FormatPolicy(exclude_libraries={"bzip3"}), "mean OptionalLibrary.BZIP3?"),
        (FormatPolicy(only_libraries={"BZIP3"}), "mean OptionalLibrary.BZIP3?"),
        (
            FormatPolicy(exclude_libraries={"backports-zstd"}),
            "mean OptionalLibrary.BACKPORTS_ZSTD?",
        ),
        (FormatPolicy(exclude={ContainerFormat("ZIP")}), "mean ContainerFormat.ZIP?"),
        (FormatPolicy(exclude={ContainerFormat("seven_z")}), "ContainerFormat.SEVEN_Z"),
    ],
)
def test_a_policy_with_such_a_name_is_refused_when_a_call_starts(
    policy: FormatPolicy, message: str
) -> None:
    """Never an exclusion that excludes nothing."""
    config = ArchiveyConfig(formats=policy)
    for call in (
        lambda: open_archive(_Unread(), config=config),
        lambda: open_stream(_Unread(), config=config),
        lambda: detect_format(_Unread(), config=config),
        lambda: format_availability(ArchiveFormat.ZIP, config=config),
        lambda: archivey.core.list_supported_formats(config=config),
    ):
        with pytest.raises(ArchiveyUsageError, match=re.escape(message)):
            call()
    with pytest.raises(ArchiveyUsageError, match=re.escape(message)):
        policy.allows(ArchiveFormat.ZIP)
    with pytest.raises(ArchiveyUsageError, match=re.escape(message)):
        policy.allows_library("lz4")


@pytest.mark.parametrize(
    ("fmt", "message"),
    [
        (ArchiveFormat("ace"), "ContainerFormat('ace')"),
        (ArchiveFormat("tar", "ace"), "StreamFormat('ace')"),
        (ArchiveFormat("ZIPP"), "ContainerFormat('ZIPP')"),
    ],
)
def test_allows_refuses_a_format_nothing_goes_by(
    fmt: ArchiveFormat, message: str
) -> None:
    """As the calls that take ``format=`` do, whatever the policy lists."""
    for policy in (FormatPolicy(), FormatPolicy(only={ContainerFormat.ZIP})):
        with pytest.raises(ArchiveyUsageError, match=re.escape(message)):
            policy.allows(fmt)


@pytest.mark.parametrize(
    "value", ["zip", ContainerFormat.ZIP, OptionalLibrary.LZ4, None], ids=repr
)
def test_allows_takes_an_archive_format_only(value: Any) -> None:
    with pytest.raises(ArchiveyUsageError, match="ArchiveFormat") as caught:
        FormatPolicy().allows(value)
    assert isinstance(caught.value, TypeError)


def test_a_name_read_before_its_plugin_registers_works_after() -> None:
    fmt = ArchiveFormat("toys")
    policy = FormatPolicy(only={fmt.container, StreamFormat("toy"), StreamFormat.GZIP})
    config = ArchiveyConfig(formats=policy)
    with registration_scope():
        register_format(ToysHandler)
        register_codec(ToyCodec)
        assert format_availability(fmt, config=config).format == ToysHandler.format
        assert policy.allows(ToysHandler.format)
        assert not policy.allows(ArchiveFormat.ZIP)


class _NeedsConstantNames(ToyCodec):
    requires = tuple(
        lib.name.lower()
        for lib in core_names(OptionalLibrary)
        if lib.name.lower() != lib.value
    )


def test_a_plugins_package_named_as_a_constant_is_not_the_constants_package() -> None:
    """``BZIP3`` is the package imported as ``bz3``, so the string ``"bzip3"`` is a
    plugin's package of that import name, and not archivey's."""
    assert "bzip3" in _NeedsConstantNames.requires
    with registration_scope():
        register_codec(_NeedsConstantNames)
        for name in _NeedsConstantNames.requires:
            constant = OptionalLibrary.__dict__[name.upper()]
            assert OptionalLibrary(name) in archivey.core.list_known_libraries()
            excluding = FormatPolicy(exclude_libraries={name})
            assert not excluding.allows_library(name)
            assert excluding.allows_library(constant)
            only = FormatPolicy(only_libraries={name})
            assert only.allows_library(name)
            assert not only.allows_library(constant)


class _NeedsLibraries(ToyCodec):
    requires = ("archivey_no_such_library.core",)
    speedups = ("Archivey_No_Such_Speedup", "json")


@pytest.mark.parametrize("param", ["exclude_libraries", "only_libraries"])
def test_a_library_a_registered_plugin_names_is_known(param: str) -> None:
    """By its package too, and installed or not."""

    def config(name: str) -> ArchiveyConfig:
        return ArchiveyConfig(formats=FormatPolicy(**{param: {name}}))  # type: ignore[arg-type]

    names = (
        "archivey_no_such_library",
        "archivey_no_such_library.core",
        "Archivey_No_Such_Speedup",
    )
    for name in names:
        with pytest.raises(ArchiveyUsageError, match=name):
            format_availability("zip", config=config(name))
    with registration_scope():
        register_codec(_NeedsLibraries)
        for name in names:
            format_availability("zip", config=config(name))
        with pytest.raises(ArchiveyUsageError, match="did you mean 'Archivey_No_Such"):
            format_availability("zip", config=config("archivey_no_such_speedup"))


def test_only_an_allow_list_takes_an_installed_package_nothing_declares() -> None:
    """A plugin may import a package only for some archives, and has nowhere to
    declare it, so a policy may allow it. Excluding a package nothing declares would
    turn nothing off (``rarfile`` does not read archivey's RAR), so that is an error."""
    excluding = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"pytest"}))
    with pytest.raises(ArchiveyUsageError, match="would turn nothing off"):
        format_availability("zip", config=excluding)
    config = ArchiveyConfig(formats=FormatPolicy(only_libraries={"pytest"}))
    assert config.formats.allows_library("pytest")
    format_availability("zip", config=config)


def test_a_message_calls_an_open_name_what_it_is() -> None:
    itself = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"archivey"}))
    with pytest.raises(ArchiveyUsageError, match="archivey itself, which cannot"):
        format_availability("zip", config=itself)
    with pytest.raises(ArchiveyUsageError, match=r"got CompressionAlgorithm\.XZ\. "):
        archivey.open_archive("x.zip", format=CompressionAlgorithm.XZ)  # type: ignore[arg-type]


@pytest.mark.parametrize("library", core_names(OptionalLibrary))
@pytest.mark.parametrize(
    "call",
    [
        lambda fmt: open_archive(_Unread(), format=fmt),
        lambda fmt: open_stream(_Unread(), format=fmt),
        format_availability,
    ],
)
def test_a_library_is_no_spelling_of_a_format(
    call: Callable[[Any], object], library: OptionalLibrary
) -> None:
    """``OptionalLibrary.LZ4`` is a string, and ``"lz4"`` spells a format."""
    with pytest.raises(ArchiveyUsageError, match="got OptionalLibrary") as info:
        call(library)
    assert isinstance(info.value, TypeError)


def test_known_libraries_are_archiveys_and_the_registered_plugins() -> None:
    own = list(core_names(OptionalLibrary))
    assert archivey.core.list_known_libraries() == own
    with registration_scope():
        register_codec(_NeedsLibraries)
        assert archivey.core.list_known_libraries() == [
            *own,
            "archivey_no_such_library.core",
            "Archivey_No_Such_Speedup",
        ]


@pytest.mark.parametrize(
    ("fmt", "outer"),
    [
        (ArchiveFormat.TAR_GZ, StreamFormat.GZIP),
        (ArchiveFormat.XZ, StreamFormat.XZ),
        (ArchiveFormat("cpio", "zst"), StreamFormat.ZSTD),
        (ArchiveFormat("toys", "gz"), StreamFormat.GZIP),
        (ArchiveFormat.TAR, None),
        (ArchiveFormat.ZIP, None),
        (ArchiveFormat("zip", "gz"), None),
        (ArchiveFormat.DIRECTORY, None),
    ],
)
def test_outer_stream(fmt: ArchiveFormat, outer: StreamFormat | None) -> None:
    assert fmt.outer_stream is outer


def test_a_streams_name_in_exclude_does_not_reach_a_members_compression() -> None:
    policy = FormatPolicy(exclude={StreamFormat("xz")})
    assert policy == FormatPolicy(exclude={StreamFormat.XZ})
    assert not policy.allows(ArchiveFormat.TAR_XZ)
    from archivey.types import CompressionMethod

    assert not policy._excluded_methods((CompressionMethod(CompressionAlgorithm.XZ),))


@pytest.mark.parametrize("spelling", ["ZIP", "Zip", "tar.GZ", "SEVEN_Z", "raw-stream"])
def test_a_format_argument_still_ignores_case(spelling: str) -> None:
    if spelling == "raw-stream":
        assert ArchiveFormat(spelling, "gz") == ArchiveFormat.GZ
    else:
        assert format_availability(spelling).format in (
            ArchiveFormat.ZIP,
            ArchiveFormat.TAR_GZ,
            ArchiveFormat.SEVEN_Z,
        )
