"""The optional packages a codec decodes faster with, for ``FormatAvailability.faster_with``.

Each package here only speeds a decode up: without it archivey decodes the same data
in Python, or with the standard library, and gets the same bytes. So none of them can
make a format unreadable, and ``format_availability`` lists an absent one in
``faster_with``, never in ``missing``.

A codec reports them through :meth:`StreamCodec.missing_speedups
<archivey.internal.streams.codecs.base.StreamCodec.missing_speedups>`, which calls
:func:`missing_speedup` once per job: Snappy has two, its block decoder and its CRC.
"""

from __future__ import annotations

import platform
import sys
import sysconfig
from importlib.machinery import PathFinder
from importlib.util import find_spec

from archivey.config import AcceleratorMode, ArchiveyConfig, ProcessIsolation
from archivey.internal.excluded_libraries import (
    LibrariesOff,
    as_reported,
)
from archivey.internal.streams.codecs import deps
from archivey.internal.streams.codecs.rapidgzip_select import rapidgzip_requirement
from archivey.types import MissingComponent, OptionalLibrary

RECOMMENDED_HINT = "pip install archivey[recommended]"


def _cpython() -> bool:
    return sys.implementation.name == "cpython"


def _speedups_have_wheels() -> bool:
    """Whether archivey-speedups has a wheel for this machine, so ``[recommended]``
    installs it: the marker in pyproject.toml, which a test compares with this."""
    machine = platform.machine()
    return _cpython() and (
        sys.platform == "darwin"
        or (sys.platform == "win32" and machine in ("AMD64", "ARM64"))
        or (sys.platform == "linux" and machine in ("x86_64", "aarch64"))
    )


def _speedups_install() -> bool:
    """Whether archivey-speedups can be installed here at all, from source included:
    not on PyPy, nor on free-threaded Python 3.13, which PyO3 refuses."""
    free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
    return _cpython() and not (free_threaded and sys.version_info < (3, 14))


def rapidgzip_speedup() -> MissingComponent:
    """rapidgzip: parallel decoding of large gzip, zlib, DEFLATE and bzip2 data. The
    component its ``AcceleratorMode.ON`` error names, so the two cannot drift."""
    return rapidgzip_requirement()


def speedups_speedup(used_for: str) -> MissingComponent:
    """archivey-speedups: Rust LZO1X and Snappy, its CRC-32C included."""
    hint = (
        RECOMMENDED_HINT if _speedups_have_wheels() else "pip install archivey-speedups"
    )
    return MissingComponent(OptionalLibrary.ARCHIVEY_SPEEDUPS, hint, (used_for,))


def compress_utils_speedup(used_for: str) -> MissingComponent:
    """compress-utils: native LZO1X and Snappy block decoding. In no extra."""
    return MissingComponent(
        OptionalLibrary.COMPRESS_UTILS, "pip install compress-utils", (used_for,)
    )


def crc32c_speedup() -> MissingComponent:
    """google-crc32c: a native CRC-32C for Snappy chunks. In no extra."""
    return MissingComponent(
        OptionalLibrary.GOOGLE_CRC32C, "pip install google-crc32c", ("snappy crc",)
    )


def speedups_can_decode(module: str, excluded: LibrariesOff) -> bool:
    """Whether archivey-speedups is installed with ``module`` and ``excluded`` leaves it
    on: 0.1.0 has ``lzo1x`` and not ``snappy``. Looks for the module's file, since
    listing formats must not import the package. So it does not see a kernel's
    revision, which only an import tells; that is enough while the kernels asked about
    here need revision 1 (``MIN_REVISIONS``)."""
    installed = deps.archivey_speedups
    if installed.name in excluded or not installed.available():
        return False
    package = find_spec(str(OptionalLibrary.ARCHIVEY_SPEEDUPS))
    return package is not None and (
        PathFinder.find_spec(
            f"{package.name}.{module}", package.submodule_search_locations
        )
        is not None
    )


def _speedups_option(
    module: str, used_for: str, excluded: LibrariesOff
) -> tuple[tuple[MissingComponent, deps.LazyOptional], ...]:
    """archivey-speedups as the first way to speed up what its ``module`` decodes. A
    version without the module counts as absent, since the advice upgrades it. Not
    offered where it cannot be installed."""
    package = deps.archivey_speedups
    if package.name not in excluded and not speedups_can_decode(module, excluded):
        if not _speedups_install():
            return ()
        package = deps.LazyOptional(OptionalLibrary.ARCHIVEY_SPEEDUPS, present=False)
    return ((speedups_speedup(used_for), package),)


def crc32c_fallback_speedup() -> MissingComponent:
    """crc32c: a native CRC-32C for Snappy chunks, used when google-crc32c is not."""
    return MissingComponent(
        OptionalLibrary.CRC32C, "pip install crc32c", ("snappy crc",)
    )


def missing_snappy_native(
    excluded: LibrariesOff,
) -> tuple[MissingComponent, ...]:
    """Snappy's two jobs: the raw-block decoder, faster with archivey-speedups or
    compress-utils, and the CRC-32C, faster with any of three packages. Without them
    both run in Python. archivey-speedups does both, so it is reported once."""
    libraries = deps.snappy_libraries
    blocks = missing_speedup(
        (
            *_speedups_option("snappy", "snappy", excluded),
            (
                compress_utils_speedup("snappy"),
                libraries[OptionalLibrary.COMPRESS_UTILS],
            ),
        ),
        excluded,
    )
    crc = missing_speedup(
        (
            *_speedups_option("snappy", "snappy", excluded),
            (crc32c_speedup(), libraries[OptionalLibrary.GOOGLE_CRC32C]),
            (crc32c_fallback_speedup(), libraries[OptionalLibrary.CRC32C]),
        ),
        excluded,
    )
    return blocks if blocks == crc else blocks + crc


def accelerator_used(mode: AcceleratorMode, config: ArchiveyConfig) -> bool:
    """Whether ``config`` would ever decode through rapidgzip with ``mode`` (its
    ``use_rapidgzip``), were it installed: not under ``OFF``,
    and not under ``ProcessIsolation.NONE``, since rapidgzip runs only in a child."""
    return (
        mode is not AcceleratorMode.OFF
        and config.process_isolation is not ProcessIsolation.NONE
    )


def missing_rapidgzip(
    excluded: LibrariesOff,
    mode: AcceleratorMode,
    config: ArchiveyConfig,
) -> tuple[MissingComponent, ...]:
    """rapidgzip, for the deflate family and bzip2 (``mode`` = ``use_rapidgzip``). It
    decodes large data in parallel, in a child process, so a config that never starts
    one has nothing to gain from it."""
    if not accelerator_used(mode, config):
        return ()
    return missing_speedup(((rapidgzip_speedup(), deps.rapidgzip),), excluded)


def missing_lzo_native(
    excluded: LibrariesOff,
) -> tuple[MissingComponent, ...]:
    """archivey-speedups or compress-utils, for ``.lzo`` files and raw LZO1X blocks.
    Without them, LZO1X decodes in Python, 20 to 30 times slower."""
    return missing_speedup(
        (
            *_speedups_option("lzo1x", "lzo", excluded),
            (compress_utils_speedup("lzo"), deps.compress_utils),
        ),
        excluded,
    )


def missing_speedup(
    options: tuple[tuple[MissingComponent, deps.LazyOptional], ...],
    excluded: LibrariesOff,
) -> tuple[MissingComponent, ...]:
    """One job's speed-up: ``()`` when any package in ``options`` is installed and
    left on by ``excluded``. Any one is enough: Snappy's CRC-32C comes
    from google-crc32c or crc32c. Looks each package up without importing it.

    Otherwise the first package ``excluded`` leaves on is reported, with its install
    hint: installing it would help. When ``excluded`` turns every one off, the first
    is reported with the policy as its reason, as a ``missing`` entry is.
    """
    if any(p.available() and p.name not in excluded for _, p in options):
        return ()
    for component, package in options:
        if package.name not in excluded:
            return (component,)
    return (as_reported(options[0][0], excluded),)
