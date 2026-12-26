"""Failing tests from bug-finding sweep S85 for Area 1 (finding and loading packages).

Base commit: ``9b0b33320f6491daa1810e2ca538d1de22fe5607``.

Each test asserts the promised behaviour from the handbook, user docs or public
docstrings and stays ``xfail(strict=True)`` with ``raises=`` pinned to the failure the
bug produces today until its fix lands.
"""

from __future__ import annotations

import bz2
import gzip
import io
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    ContainerFormat,
    FormatDetectionError,
    FormatPolicy,
    PackageNotInstalledError,
    detect_format,
    format_availability,
    open_archive,
    open_stream,
)
from archivey.diagnostics import Diagnostic
from archivey.exceptions import PluginError
from archivey.formats import IndexedFormatHandler, disable_autoload
from archivey.internal import autoload, discovery
from archivey.internal.format_adapter import registration_scope
from archivey.internal.registry import get_registry
from archivey.types import FormatSupport
from tests.plugin_packages import (
    RECORD_RUN,
    ZOO_MAGIC,
    ZOO_MANIFEST,
    install,
    zoo_package,
)
from tests.streams_util import NonSeekableBytesIO

_TOZ_MAGIC = b"TOZ\x00\x01"

_TOZ_MANIFEST = """
api = "1.0"

[[codec]]
name = "toz"
signatures = [{ offset = 0, hex = "544f5a0001" }]
handler = "toz_plugin.codec:TozHandler"
"""

_TOZ_CODEC = """
import bz2

from archivey import CorruptionError
from archivey.formats import CodecHandler
from archivey.types import StreamFormat


class TozDecompressor:
    def __init__(self) -> None:
        self._decoder = bz2.BZ2Decompressor()
        self._head = 5

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        skip = min(self._head, len(data))
        self._head -= skip
        return self._decoder.decompress(data[skip:], max_length)

    @property
    def needs_input(self) -> bool:
        return self._head > 0 or self._decoder.needs_input

    @property
    def eof(self) -> bool:
        return self._decoder.eof

    @property
    def unused_data(self) -> bool:
        return self._decoder.unused_data


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    checks_content = True

    def decompressor(self, call):
        return TozDecompressor()

    def translate_exception(self, exc):
        if isinstance(exc, OSError):
            return CorruptionError(f"bad TOZ stream: {exc}")
        return None
"""


def _toz_compress(data: bytes) -> bytes:
    return _TOZ_MAGIC + bz2.compress(data)


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Isolated directory on ``sys.path`` with registry and autoload state restored."""
    get_registry()
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delenv(autoload.SWITCH, raising=False)
    before = set(sys.modules)
    discovery._exposing.cache_clear()
    with registration_scope():
        autoload._state.packages.clear()
        yield path
    discovery._exposing.cache_clear()
    for name in set(sys.modules) - before:
        if name.startswith(("zoo_", "toz_")):
            del sys.modules[name]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-1: manifest-configured [[codec]] drops concatenated streams",
)
def test_s85_1_manifest_codec_concatenated_streams_dropped(site: Path) -> None:
    """CONFIRMED — 🔴 blocking.

    When an installed plugin package declares a ``[[codec]]`` with offset-0
    ``signatures`` in ``archivey-manifest.toml`` and leaves ``magic = ()`` at its
    default on the ``CodecHandler`` class, reading two concatenated streams
    (``_toz_compress(b"hello ") + _toz_compress(b"world")``) through ``open_stream()``
    or ``open_archive()`` silently drops the second stream and returns ``b"hello "``
    without raising an error.

    Rule broken: ``docs/adding-a-format.md`` (§"Adding a compression format": when
    ``concatenated`` is true, bytes starting with an offset-0 ``magic`` begin a
    further stream whose output follows the first's; §"A package archivey finds by
    itself": archivey goes by the manifest and the handler may leave listed attributes
    at their defaults).

    Bug location: ``handler_stream_start`` in
    ``src/archivey/internal/codec_adapter.py:320`` (reads ``handler.magic`` instead of
    ``owner.magic``; ``_check_declaration`` at line 1250 does the same).

    Suggested fix: Build ``offset0_start`` from ``owner.magic`` when
    ``handler.further_stream_magic is None`` (and check ``entry.magic`` for leading
    NUL bytes on concatenated manifest codecs).
    """
    install(
        site,
        "archivey-toz",
        {
            "toz_plugin/__init__.py": "",
            "toz_plugin/codec.py": _TOZ_CODEC,
            "toz_plugin/archivey-manifest.toml": _TOZ_MANIFEST,
        },
        points="toz = toz_plugin",
    )
    autoload.load_one(get_registry(), "archivey-toz")

    concatenated = _toz_compress(b"hello ") + _toz_compress(b"world")
    with open_stream(io.BytesIO(concatenated)) as stream:
        assert stream.read() == b"hello world"
    with open_archive(io.BytesIO(concatenated)) as archive:
        (member,) = archive
        assert archive.read(member) == b"hello world"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-2: refinement check runs and imports library barred by policy",
)
def test_s85_2_refinement_runs_with_excluded_library(site: Path) -> None:
    """CONFIRMED — 🟡 important.

    When a plugin package's ``[[format]]`` declares both ``refines`` and
    ``requires = ["zoo_library"]``, calling ``detect_format()`` on bytes matching the
    wider format's signature under ``FormatPolicy(exclude_libraries={"zoo_library"})``
    or ``FormatPolicy(only_libraries=set())`` still imports and runs the refinement
    check and imports ``zoo_library``.

    Rule broken: ``dev-docs/topics/format-support.md`` (§"Guarantees", "What the
    policy decides": ``providers=``, ``exclude_libraries=`` and ``only_libraries=``
    hold for all code in the call) and ``src/archivey/format_policy.py``
    (``FormatPolicy.exclude_libraries`` docstring).

    Bug location: ``_near_magic_hit`` in ``src/archivey/internal/detection.py:2328``
    (checks ``_allows_provider(refined)`` only, omitting ``needs_excluded_package``).

    Suggested fix: Guard refinement check execution in ``_near_magic_hit`` with
    ``detection.registry.needs_excluded_package(refined, workspace.excluded_libraries)``
    alongside ``_allows_provider(refined)``.
    """
    check_code = (
        RECORD_RUN
        + """
import zoo_library


def is_zpkg(peek, name):
    return b"ZPKG" in peek(32)
"""
    )
    manifest = (
        ZOO_MANIFEST
        + """
[[format]]
name = "zpkg"
extensions = [".zpkg"]
refines = [{ format = "zoo", check = "zoo_plugin.check:is_zpkg" }]
requires = ["zoo_library"]
handler = "zoo_plugin.reader:ZooHandler"
"""
    )
    install(site, "zoo-library", {"zoo_library.py": RECORD_RUN})
    install(
        site,
        "archivey-zoo",
        zoo_package(manifest, {"zoo_plugin/check.py": check_code}),
        points="zoo = zoo_plugin",
    )
    autoload.load_one(get_registry(), "archivey-zoo")

    config = ArchiveyConfig(
        formats=FormatPolicy(exclude_libraries={"zoo_library"}),
    )
    detect_format(io.BytesIO(ZOO_MAGIC + b"ZPKGpayload"), config=config)
    assert "zoo_library" not in sys.modules
    assert "zoo_plugin.check" not in sys.modules


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-3: sequential format refines check skipped inside outer stream",
)
def test_s85_3_sequential_refinement_skipped_inside_compressed_stream(
    site: Path,
) -> None:
    """CONFIRMED — 🟡 important.

    When a plugin package's manifest defines a sequential wider format (``zoo``) and a
    sequential narrower format (``zpkg``) with ``refines``, an uncompressed ``zpkg``
    archive is detected as ``ArchiveFormat("zpkg")``, whereas the same bytes wrapped
    in gzip (``sample.zpkg.gz``) skip ``refines``, emit a false
    ``FORMAT_EXTENSION_CONFLICT`` diagnostic, and are detected as
    ``ArchiveFormat("zoo", "gz")`` instead of ``ArchiveFormat("zpkg", "gz")``.

    Rule broken: ``docs/adding-a-format.md`` (§"A package archivey finds by itself":
    ``refines`` runs every time the wider format's signature matches) and
    ``src/archivey/internal/registry.py`` (``BackendRegistry.inner_magic_entries``:
    "so that a file and its compressed copy are detected as the same format").

    Bug location: ``_InnerCandidates.match`` in
    ``src/archivey/internal/detection.py:699-701`` (returns ``sig.format`` without
    consulting ``registry.magic_refinements()``).

    Suggested fix: Apply ``registry.magic_refinements()`` to inner magic matches in
    ``_probe_inner_container`` before returning the inner container format.
    """
    check_code = """
def is_zpkg(peek, name):
    return peek(10)[6:10] == b"ZPKG"
"""
    manifest = (
        ZOO_MANIFEST
        + "sequential = true\n"
        + """
[[format]]
name = "zpkg"
extensions = [".zpkg"]
sequential = true
refines = [{ format = "zoo", check = "zoo_plugin.check:is_zpkg" }]
handler = "zoo_plugin.reader:ZooHandler"
"""
    )
    install(
        site,
        "archivey-zoo",
        zoo_package(manifest, {"zoo_plugin/check.py": check_code}),
        points="zoo = zoo_plugin",
    )
    autoload.load_one(get_registry(), "archivey-zoo")

    raw = ZOO_MAGIC + b"ZPKGhello"
    assert detect_format(io.BytesIO(raw)).format == ArchiveFormat("zpkg")

    compressed = io.BytesIO(gzip.compress(raw))
    compressed.name = "sample.zpkg.gz"
    diagnostics: list[Diagnostic] = []
    found = detect_format(compressed, on_diagnostic=diagnostics.append)
    assert found.format == ArchiveFormat("zpkg", "gz")
    assert [d.code for d in diagnostics] == []


@pytest.mark.xfail(
    strict=True,
    raises=FormatDetectionError,
    reason="S85-LOAD-4: _far_magic gates all far signatures on max offset (32774)",
)
def test_s85_4_plugin_far_signature_missed_on_seekable_source_under_iso_offset(
    site: Path,
) -> None:
    """CONFIRMED — 🟡 important.

    When a plugin package declares a signature past ``DETECTION_LIMIT`` (4,096 bytes)
    and below ISO 9660's offset (32,774 bytes), such as offset 5,000, a 5,011-byte
    archive is detected as ``ArchiveFormat("zoo")`` from a forward-only pipe
    (``NonSeekableBytesIO``), but raises ``FormatDetectionError`` from a seekable
    ``BytesIO`` or file of the exact same bytes.

    Rule broken: ``dev-docs/invariants.md`` / ``dev-docs/topics/detection.md``
    (identical format detection across seekable and forward-only sources when the
    signature is within budget) and ``docs/adding-a-format.md`` (§"A package archivey
    finds by itself", ``signatures``).

    Bug location: ``_far_magic`` in ``src/archivey/internal/detection.py:2465-2467``
    (returns ``None`` when ``length < max(e.offset + len(e.magic) for e in
    reachable_far)``, gating the whole tier on ISO's 32,774-byte offset).

    Suggested fix: Filter ``reachable_far`` to signatures with ``length is None or
    length >= e.offset + len(e.magic)`` before computing ``far_needed``.
    """
    manifest = ZOO_MANIFEST.replace("offset = 0", "offset = 5000")
    install(site, "archivey-zoo", zoo_package(manifest), points="zoo = zoo_plugin")
    autoload.load_one(get_registry(), "archivey-zoo")

    payload = bytes(5000) + ZOO_MAGIC + b"hello"
    assert detect_format(NonSeekableBytesIO(payload)).format == ArchiveFormat("zoo")
    assert detect_format(io.BytesIO(payload)).format == ArchiveFormat("zoo")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-5: plugin far signature runs before built-in trailer signatures",
)
def test_s85_5_plugin_far_signature_preempts_builtin_trailer(site: Path) -> None:
    """CONFIRMED — 🟡 important.

    Installing a plugin package whose format declares a signature past 4,096 bytes
    (e.g. offset 5,000) causes ``detect_format()`` to report a UDIF ``.dmg`` file
    (identified by its built-in 512-byte ``koly`` trailer at the end of the file) as
    the plugin's format whenever the image's body contains those bytes at offset 5,000.

    Rule broken: ``dev-docs/topics/detection.md`` (§"Guarantees", "Which format wins":
    "Installing a plugin does not change the answer for a file that a built-in
    signature identifies, at the start, behind a program or at the end of the file").

    Bug location: ``_detect_format_body`` in ``src/archivey/internal/detection.py:2019``
    and ``2065-2088`` (``far`` is not split by ``_is_plugin_format``, so plugin far
    signatures run in step 3 ahead of step 4 ``_match_trailer``).

    Suggested fix: Split ``far`` into built-in and plugin lists via
    ``_is_plugin_format(e.format)`` and run plugin far signatures in step 4a after
    ``_match_trailer``.
    """
    koly_trailer = (
        b"koly" + (4).to_bytes(4, "big") + (512).to_bytes(4, "big") + bytes(500)
    )
    dmg_bytes = bytes(5000) + ZOO_MAGIC + bytes(30_000) + koly_trailer
    assert detect_format(io.BytesIO(dmg_bytes)).format == ArchiveFormat("dmg")

    manifest = ZOO_MANIFEST.replace("offset = 0", "offset = 5000")
    install(site, "archivey-zoo", zoo_package(manifest), points="zoo = zoo_plugin")
    autoload.load_one(get_registry(), "archivey-zoo")

    assert detect_format(io.BytesIO(dmg_bytes)).format == ArchiveFormat("dmg")


@pytest.mark.xfail(
    strict=True,
    raises=PluginError,
    reason="S85-LOAD-6: manifest password=true raises PluginError when class omits it",
)
def test_s85_6_manifest_password_flag_ignored_without_handler_attribute(
    site: Path,
) -> None:
    """CONFIRMED — 🟡 important.

    When an installed plugin package declares ``password = true`` in
    ``archivey-manifest.toml`` and leaves ``supports_password`` at its default
    (``False``) on the ``FormatHandler`` class, ``open_archive(..., password="secret")``
    accepts the ``password=`` argument, drops the candidate passwords, and raises
    ``PluginError("...supports_password is False")`` when the reader hands over a
    ``NeedsPassword`` request.

    Rule broken: ``docs/adding-a-format.md`` (§"A package archivey finds by itself":
    "archivey goes by the manifest. The handler needs only ``format``, and may leave
    the attributes in the table above at their defaults", row ``password`` /
    ``supports_password``).

    Bug location: ``_PluginAdapter.__init__`` in
    ``src/archivey/internal/format_adapter.py:380`` and ``_PluginAdapter._resolve`` in
    ``src/archivey/internal/format_adapter.py:556`` (both read
    ``plugin.supports_password`` instead of the backend's ``SUPPORTS_PASSWORD``).

    Suggested fix: Pass ``supports_password=self.SUPPORTS_PASSWORD`` from
    ``_PluginBackend.open_read`` to ``_PluginAdapter`` and check that flag instead of
    ``self._plugin.supports_password``.
    """
    reader_code = """
from archivey.formats import (
    IndexedFormatHandler,
    IndexedReader,
    MemberData,
    MemberRecord,
    NeedsPassword,
)
from archivey.types import ArchiveFormat, ArchiveMember, MemberType


class Reader(IndexedReader):
    def iter_members(self):
        yield MemberRecord(
            ArchiveMember(type=MemberType.FILE, name="a", size=5), "a"
        )

    def open_member(self, member, key):
        return NeedsPassword(
            what="member",
            check=lambda pw: b"hello" if pw == b"secret" else None,
            then=lambda data: MemberData.from_bytes(data),
        )

    def close(self) -> None:
        pass


class ZooHandler(IndexedFormatHandler):
    format = ArchiveFormat("zoo")

    def open(self, source, context):
        return Reader()
"""
    install(
        site,
        "archivey-zoo",
        zoo_package(
            ZOO_MANIFEST + "password = true\n",
            {"zoo_plugin/reader.py": reader_code},
        ),
        points="zoo = zoo_plugin",
    )
    autoload.load_one(get_registry(), "archivey-zoo")

    with open_archive(io.BytesIO(ZOO_MAGIC + b"12345"), password="secret") as archive:
        assert archive.read("a") == b"hello"


@pytest.mark.xfail(
    strict=True,
    raises=PluginError,
    reason="S85-LOAD-7: manifest [[codec]] speedups ignored by call.native(optional=True)",
)
def test_s85_7_manifest_codec_speedups_ignored_by_native_optional(site: Path) -> None:
    """CONFIRMED — 🟡 important.

    When an installed plugin package declares ``speedups = ["toz_fast"]`` in a
    ``[[codec]]`` entry of ``archivey-manifest.toml`` and leaves ``speedups = ()`` at
    its default on the ``CodecHandler`` class, ``format_availability()`` reads the
    manifest's ``speedups``, but decoding with ``call.native(optional=True)`` crashes
    with ``PluginError("CodecCall.native(optional=True) is for a codec whose handler
    lists CodecHandler.speedups")``.

    Rule broken: ``docs/adding-a-format.md`` (§"A package archivey finds by itself":
    ``[[codec]]`` ``speedups`` manifest example and rule that handler attributes in the
    manifest table may be left at their defaults).

    Bug location: ``PackagedCodec._load`` in
    ``src/archivey/internal/codec_adapter.py:1328`` (passes ``tuple(handler.speedups)``
    instead of ``entry.speedups`` when constructing ``NativeTarget``).

    Suggested fix: Pass ``entry.speedups`` when building ``NativeTarget`` in
    ``PackagedCodec._load``.
    """
    manifest = _TOZ_MANIFEST + 'speedups = ["toz_fast"]\n'
    codec_code = """
import bz2

from archivey.formats import CodecHandler
from archivey.types import StreamFormat


class NativeDecoder:
    def __init__(self, fast_mod=None) -> None:
        assert fast_mod is not None and fast_mod.TAG == "fast"
        self._decoder = bz2.BZ2Decompressor()

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        return self._decoder.decompress(data, max_length)

    @property
    def needs_input(self) -> bool:
        return self._decoder.needs_input

    @property
    def eof(self) -> bool:
        return self._decoder.eof

    @property
    def unused_data(self) -> bytes:
        return self._decoder.unused_data


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    native = "toz_plugin.codec:NativeDecoder"

    def decompressor(self, call):
        return call.native(optional=True)
"""
    install(
        site,
        "archivey-toz",
        {
            "toz_plugin/__init__.py": "",
            "toz_plugin/codec.py": codec_code,
            "toz_plugin/archivey-manifest.toml": manifest,
            "toz_fast.py": 'TAG = "fast"\n',
        },
        points="toz = toz_plugin",
    )
    autoload.load_one(get_registry(), "archivey-toz")

    with open_stream(io.BytesIO(bz2.compress(b"hello")), format="toz") as stream:
        assert stream.read() == b"hello"


@pytest.mark.xfail(
    strict=True,
    raises=ArchiveyUsageError,
    reason="S85-LOAD-8: compressed-pair strings of unusable packages raise usage error",
)
def test_s85_8_unusable_package_compressed_pair_string_raises_usage_error(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONFIRMED — 🟡 important.

    When an installed plugin package defines a sequential ``[[format]]`` (``zoo``) or
    a ``[[codec]]`` (``toz``) and is not usable (incompatible ``api``, refused, or not
    loaded because ``disable_autoload()`` ran), ``ArchiveFormat("zoo", "gz")`` and
    ``ArchiveFormat("cpio", "toz")`` report ``FormatSupport.NONE`` in
    ``format_availability()`` and raise ``PackageNotInstalledError`` in
    ``open_archive()``, whereas the equivalent string spellings ``"zoo.gz"`` and
    ``"cpio.toz"`` raise ``ArchiveyUsageError`` as unknown format names.

    Rule broken: ``dev-docs/topics/plugin-packages.md`` (§"Guarantees": "A format of a
    package that cannot be used is still known by name, and opening it raises
    ``PackageNotInstalledError`` with the reason") and
    ``dev-docs/topics/format-support.md`` (§"Guarantees", "What ``format=`` may be").

    Bug location: ``_unusable_format`` in
    ``src/archivey/internal/format_args.py:310-324`` (checks ``why_unusable(value)``
    only on bare single names, ignoring ``<container>.<stream>`` compressed pairs).

    Suggested fix: Resolve ``<container>.<stream>`` spellings in ``_unusable_format``
    when either half is in an unusable/unloaded package and the other half is a valid
    or unusable sequential container / stream codec.
    """
    manifest = (
        ZOO_MANIFEST
        + "sequential = true\n"
        + """
[[codec]]
name = "toz"
signatures = [{ offset = 0, hex = "544f5a0001" }]
handler = "zoo_plugin.reader:ZooHandler"
"""
    )
    install(site, "archivey-zoo", zoo_package(manifest), points="zoo = zoo_plugin")
    monkeypatch.setattr(autoload._state, "listed", False)
    disable_autoload()
    autoload.register_installed(get_registry())

    for spelling in ("zoo.gz", "cpio.toz"):
        availability = format_availability(spelling)
        assert availability.support is FormatSupport.NONE
        assert [m.name for m in availability.missing] == ["archivey-zoo"]
        with pytest.raises(PackageNotInstalledError, match="load_provider"):
            open_archive(io.BytesIO(gzip.compress(b"x")), format=spelling)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-9: outer_stream_format treats indexed plugin containers as sequential",
)
def test_s85_9_indexed_plugin_format_accepted_as_outer_stream(site: Path) -> None:
    """CONFIRMED — 🟡 important.

    ``ArchiveFormat("iso", "gz").outer_stream`` (and every other indexed packaged or
    plugin container, such as ``"dmg"``, ``"cab"``, ``"lha"``, ``"arj"`` or a
    registered ``IndexedFormatHandler``) returns ``StreamFormat.GZIP`` instead of
    ``None``, and ``open_stream(..., format=ArchiveFormat("iso", "gz"))`` succeeds and
    decodes the gzip layer instead of raising ``ArchiveyUsageError`` (even when the
    container belongs to an incompatible plugin package).

    Rule broken: ``src/archivey/types.py`` (``ArchiveFormat.outer_stream`` docstring),
    ``src/archivey/internal/format_args.py`` (``outer_stream_format`` docstring: only
    ``RAW_STREAM`` and containers read in one forward pass have an outer compression
    stream), and ``dev-docs/topics/format-support.md`` (§"Guarantees", "What
    ``format=`` may be": anything else raises ``ArchiveyUsageError`` before the source
    is read).

    Bug location: ``outer_stream_format`` in
    ``src/archivey/internal/format_args.py:398`` (tests
    ``is_plugin_name(fmt.container)`` without checking whether ``fmt.container`` is a
    sequential ``STREAM_PAIRS`` container; ``_open_stream_from_source`` in
    ``src/archivey/core.py:1763`` also checks ``knows_unusable_name`` only on
    ``stream_format``).

    Suggested fix: Check ``ArchiveFormat(fmt.container) in
    get_registry().stream_pair_bases()`` in ``outer_stream_format`` (and raise the
    unusable-package error in ``open_stream`` when ``opened_format.container`` is
    unusable).
    """
    install(
        site,
        "archivey-zoo",
        zoo_package(ZOO_MANIFEST.replace('"1.0"', '"9.0"')),
        points="zoo = zoo_plugin",
    )
    autoload.register_installed(get_registry())

    for container in ("iso", "dmg", "zoo"):
        fmt = ArchiveFormat(container, "gz")
        assert fmt.outer_stream is None
        raised = False
        try:
            with open_stream(io.BytesIO(gzip.compress(b"hello")), format=fmt):
                pass
        except (ArchiveyUsageError, PackageNotInstalledError):
            raised = True
        assert raised, f"open_stream accepted indexed or unusable {fmt!r}"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S85-LOAD-10: check_replacement accepts requires as a bare str",
)
def test_s85_10_replacement_handler_bare_string_requires_accepted() -> None:
    """CONFIRMED — 🟢 minor.

    ``FormatPolicy(replace={ContainerFormat.ZIP: Handler})`` accepts an
    ``IndexedFormatHandler`` subclass whose ``requires`` is a bare ``str``
    (``requires = "lz4"``) instead of a ``tuple[str, ...]``, causing
    ``format_availability()`` and ``open_archive()`` to read it one character per
    module (``'l'``, ``'z'``, ``'4'``).

    Rule broken: ``src/archivey/formats.py`` (``FormatHandler.requires``: tuple of
    module names) and ``src/archivey/internal/format_adapter.py:5216-5220, 5250-5253``
    (``check_requires`` and ``check_replacement``: refuse invalid replacement handlers
    when the policy is built).

    Bug location: ``check_replacement`` in
    ``src/archivey/internal/format_adapter.py:5249-5290`` (omits
    ``check_requires(name, plugin.requires)``).

    Suggested fix: Call ``check_requires(name, plugin.requires)`` in
    ``check_replacement``.
    """

    class BadZipReplacement(IndexedFormatHandler):
        format = ArchiveFormat.ZIP
        requires = "lz4"  # type: ignore[assignment]

        def open(self, source: object, context: object) -> None:
            raise NotImplementedError

    raised = False
    try:
        FormatPolicy(replace={ContainerFormat.ZIP: BadZipReplacement})
    except ArchiveyUsageError:
        raised = True
    assert raised, "FormatPolicy(replace=...) accepted requires='lz4' as a bare str"
