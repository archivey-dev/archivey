"""The optional packages the codecs use, found once and read at call time.

Codec modules read these as ``deps.zstd`` and so on, never ``from deps import zstd``, so a
test that patches a name here reaches every codec.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

from archivey.internal.streams.lazy_optional import LazyOptional, warn_import_failed
from archivey.types import OptionalLibrary


# Optional packages: resolved once via importlib (rather than static imports) because
# several of these have no type stubs and are absent in the core-only environment. Absence
# becomes a clear PackageNotInstalledError when the corresponding codec is opened.
def _optional(name: str) -> ModuleType | None:
    try:
        return importlib.import_module(name)
    except ImportError:  # pragma: no cover - runs in the core-only CI leg
        return None
    except Exception as exc:  # noqa: BLE001 - any import failure means absent
        warn_import_failed(name, exc)
        return None


def _optional_zstd() -> tuple[ModuleType | None, OptionalLibrary | None]:
    """Stdlib ``compression.zstd`` (3.14+) or ``backports.zstd`` (older Pythons), and
    which of the two it is."""
    for name in (OptionalLibrary.COMPRESSION_ZSTD, OptionalLibrary.BACKPORTS_ZSTD):
        try:
            return importlib.import_module(name), name
        except ImportError:
            continue
        except Exception as exc:  # noqa: BLE001 - any import failure means absent
            warn_import_failed(name, exc)
    return None, None


# One zstd module per process: turning it off (``FormatPolicy._libraries_off``) turns
# zstd off, and excluding the other name changes nothing. backports.zstd does not
# install on 3.14 and later, so the two are not found together.
zstd, zstd_library = _optional_zstd()
# Packages archivey does not use under PyPy, with why. It reads as if they were absent, and
# the reason replaces the install advice wherever a missing package is reported
# (``MissingComponent.reason``). dev-docs/known-issues.md has the symptoms, the versions
# measured and the upstream status. tests/conftest.py keeps its own copy of these names
# (``UNUSED_UNDER_PYPY``), because it must block the imports before archivey loads.
UNDER_PYPY = sys.implementation.name == "pypy"
_UNUSED_UNDER_PYPY: dict[OptionalLibrary, str] = {
    OptionalLibrary.LZ4: (
        "archivey does not use lz4 under PyPy, where its frame decoder crashes the interpreter"
    ),
    OptionalLibrary.PYPPMD: (
        "archivey does not use pyppmd under PyPy, where it returns PPMd data cut short"
    ),
    OptionalLibrary.RAPIDGZIP: (
        "archivey does not use rapidgzip under PyPy, where it misreads valid streams"
    ),
    OptionalLibrary.INFLATE64: (
        "archivey does not use inflate64 under PyPy, where it decodes larger "
        "Deflate64 input wrong or crashes the interpreter"
    ),
}


def unused_reason(package: OptionalLibrary) -> str:
    """Why archivey does not use ``package`` on this interpreter although it may be
    installed, or ``""`` when it uses it whenever it is installed."""
    return _UNUSED_UNDER_PYPY.get(package, "") if UNDER_PYPY else ""


_LZ4_UNUSED = bool(unused_reason(OptionalLibrary.LZ4))
lz4_frame = None if _LZ4_UNUSED else _optional("lz4.frame")
# Not tried after a failed ``lz4.frame``: one package, reported once.
lz4_block = None if lz4_frame is None else _optional("lz4.block")
brotli = LazyOptional(OptionalLibrary.BROTLI)
# compress-utils: only an accelerator, since LZO1X decodes in Python without it. It
# keeps the GIL disabled (0.12.1, measured 2026-11-17 on 3.14t); lazy so that a
# program that never reads LZO does not load it.
compress_utils = LazyOptional(OptionalLibrary.COMPRESS_UTILS)
# bzip3 (imported as ``bz3``): decoded in a child process unless isolation is NONE, so
# this process imports it only then.
bzip3 = LazyOptional(OptionalLibrary.BZIP3)
pyppmd = LazyOptional(
    OptionalLibrary.PYPPMD,
    present=False if unused_reason(OptionalLibrary.PYPPMD) else None,
)
inflate64 = LazyOptional(
    OptionalLibrary.INFLATE64,
    present=False if unused_reason(OptionalLibrary.INFLATE64) else None,
)
# rapidgzip runs in a child process for every codec it decodes (gzip, zlib, raw deflate
# and bzip2), so this process only needs to know it is installed. bzip2 uses rapidgzip's
# bundled IndexedBzip2File, never the separate indexed_bzip2 package: the two loaded into
# one process corrupt the heap on macOS (ADR 0008). Under PyPy it reads as absent, so
# ``ON`` raises the PackageNotInstalledError of an absent package and ``AUTO`` stays
# quiet; ``rapidgzip_child_unavailable_reason`` keeps refusing a child there as well.
rapidgzip = LazyOptional(
    OptionalLibrary.RAPIDGZIP,
    present=False if unused_reason(OptionalLibrary.RAPIDGZIP) else None,
)
# archivey-speedups: Rust versions of archivey's own Python decoders, used through
# ``archivey.internal.kernels``. Its module declares ``gil_used = false``; lazy so that a
# program that never needs one of its kernels does not load it.
archivey_speedups = LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS)
# Snappy (``.sz``): the raw-block decoders and the CRC-32C packages. All optional, as
# the Python decoder and CRC need nothing; lazy, as none has been measured to keep the
# GIL disabled on a free-threaded build.
snappy_libraries: dict[OptionalLibrary, LazyOptional] = {
    OptionalLibrary.COMPRESS_UTILS: compress_utils,
    OptionalLibrary.CRAMJAM: LazyOptional(OptionalLibrary.CRAMJAM),
    OptionalLibrary.GOOGLE_CRC32C: LazyOptional(OptionalLibrary.GOOGLE_CRC32C),
    OptionalLibrary.CRC32C: LazyOptional(OptionalLibrary.CRC32C),
}
