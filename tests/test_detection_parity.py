"""Detection parity for the refinements in core's table: deb over ar, pkg over xar.

The plugin plan (``openspec/changes/plugin-platform``, task 1.7) asks for each pair
with a correct, a missing and a misleading suffix: ``detect_format()`` and
``open_archive()`` agree, a forward-only source gives the same answer or a refusal,
and detection stays inside its read budget. deb's refinement is a longer signature,
so it holds whatever order the table lists deb and ar in.
"""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest

from archivey import ArchiveFormat, detect_format, open_archive
from archivey.detection_cost import BALANCED_BUDGET
from archivey.exceptions import StreamNotSeekableError
from archivey.internal.registry import _longer_signatures_first
from archivey.types import MagicSignature
from tests.conftest import requires
from tests.detection_cost_util import within_budget
from tests.pkg_samples import PRODUCT as _PRODUCT
from tests.streams_util import NonSeekableBytesIO
from tests.test_ar import _ar
from tests.xar_util import XarFile, write_xar

DEB_FIXTURE = Path(__file__).parent / "fixtures" / "deb" / "hello-xz.deb"

_SAMPLES = {
    "deb": DEB_FIXTURE.read_bytes(),
    "ar": _ar((b"a.txt", b"hello")),
    "pkg": _PRODUCT,
    "xar": write_xar([XarFile("a.txt", b"hello")]),
}
_SAMPLE_CASES = [
    pytest.param(
        sample,
        marks=[requires("archivey_package_formats")]
        if sample in ("pkg", "xar")
        else [],
    )
    for sample in _SAMPLES
]
_NAMES = [None, "x.deb", "x.a", "x.pkg", "x.xar", "x"]


def _expected(sample: str, name: str | None) -> ArchiveFormat:
    """deb and ar go by their bytes whatever the name says. A xar's extension
    decides between pkg and plain xar; with no telling extension, the table of
    contents does."""
    if sample == "deb":
        return ArchiveFormat.DEB
    if sample == "ar":
        return ArchiveFormat.AR
    if name == "x.xar":
        return ArchiveFormat("xar")
    if name == "x.pkg":
        return ArchiveFormat("pkg")
    return ArchiveFormat("pkg") if sample == "pkg" else ArchiveFormat("xar")


@pytest.mark.parametrize("name", _NAMES, ids=lambda n: n or "unnamed")
@pytest.mark.parametrize("sample", _SAMPLE_CASES)
def test_detect_and_open_agree(tmp_path: Path, sample: str, name: str | None) -> None:
    data = _SAMPLES[sample]
    if name is None:
        source: Path | io.BytesIO = io.BytesIO(data)
        again: Path | io.BytesIO = io.BytesIO(data)
    else:
        source = again = tmp_path / name
        source.write_bytes(data)
    info = detect_format(source)
    assert info.format == _expected(sample, name)
    assert info.cost_receipt is not None
    assert within_budget(info.cost_receipt, BALANCED_BUDGET)
    with open_archive(again) as reader:
        assert reader.format == info.format


@pytest.mark.parametrize("sample", _SAMPLE_CASES)
def test_a_forward_only_source_reads_the_same_or_is_refused(sample: str) -> None:
    """deb and ar read in one pass, so a pipe reads them as a file would; xar keeps
    its table of contents at the start but its data by offset, so it is refused."""
    data = _SAMPLES[sample]
    if sample in ("deb", "ar"):
        with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
            assert reader.format == _expected(sample, None)
        return
    with pytest.raises(StreamNotSeekableError):
        open_archive(NonSeekableBytesIO(data), pipe=True)


def test_a_longer_signature_goes_ahead_of_the_one_it_refines() -> None:
    short = MagicSignature(0, b"!<arch>\n", ArchiveFormat.AR)
    long = MagicSignature(0, b"!<arch>\ndebian-binary   ", ArchiveFormat.DEB)
    other = MagicSignature(0, b"xar!", ArchiveFormat("xar"))
    later = MagicSignature(0x8001, b"CD001", ArchiveFormat.ISO)
    assert _longer_signatures_first([other, short, later, long]) == [
        other,
        long,
        short,
        later,
    ]
    # Already in order, or at another offset: nothing moves.
    assert _longer_signatures_first([long, short]) == [long, short]
    shifted = MagicSignature(1, b"!<arch>\ndebian", ArchiveFormat.DEB)
    assert _longer_signatures_first([short, shifted]) == [short, shifted]


def test_deb_wins_whatever_order_the_table_lists_deb_and_ar_in() -> None:
    """With ar listed before deb in core's table, a ``.deb`` is still a deb."""
    script = (
        "import io, sys\n"
        "from archivey.internal import format_table\n"
        "from archivey.types import ArchiveFormat\n"
        "table = list(format_table.CORE_FORMATS)\n"
        "fmt = lambda e: getattr(e, 'format', None)\n"
        "deb = next(i for i, e in enumerate(table) if fmt(e) == ArchiveFormat.DEB)\n"
        "ar = next(i for i, e in enumerate(table) if fmt(e) == ArchiveFormat.AR)\n"
        "assert deb < ar\n"
        "table[deb], table[ar] = table[ar], table[deb]\n"
        "format_table.CORE_FORMATS = tuple(table)\n"
        "from archivey import detect_format\n"
        "data = open(sys.argv[1], 'rb').read()\n"
        "print(detect_format(io.BytesIO(data)).format == ArchiveFormat.DEB)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script, str(DEB_FIXTURE)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert out.strip() == "True"


def test_a_plugin_codec_never_goes_ahead_of_a_built_in_signature_it_extends() -> None:
    """A plugin cannot refine a built-in format on its own word: a plugin codec whose
    magic starts with ZIP's stays after ZIP's in the list detection tries."""
    from archivey.formats import Magic, register_codec
    from archivey.internal.format_adapter import registration_scope
    from archivey.internal.registry import get_registry
    from tests.test_codec_api import ToyHandler

    longer = b"PK\x03\x04\x14\x00"

    class ZipLike(ToyHandler):
        magic = (Magic(0, longer),)

    with registration_scope():
        register_codec(ZipLike)
        entries = get_registry().magic_entries()
        zip_at = next(i for i, e in enumerate(entries) if e.format == ArchiveFormat.ZIP)
        plugin_at = next(i for i, e in enumerate(entries) if e.magic == longer)
        assert zip_at < plugin_at
