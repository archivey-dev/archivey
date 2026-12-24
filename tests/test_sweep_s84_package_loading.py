"""Bug-finding sweep S84 for plugin package discovery and loading (AREA = LOAD).

Each test asserts the promised behaviour for a finding recorded at base commit
``15c222acd896d5896420850eb486ebec784b6250`` and stays ``xfail(strict=True)`` until
its fix lands. Every input and synthetic plugin distribution is built in memory or
in ``tmp_path`` using :mod:`tests.plugin_packages`.
"""

from __future__ import annotations

import builtins
import io
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    FormatPolicy,
    PackageNotInstalledError,
    UnsupportedFeatureError,
    detect_format,
    format_availability,
    open_archive,
)
from archivey.core import list_supported_formats
from archivey.formats import ProviderStatus, disable_autoload, list_providers
from archivey.internal import autoload, discovery
from archivey.internal.format_adapter import registration_scope
from archivey.internal.registry import get_registry
from archivey.types import ContainerFormat, FormatSupport, StreamFormat
from tests.plugin_packages import (
    RAN,
    RECORD_RUN,
    ZOO_MAGIC,
    install,
    zoo_package,
)

_TOZ_MANIFEST = """
api = "1.0"

[[codec]]
name = "toz"
signatures = [{ offset = 0, hex = "544f5a31" }]
handler = "toz_plugin.codec:TozHandler"
"""

_TOZ_CODEC = """
from archivey import StreamFormat
from archivey.formats import CodecHandler, Magic


class _Identity:
    eof = False
    needs_input = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self.eof = True
        self.needs_input = False
        return data


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    magic = (Magic(0, b"TOZ1"),)

    def decompressor(self, call):
        return _Identity()
"""


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """An isolated site directory on ``sys.path`` with autoload state restored on exit."""
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    monkeypatch.delenv(autoload.SWITCH, raising=False)
    before = set(sys.modules)
    discovery._exposing.cache_clear()
    with registration_scope():
        autoload._state.packages.clear()
        autoload._state.left_out.clear()
        autoload._state.listed = False
        autoload._state.off = False
        autoload._state.disabled = False
        try:
            yield path
        finally:
            for name in set(sys.modules) - before:
                if name.startswith(("zoo_", "toz_")):
                    sys.modules.pop(name, None)
            discovery._exposing.cache_clear()


@pytest.fixture
def ran() -> Iterator[list[str]]:
    """The modules of test distributions that ran during the test."""
    recorded: list[str] = []
    builtins.__dict__[RAN] = recorded
    try:
        yield recorded
    finally:
        builtins.__dict__.pop(RAN, None)


def _load_installed() -> None:
    autoload.register_installed(get_registry())


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-LOAD-1: format_availability and list_supported_formats change under providers=",
)
def test_s84_LOAD_1_format_availability_ignores_providers_policy(site: Path) -> None:
    """🟡 important: ``format_availability(config=)`` and ``list_supported_formats(config=)``
    report a packaged codec as ``NONE`` (and drop it from supported formats) when
    ``FormatPolicy(providers=)`` leaves its provider out.

    With a packaged codec ``toz`` installed and
    ``FormatPolicy(providers={"archivey"})``, ``format_availability("toz", config=cfg)``
    returns ``FormatSupport.NONE`` (and ``list_supported_formats(config=cfg)`` omits
    it), because ``FormatPolicy._libraries_off`` carries ``providers`` into
    ``PackagedCodec.excluded_by()``. Meanwhile packaged formats (such as ``iso``) still
    report ``FormatSupport.FULL``.

    Breaks ``dev-docs/topics/format-support.md`` §Guarantees ("``only=``, ``exclude=``
    and ``providers=`` do not change the answer; ``config.formats.allows()`` answers for
    those") and ``format_availability()`` / ``list_supported_formats()`` docstrings.

    Lives in ``src/archivey/internal/registry.py:1378`` (``format_availability``),
    ``src/archivey/internal/registry.py:1161``
    (``BackendRegistry.list_supported_formats``), and
    ``src/archivey/internal/codec_adapter.py:1320`` (``PackagedCodec.excluded_by``).

    Fix: pass a ``PolicyLibraries`` without ``providers`` when querying availability in
    ``format_availability`` and ``list_supported_formats``.
    """
    install(
        site,
        "archivey-toz",
        {
            "toz_plugin/__init__.py": RECORD_RUN,
            "toz_plugin/codec.py": RECORD_RUN + _TOZ_CODEC,
            "toz_plugin/archivey-manifest.toml": _TOZ_MANIFEST,
        },
        points="toz = toz_plugin",
    )
    _load_installed()

    toz_fmt = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("toz"))
    cfg = ArchiveyConfig(formats=FormatPolicy(providers={"archivey"}))

    assert format_availability(toz_fmt).support is FormatSupport.FULL
    assert format_availability(toz_fmt, config=cfg).support is FormatSupport.FULL
    assert toz_fmt in list_supported_formats(config=cfg)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-LOAD-2: _lazy_content_probe permanently caches a first-load failure",
)
def test_s84_LOAD_2_codec_probe_retries_after_transient_load_failure(
    site: Path,
) -> None:
    """🟡 important: ``_lazy_content_probe`` caches a first-load exception forever, so a
    transient import error permanently breaks the codec's probe for the rest of the
    process.

    When a packaged ``[[codec]]`` with a ``probe`` fails to import on its first probe
    call (for example a transient ``RuntimeError`` or ``ImportError``),
    ``_lazy_content_probe`` catches ``Exception``, wraps the stale exception in a dummy
    probe function, and appends it to ``made``. Every subsequent ``detect_format()``
    call keeps re-raising the stale exception and never calls ``load(path)`` again, so
    detection falls back to extension instead of running the probe once the condition is
    cleared.

    Breaks ``src/archivey/internal/discovery.py:118`` (``PluginPackage.load``: "Nothing
    is kept then, so a later call tries again") and
    ``dev-docs/topics/plugin-packages.md`` §Guarantees ("A fault in one package changes
    nothing for the others, and never makes an unrelated call fail").

    Lives in ``src/archivey/internal/codec_adapter.py:1448-1469``
    (``_lazy_content_probe``).

    Fix: do not append a failure wrapper to ``made`` when ``load(path)`` raises; let the
    exception propagate (matching ``format_adapter._lazy``) so a later call retries.
    """
    flag = "_archivey_s84_load2_fail"
    manifest = """
api = "1.0"

[[codec]]
name = "toz"
handler = "toz_probe_plugin.codec:TozHandler"
probe = "toz_probe_plugin.codec:probe_toz"
"""
    codec_src = f"""
import builtins

if builtins.__dict__.get({flag!r}):
    raise RuntimeError("transient import failure")

from archivey import StreamFormat
from archivey.detection import DetectionConfidence
from archivey.formats import CodecHandler


class _Identity:
    eof = False
    needs_input = True

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        self.eof = True
        self.needs_input = False
        return data


def probe_toz(prefix: bytes) -> DetectionConfidence:
    if prefix.startswith(b"TOZP"):
        return DetectionConfidence.PROBABLE
    return DetectionConfidence.REJECTED


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    probe = staticmethod(probe_toz)

    def decompressor(self, call):
        return _Identity()
"""
    install(
        site,
        "archivey-toz-probe",
        {
            "toz_probe_plugin/__init__.py": RECORD_RUN,
            "toz_probe_plugin/codec.py": RECORD_RUN + codec_src,
            "toz_probe_plugin/archivey-manifest.toml": manifest,
        },
        points="toz = toz_probe_plugin",
    )
    _load_installed()

    sample = io.BytesIO(b"TOZPpayload")
    sample.name = "sample.toz"  # type: ignore[attr-defined]
    builtins.__dict__[flag] = True
    try:
        # First call: import fails transiently, probe counts as no match -> extension.
        first = detect_format(sample)
        assert first.detected_by == "extension"

        # Second call: transient failure is gone, probe must retry and match.
        builtins.__dict__[flag] = False
        sample.seek(0)
        second = detect_format(sample)
        assert second.format == ArchiveFormat(
            ContainerFormat.RAW_STREAM, StreamFormat("toz")
        )
        assert second.detected_by == "content_probe"
    finally:
        builtins.__dict__.pop(flag, None)


@pytest.mark.xfail(
    strict=True,
    raises=ArchiveyUsageError,
    reason="S84-LOAD-3: _one_owner drops manifest so refused plugin formats are unknown by name",
)
def test_s84_LOAD_3_duplicate_owner_refused_format_still_known_by_name(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """🟡 important: ``_one_owner`` discards ``found.manifest`` when refusing two plugins
    that share a top-level package name, so opening their format by name raises
    ``ArchiveyUsageError`` ("no such format") instead of ``PackageNotInstalledError``.

    When ``zoo-alpha`` and ``zoo-beta`` both expose ``zoo_plugin``, ``_read()`` parses
    ``zoo-alpha``'s manifest (finding format ``zoo``), but ``_one_owner()`` constructs
    the refused ``FoundPlugin`` without ``manifest=found.manifest``. Calling
    ``open_archive(..., format="zoo")`` then fails with ``ArchiveyUsageError`` instead
    of ``PackageNotInstalledError`` explaining why the package was refused.

    Breaks ``dev-docs/topics/plugin-packages.md`` §Guarantees ("A format of a package
    that cannot be used is still known by name, and opening it raises
    ``PackageNotInstalledError`` with the reason").

    Lives in ``src/archivey/internal/discovery.py:406-411`` (``_one_owner``).

    Fix: pass ``manifest=found.manifest`` when ``_one_owner`` returns the refused
    ``FoundPlugin``.
    """
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.syspath_prepend(str(other))
    install(site, "zoo-alpha", zoo_package(), points="zoo = zoo_plugin")
    install(other, "zoo-beta", zoo_package(), points="zoo = zoo_plugin")
    _load_installed()

    with pytest.raises(PackageNotInstalledError, match="zoo-beta"):
        open_archive(io.BytesIO(ZOO_MAGIC + b"hi"), format="zoo")


@pytest.mark.xfail(
    strict=True,
    raises=UnsupportedFeatureError,
    reason="S84-LOAD-4: FormatPolicy(providers=) refuses unusable/not-loaded plugin as no-provider",
)
def test_s84_LOAD_4_providers_policy_allowing_not_loaded_package_raises_package_error(
    site: Path,
) -> None:
    """🟡 important: ``FormatPolicy(providers=...)`` refuses a format of a ``NOT_LOADED``
    (or ``INCOMPATIBLE``) plugin package with ``UnsupportedFeatureError`` claiming it
    was "registered with no provider=", even when ``providers=`` explicitly lists that
    package.

    With ``disable_autoload()`` active and ``archivey-zoo`` installed (not loaded),
    opening with ``format="zoo"`` and
    ``FormatPolicy(providers={"archivey", "archivey-zoo"})`` calls
    ``get_registry().provider_of(ContainerFormat("zoo"))``, which returns ``None``
    because the format is not in ``_providers``. ``FormatPolicy._provider_refusal`` then
    raises ``UnsupportedFeatureError`` instead of letting the open raise
    ``PackageNotInstalledError`` naming ``load_provider('archivey-zoo')``.

    Breaks ``dev-docs/topics/plugin-packages.md`` §Guarantees ("A format of a package
    that cannot be used is still known by name, and opening it raises
    ``PackageNotInstalledError`` with the reason") and §2 ("At the open the policy is
    checked first, then the package. The error tells these apart: not installed, wrong
    version, refused, not loaded").

    Lives in ``src/archivey/format_policy.py:627-635``
    (``FormatPolicy._provider_refusal``) and
    ``src/archivey/internal/registry.py:428-431`` (``BackendRegistry.provider_of``).

    Fix: fall back to the unusable/not-loaded package's provider name from
    ``autoload.why_unusable`` when ``_providers`` has no entry for an unusable format.
    """
    install(site, "archivey-zoo", zoo_package(), points="zoo = zoo_plugin")
    disable_autoload()
    _load_installed()

    cfg = ArchiveyConfig(formats=FormatPolicy(providers={"archivey", "archivey-zoo"}))
    with pytest.raises(PackageNotInstalledError, match="load_provider"):
        open_archive(io.BytesIO(ZOO_MAGIC + b"hi"), format="zoo", config=cfg)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "S84-LOAD-5: _exposes misses editable distribution with quoted .pth in RECORD"
    ),
)
def test_s84_LOAD_5_quoted_pth_editable_counts_as_second_owner(
    site: Path, tmp_path: Path, ran: list[str]
) -> None:
    """🟡 important: ``discovery._exposes`` checks ``".pth," in record`` and misses an
    editable distribution whose ``.pth`` filename is quoted in ``RECORD`` (e.g. contains
    a space), failing to detect it as a second owner of a plugin's top-level package.

    When a non-plugin editable distribution lists ``"rival editable.pth",,`` in its
    ``RECORD`` pointing to a directory that contains ``zoo_plugin/``,
    ``importlib.metadata`` reads the ``.pth`` file normally, but ``_exposes`` sees
    ``'.pth",'`` rather than ``'.pth,'`` and returns ``False``. ``list_providers()``
    then reports ``archivey-zoo`` as ``LOADED`` instead of ``REFUSED`` and opening a
    ``.zoo`` archive runs ``zoo_plugin``.

    Breaks ``dev-docs/topics/plugin-packages.md`` §Guarantees ("Only files of the
    package itself run for it. When another package, a directory on ``sys.path`` or an
    import hook could answer to the same name, the open is refused") and §4 ("2. No
    other installed distribution has the same top-level name, a plugin or not").

    Lives in ``src/archivey/internal/discovery.py:527`` (``_exposes``).

    Fix: check for ``".pth"`` before ``,`` or ``",`` (e.g.
    ``re.search(r'\\.pth"?(?:,|\\r|$)', record)``) instead of literal
    ``".pth," in record``.
    """
    install(site, "archivey-zoo", zoo_package(), points="zoo = zoo_plugin")

    # Non-plugin editable install whose .pth filename contains a space (quoted in
    # RECORD).
    src = tmp_path / "rival_src"
    (src / "zoo_plugin").mkdir(parents=True)
    (src / "zoo_plugin" / "__init__.py").write_text("", encoding="utf-8")
    pth_name = "rival editable.pth"
    (site / pth_name).write_text(f"{src}\n", encoding="utf-8")

    info_dir = site / "rival_pkg-1.0.dist-info"
    info_dir.mkdir()
    (info_dir / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: rival-pkg\nVersion: 1.0\n", encoding="utf-8"
    )
    (info_dir / "direct_url.json").write_text(
        json.dumps({"url": src.as_uri(), "dir_info": {"editable": True}}),
        encoding="utf-8",
    )
    (info_dir / "RECORD").write_text(
        f'"{pth_name}",,\n'
        "rival_pkg-1.0.dist-info/METADATA,,\n"
        "rival_pkg-1.0.dist-info/direct_url.json,,\n"
        "rival_pkg-1.0.dist-info/RECORD,,\n",
        encoding="utf-8",
    )

    _load_installed()

    (provider,) = [p for p in list_providers() if p.name == "archivey-zoo"]
    assert provider.status is ProviderStatus.REFUSED
    assert any("rival-pkg" in problem for problem in provider.problems)
    with pytest.raises(PackageNotInstalledError, match="rival-pkg"):
        open_archive(io.BytesIO(ZOO_MAGIC + b"hi"))
    assert ran == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="S84-LOAD-6: packaged codec probe imports package code when required library is missing",
)
def test_s84_LOAD_6_packaged_codec_probe_does_not_run_when_required_library_missing(
    site: Path, ran: list[str]
) -> None:
    """🟡 important: ``_lazy_content_probe`` imports and runs a packaged codec's module
    during ``detect_format()`` even when a library listed in its ``requires`` is not
    installed.

    For a ``[[codec]]`` declaring ``probe`` and
    ``requires = ["_archivey_missing_lib_s84"]``, calling ``detect_format()`` on a file
    with that codec's extension invokes ``_lazy_content_probe`` without checking
    ``self.available()``, importing the package's ``__init__.py`` and codec module
    before discovering the library is absent.

    Breaks ``dev-docs/topics/plugin-packages.md`` §3 ("When the codec needs a library
    that is missing or turned off, nothing of the package runs, and the open names the
    library").

    Lives in ``src/archivey/internal/codec_adapter.py:1454-1467``
    (``_lazy_content_probe``) and ``src/archivey/internal/detection.py:2188-2205``
    (``_candidate_tables``).

    Fix: check ``self.available()`` (or skip unavailable codec probes in
    ``_lazy_content_probe``) before calling ``load(path)``.
    """
    manifest = """
api = "1.0"

[[codec]]
name = "toz"
handler = "toz_req_plugin.codec:TozHandler"
probe = "toz_req_plugin.codec:probe_toz"
requires = ["_archivey_missing_lib_s84"]
install_hint = "pip install _archivey_missing_lib_s84"
"""
    codec_src = """
from archivey import StreamFormat
from archivey.detection import DetectionConfidence
from archivey.formats import CodecHandler


def probe_toz(prefix: bytes) -> DetectionConfidence:
    return DetectionConfidence.REJECTED


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    probe = staticmethod(probe_toz)
    requires = ("_archivey_missing_lib_s84",)
    install_hint = "pip install _archivey_missing_lib_s84"

    def decompressor(self, call):
        raise NotImplementedError
"""
    install(
        site,
        "archivey-toz-req",
        {
            "toz_req_plugin/__init__.py": RECORD_RUN,
            "toz_req_plugin/codec.py": RECORD_RUN + codec_src,
            "toz_req_plugin/archivey-manifest.toml": manifest,
        },
        points="toz = toz_req_plugin",
    )
    _load_installed()

    sample = io.BytesIO(b"arbitrary bytes")
    sample.name = "data.toz"  # type: ignore[attr-defined]
    info = detect_format(sample)
    assert info.format == ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("toz"))
    assert ran == []
