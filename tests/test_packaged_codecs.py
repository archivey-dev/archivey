"""Codecs and methods of installed packages: the ``[[codec]]`` and ``[[method]]`` tables
of a manifest, and the places archivey keeps for those that left it for a package of
their own (``CodecEntry.package``)."""

from __future__ import annotations

import builtins
import bz2
import importlib
import io
import json
import ntpath
import os
import shutil
import subprocess
import sys
import tarfile
import zipimport
from collections.abc import Iterator, Mapping
from importlib.machinery import ModuleSpec
from pathlib import Path

import pytest

from archivey import (
    ArchiveFormat,
    ArchiveyConfig,
    ArchiveyUsageError,
    ContainerFormat,
    CorruptionError,
    FormatDetectionError,
    FormatPolicy,
    PackageNotInstalledError,
    StreamFormat,
    UnsupportedFeatureError,
    detect_format,
    format_availability,
    open_archive,
    open_stream,
)
from archivey.cli.version_report import _provider_lines
from archivey.config import ProcessIsolation
from archivey.core import list_known_formats, list_supported_formats
from archivey.exceptions import PluginError
from archivey.formats import (
    CodecCall,
    CodecHandler,
    Decompressor,
    ProviderInfo,
    ProviderStatus,
    list_providers,
    register_codec,
)
from archivey.internal import autoload, discovery
from archivey.internal.codec_adapter import PackagedCodec, register_codec_hint
from archivey.internal.excluded_libraries import NO_EXCLUSIONS
from archivey.internal.format_adapter import registration_scope
from archivey.internal.registry import get_registry
from archivey.internal.streams.codecs import decoder_worker, registry as codec_registry
from archivey.internal.streams.codecs.base import Codec
from archivey.types import CompressionAlgorithm, FormatSupport
from tests.conftest import requires
from tests.plugin_packages import RAN, RECORD_RUN, ace_package, install
from tests.zip_legacy_build import build_zip, shrink_entry

TOZ = ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("toz"))
TAR_TOZ = ArchiveFormat(ContainerFormat.TAR, StreamFormat("toz"))
MAGIC = b"TOZ\0\1"
OWNER = "archivey-toz"
POINT = "toz = toz_plugin"
TEXT = b"the quick brown fox jumps over the lazy dog\n" * 300

MANIFEST = """
api = "1.0"

[[codec]]
name = "toz"
extensions = [".tzz"]
signatures = [{ offset = 0, hex = "544f5a0001" }]
handler = "toz_plugin.codec:TozHandler"
"""

# bzip2 data after a signature of its own.
CODEC = """
import bz2

from archivey import CorruptionError
from archivey.formats import CodecHandler, Magic, NativeError
from archivey.types import StreamFormat


class TozDecompressor:
    def __init__(self, decoder):
        self._decoder = decoder
        self._head = 5

    def decompress(self, data, max_length=-1):
        skip = min(self._head, len(data))
        self._head -= skip
        return self._decoder.decompress(data[skip:], max_length)

    @property
    def needs_input(self):
        return self._head > 0 or self._decoder.needs_input

    @property
    def eof(self):
        return self._decoder.eof

    @property
    def unused_data(self):
        return self._decoder.unused_data


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    checks_content = True

    def decompressor(self, call):
        return TozDecompressor(bz2.BZ2Decompressor())

    def translate_exception(self, exc):
        if isinstance(exc, (OSError, NativeError)):
            return CorruptionError(f"bad TOZ stream: {exc}")
        return None
"""

METHOD_MANIFEST = """
api = "1.0"

[[method]]
name = "shrink"
handler = "toz_plugin.shrink:Shrink"
"""
METHOD = """
from archivey_legacy_formats.zip_methods import ShrinkHandler


class Shrink(ShrinkHandler):
    pass
"""


def toz(data: bytes) -> bytes:
    return MAGIC + bz2.compress(data)


def _package(
    manifest: str = MANIFEST, codec: str = CODEC, more: Mapping[str, str] = {}
) -> dict[str, str]:
    modules = {
        "toz_plugin/__init__.py": "",
        "toz_plugin/codec.py": codec,
        "toz_plugin/shrink.py": METHOD,
        **more,
    }
    files = {name: RECORD_RUN + text for name, text in modules.items()}
    return {**files, "toz_plugin/archivey-manifest.toml": manifest}


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on ``sys.path`` to install in, and a registry with no plugin."""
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
        if name.startswith("toz_"):
            del sys.modules[name]


def _install(site: Path, files: Mapping[str, str], dist: str = OWNER) -> ProviderInfo:
    install(site, dist, files, points=POINT)
    autoload.register_installed(get_registry())
    return _provider(dist)


def _provider(name: str = OWNER) -> ProviderInfo:
    (info,) = [p for p in list_providers() if p.name == name]
    return info


def _vacate(codec: Codec) -> None:
    """Take archivey's own ``codec`` out of the tables, until the scope ends."""
    held = codec_registry._BY_CODEC.pop(codec)
    codec_registry._STREAM_CODECS.remove(held)
    if held.stream_format is not None:
        del codec_registry._BY_STREAM_FORMAT[held.stream_format]
    if isinstance(held, PackagedCodec):
        del get_registry()._hinted_codecs[held.name]
    codec_registry._codecs_changed()


@pytest.fixture
def stream_hint(site: Path) -> None:
    """A place kept for ``toz``, under the id of a codec archivey has no more."""
    _vacate(Codec.SHRINK)
    register_codec_hint(
        get_registry(),
        Codec.SHRINK,
        OWNER,
        stream=StreamFormat("toz"),
        method=None,
        extensions=(".tzz",),
        magic=((0, MAGIC),),
    )


@pytest.fixture
def method_hint(site: Path) -> None:
    _vacate(Codec.SHRINK)
    register_codec_hint(
        get_registry(),
        Codec.SHRINK,
        OWNER,
        stream=None,
        method=CompressionAlgorithm("shrink"),
    )


def _tar(data: bytes) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _policy(**policy: object) -> ArchiveyConfig:
    return ArchiveyConfig(formats=FormatPolicy(**policy))  # ty: ignore[invalid-argument-type]


# -- a compressed file type ------------------------------------------------------------


def test_an_installed_package_s_codec_reads_like_any_other(
    site: Path, tmp_path: Path
) -> None:
    info = _install(site, _package())
    assert (info.status, info.formats, info.problems) == (
        ProviderStatus.LOADED,
        (TOZ,),
        (),
    )
    assert info.methods == ()
    found = detect_format(io.BytesIO(toz(TEXT)))
    assert (found.format, found.provider) == (TOZ, OWNER)
    for name in ("x.toz", "x.tzz"):
        path = tmp_path / name
        path.write_bytes(toz(TEXT))
        with open_archive(path) as archive:
            (member,) = archive
            assert archive.read(member) == TEXT
    with open_stream(io.BytesIO(toz(TEXT)), format=TOZ) as stream:
        assert stream.read() == TEXT
    with open_archive(io.BytesIO(toz(_tar(TEXT)))) as archive:
        assert archive.format == TAR_TOZ
        assert archive.read("a.txt") == TEXT
    assert TOZ in list_supported_formats()


def test_its_own_errors_are_translated(site: Path) -> None:
    _install(site, _package())
    data = bytearray(toz(TEXT))
    data[40] ^= 0xFF
    with pytest.raises(CorruptionError), open_stream(io.BytesIO(data)) as stream:
        stream.read()


def test_only_a_decode_that_is_allowed_runs_its_code(
    site: Path, tmp_path: Path
) -> None:
    install(site, OWNER, _package(), points=POINT)
    path = tmp_path / "x"
    path.write_bytes(toz(TEXT))
    script = f"""
import builtins, io, json, sys
import archivey
from archivey import ArchiveyConfig, FormatPolicy, PackageNotInstalledError
from archivey.core import list_supported_formats
from archivey.formats import list_providers
ran = lambda: list(builtins.__dict__.get({RAN!r}, []))
steps = []
barred = ArchiveyConfig(formats=FormatPolicy(providers={{"archivey"}}))
try:
    archivey.open_archive(sys.argv[1], config=barred)
except archivey.FormatDetectionError:
    steps.append(["barred", ran()])
list_supported_formats(); list_providers(); archivey.format_availability("toz")
FormatPolicy(only={{archivey.StreamFormat("toz")}})
steps.append(["listed", ran()])
archivey.detect_format(sys.argv[1])
steps.append(["detected", ran()])
with archivey.open_stream(sys.argv[1]) as stream:
    stream.read()
steps.append(["read", ran()])
print(json.dumps(steps))
"""
    done = subprocess.run(
        [sys.executable, "-c", script, str(path)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(site), *sys.path])},
        capture_output=True,
        text=True,
        check=True,
    )
    # Detection reads the start of the data, which may be a TAR.
    code = ["toz_plugin", "toz_plugin.codec"]
    assert json.loads(done.stdout) == [
        ["barred", []],
        ["listed", []],
        ["detected", code],
        ["read", code],
    ]


def test_a_probe_from_the_manifest_finds_a_file(site: Path) -> None:
    probe = """
from archivey.formats import DetectionConfidence


def is_toz(prefix):
    if b"BZh" in prefix[:8]:
        return DetectionConfidence.PROBABLE
    return DetectionConfidence.UNKNOWN
"""
    manifest = MANIFEST.replace(
        'signatures = [{ offset = 0, hex = "544f5a0001" }]',
        'probe = "toz_plugin.probe:is_toz"',
    )
    info = _install(site, _package(manifest, more={"toz_plugin/probe.py": probe}))
    assert info.problems == ()
    config = ArchiveyConfig(always_probe_content=True)
    assert detect_format(io.BytesIO(toz(TEXT)), config=config).format == TOZ
    barred = ArchiveyConfig(
        always_probe_content=True, formats=FormatPolicy(providers={"archivey"})
    )
    with pytest.raises(FormatDetectionError):
        detect_format(io.BytesIO(toz(TEXT)), config=barred)


def test_a_codec_s_signature_past_the_far_window_is_a_problem(site: Path) -> None:
    """As a format's: the codec stays, found by its other signature and its extension."""
    near = '{ offset = 0, hex = "544f5a0001" }'
    past = '{ offset = 32770, hex = "544f5a0001" }'
    info = _install(site, _package(MANIFEST.replace(near, f"{near}, {past}")))
    assert info.status is ProviderStatus.LOADED
    assert len(info.problems) == 1
    assert "0x544f5a0001 at offset 32770 ends at byte 32775" in info.problems[0]
    assert detect_format(io.BytesIO(toz(TEXT))).format == TOZ


PROBE = """
import toz_condition
from archivey.formats import DetectionConfidence


def is_toz(prefix):
    return DetectionConfidence.PROBABLE
"""
PROBE_MANIFEST = MANIFEST.replace(
    'signatures = [{ offset = 0, hex = "544f5a0001" }]',
    'probe = "toz_plugin.probe:is_toz"',
)


def _named(name: str) -> io.BytesIO:
    source = io.BytesIO(toz(TEXT))
    source.name = name
    return source


def test_a_probe_that_did_not_import_is_tried_again(
    site: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _install(site, _package(PROBE_MANIFEST, more={"toz_plugin/probe.py": PROBE}))
    for error in ("RuntimeError", "OSError"):
        (site / "toz_condition.py").write_text(f"raise {error}('not now')")
        importlib.invalidate_caches()
        assert detect_format(_named("x.tzz")).detected_by == "extension"
    levels = [r.levelname for r in caplog.records if "toz_plugin.probe" in r.message]
    assert levels.count("WARNING") == 1
    # Another size, so that no compiled file of the first is taken for it.
    (site / "toz_condition.py").write_text("")
    importlib.invalidate_caches()
    assert detect_format(_named("x.tzz")).detected_by == "content_probe"


@pytest.mark.usefixtures("stream_hint")
@pytest.mark.parametrize("detect_first", [False, True])
def test_a_package_that_fills_a_place_later_is_asked(
    site: Path, detect_first: bool
) -> None:
    """The codec takes the place core kept for it, also after a detection has gone
    through the codecs there were."""
    source = io.BytesIO(b"\x01\x02 no magic here " * 50)
    config = ArchiveyConfig(always_probe_content=True)
    if detect_first:
        with pytest.raises(FormatDetectionError):
            detect_format(source, config=config)
    probe = PROBE.replace("import toz_condition\n", "")
    _install(site, _package(PROBE_MANIFEST, more={"toz_plugin/probe.py": probe}))
    assert detect_format(source, config=config).detected_by == "content_probe"


def test_a_probe_does_not_run_without_a_library_the_codec_needs(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(builtins, RAN, ran, raising=False)
    manifest = PROBE_MANIFEST + 'requires = ["toz_condition"]\n'
    _install(site, _package(manifest, more={"toz_plugin/probe.py": PROBE}))
    found = detect_format(_named("x.tzz"))
    assert (found.format, found.detected_by) == (TOZ, "extension")
    with pytest.raises(PackageNotInstalledError, match="toz_condition"):
        open_archive(_named("x.tzz"))
    assert ran == []


NATIVE = """
import bz2
import os


class Decoder:
    def __init__(self):
        self._decoder = bz2.BZ2Decompressor()
        path = os.environ["TOZ_PIDS"]
        with open(path, "a") as out:
            out.write(f"{os.getpid()} {__name__}\\n")

    def decompress(self, data, max_length=-1):
        return self._decoder.decompress(data, max_length)

    @property
    def needs_input(self):
        return self._decoder.needs_input

    @property
    def eof(self):
        return self._decoder.eof

    @property
    def unused_data(self):
        return self._decoder.unused_data
"""


@pytest.mark.parametrize("zipped", [False, True], ids=["folder", "zip"])
@pytest.mark.parametrize("worker", ["native.py", "native/__init__.py"])
@pytest.mark.parametrize("child", [False, True], ids=["in-process", "child"])
def test_its_own_worker_module_runs_where_the_setting_puts_it(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    child: bool,
    worker: str,
    zipped: bool,
) -> None:
    pids = tmp_path / "pids"
    monkeypatch.setenv("TOZ_PIDS", str(pids))
    codec = CODEC.replace("bz2.BZ2Decompressor()", "call.native()").replace(
        "    checks_content = True",
        '    checks_content = True\n    native = "toz_plugin.native:Decoder"\n'
        '    native_errors = ("OSError",)\n    native_isolation = "known_crashes"',
    )
    files = _package(codec=codec, more={f"toz_plugin/{worker}": NATIVE})
    if zipped:
        unpacked = tmp_path / "unpacked"
        install(unpacked, OWNER, files, points=POINT)
        bundle = shutil.make_archive(str(tmp_path / "bundle"), "zip", unpacked)
        monkeypatch.syspath_prepend(bundle)
        autoload.register_installed(get_registry())
    else:
        _install(site, files)
    isolation = ProcessIsolation.KNOWN_CRASHES if child else ProcessIsolation.NONE
    config = ArchiveyConfig(process_isolation=isolation)
    with open_stream(io.BytesIO(toz(TEXT)), config=config) as stream:
        assert stream.read() == TEXT
    # Detection builds one too, to try the data.
    made = [line.split() for line in pids.read_text().splitlines()]
    assert {name for _, name in made} == {"toz_plugin.native"}
    assert {int(pid) != os.getpid() for pid, _ in made} == {child}


@pytest.mark.parametrize("own", [True, False], ids=["own-file", "another-file"])
def test_a_worker_module_in_a_zip_is_found_with_mixed_separators(
    monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """On Windows, Python 3.11 gives the file as ``bundle.zip/toz_plugin\\native.py``."""
    name = "native" if own else "other"
    spec = ModuleSpec("toz_plugin.native", None)
    spec.origin = rf"C:\bundle.zip\toz_plugin\{name}.py"
    folders: list[str] = []

    class Importer:
        def __init__(self, folder: str) -> None:
            folders.append(folder)

        def find_spec(self, module_name: str) -> ModuleSpec:
            assert module_name == spec.name
            return spec

    with monkeypatch.context() as patch:
        patch.setattr(os, "path", ntpath)
        patch.setattr(zipimport, "zipimporter", Importer)
        found = decoder_worker._spec_in_zip(
            spec.name, r"C:\bundle.zip/toz_plugin\native.py"
        )
    assert folders == [r"C:\bundle.zip/toz_plugin"]
    assert found is (spec if own else None)


def test_a_worker_module_the_package_does_not_list_is_refused(site: Path) -> None:
    codec = CODEC.replace(
        "    checks_content = True", '    native = "toz_plugin.absent:Decoder"'
    )
    _install(site, _package(codec=codec))
    with pytest.raises(PackageNotInstalledError, match="absent"):
        open_stream(io.BytesIO(toz(TEXT))).read()


@pytest.mark.parametrize(
    ("line", "says"),
    [
        ('extension_aliases = (".tzq",)', "extensions in the manifest"),
        ('speedups = ("nothing_here",)', "speedups in the manifest"),
        ('requires = ("nothing_here",)', "requires in the manifest"),
        ("magic = (Magic(1, b'x'),)", "signatures in the manifest"),
        ('install_hint = "pip install x"', "install_hint in the manifest"),
        ("probe = staticmethod(lambda prefix: None)", "probe in the manifest"),
        ('stream_format = StreamFormat("other")', "does not decode toz"),
        ("restart_points = 3", "restart_points must be True or False"),
        ("requires = None", "class attribute archivey cannot read"),
    ],
)
def test_a_handler_that_is_not_what_the_manifest_says_does_not_decode(
    site: Path, line: str, says: str
) -> None:
    _install(site, _package(codec=CODEC.replace("checks_content = True", line)))
    with pytest.raises(PackageNotInstalledError, match=says) as info:
        open_stream(io.BytesIO(toz(TEXT))).read()
    assert [m.name for m in info.value.missing] == [OWNER]


def test_a_missing_library_is_known_without_the_code(site: Path) -> None:
    manifest = MANIFEST + 'requires = ["no_such_lib"]\ninstall_hint = "pip install y"\n'
    _install(site, _package(manifest))
    availability = format_availability("toz")
    assert availability.support is FormatSupport.NONE
    assert [m.install_hint for m in availability.missing] == ["pip install y"]
    with pytest.raises(PackageNotInstalledError, match="pip install y"):
        open_stream(io.BytesIO(toz(TEXT)))
    assert "toz_plugin" not in sys.modules


def test_a_listing_imports_no_required_module(site: Path) -> None:
    """The library is there: a listing says so without running it, and a decode does."""
    requires = 'requires = ["toz_dependency"]\n'
    codec = CODEC.replace("import bz2\n", "import bz2\nimport toz_dependency\n", 1)
    codec = codec.replace(
        "    checks_content = True",
        '    checks_content = True\n    requires = ("toz_dependency",)',
    )
    files = _package(MANIFEST + requires, codec)
    _install(site, {**files, "toz_dependency.py": ""})
    assert format_availability("toz").support is FormatSupport.FULL
    assert format_availability(TAR_TOZ).support is FormatSupport.FULL
    assert TOZ in list_supported_formats()
    entry = codec_registry.stream_codec_for_format(StreamFormat("toz"))
    assert entry.requirement_under(NO_EXCLUSIONS) is not None
    assert "toz_dependency" not in sys.modules
    assert open_stream(io.BytesIO(toz(TEXT))).read() == TEXT
    assert "toz_dependency" in sys.modules


def test_a_required_module_that_does_not_import_is_reported_by_the_open(
    site: Path,
) -> None:
    requires = 'requires = ["toz_dependency"]\n'
    codec = CODEC.replace("import bz2\n", "import bz2\nimport toz_dependency\n", 1)
    files = _package(MANIFEST + requires, codec)
    _install(site, {**files, "toz_dependency.py": "import no_such_lib\n"})
    with pytest.raises(PackageNotInstalledError, match="no_such_lib"):
        open_stream(io.BytesIO(toz(TEXT)), format="toz").read()


@pytest.mark.parametrize("codec_first", [True, False], ids=["codec", "format"])
def test_the_earlier_package_is_asked_first_whatever_it_adds(
    site: Path, codec_first: bool
) -> None:
    """``toz``'s signature starts with the format's, which another package has."""
    ace = ace_package().copy()
    manifest = ace["ace_plugin/archivey-manifest.toml"]
    ace["ace_plugin/archivey-manifest.toml"] = manifest.replace(
        "414345500001", MAGIC[:3].hex()
    )
    install(
        site,
        "archivey-zzz" if codec_first else "archivey-aaa",
        ace,
        points="z = ace_plugin",
    )
    _install(site, _package())
    expected = TOZ if codec_first else ArchiveFormat("ace")
    assert detect_format(io.BytesIO(toz(TEXT))).format == expected


def test_a_longer_signature_goes_first_within_one_package_whatever_it_is_of(
    site: Path,
) -> None:
    also = """
[[format]]
name = "ace"
signatures = [{ offset = 0, hex = "544f5a00015a" }]
handler = "toz_plugin.reader:AceHandler"
"""
    _install(site, _package(MANIFEST + also))
    assert detect_format(io.BytesIO(toz(TEXT))).format == TOZ
    assert detect_format(io.BytesIO(MAGIC + b"Z")).format == ArchiveFormat("ace")


# -- names that are taken --------------------------------------------------------------


@pytest.mark.parametrize(
    ("old", "new", "says"),
    [
        ('"toz"', '"zip"', "is a built-in format's name"),
        ('"544f5a0001"', '"1f8b"', "signature 0x1f8b at offset 0 is"),
    ],
    ids=["container", "signature"],
)
def test_a_taken_name_or_signature_refuses_the_codec(
    site: Path, old: str, new: str, says: str
) -> None:
    info = _install(site, _package(MANIFEST.replace(old, new)))
    assert (info.status, info.formats) == (ProviderStatus.REFUSED, ())
    (problem,) = info.problems
    assert says in problem


@pytest.mark.parametrize("taken", [".gz", ".tgz", ".zip"])
def test_a_taken_extension_is_left_out_alone(site: Path, taken: str) -> None:
    info = _install(site, _package(MANIFEST.replace(".tzz", taken)))
    assert info.formats == (TOZ,)
    (problem,) = info.problems
    assert repr(taken) in problem
    assert detect_format(io.BytesIO(toz(TEXT))).format == TOZ


def test_a_method_no_reader_knows_is_refused(site: Path) -> None:
    info = _install(site, _package(METHOD_MANIFEST.replace('"shrink"', '"shrunk"')))
    assert (info.status, info.methods) == (ProviderStatus.REFUSED, ())
    assert "takes a method only from" in info.problems[0]


def test_the_error_for_a_refused_codec_says_why(site: Path) -> None:
    manifest = MANIFEST.replace('"544f5a0001"', '"1f8b"')
    _install(site, _package(manifest))
    for kwargs in ({"format": "toz"}, {"format": TOZ}):
        with pytest.raises(PackageNotInstalledError, match="1f8b"):
            open_stream(io.BytesIO(toz(TEXT)), **kwargs)
    for kwargs in ({"format": "toz"}, {"format": TOZ}, {"format": TAR_TOZ}):
        with pytest.raises(PackageNotInstalledError, match="1f8b"):
            open_archive(io.BytesIO(toz(TEXT)), **kwargs)


# -- the places archivey keeps ---------------------------------------------------------


@pytest.mark.usefixtures("stream_hint")
def test_a_stream_is_recognised_without_its_package(tmp_path: Path) -> None:
    for config in (None, _policy(providers={"archivey"})):
        found = detect_format(io.BytesIO(toz(TEXT)), config=config)
        assert (found.format, found.provider) == (TOZ, OWNER)
    named = tmp_path / "x.tzz"
    named.write_bytes(b"no signature")
    assert detect_format(named).format == TOZ
    for data in (toz(TEXT), toz(_tar(TEXT))):
        with pytest.raises(
            PackageNotInstalledError, match="pip install archivey-toz"
        ) as info:
            open_archive(io.BytesIO(data))
        assert [m.name for m in info.value.missing] == [OWNER]
    availability = format_availability("toz")
    assert availability.support is FormatSupport.NONE
    assert availability.missing == info.value.missing
    assert TOZ in list_known_formats()
    assert TOZ not in list_supported_formats()


@pytest.mark.usefixtures("stream_hint")
def test_the_package_fills_the_place_of_a_stream(site: Path) -> None:
    order = [c.codec for c in codec_registry.stream_codecs()]
    info = _install(site, _package())
    assert (info.formats, info.problems) == ((TOZ,), ())
    assert [c.codec for c in codec_registry.stream_codecs()] == order
    with open_archive(io.BytesIO(toz(_tar(TEXT)))) as archive:
        assert archive.read("a.txt") == TEXT


@pytest.mark.usefixtures("stream_hint")
def test_a_barred_package_s_stream_is_detected_and_refused(site: Path) -> None:
    _install(site, _package())
    config = _policy(providers={"archivey"})
    assert detect_format(io.BytesIO(toz(TEXT)), config=config).format == TOZ
    with pytest.raises(UnsupportedFeatureError):
        open_archive(io.BytesIO(toz(TEXT)), config=config)
    assert "toz_plugin" not in sys.modules


@pytest.mark.usefixtures("stream_hint")
def test_only_the_signals_archivey_knows_are_used(site: Path, tmp_path: Path) -> None:
    manifest = MANIFEST.replace('[".tzz"]', '[".tzz", ".tz2"]').replace(
        '{ offset = 0, hex = "544f5a0001" }',
        '{ offset = 0, hex = "544f5a0001" }, { offset = 0, hex = "544f5a0002" }',
    )
    info = _install(site, _package(manifest))
    assert info.formats == (TOZ,)
    assert len(info.problems) == 2
    assert "0x544f5a0002" in info.problems[0]
    assert "'.tz2'" in info.problems[1]


@pytest.mark.usefixtures("stream_hint")
def test_nobody_else_gets_the_place_of_a_stream(site: Path) -> None:
    info = _install(site, _package(), dist="archivey-other")
    # A call may name it; every other call still says that the package is missing.
    assert (info.status, info.formats) == (ProviderStatus.LOADED, ())
    assert f"because {OWNER} has that format" in info.problems[0]
    with pytest.raises(PackageNotInstalledError, match=OWNER):
        open_archive(io.BytesIO(toz(TEXT)))
    other = FormatPolicy(replace={StreamFormat("toz"): "archivey-other"})
    with open_archive(
        io.BytesIO(toz(TEXT)), config=ArchiveyConfig(formats=other)
    ) as reader:
        assert reader.read(reader.members()[0]) == TEXT

    class Mine(CodecHandler):
        stream_format = StreamFormat("toz")

        def decompressor(self, call: CodecCall) -> Decompressor:
            raise NotImplementedError

        def translate_exception(self, exc: Exception) -> None:
            return None

    with pytest.raises(ArchiveyUsageError, match=OWNER):
        register_codec(Mine)


SHRUNK = shrink_entry("a.txt", TEXT)


def _zip() -> io.BytesIO:
    return io.BytesIO(build_zip([SHRUNK]))


@pytest.mark.usefixtures("method_hint")
def test_a_method_without_its_package_lists_and_is_refused(site: Path) -> None:
    with open_archive(_zip()) as archive:
        (member,) = archive
        assert member.name == "a.txt"
        assert member.compression[0].algo == CompressionAlgorithm("shrink")
        with pytest.raises(PackageNotInstalledError, match="pip install archivey-toz"):
            archive.read(member)


@requires("archivey_legacy_formats")
@pytest.mark.usefixtures("method_hint")
def test_the_package_s_method_decodes_the_members(site: Path) -> None:
    info = _install(site, _package(METHOD_MANIFEST))
    assert (info.status, info.formats) == (ProviderStatus.LOADED, ())
    assert info.methods == (CompressionAlgorithm("shrink"),)
    assert any("shrink (method)" in line for line in _provider_lines([info]))
    with open_archive(_zip()) as archive:
        assert "toz_plugin" not in sys.modules
        assert archive.read("a.txt") == TEXT
    with (
        open_archive(_zip(), config=_policy(providers={"archivey"})) as archive,
        pytest.raises(UnsupportedFeatureError, match="providers= does not list"),
    ):
        archive.read("a.txt")


def test_providers_changes_no_availability(site: Path) -> None:
    # What an install can read, and whose code a call may run, are two questions. The
    # formats include the containers whose members a package's codec may decode.
    _install(site, _package())
    assert TOZ in list_supported_formats()
    barred = _policy(providers={"archivey"})
    for fmt in list_known_formats():
        assert format_availability(fmt, config=barred) == format_availability(fmt)
    assert list_supported_formats(config=barred) == list_supported_formats()


@requires("archivey_legacy_formats")
@pytest.mark.usefixtures("method_hint")
def test_a_bug_in_the_package_s_method_names_the_package(site: Path) -> None:
    """A method's handler has no stream format to look its package up by."""
    broken = """
class Shrink(ShrinkHandler):
    def decompressor(self, call):
        return None
"""
    modules = {"toz_plugin/shrink.py": METHOD.partition("\n\n\n")[0] + "\n\n" + broken}
    _install(site, _package(METHOD_MANIFEST, more=modules))
    with open_archive(_zip()) as archive, pytest.raises(PluginError) as info:
        archive.read("a.txt")
    assert (info.value.plugin, info.value.provider) == ("Shrink", OWNER)


@pytest.mark.usefixtures("method_hint")
def test_a_package_that_was_not_loaded_says_so(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(site, OWNER, _package(METHOD_MANIFEST), points=POINT)
    monkeypatch.setenv(autoload.SWITCH, "0")
    autoload.register_installed(get_registry())
    with (
        open_archive(_zip()) as archive,
        pytest.raises(PackageNotInstalledError, match="load_provider"),
    ):
        archive.read("a.txt")


@pytest.mark.usefixtures("method_hint")
def test_a_package_without_the_method_says_so(site: Path) -> None:
    _install(site, _package())
    with (
        open_archive(_zip()) as archive,
        pytest.raises(PackageNotInstalledError, match="has no method 'shrink'"),
    ):
        archive.read("a.txt")


def test_the_manifest_s_signature_starts_a_further_stream(site: Path) -> None:
    """A handler that leaves ``magic`` at its default still has each joined stream read:
    the signature the manifest gives starts one."""
    _install(site, _package())
    joined = toz(b"hello ") + toz(b"world")
    with open_stream(io.BytesIO(joined)) as stream:
        assert stream.read() == b"hello world"
    with open_archive(io.BytesIO(joined)) as archive:
        (member,) = archive
        assert archive.read(member) == b"hello world"


@pytest.mark.parametrize(
    ("line", "refused"),
    [("checks_content = True", True), ("concatenated = False", False)],
)
def test_a_further_stream_s_signature_cannot_start_with_a_zero(
    site: Path, line: str, refused: bool
) -> None:
    """The rule ``register_codec`` applies to ``magic`` holds for the manifest's
    signatures: zeros after a stream are padding, so such a stream would be lost."""
    manifest = MANIFEST.replace("544f5a0001", "004f5a0001")
    codec = CODEC.replace("checks_content = True", line)
    _install(site, _package(manifest, codec=codec))
    data = b"\0OZ\0\1" + bz2.compress(TEXT)
    if refused:
        with pytest.raises(PackageNotInstalledError, match="cannot start with a zero"):
            open_stream(io.BytesIO(data)).read()
    else:
        assert open_stream(io.BytesIO(data)).read() == TEXT


def test_the_manifest_s_speedups_reach_the_native_decoder(site: Path) -> None:
    codec = """
import bz2

from archivey.formats import CodecHandler
from archivey.types import StreamFormat


class Decoder:
    def __init__(self, *, libraries):
        assert libraries == ("toz_fast",)
        self._decoder = bz2.BZ2Decompressor()

    def decompress(self, data, max_length=-1):
        return self._decoder.decompress(data, max_length)

    needs_input = property(lambda self: self._decoder.needs_input)
    eof = property(lambda self: self._decoder.eof)
    unused_data = property(lambda self: self._decoder.unused_data)


class TozHandler(CodecHandler):
    stream_format = StreamFormat("toz")
    native = "toz_plugin.codec:Decoder"

    def decompressor(self, call):
        return call.native(optional=True)

    def translate_exception(self, exc):
        return None
"""
    files = _package(MANIFEST + 'speedups = ["toz_fast"]\n', codec=codec)
    _install(site, {**files, "toz_fast.py": 'TAG = "fast"\n'})
    with open_stream(io.BytesIO(bz2.compress(TEXT)), format="toz") as stream:
        assert stream.read() == TEXT
