"""``FormatPolicy``: which formats one open may use (``ArchiveyConfig.formats``).

Every format is detected as always and refused after detection, except that a provider
``providers=`` bars is left out of detection. The plugin formats here are TOYA
variants from ``tests/test_format_api.py``.
"""

from __future__ import annotations

import copy
import dataclasses
import gzip
import io
import pickle
import re
import tarfile
import warnings
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveMember,
    ArchiveyConfig,
    ArchiveyUsageError,
    ContainerFormat,
    DiagnosticCode,
    FormatDetectionError,
    FormatPolicy,
    MemberType,
    PackageNotInstalledError,
    StreamFormat,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
    open_stream,
)
from archivey.config import DEFAULT_ARCHIVEY_CONFIG
from archivey.detection import DetectionConfidence
from archivey.detection_cost import TierSkipReason
from archivey.exceptions import StreamNotSeekableError
from archivey.formats import (
    FormatHandler,
    IndexedFormatHandler,
    IndexedReader,
    Magic,
    MemberData,
    MemberRecord,
    ReaderContext,
    ReaderSource,
    SequentialFormatHandler,
    SequentialReader,
    register_codec,
    register_format,
)
from archivey.internal.detection import probe_config
from archivey.internal.format_adapter import registration_scope
from archivey.internal.format_table import replaceable_containers
from archivey.internal.open_names import core_names
from archivey.types import OptionalLibrary
from tests import moved_formats
from tests.conftest import requires
from tests.iso_util import raw_image as _raw_sector_image
from tests.pkg_samples import PRODUCT as _PKG
from tests.test_codec_api import TAR_TOY, TOY, ToyHandler, toy_compress
from tests.test_format_api import _ENTRIES, _MAGIC, _plugin_with, build_toya
from tests.test_format_api_sequential import (
    _ENTRIES as _TOYS_ENTRIES,
    _MAGIC as _TOYS_MAGIC,
    ToysHandler,
    ToysReader,
    build_toys,
)
from tests.test_sfx import _pe_stub

C = ContainerFormat
S = StreamFormat


@pytest.fixture
def clean_registry() -> Iterator[None]:
    with registration_scope():
        yield


def _config(**kwargs: object) -> ArchiveyConfig:
    return ArchiveyConfig(formats=FormatPolicy(**kwargs))  # type: ignore[arg-type]


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", b"alpha")
    return buf.getvalue()


def _tar_bytes() -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 5
        tf.addfile(info, io.BytesIO(b"alpha"))
    return raw.getvalue()


def _tar_gz_bytes() -> bytes:
    return gzip.compress(_tar_bytes())


# --- construction ---------------------------------------------------------------


def test_the_default_policy_allows_every_format() -> None:
    policy = FormatPolicy()
    for fmt in (ArchiveFormat.ZIP, ArchiveFormat.TAR_GZ, ArchiveFormat.DIRECTORY):
        assert policy.allows(fmt)
    assert ArchiveyConfig().formats == policy


def test_arguments_are_stored_as_frozensets() -> None:
    policy = FormatPolicy(only=[C.ZIP, S.GZIP], exclude=(C.RAR,))
    assert policy.only == frozenset({C.ZIP, S.GZIP})
    assert policy.exclude == frozenset({C.RAR})


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"only": {C.UNKNOWN}}, "names no format"),
        ({"exclude": {S.UNCOMPRESSED}}, "UNCOMPRESSED in exclude"),
        ({"only": {C.ZIP}, "exclude": {C.ZIP}}, "both only= and exclude="),
        ({"only": {ArchiveFormat.TAR_GZ}}, "ContainerFormat.TAR"),
        ({"only": {"zip"}}, "got 'zip'"),
        ({"only": "zip"}, "collection"),
        ({"exclude": None}, "collection"),
        ({"plugins": "no"}, "plugins="),
        ({"providers": "archivey"}, "a set of distribution names"),
        ({"providers": {"archivey", 3}}, "distribution name as a string"),
        ({"providers": {"archivey", "a b"}}, "not a distribution name"),
        ({"providers": {"acme-disk"}}, "without 'archivey'"),
        ({"providers": ()}, "without 'archivey'"),
    ],
)
def test_construction_refusals(kwargs: dict[str, object], match: str) -> None:
    with pytest.raises(ArchiveyUsageError, match=match):
        FormatPolicy(**kwargs)  # type: ignore[arg-type]


def test_a_listed_plugin_container_without_its_provider_is_refused(
    clean_registry: None,
) -> None:
    plugin = _plugin_with("listed")
    with pytest.raises(ArchiveyUsageError, match="providers="):
        FormatPolicy(only={plugin.format.container}, providers={"archivey"})


def test_archivey_config_refuses_a_policy_of_the_wrong_type() -> None:
    with pytest.raises(ArchiveyUsageError, match="formats"):
        ArchiveyConfig(formats={C.ZIP})  # type: ignore[arg-type]


# --- allows(): the design.md §3 table ---------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "opens", "refuses"),
    [
        (
            {"only": {C.ZIP, C.TAR}},
            [ArchiveFormat.ZIP, ArchiveFormat.TAR],
            [
                ArchiveFormat.TAR_GZ,
                ArchiveFormat.GZ,
                ArchiveFormat.SEVEN_Z,
                ArchiveFormat.DIRECTORY,
            ],
        ),
        (
            {"only": {C.TAR, *core_names(StreamFormat)}},
            [ArchiveFormat.TAR, ArchiveFormat.TAR_GZ, ArchiveFormat.TAR_ZST],
            [ArchiveFormat.GZ, ArchiveFormat.ZIP],
        ),
        (
            {"only": {C.RAW_STREAM, S.GZIP}},
            [ArchiveFormat.GZ],
            [ArchiveFormat.TAR_GZ, ArchiveFormat.XZ],
        ),
        (
            {"exclude": {S("br")}},
            [ArchiveFormat.ZIP, ArchiveFormat.GZ, ArchiveFormat.TAR],
            [moved_formats.BROTLI, ArchiveFormat(C.TAR, S("br"))],
        ),
        (
            {"exclude": {C.RAR}, "providers": {"archivey"}},
            [ArchiveFormat.ZIP, ArchiveFormat.TAR],
            [ArchiveFormat.RAR, ArchiveFormat("iso")],
        ),
    ],
)
def test_allows_takes_both_halves_of_the_format(
    kwargs: dict[str, object],
    opens: list[ArchiveFormat],
    refuses: list[ArchiveFormat],
) -> None:
    policy = FormatPolicy(**kwargs)  # type: ignore[arg-type]
    assert [f for f in opens if not policy.allows(f)] == []
    assert [f for f in refuses if policy.allows(f)] == []


def test_plugin_formats_follow_providers_and_only(clean_registry: None) -> None:
    listed = _plugin_with("listed").format
    other = _plugin_with("other").format
    assert FormatPolicy().allows(listed)
    assert not FormatPolicy(providers={"archivey"}).allows(listed)
    only = FormatPolicy(only={C.ZIP, listed.container})
    assert only.allows(listed)
    assert only.allows(ArchiveFormat.ZIP)
    assert not only.allows(other)
    assert not only.allows(ArchiveFormat.TAR)
    assert not FormatPolicy(exclude={listed.container}).allows(listed)


# --- refusals at open ---------------------------------------------------------------


def test_a_compression_missing_from_only_is_refused_by_name(tmp_path: Path) -> None:
    path = tmp_path / "a.tar.gz"
    path.write_bytes(_tar_gz_bytes())
    config = _config(only={C.TAR})
    with pytest.raises(UnsupportedFeatureError) as exc_info:
        open_archive(path, config=config)
    assert exc_info.value.source_format == ArchiveFormat.TAR_GZ
    assert "StreamFormat.GZIP" in str(exc_info.value)
    assert "a.tar.gz" in str(exc_info.value)
    # Detection still reports the true built-in format.
    assert detect_format(path, config=config).format == ArchiveFormat.TAR_GZ
    with open_archive(path, config=_config(only={C.TAR, S.GZIP})) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"only": {C.ZIP}},
            "only= does not list ContainerFormat.TAR or StreamFormat.GZIP; add them",
        ),
        (
            {"exclude": {C.TAR}, "only": {S.GZIP}},
            "exclude= lists ContainerFormat.TAR.",
        ),
        (
            {"exclude": {C.TAR, S.GZIP}},
            "exclude= lists ContainerFormat.TAR, and exclude= lists StreamFormat.GZIP.",
        ),
        (
            {"exclude": {S.GZIP}, "only": {C.ZIP}},
            (
                "exclude= lists StreamFormat.GZIP, and only= does not list "
                "ContainerFormat.TAR; add it"
            ),
        ),
    ],
)
def test_one_refusal_names_every_entry_to_change(
    kwargs: dict[str, object], expected: str
) -> None:
    refusal = FormatPolicy(**kwargs)._refusal(ArchiveFormat.TAR_GZ)  # type: ignore[arg-type]
    assert refusal is not None
    assert expected in refusal


@requires("archivey_package_formats")
def test_a_refinement_the_policy_leaves_out_is_refused_by_name() -> None:
    """A ``.pkg`` is a XAR with a package inside. A policy that allows XAR only refuses
    it as the package it is, and does not read it as its base format."""
    config = _config(only={C("xar")})
    data = _PKG
    assert detect_format(io.BytesIO(data), config=config).format == ArchiveFormat("pkg")
    with pytest.raises(
        UnsupportedFeatureError, match=re.escape("ContainerFormat('pkg')")
    ):
        open_archive(io.BytesIO(data), config=config)


def test_format_does_not_bypass_the_policy(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_bytes())
    with pytest.raises(UnsupportedFeatureError, match="exclude= lists"):
        open_archive(path, format=ArchiveFormat.ZIP, config=_config(exclude={C.ZIP}))


def test_a_directory_is_refused_when_only_omits_it(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"a")
    with pytest.raises(UnsupportedFeatureError, match="ContainerFormat.DIRECTORY"):
        open_archive(tmp_path, config=_config(only={C.ZIP}))


def test_the_policy_refusal_comes_before_the_pipe_refusal() -> None:
    class Pipe(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def readinto(self, b: bytearray) -> int:  # type: ignore[override]
            return self._buf.readinto(b)

    # 7z cannot be read from a pipe; the caller who turned it off is told that instead.
    seven_z = b"7z\xbc\xaf\x27\x1c" + bytes(26)
    with pytest.raises(UnsupportedFeatureError, match="ContainerFormat.SEVEN_Z"):
        open_archive(
            io.BufferedReader(Pipe(seven_z)), config=_config(exclude={C.SEVEN_Z})
        )


def test_open_stream_follows_the_policy(tmp_path: Path) -> None:
    path = tmp_path / "a.gz"
    path.write_bytes(gzip.compress(b"alpha"))
    with pytest.raises(UnsupportedFeatureError, match="StreamFormat.GZIP") as exc_info:
        open_stream(path, config=_config(exclude={S.GZIP}))
    assert exc_info.value.archive_name == str(path)
    with pytest.raises(UnsupportedFeatureError, match="ContainerFormat.RAW_STREAM"):
        open_stream(path, format=S.GZIP, config=_config(only={C.TAR, S.GZIP}))
    tar_gz = tmp_path / "a.tar.gz"
    tar_gz.write_bytes(_tar_gz_bytes())
    with open_stream(tar_gz, config=_config(only={C.TAR, S.GZIP})) as stream:
        assert stream.read(5) == b"a.txt"


# --- providers -------------------------------------------------------------------


def test_provider_names_compare_as_distribution_names() -> None:
    policy = FormatPolicy(providers=["Archivey", "Acme_Disk", "acme.disk"])
    assert policy.providers == frozenset({"archivey", "acme-disk"})
    assert FormatPolicy().providers is None


def test_a_policy_allows_the_providers_it_lists(clean_registry: None) -> None:
    dmg = _plugin_with("disk", provider="Acme_Disk").format
    other = _plugin_with("other", provider="other-dist").format
    unnamed = _plugin_with("unnamed").format
    policy = FormatPolicy(providers={"archivey", "acme-disk"})
    assert policy.allows(dmg)
    assert policy.allows(ArchiveFormat.ZIP)
    assert not policy.allows(other)
    assert not policy.allows(unnamed)
    assert "does not list 'other-dist'" in str(policy._refusal(other))
    assert "registered with no provider=" in str(policy._refusal(unnamed))
    # The provider is allowed; the format still has to be.
    assert not FormatPolicy(only={C.ZIP}, providers={"archivey", "acme-disk"}).allows(
        dmg
    )


def test_format_info_names_the_provider(clean_registry: None) -> None:
    register_codec(ToyHandler, provider="toy-dist")
    _plugin_with("disk", magic=(Magic(0, _MAGIC),), provider="Acme_Disk")
    assert detect_format(io.BytesIO(_zip_bytes())).provider == "archivey"
    disk = detect_format(io.BytesIO(build_toya(_ENTRIES)))
    assert disk.provider == "acme-disk"
    # A built-in container in a plugin's compression needs the plugin's code.
    tar_toy = detect_format(io.BytesIO(toy_compress(_tar_bytes())))
    assert tar_toy.format == TAR_TOY
    assert tar_toy.provider == "toy-dist"


def test_registration_forgets_the_provider_with_the_format() -> None:
    with registration_scope():
        assert _plugin_with("scoped", provider="first").format
    with registration_scope():
        fmt = _plugin_with("scoped").format
        assert not FormatPolicy(providers={"archivey", "first"}).allows(fmt)


@pytest.mark.parametrize(
    ("provider", "match"),
    [
        ("archivey", "archivey's own name"),
        ("Archivey", "archivey's own name"),
        ("", "not a distribution name"),
        ("two words", "not a distribution name"),
        (3, "distribution name as a string"),
    ],
)
def test_registration_refuses_a_bad_provider(
    clean_registry: None, provider: object, match: str
) -> None:
    before = core_names(ContainerFormat)
    with pytest.raises(ArchiveyUsageError, match=match):
        _plugin_with("refused", provider=provider)  # type: ignore[arg-type]
    with pytest.raises(ArchiveyUsageError, match=match):
        register_codec(ToyHandler, provider=provider)  # type: ignore[arg-type]
    assert core_names(ContainerFormat) == before
    # Nothing was registered: the same names are still free.
    _plugin_with("refused")
    register_codec(ToyHandler)


def test_extending_common_keeps_its_other_settings(clean_registry: None) -> None:
    """The recipe the docs give: a rebuilt ``FormatPolicy(only=...)`` would drop
    ``providers`` and ``exclude`` without a word, so it uses ``replace``."""
    calls: list[bytes] = []
    _probe_only_sequential(calls)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        policy = dataclasses.replace(
            FormatPolicy.COMMON, only=FormatPolicy.COMMON.only | {S.LZIP}
        )
    assert policy.providers == {"archivey"}
    assert policy.exclude == FormatPolicy.COMMON.exclude
    assert policy.allows(ArchiveFormat(C.TAR, S.LZIP))
    data = build_toys(_TOYS_ENTRIES)
    for formats in (FormatPolicy.COMMON, policy):
        config = ArchiveyConfig(always_probe_content=True, formats=formats)
        with pytest.raises(FormatDetectionError):
            detect_format(io.BytesIO(data), config=config)
    assert not calls
    detect_format(io.BytesIO(data), config=ArchiveyConfig(always_probe_content=True))
    assert calls


def test_extending_common_with_a_packages_format_names_the_package() -> None:
    common = FormatPolicy.COMMON
    policy = dataclasses.replace(
        common,
        only=common.only | {S("lz4")},
        providers=common.providers | {"archivey-compressors"},
    )
    assert policy.allows(moved_formats.TAR_LZ4)
    assert not policy.allows(moved_formats.BROTLI)
    with pytest.raises(ArchiveyUsageError, match="providers="):
        dataclasses.replace(common, only=common.only | {S("lz4")})


def test_plugins_is_a_deprecated_spelling_of_providers() -> None:
    with pytest.warns(DeprecationWarning, match="providers=") as caught:
        off = FormatPolicy(plugins=False)
    assert caught[0].filename == __file__
    assert off == FormatPolicy(providers={"archivey"})
    with pytest.warns(DeprecationWarning, match="providers="):
        assert FormatPolicy(plugins=True) == FormatPolicy()
    with pytest.warns(DeprecationWarning, match=r"FormatPolicy\.providers"):
        assert not off.plugins
    with pytest.warns(DeprecationWarning, match=r"FormatPolicy\.providers"):
        assert FormatPolicy().plugins


@pytest.mark.parametrize("plugins", [True, False])
def test_plugins_may_not_contradict_providers(plugins: bool) -> None:
    providers = {"archivey"} if plugins else {"archivey", "acme-disk"}
    with (
        pytest.warns(DeprecationWarning),
        pytest.raises(ArchiveyUsageError, match="a different providers="),
    ):
        FormatPolicy(plugins=plugins, providers=providers)


@pytest.mark.parametrize(
    ("held", "plugins", "expected"),
    [
        ({"archivey"}, True, None),
        ({"archivey"}, False, {"archivey"}),
        (None, False, {"archivey"}),
        (None, True, None),
        ({"archivey", "acme-disk"}, False, {"archivey"}),
        ({"archivey", "acme-disk"}, True, {"archivey", "acme-disk"}),
    ],
)
@pytest.mark.parametrize(
    "clone", [lambda p: p, copy.deepcopy, lambda p: pickle.loads(pickle.dumps(p))]
)
def test_replace_takes_the_deprecated_plugins(
    held: set[str] | None,
    plugins: bool,
    expected: set[str] | None,
    clone: Callable[[FormatPolicy], FormatPolicy],
) -> None:
    """``dataclasses.replace`` passes the policy's own ``providers`` on beside it."""
    policy = clone(FormatPolicy(providers=held))
    with pytest.warns(DeprecationWarning, match="providers="):
        assert dataclasses.replace(policy, plugins=plugins).providers == expected


def test_replacing_another_field_keeps_providers() -> None:
    policy = FormatPolicy(providers={"archivey", "acme-disk"})
    changed = dataclasses.replace(policy, exclude={ContainerFormat.RAR})
    assert changed.providers == policy.providers
    assert repr(FormatPolicy(providers={"archivey"}).providers) == (
        "frozenset({'archivey'})"
    )


def test_an_off_plugin_runs_no_probe_even_when_every_probe_is_asked_for(
    clean_registry: None,
) -> None:
    calls: list[bytes] = []

    def probe(prefix: bytes) -> DetectionConfidence:
        calls.append(prefix)
        return (
            DetectionConfidence.PROBABLE
            if prefix.startswith(_MAGIC)
            else DetectionConfidence.REJECTED
        )

    plugin = _plugin_with("probed", probe=probe)
    data = build_toya(_ENTRIES)
    config = ArchiveyConfig(
        always_probe_content=True, formats=FormatPolicy(providers={"archivey"})
    )
    with pytest.raises(FormatDetectionError) as exc_info:
        detect_format(io.BytesIO(data), config=config)
    assert not calls
    assert "ArchiveyConfig.formats" in str(exc_info.value)
    assert plugin.format.display_name in str(exc_info.value)
    # The same call with the plugin on runs it and finds the format.
    on = ArchiveyConfig(always_probe_content=True)
    assert detect_format(io.BytesIO(data), config=on).format == plugin.format
    assert calls


def test_a_barred_provider_does_not_shadow_an_allowed_one(
    clean_registry: None,
) -> None:
    # Both claim the same magic; the first registered would win if it were a candidate.
    first = _plugin_with("first", magic=(Magic(0, _MAGIC),), provider="one")
    second = _plugin_with("second", magic=(Magic(0, _MAGIC),), provider="two")
    data = build_toya(_ENTRIES)
    assert detect_format(io.BytesIO(data)).format == first.format
    config = _config(providers={"archivey", "two"})
    info = detect_format(io.BytesIO(data), config=config)
    assert info.format == second.format
    skipped = {(s.tier, s.reason) for s in info.unavailable_tiers}
    assert ("near_magic", TierSkipReason.NOT_ENABLED_BY_POLICY) in skipped
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert reader.format == second.format


@pytest.mark.parametrize("setting", ["only", "exclude"])
def test_a_plugin_format_the_policy_refuses_is_still_detected(
    clean_registry: None, setting: str
) -> None:
    """``only`` and ``exclude`` judge the answer, for a plugin's format as for a
    built-in one: the file is not read as the next plugin's format instead."""
    first = _plugin_with("first", magic=(Magic(0, _MAGIC),))
    second = _plugin_with("second", magic=(Magic(0, _MAGIC),))
    listed = second if setting == "only" else first
    config = _config(**{setting: {listed.format.container}})
    data = build_toya(_ENTRIES)
    info = detect_format(io.BytesIO(data), config=config)
    assert info.format == first.format
    assert TierSkipReason.NOT_ENABLED_BY_POLICY not in {
        s.reason for s in info.unavailable_tiers
    }
    with pytest.raises(UnsupportedFeatureError, match=f"{setting}="):
        open_archive(io.BytesIO(data), config=config)


def _probe_only_sequential(
    calls: list[bytes], requires: tuple[str, ...] = ()
) -> ArchiveFormat:
    """A sequential TOYS variant with no magic, found by a probe that records its
    calls."""
    fmt = ArchiveFormat(ContainerFormat("toys-probed"), S.UNCOMPRESSED)

    def probe(prefix: bytes) -> DetectionConfidence:
        calls.append(prefix)
        return (
            DetectionConfidence.PROBABLE
            if prefix.startswith(_TOYS_MAGIC)
            else DetectionConfidence.REJECTED
        )

    class Probed(SequentialFormatHandler):
        format = fmt
        extensions = (".ptoys",)

        def open_sequential(self, context: ReaderContext) -> ToysReader:
            return ToysReader(context)

    Probed.probe = staticmethod(probe)  # type: ignore[assignment]
    Probed.requires = requires
    register_format(Probed)
    return fmt


def test_an_off_plugin_is_not_found_inside_a_compression_stream(
    clean_registry: None,
) -> None:
    """The decoded start of a ``.gz`` is matched against the providers the policy
    allows, as an uncompressed source is. ``only`` leaves the format in, and the open
    refuses it."""
    register_format(ToysHandler)
    data = gzip.compress(build_toys(_TOYS_ENTRIES))
    toys_gz = ArchiveFormat(ContainerFormat("toys"), S.GZIP)
    assert detect_format(io.BytesIO(data)).format == toys_gz
    config = _config(only={C.TAR, S.GZIP})
    assert detect_format(io.BytesIO(data), config=config).format == toys_gz
    with pytest.raises(UnsupportedFeatureError, match="only= does not list"):
        open_archive(io.BytesIO(data), config=config)
    config = _config(providers=moved_formats.OUR_PROVIDERS)
    info = detect_format(io.BytesIO(data), config=config)
    assert info.format == ArchiveFormat.GZ
    skipped = {(s.tier, s.reason) for s in info.unavailable_tiers}
    assert ("inner_tar", TierSkipReason.NOT_ENABLED_BY_POLICY) in skipped
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert reader.format == ArchiveFormat.GZ
    # A tarball inside the gzip is still found: TAR is built in.
    assert detect_format(io.BytesIO(_tar_gz_bytes()), config=config).format == (
        ArchiveFormat.TAR_GZ
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"providers": {"archivey"}},
        {"exclude_libraries": "lib"},
    ],
    ids=["off", "excluded-package"],
)
def test_an_off_plugin_runs_no_probe_inside_a_compression_stream(
    clean_registry: None, kwargs: dict[str, object]
) -> None:
    calls: list[bytes] = []
    library = OptionalLibrary.PYPPMD
    # Only the excluded-package case needs a requirement; the other runs on every
    # config.
    excluding = kwargs.get("exclude_libraries") == "lib"
    fmt = _probe_only_sequential(calls, requires=(library.value,) if excluding else ())
    if excluding:
        kwargs = {"exclude_libraries": {library}}
    data = gzip.compress(build_toys(_TOYS_ENTRIES))
    probing = ArchiveyConfig(always_probe_content=True)
    if detect_format(io.BytesIO(data), config=probing).format.container is C.RAW_STREAM:
        pytest.skip(f"{library.value}, which the plugin requires, is not installed")
    assert calls
    calls.clear()
    config = ArchiveyConfig(
        always_probe_content=True,
        formats=FormatPolicy(**kwargs),  # type: ignore[arg-type]
    )
    assert detect_format(io.BytesIO(data), config=config).format == ArchiveFormat.GZ
    assert not calls
    assert fmt.container == ContainerFormat("toys-probed")


def test_a_plugin_codec_allowed_only_under_a_container_is_still_detected(
    clean_registry: None,
) -> None:
    """A codec's magic is also how a tarball inside it is found, so a policy that
    allows ``(TAR, codec)`` but not the bare stream keeps the magic, as it keeps
    gzip's under ``only={TAR, GZIP}``. The bare stream is refused at open."""
    register_codec(ToyHandler)
    data = toy_compress(_tar_bytes())
    config = _config(only={C.TAR, StreamFormat("toy")})
    assert detect_format(io.BytesIO(data), config=config).format == TAR_TOY
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert reader.format == TAR_TOY
        assert reader.read("a.txt") == b"alpha"
    raw = toy_compress(b"not a tarball" * 50)
    assert detect_format(io.BytesIO(raw), config=config).format == TOY
    with pytest.raises(UnsupportedFeatureError, match="only= does not list"):
        open_archive(io.BytesIO(raw), config=config)
    # With plugins off, the codec is still out of detection altogether.
    with pytest.raises(FormatDetectionError, match="ArchiveyConfig.formats"):
        detect_format(
            io.BytesIO(data), config=_config(providers=moved_formats.OUR_PROVIDERS)
        )


def test_the_policy_error_names_each_off_plugin_once(clean_registry: None) -> None:
    register_format(ToysHandler)
    _probe_only_sequential([])
    register_codec(ToyHandler)
    data = b"hello world, nothing archive-like here\n" * 20
    with pytest.raises(FormatDetectionError) as exc_info:
        detect_format(
            io.BytesIO(data), config=_config(providers=moved_formats.OUR_PROVIDERS)
        )
    message = str(exc_info.value)
    assert (
        "providers of the plugin formats TOY, TOYS, TOYS-PROBED (providers=)" in message
    )
    assert "GZIP" not in message


def test_the_policy_error_leaves_out_a_plugin_whose_provider_is_listed(
    clean_registry: None,
) -> None:
    # ``.toys.toy`` needs both plugins; only the codec's provider is barred.
    register_format(ToysHandler, provider="toys-dist")
    register_codec(ToyHandler, provider="toy-dist")
    config = _config(providers={*moved_formats.OUR_PROVIDERS, "toys-dist"})
    with pytest.raises(FormatDetectionError) as exc_info:
        detect_format(io.BytesIO(bytes(600)), config=config)
    assert "of the plugin formats TOY (providers=)" in str(exc_info.value)


def test_an_off_plugins_extension_is_not_a_guess(
    clean_registry: None, tmp_path: Path
) -> None:
    plugin = _plugin_with("named")
    path = tmp_path / "a.named"
    path.write_bytes(b"no magic here" * 4)
    assert detect_format(path).format == plugin.format
    config = _config(providers=moved_formats.OUR_PROVIDERS)
    with pytest.raises(FormatDetectionError, match="ArchiveyConfig.formats"):
        detect_format(path, config=config)
    with pytest.raises(FormatDetectionError, match="ArchiveyConfig.formats"):
        open_archive(path, config=config)


def test_an_unrelated_off_plugin_keeps_the_advice_for_magic_less_streams(
    clean_registry: None,
) -> None:
    # The plugin could never claim these bytes; the message adds the policy to the
    # advice that reaches the formats the file might be, and claims no probe ran.
    plugin = _plugin_with("named", magic=(Magic(0, _MAGIC),))
    data = b"hello world, nothing archive-like here\n" * 20
    with pytest.raises(FormatDetectionError) as exc_info:
        detect_format(
            io.BytesIO(data), config=_config(providers=moved_formats.OUR_PROVIDERS)
        )
    message = str(exc_info.value)
    assert "(.lzma, .zz, .br)" in message
    assert "content probe" not in message
    assert f"providers of the plugin formats {plugin.format.display_name} " in message


def test_internal_detections_carry_the_policy() -> None:
    # The stub check and the empty-listing rescan detect under probe_config; a caller
    # whose only setting is the policy must not get the default policy back there.
    config = _config(providers=moved_formats.OUR_PROVIDERS)
    assert probe_config(config).formats == config.formats
    assert probe_config(ArchiveyConfig()) is DEFAULT_ARCHIVEY_CONFIG


def test_format_naming_an_off_plugin_is_refused_by_name(
    clean_registry: None, tmp_path: Path
) -> None:
    plugin = _plugin_with("named", magic=(Magic(0, _MAGIC),))
    path = tmp_path / "a.named"
    path.write_bytes(build_toya(_ENTRIES))
    with pytest.raises(UnsupportedFeatureError, match="providers="):
        open_archive(
            path,
            format=plugin.format,
            config=_config(providers=moved_formats.OUR_PROVIDERS),
        )


def test_a_builtin_answer_does_not_depend_on_the_policy(clean_registry: None) -> None:
    _plugin_with("ziplike", magic=(Magic(0, b"PK\x03\x04"),))
    data = _zip_bytes()
    for kwargs in ({}, {"providers": {"archivey"}}, {"only": {C.TAR}}):
        info = detect_format(io.BytesIO(data), config=_config(**kwargs))
        assert info.format == ArchiveFormat.ZIP


# --- replacement plugins ------------------------------------------------------------


class _StdlibZipReader(IndexedReader[str]):
    """Reads a ZIP with the standard library: a stand-in for a plugin that supports
    something the built-in reader refuses."""

    def __init__(self, source: ReaderSource, context: ReaderContext) -> None:
        self._zip = zipfile.ZipFile(source.view(0))

    def iter_members(self) -> Iterator[MemberRecord[str]]:
        for info in self._zip.infolist():
            member = ArchiveMember(
                type=MemberType.FILE,
                name=info.filename,
                raw_name=info.filename.encode(),
                size=info.file_size,
            )
            yield MemberRecord(member, locator=info.filename)

    def open_member(self, member: ArchiveMember, locator: str) -> MemberData:
        return MemberData(self._zip.open(locator))

    def close(self) -> None:
        self._zip.close()


_opened: list[str] = []


class StdlibZipPlugin(IndexedFormatHandler):
    format = ArchiveFormat.ZIP

    def open(self, source: ReaderSource, context: ReaderContext) -> _StdlibZipReader:
        _opened.append(type(self).__name__)
        return _StdlibZipReader(source, context)


_REPLACE_ZIP = ArchiveyConfig(formats=FormatPolicy(replace={C.ZIP: StdlibZipPlugin}))


@pytest.fixture(autouse=True)
def _reset_opened() -> None:
    _opened.clear()


def test_a_replacement_reads_the_builtin_container(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_bytes())
    with open_archive(path, config=_REPLACE_ZIP) as reader:
        assert reader.format == ArchiveFormat.ZIP
        assert reader.format_info is not None
        assert reader.format_info.provider == "archivey"
        assert [m.name for m in reader.members()] == ["a.txt"]
        with reader.open("a.txt") as stream:
            assert stream.read() == b"alpha"
    assert _opened == ["StdlibZipPlugin"]
    # Detection is the built-in's, with or without the replacement.
    plain = detect_format(path)
    replaced = detect_format(path, config=_REPLACE_ZIP)
    assert (replaced.format, replaced.detected_by) == (plain.format, plain.detected_by)
    # Without it, the built-in reader opens the file.
    with open_archive(path) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
    assert _opened == ["StdlibZipPlugin"]


def test_a_replacement_is_hashable_and_compares_by_value() -> None:
    again = FormatPolicy(replace={C.ZIP: StdlibZipPlugin})
    assert again == _REPLACE_ZIP.formats
    assert hash(again) == hash(_REPLACE_ZIP.formats)
    assert hash(_REPLACE_ZIP)
    assert dict(again.replace) == {C.ZIP: StdlibZipPlugin}


def _replacement(**attrs: object) -> type[IndexedFormatHandler]:
    return type("Variant", (StdlibZipPlugin,), attrs)


class _SequentialZip(SequentialFormatHandler):
    format = ArchiveFormat.ZIP

    def open_sequential(self, context: ReaderContext) -> SequentialReader:
        raise NotImplementedError


class _BareZip(FormatHandler):
    """The base class alone: neither shape."""

    format = ArchiveFormat.ZIP


@pytest.mark.parametrize(
    ("replace", "match"),
    [
        ({C.TAR: StdlibZipPlugin}, "cannot replace ContainerFormat.TAR"),
        ({C.DIRECTORY: StdlibZipPlugin}, "cannot replace ContainerFormat.DIRECTORY"),
        ({"zip": StdlibZipPlugin}, "ContainerFormat keys"),
        ({C.ZIP: object}, "IndexedFormatHandler subclass"),
        ({C.ZIP: _SequentialZip}, "SequentialFormatHandler"),
        ({C.ZIP: _BareZip}, "IndexedFormatHandler subclass"),
        ({C.SEVEN_Z: StdlibZipPlugin}, "must be ArchiveFormat"),
        ({C.ZIP: _replacement(magic=(Magic(0, b"PK"),))}, "declares extensions"),
        ({C.ZIP: _replacement(extensions=(".zap",))}, "declares extensions"),
        ({C.ZIP: _replacement(probe=lambda prefix: True)}, "declares extensions"),
        ([C.ZIP], "mapping"),
    ],
)
def test_replacement_refusals(replace: object, match: str) -> None:
    with pytest.raises(ArchiveyUsageError, match=match):
        FormatPolicy(replace=replace)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs", [{"exclude": {C.ZIP}}, {"only": {C.TAR}}], ids=["exclude", "only"]
)
def test_a_replaced_container_must_be_allowed(kwargs: dict[str, object]) -> None:
    with pytest.raises(ArchiveyUsageError, match="turns it off"):
        FormatPolicy(replace={C.ZIP: StdlibZipPlugin}, **kwargs)  # type: ignore[arg-type]


def test_providers_do_not_turn_a_replacement_off(tmp_path: Path) -> None:
    # A replacement is not a plugin format: the call that names it runs it.
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_bytes())
    config = ArchiveyConfig(
        formats=FormatPolicy(providers={"archivey"}, replace={C.ZIP: StdlibZipPlugin})
    )
    with open_archive(path, config=config) as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
    assert _opened == ["StdlibZipPlugin"]


def test_unused_arguments_name_the_replacement_not_the_format(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_bytes())
    with (
        pytest.warns(DeprecationWarning, match="encoding"),
        open_archive(
            path, password="secret", encoding="cp437", config=_REPLACE_ZIP
        ) as reader,
    ):
        found = {
            d.code: d
            for d in reader.diagnostics.retained
            if d.code
            in (
                DiagnosticCode.PASSWORD_ARGUMENT_UNUSED,
                DiagnosticCode.ENCODING_ARGUMENT_UNUSED,
            )
        }
    assert set(found) == {
        DiagnosticCode.PASSWORD_ARGUMENT_UNUSED,
        DiagnosticCode.ENCODING_ARGUMENT_UNUSED,
    }
    for record in found.values():
        assert "StdlibZipPlugin reads it" in record.message
        assert "carries no encryption" not in record.message
        assert "decodes member names without it" not in record.message
        assert "replacement reader" in record.context.reason  # type: ignore[union-attr]


class _RecordingIsoPlugin(IndexedFormatHandler):
    format = ArchiveFormat("iso")

    def open(self, source: ReaderSource, context: ReaderContext) -> _StdlibZipReader:
        _opened.append(type(self).__name__)
        raise AssertionError("the plugin was given a raw sector image")


def test_a_replacement_is_not_given_a_raw_sector_image(tmp_path: Path) -> None:
    path = tmp_path / "disc.bin"
    path.write_bytes(_raw_sector_image(mode=1))
    config = ArchiveyConfig(
        formats=FormatPolicy(replace={C("iso"): _RecordingIsoPlugin})
    )
    # A Mode 1 image, which the built-in reader opens: a replacement is refused it.
    with pytest.raises(
        UnsupportedFeatureError,
        match="_RecordingIsoPlugin .*cannot read a raw CD sector image",
    ):
        open_archive(path, config=config)
    assert _opened == []


class _PlainIsoPlugin(IndexedFormatHandler):
    format = ArchiveFormat("iso")

    def open(self, source: ReaderSource, context: ReaderContext) -> _StdlibZipReader:
        _opened.append(source.read_at(0, 5).decode())
        raise UnsupportedFeatureError("reached")


def test_a_replacement_reads_a_plain_image_from_its_start() -> None:
    """The check for raw sectors reads the start of the source and goes back."""
    source = io.BytesIO(b"before" + b"image" + bytes(4096))
    source.seek(6)
    config = ArchiveyConfig(formats=FormatPolicy(replace={C("iso"): _PlainIsoPlugin}))
    with pytest.raises(UnsupportedFeatureError, match="reached"):
        open_archive(source, format=ArchiveFormat("iso"), config=config)
    assert _opened == ["image"]


def test_the_containers_a_plugin_can_replace() -> None:
    """The set ``FormatPolicy.replace`` and the plugin guide name, and no more."""
    assert replaceable_containers() == {
        C.ZIP,
        C.SEVEN_Z,
        C.RAR,
        C("iso"),
        C("squashfs"),
        C("xar"),
        C("cab"),
        C("lha"),
        C("arj"),
        C("zoo"),
        C("dmg"),
    }


class _RecordingSquashfsPlugin(IndexedFormatHandler):
    format = ArchiveFormat("squashfs")

    def open(self, source: ReaderSource, context: ReaderContext) -> _StdlibZipReader:
        _opened.append(type(self).__name__)
        raise AssertionError("reached")


def test_a_squashfs_image_reaches_its_replacement() -> None:
    config = ArchiveyConfig(
        formats=FormatPolicy(replace={C("squashfs"): _RecordingSquashfsPlugin})
    )
    image = Path(__file__).parent / "fixtures" / "squashfs" / "gzip.sqfs"
    with pytest.raises(AssertionError, match="reached"):
        open_archive(image, config=config)
    assert _opened == ["_RecordingSquashfsPlugin"]


def test_a_replacement_is_not_given_a_volume_set(tmp_path: Path) -> None:
    data = _zip_bytes()
    (tmp_path / "a.zip.001").write_bytes(data[:40])
    (tmp_path / "a.zip.002").write_bytes(data[40:])
    with open_archive(tmp_path / "a.zip.001") as reader:
        assert [m.name for m in reader.members()] == ["a.txt"]
    with pytest.raises(UnsupportedFeatureError, match="multi-volume set"):
        open_archive(tmp_path / "a.zip.001", config=_REPLACE_ZIP)
    assert _opened == []


def test_a_replacement_is_not_given_an_archive_behind_a_stub(tmp_path: Path) -> None:
    path = tmp_path / "a.exe"
    path.write_bytes(_pe_stub() + _zip_bytes())
    assert detect_format(path).payload_offset > 0
    with pytest.raises(UnsupportedFeatureError, match="behind a prefix"):
        open_archive(path, config=_REPLACE_ZIP)
    assert _opened == []


def test_a_replacement_is_not_given_a_pipe() -> None:
    class Pipe(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def readable(self) -> bool:
            return True

        def readinto(self, b: bytearray) -> int:  # type: ignore[override]
            return self._buf.readinto(b)

    with pytest.raises(StreamNotSeekableError):
        open_archive(
            io.BufferedReader(Pipe(_zip_bytes())), pipe=True, config=_REPLACE_ZIP
        )
    assert _opened == []


def test_a_replacements_missing_requirement_is_reported_before_it_opens(
    tmp_path: Path,
) -> None:
    plugin = _replacement(requires=("archivey_no_such_module",), install_hint="hint")
    path = tmp_path / "a.zip"
    path.write_bytes(_zip_bytes())
    config = ArchiveyConfig(formats=FormatPolicy(replace={C.ZIP: plugin}))
    with pytest.raises(PackageNotInstalledError, match="archivey_no_such_module") as e:
        open_archive(path, config=config)
    assert _opened == []
    # The plugin's missing requirement, as data a caller can act on.
    assert [m.name for m in e.value.missing] == ["archivey_no_such_module"]
