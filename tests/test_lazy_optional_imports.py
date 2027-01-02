"""An optional package is imported only when a stream needs it and the policy allows it.

On a free-threaded CPython, importing an extension module that has not declared
free-thread support re-enables the GIL for the whole process. pyppmd, inflate64, brotli
and rapidgzip are such modules. A caller also turns a package off to keep its native
code out of the process. So ``codecs/deps.py`` finds every package without importing it,
and imports it only when a stream needs it (``LazyOptional``). These tests run a
fresh interpreter, because this pytest process has imported them already.
"""

from __future__ import annotations

import bz2
import importlib.metadata
import importlib.util
import io
import logging
import os
import subprocess
import sys
import sysconfig
import textwrap
from pathlib import Path

import pytest

import archivey
from archivey import open_stream
from archivey.exceptions import PackageNotInstalledError, ResourceLimitError
from archivey.internal.config import AcceleratorMode, StreamConfig
from archivey.internal.streams import codecs
from archivey.internal.streams.codecs import Codec, deps
from archivey.internal.streams.codecs.deps import LazyOptional
from archivey.internal.streams.codecs.registry import stream_codec
from archivey.types import ArchiveFormat, ContainerFormat, OptionalLibrary, StreamFormat
from tests.conftest import has_package, importorskip, requires, requires_for

_GIL_REENABLING = ("pyppmd", "inflate64", "brotli", "rapidgzip")

_FIXTURES = Path(__file__).parent / "fixtures"

_PROBE = textwrap.dedent(
    """
    import sys
    import archivey
    from archivey.core import list_supported_formats

    list_supported_formats()
    print("imported=" + ",".join(m for m in {names!r} if m in sys.modules))
    print(sys._is_gil_enabled() if hasattr(sys, "_is_gil_enabled") else "n/a")
    """
)


@pytest.mark.parametrize("package", ["compress_utils", "archivey_speedups"])
def test_import_and_format_listing_do_not_import_a_decoder(package: str) -> None:
    """These keep the GIL disabled, but are imported only when they decode something, so
    a program that never needs them does not load them (``deps.py``)."""
    importorskip(package)
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            _PROBE.format(names=(package,)),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "imported=\n" in proc.stdout, proc.stdout


def test_a_listing_does_not_import_the_package_that_stands_in_for_pyppmd_and_brotli() -> (
    None
):
    """archivey-speedups alone decodes PPMd and Brotli, as ``[recommended]`` installs it,
    so a listing asks for it. It finds the package without importing it."""
    importorskip("archivey_speedups")
    probe = textwrap.dedent(
        """
        import sys
        from archivey import format_availability
        from archivey.internal.streams.codecs import Codec, deps, is_codec_available
        from archivey.types import ArchiveFormat, OptionalLibrary

        for hook in ("pyppmd", "brotli"):
            setattr(deps, hook, deps.LazyOptional(hook, present=False))
        format_availability(ArchiveFormat.SEVEN_Z)
        off = frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
        for codec in CODECS:
            codec = Codec[codec]
            print(is_codec_available(codec), is_codec_available(codec, off))
        print("archivey_speedups" in sys.modules)
        """
    )
    codecs_to_ask = ["PPMD"]
    if has_package("archivey_compressors"):
        codecs_to_ask.append("BROTLI")
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            probe.replace("CODECS", repr(codecs_to_ask)),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    expected = ["True False"] * len(codecs_to_ask) + ["False"]
    assert proc.stdout.splitlines() == expected


def test_import_and_format_listing_do_not_import_gil_reenabling_packages() -> None:
    # ``find_spec``, not ``has_package``: the claim is that archivey never imports
    # these, which holds for an installed package it does not use (under PyPy) too.
    installed = [m for m in _GIL_REENABLING if importlib.util.find_spec(m)]
    if not installed:
        # The free-threaded CI job sets this on the step that installs them, so that
        # step cannot pass by skipping.
        if os.environ.get("ARCHIVEY_EXPECT_GIL_REENABLING_PACKAGES"):
            pytest.fail(f"none of {_GIL_REENABLING} is installed")
        pytest.skip(
            f"none of {_GIL_REENABLING} is installed; nothing to leave unimported"
        )
    proc = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", _PROBE.format(names=_GIL_REENABLING)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    imported, gil = proc.stdout.strip().splitlines()
    assert imported == "imported=", f"importing archivey {imported}"
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        assert gil == "False", "importing archivey re-enabled the GIL"


_READ_ALL_PROBE = textwrap.dedent(
    """
    import sys
    import archivey
    from archivey import ArchiveyConfig, FormatPolicy
    from archivey.internal.open_names import core_names
    from archivey.types import OptionalLibrary

    def optional():
        # Python's own modules may import ``compression.zstd`` (``shutil`` does).
        return {{
            str(name)
            for name in core_names(OptionalLibrary)
            if str(name) in sys.modules and name != "compression.zstd"
        }}

    print("import:", sorted(optional()))
    config = ArchiveyConfig(formats=FormatPolicy(only_libraries={allowed}))
    read = 0
    for path in {paths!r}:
        try:
            with archivey.open_archive(path, config=config) as archive:
                for member in archive.members():
                    if member.is_file:
                        try:
                            archive.read(member)
                            read += 1
                        except archivey.ArchiveyError:
                            pass
        except archivey.ArchiveyError:
            pass
    assert read > 20, read
    print("read:", sorted(optional()))
    """
)


def _optional_packages_read_with(allowed: str) -> list[str]:
    """What a fresh interpreter has imported of the optional packages after importing
    archivey, and after reading the archives of ``fixtures/`` with ``only_libraries=``."""
    paths = sorted(
        str(path)
        for folder in ("sevenzip", "rar", "external")
        for path in (_FIXTURES / folder).rglob("*")
        if path.is_file() and path.stat().st_size < 100_000
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "ignore",
            "-c",
            _READ_ALL_PROBE.format(paths=paths, allowed=allowed),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip().splitlines()


def test_a_turned_off_package_is_never_imported() -> None:
    """Neither ``import archivey`` nor a read imports a package the policy turns off,
    whatever the archive asks for."""
    assert _optional_packages_read_with("set()") == ["import: []", "read: []"]


def test_the_same_read_imports_the_packages_that_are_on() -> None:
    """The archives of the test above do need optional packages."""
    if not has_package("cryptography"):
        pytest.skip("needs cryptography")
    imported, read = _optional_packages_read_with("{'cryptography'}")
    assert (imported, read) == ("import: []", "read: ['cryptography']")


def test_lazy_optional_looks_up_without_importing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lazy = codecs.deps.LazyOptional("archivey_no_such_package")
    assert not lazy.available()
    assert lazy.load() is None
    assert lazy.loaded() is None

    name = "archivey_lazy_optional_stub"
    (tmp_path / f"{name}.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    present = codecs.deps.LazyOptional(name)
    assert present.available()
    assert present.loaded() is None
    assert name not in sys.modules
    module = present.load()
    assert module is not None and module is sys.modules[name]
    assert present.loaded() is module


@pytest.mark.parametrize(
    ("installed", "used"),
    [("1.3.1", False), ("1.3", False), ("1.3.3", True), ("1.3.3.post1", True)]
    + [("1.3.3rc1", False), ("1.3.3.dev0", False), ("1.3.4a1", True)]
    + [("1.10.0", True), ("2.0.0", True), ("unknown", True), ("", True), (None, True)],
)
def test_lazy_optional_reads_an_older_release_as_absent(
    installed: str | None,
    used: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A package without metadata (a frozen application), or whose metadata names no
    version, is used as it is."""
    name = "archivey_old_optional_stub"
    (tmp_path / f"{name}.py").write_text("")
    if installed is not None:
        info = tmp_path / f"{name}-{installed}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\n"
            + (f"Version: {installed}\n" if installed else "")
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    lazy = codecs.deps.LazyOptional(name, minimum=(1, 3, 3))
    assert lazy.available() is used
    assert lazy.too_old() == ("" if used else installed)
    assert (lazy.load() is not None) is used


def _old(
    monkeypatch: pytest.MonkeyPatch, lazy: codecs.deps.LazyOptional, version: str
) -> None:
    """Make ``lazy`` find ``version`` installed."""
    monkeypatch.setattr(lazy, "_present", False)
    monkeypatch.setattr(lazy, "_too_old", version)
    monkeypatch.setattr(lazy, "_module", None)


def test_an_old_pyppmd_is_refused_with_its_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It can crash the process, so PPMd data is refused and says what to upgrade."""
    if deps.unused_reason(OptionalLibrary.PYPPMD):
        pytest.skip("archivey does not use pyppmd here, whatever its version")
    _old(monkeypatch, codecs.deps.pyppmd, "1.3.1")
    excluded = frozenset({OptionalLibrary.ARCHIVEY_SPEEDUPS})
    codec = stream_codec(Codec.PPMD)
    assert not codec.available(excluded)
    missing = codec.requirement_under(excluded)
    assert missing is not None
    assert missing.reason == (
        "archivey needs pyppmd 1.3.3 or newer, and pyppmd 1.3.1, which can crash on "
        "damaged data, is installed: run pip install 'pyppmd>=1.3.3'"
    )


@requires("archivey_compressors")
def test_an_old_bzip3_is_refused_with_its_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It can return uninitialized memory as file data. Its import name, ``bz3``, is not
    its name on PyPI, which is where its version is read."""
    _old(monkeypatch, codecs.deps.bzip3, "0.1.10")
    codec = stream_codec(Codec.BZIP3)
    assert not codec.available(frozenset())
    missing = codec.requirement_under(frozenset())
    assert missing is not None
    assert missing.reason == (
        "archivey needs bzip3 0.1.11 or newer, and bzip3 0.1.10, which can return "
        "leftover memory as file data, is installed: run pip install 'bzip3>=0.1.11'"
    )
    with pytest.raises(PackageNotInstalledError, match=r"bzip3 0\.1\.10"):
        open_stream(
            io.BytesIO(b"BZ3v1" + bytes(20)),
            format=ArchiveFormat(ContainerFormat.RAW_STREAM, StreamFormat("bz3")),
        ).read()


@requires("bz3")
def test_bzip3s_version_is_read_by_its_name_on_pypi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lazy = codecs.deps.LazyOptional(
        OptionalLibrary.BZIP3, minimum=(99,), distribution="bzip3"
    )
    assert lazy.too_old() == importlib.metadata.version("bzip3")


@pytest.fixture
def broken_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """A package that ``find_spec`` finds and that raises when imported."""
    name = "archivey_broken_optional_stub"
    (tmp_path / name).mkdir()
    (tmp_path / name / "__init__.py").write_text(
        "raise OSError('libstdc++.so.6: cannot open shared object file')\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    return name


def test_lazy_optional_treats_a_failed_import_as_absent(
    broken_package: str, caplog: pytest.LogCaptureFixture
) -> None:
    lazy = codecs.deps.LazyOptional(broken_package)
    assert lazy.available()
    with caplog.at_level(logging.WARNING, logger="archivey.streams"):
        assert lazy.load() is None
        assert lazy.load() is None
    assert lazy.loaded() is None
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1, messages
    assert "failed to import" in messages[0] and "libstdc++" in messages[0]


def test_bzip2_auto_falls_back_when_the_child_cannot_import_rapidgzip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rapidgzip's bzip2 decoder runs in a child process, so a rapidgzip that fails to
    import fails there, as a start failure: ``AUTO`` reads with the standard library and
    ``ON`` raises ``ResourceLimitError``. This process never imports it."""
    stub = tmp_path / "stub" / "rapidgzip"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text(
        "raise ImportError('libstdc++.so.6: cannot open shared object file')\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(stub.parent))
    monkeypatch.setattr(
        codecs.deps, "rapidgzip", codecs.deps.LazyOptional("rapidgzip", present=True)
    )
    monkeypatch.setattr(codecs.rapidgzip_select, "_child_fallback_warned", set())
    # The stub fails at import before any rapidgzip code runs, so PyPy, where archivey
    # otherwise never starts the child, takes the same path.
    monkeypatch.setattr(codecs.deps, "UNDER_PYPY", False)
    data = b"hello bzip2 " * 1000
    auto = StreamConfig(seekable=True)
    assert auto.use_indexed_bzip2 is AcceleratorMode.AUTO
    with codecs.open_codec_stream(
        codecs.Codec.BZIP2, io.BytesIO(bz2.compress(data)), config=auto
    ) as stream:
        assert stream.read() == data

    on = StreamConfig(seekable=True, use_indexed_bzip2=AcceleratorMode.ON)
    with pytest.raises(ResourceLimitError, match="cannot import rapidgzip"):
        codecs.open_codec_stream(
            codecs.Codec.BZIP2, io.BytesIO(bz2.compress(data)), config=on
        )


@requires_for("archivey_dmg", "dmg")
@requires_for("archivey_compressors", "lz4", "brotli")
@pytest.mark.parametrize(
    ("package", "code", "expected"),
    [
        pytest.param(
            "lz4",
            """
            import io, archivey
            data = io.BytesIO(bytes.fromhex("04224d18") + bytes(16))
            for attempt in range(2):
                try:
                    archivey.open_stream(data, format="lz4").read()
                except archivey.PackageNotInstalledError as exc:
                    print([str(m.name) for m in exc.missing])
            """,
            "['lz4']",
            marks=pytest.mark.skipif(
                sys.implementation.name == "pypy", reason="lz4 is not used there"
            ),
            id="lz4",
        ),
        pytest.param(
            "lz4/frame",
            """
            import io, archivey
            data = io.BytesIO(bytes.fromhex("04224d18") + bytes(16))
            for attempt in range(2):
                try:
                    archivey.open_stream(data, format="lz4").read()
                except archivey.PackageNotInstalledError as exc:
                    print([str(m.name) for m in exc.missing])
            """,
            "['lz4']",
            marks=pytest.mark.skipif(
                sys.implementation.name == "pypy", reason="lz4 is not used there"
            ),
            id="lz4-frame",
        ),
        pytest.param(
            "lz4/block",
            """
            import io, archivey
            data = io.BytesIO(b"mozLz40\\0" + bytes(16))
            for attempt in range(2):
                try:
                    archivey.open_stream(data, format="mozlz4").read()
                except archivey.PackageNotInstalledError as exc:
                    print([str(m.name) for m in exc.missing])
            """,
            "['lz4']",
            marks=pytest.mark.skipif(
                sys.implementation.name == "pypy", reason="lz4 is not used there"
            ),
            id="lz4-block",
        ),
        pytest.param(
            "brotli",
            """
            import io, archivey
            for attempt in range(2):
                try:
                    archivey.open_stream(io.BytesIO(b"\\x0b"), format="br").read()
                except archivey.PackageNotInstalledError as exc:
                    print([str(m.name) for m in exc.missing])
            """,
            "['brotli']",
            marks=pytest.mark.skipif(
                has_package("archivey_speedups"), reason="its kernel reads brotli"
            ),
            id="brotli",
        ),
        pytest.param(
            "backports/zstd",
            """
            import io, archivey
            data = io.BytesIO(bytes.fromhex("28b52ffd") + bytes(16))
            for attempt in range(2):
                try:
                    archivey.open_stream(data, format="zst").read()
                except archivey.PackageNotInstalledError as exc:
                    print([str(m.name) for m in exc.missing])
            """,
            "['backports.zstd']",
            marks=pytest.mark.skipif(
                sys.version_info >= (3, 14), reason="zstd is in the standard library"
            ),
            id="zstd",
        ),
        pytest.param(
            "brokenlib",
            """
            import archivey
            from archivey.core import list_supported_formats
            from archivey.formats import CodecHandler, register_codec
            from archivey.types import StreamFormat

            class Handler(CodecHandler):
                stream_format = StreamFormat("toyb")
                requires = ("brokenlib",)
                def decompressor(self, call):
                    raise NotImplementedError

            register_codec(Handler)
            formats = list_supported_formats()
            print(archivey.ArchiveFormat.ZIP in formats, len(formats) > 5)
            """,
            "True True",
            id="plugin-requires",
        ),
        *(
            pytest.param(
                "cryptography",
                f"""
                import archivey
                archive = {str(_FIXTURES / fixture)!r}
                passwords = ["password", "header_password"]
                for attempt in range(2):
                    try:
                        with archivey.open_archive(archive, password=passwords) as r:
                            for member in r.members():
                                if member.is_file:
                                    r.read(member)
                    except archivey.PackageNotInstalledError as exc:
                        print([str(m.name) for m in exc.missing])
                """,
                "['cryptography']",
                id=f"aes-{fixture.rpartition('.')[2]}",
            )
            for fixture in (
                "rar/encrypted_header__.rar",
                "sevenzip/encrypted_link.7z",
                "external/aes_ae1_pyzipper036.zip",
                "external/dmg_hdiutil/hfs-UDZO-AES-128.dmg",
            )
        ),
    ],
)
def test_a_package_whose_import_raises_any_exception_reads_as_absent(
    package: str, code: str, expected: str, tmp_path: Path
) -> None:
    """A build for another ABI, or a half-removed install, need not raise
    ``ImportError``. The caller gets the answer for a missing package, and one
    warning."""
    broken = tmp_path / "broken" / package
    broken.mkdir(parents=True)
    if broken.parent != tmp_path / "broken":
        # An installed `backports` with an `__init__.py` (backports.zstd 1.0.0 has one)
        # wins over a folder without one, wherever each is on sys.path.
        (broken.parent / "__init__.py").touch()
    (broken / "__init__.py").write_text("raise RuntimeError('broken build')")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            f"import sys; sys.path.insert(0, {str(tmp_path / 'broken')!r})\n"
            + textwrap.dedent(code),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == expected
    assert proc.stderr.count("is installed but failed to import") == 1


def test_an_lz4_stream_needs_both_lz4_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    # A legacy frame decodes through ``lz4.block``, so a build that lacks only that
    # module is missing before the stream says which kind it is.
    frame = importorskip("lz4.frame")
    data = frame.compress(b"payload")
    with archivey.open_stream(io.BytesIO(data), format="lz4") as stream:
        assert stream.read() == b"payload"
    monkeypatch.setattr(
        deps,
        "lz4_block",
        LazyOptional(OptionalLibrary.LZ4, module="lz4.no_such_module", present=True),
    )
    with pytest.raises(archivey.PackageNotInstalledError) as caught:
        archivey.open_stream(io.BytesIO(data), format="lz4").read()
    assert [missing.name for missing in caught.value.missing] == [OptionalLibrary.LZ4]
