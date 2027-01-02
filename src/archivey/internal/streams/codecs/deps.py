"""The optional packages the codecs use, found once and read at call time.

Codec modules read these as ``deps.zstd`` and so on, never ``from deps import zstd``, so a
test that patches a name here reaches every codec.
"""

from __future__ import annotations

import importlib.util
import sys

from archivey.internal.streams.lazy_optional import LazyOptional
from archivey.types import OptionalLibrary


# Each package is only looked up here, and imported when a stream needs it, so a package
# that a call's policy turns off is never imported for that call. Several have no type
# stubs and are absent in the core-only environment. Absence becomes a clear
# PackageNotInstalledError when the corresponding codec is opened.
def _zstd() -> LazyOptional:
    """Stdlib ``compression.zstd`` (3.14+) or ``backports.zstd`` (older Pythons)."""
    if sys.version_info < (3, 14):
        return LazyOptional(OptionalLibrary.BACKPORTS_ZSTD)
    # The wrapper is always there; a Python built without libzstd has no ``_zstd``.
    built = importlib.util.find_spec("_zstd") is not None
    return LazyOptional(OptionalLibrary.COMPRESSION_ZSTD, present=built)


# One zstd module per process, ``zstd.name``: turning it off
# (``FormatPolicy._libraries_off``) turns zstd off, and excluding the other name changes
# nothing. backports.zstd does not install on 3.14 and later, so the two are not found
# together.
zstd = _zstd()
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


# Loaded only to see that they import, since archivey-compressors' own code imports the
# decoders. Two modules of one package: ``import lz4`` alone loads neither, and a raw
# block needs no ``lz4.frame``.
_LZ4_PRESENT = False if unused_reason(OptionalLibrary.LZ4) else None
lz4 = LazyOptional(OptionalLibrary.LZ4, module="lz4.frame", present=_LZ4_PRESENT)
lz4_block = LazyOptional(OptionalLibrary.LZ4, module="lz4.block", present=_LZ4_PRESENT)
brotli = LazyOptional(OptionalLibrary.BROTLI)
# compress-utils: only an accelerator, since LZO1X decodes in Python without it. It
# keeps the GIL disabled (0.12.1, measured 2026-11-17 on 3.14t); lazy so that a
# program that never reads LZO does not load it.
compress_utils = LazyOptional(OptionalLibrary.COMPRESS_UTILS)
# bzip3 is imported as ``bz3``. Releases before 0.1.11 give a crafted block's missing
# bytes from uninitialized memory (dev-docs/formats/bzip3.md §4).
bzip3 = LazyOptional(
    OptionalLibrary.BZIP3,
    minimum=(0, 1, 11),
    distribution="bzip3",
    why_minimum="can return leftover memory as file data",
)
# pyppmd before 1.3.3 can crash the process on damaged or crafted data
# (dev-docs/known-issues.md), and archivey decodes with it in this process.
PYPPMD_MINIMUM = (1, 3, 3)
pyppmd = LazyOptional(
    OptionalLibrary.PYPPMD,
    minimum=PYPPMD_MINIMUM,
    why_minimum="can crash on damaged data",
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
# Snappy (``.sz``): the raw-block decoder and the CRC-32C packages. All optional, as
# the Python decoder and CRC need nothing; lazy, as none has been measured to keep the
# GIL disabled on a free-threaded build.
snappy_libraries: dict[OptionalLibrary, LazyOptional] = {
    OptionalLibrary.COMPRESS_UTILS: compress_utils,
    OptionalLibrary.GOOGLE_CRC32C: LazyOptional(OptionalLibrary.GOOGLE_CRC32C),
    OptionalLibrary.CRC32C: LazyOptional(OptionalLibrary.CRC32C),
}
