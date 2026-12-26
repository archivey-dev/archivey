"""What archivey keeps in code of the codecs its own packages decode.

A row of ``format_table.CORE_CODECS`` with a ``package`` is data: the name, the magic
and the extensions. Some of these codecs need more than data, on every install and
before any code of the package runs:

- the library one decodes with (lz4, brotli, bzip3), with the extra that installs it and
  whether archivey can use it here. The library is looked up as archivey looks up its
  own (``deps``): never by importing one that would re-enable the GIL;
- the libraries one decodes faster with, one per job (``codecs/speedups.py``);
- where its magic may stand besides offset 0: behind skippable frames (LZ4), or after a
  shell script (``script_payload``).

A package from elsewhere gets none of this: its manifest's ``requires``, ``speedups``
and ``install_hint`` say what a listing shows.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from archivey.internal.excluded_libraries import LibrariesOff
from archivey.internal.sfx import HitValidator
from archivey.internal.streams.codecs import deps, speedups
from archivey.internal.streams.codecs.base import Codec
from archivey.internal.streams.codecs.script_payload import check_lz4
from archivey.types import MissingComponent, OptionalLibrary


@dataclass(frozen=True)
class CodecHint:
    """What archivey knows of one packaged codec.

    ``requirement`` is the library it cannot decode without, ``present`` whether that
    library is installed and used here, and ``loads``, called when a stream opens and
    not for a listing, whether it also imports: given ``isolated``, it leaves the import
    to a decoder child where that is where it runs. ``install_both`` is the command that
    installs the package and the library, for a listing where the package is missing.
    ``missing_speedups`` gives the absent libraries it would decode faster with.
    ``speedup_runs`` says whether archivey-speedups can decode it, for a codec that
    takes that decoder in place of ``requirement``'s library and so needs only one of
    the two; it imports the package. ``speedup_installed`` says whether the package is
    there to do so, without importing it, for a listing. ``checks_content`` and
    ``checks_frames`` repeat the handler's ``checks_content`` and ``frame_check`` (set or
    not), so a listing runs none of its code. ``codec_name`` is the name messages use,
    when not the codec's own.
    """

    requirement: MissingComponent | None = None
    present: Callable[[], bool] | None = None
    loads: Callable[[bool], bool] | None = None
    install_both: str | None = None
    missing_speedups: Callable[[LibrariesOff], tuple[MissingComponent, ...]] | None = (
        None
    )
    speedup_runs: Callable[..., bool] | None = None
    speedup_installed: Callable[[LibrariesOff], bool] | None = None
    checks_content: bool = False
    checks_frames: bool = False
    skippable_frames: bool = False
    script_payload_check: HitValidator | None = None
    codec_name: str | None = None


# What an LZ4 stream or block needs, shared with mozlz4 and the SquashFS reader's LZ4
# blocks.
LZ4_REQUIREMENT = MissingComponent(
    OptionalLibrary.LZ4,
    "pip install archivey[recommended]",
    ("lz4",),
    reason=deps.unused_reason(OptionalLibrary.LZ4),
)


# Both checks also run for a decoder child: a broken build then reads as absent, and lz4
# keeps the GIL disabled.
def _lz4_block_loads(isolated: bool) -> bool:
    del isolated
    return deps.lz4_block.load() is not None


def _lz4_loads(isolated: bool) -> bool:
    # A legacy stream decodes through ``lz4.block``. One package, warned about once.
    return deps.lz4.load() is not None and _lz4_block_loads(isolated)


def _brotli_loads(isolated: bool) -> bool:
    # Under ``isolated`` it may still be missing: an archivey-speedups that is installed
    # and cannot run makes the codec look available.
    package = deps.brotli
    return package.available() if isolated else package.load() is not None


def _brotli_kernel_runs(excluded: LibrariesOff, *, isolated: bool) -> bool:
    # Imported here: the kernels import the codecs package.
    from archivey.internal import kernels

    return kernels.brotli(excluded, isolated=isolated)


CODEC_HINTS: Mapping[Codec, CodecHint] = {
    Codec.LZ4: CodecHint(
        requirement=LZ4_REQUIREMENT,
        present=lambda: deps.lz4.available(),
        loads=_lz4_loads,
        install_both="pip install archivey-compressors lz4",
        checks_frames=True,
        skippable_frames=True,
        script_payload_check=check_lz4,
    ),
    Codec.LZ4_BLOCK: CodecHint(
        requirement=LZ4_REQUIREMENT,
        present=lambda: deps.lz4.available(),
        loads=_lz4_block_loads,
        install_both="pip install archivey-compressors lz4",
        codec_name="lz4",
    ),
    Codec.MOZLZ4: CodecHint(
        requirement=LZ4_REQUIREMENT,
        present=lambda: deps.lz4.available(),
        loads=_lz4_block_loads,
        install_both="pip install archivey-compressors lz4",
        codec_name="mozlz4",
    ),
    Codec.BROTLI: CodecHint(
        requirement=MissingComponent(
            OptionalLibrary.BROTLI, "pip install archivey[recommended]", ("brotli",)
        ),
        present=lambda: deps.brotli.available(),
        loads=_brotli_loads,
        speedup_runs=_brotli_kernel_runs,
        speedup_installed=lambda excluded: speedups.speedups_can_decode(
            "brotli", excluded
        ),
        install_both="pip install archivey-compressors brotli",
        codec_name="brotli",
    ),
    Codec.BZIP3: CodecHint(
        requirement=MissingComponent(
            OptionalLibrary.BZIP3, "pip install archivey[bzip3]", ("bzip3",)
        ),
        present=lambda: deps.bzip3.available(),
        # The extra, for its floor on the library's version.
        install_both="pip install archivey[bzip3]",
        checks_content=True,
        codec_name="bzip3",
    ),
    Codec.LZOP: CodecHint(
        missing_speedups=speedups.missing_lzo_native, codec_name="lzop"
    ),
    Codec.LZO: CodecHint(missing_speedups=speedups.missing_lzo_native),
    Codec.SNAPPY: CodecHint(
        missing_speedups=speedups.missing_snappy_native,
        checks_content=True,
        codec_name="snappy",
    ),
}
"""By codec, for the rows of ``CORE_CODECS`` that need it."""
