"""Pin what Archivey reads from the ambiguous ZIPs of the ZipDiff paper.

"My ZIP isn't your ZIP" (You et al., USENIX Security 2025) sorts the ways ZIP readers
disagree into 14 types, A1 to C5, and its tool, https://github.com/ouuan/ZipDiff
(Apache-2.0), writes 5,927 ZIPs that show them. None of those files is in this
repository: the tool makes them.

Off by default. Build the ZIPs (needs Rust), then point ``ARCHIVEY_ZIPDIFF`` at them::

    git clone https://github.com/ouuan/ZipDiff
    (cd ZipDiff/zip-diff && cargo run --release --bin construction)
    ARCHIVEY_ZIPDIFF=ZipDiff/constructions \\
      uv run --no-sync pytest tests/test_zipdiff_corpus.py -q

Run it on Linux, where the pins were made: other systems store some names differently.

Each ZIP is extracted five ways (``RUNS``), and one line says what came of it: ``a='a'``
for a file ``a`` that holds ``a``, or ``refused CorruptionError``, plus the diagnostic
codes the read reported. ``tests/fixtures/zipdiff/expected.json`` holds those lines,
with the ZIPs that give the same ones listed together.
``scripts/fixtures/gen_zipdiff_expected.py`` rewrites it.
``dev-docs/investigations/2026-12-zipdiff.md`` compares the first run with other tools
and explains the differences.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from archivey import ArchiveyConfig, DiagnosticPolicy
from archivey.exceptions import ArchiveyError
from archivey.types import ExtractionPolicy, OverwritePolicy
from tests.streams_util import NonSeekableBytesIO, open_archive_or_pipe

_ENV = "ARCHIVEY_ZIPDIFF"
# Where the corpus's one absolute name, /a/b (B3-1 and B3-2), would land if it escaped.
ABSOLUTE = Path("/a")
EXPECTED_PATH = Path(__file__).parent / "fixtures" / "zipdiff" / "expected.json"

_TRUSTED = (ExtractionPolicy.TRUSTED, OverwritePolicy.REPLACE, DiagnosticPolicy())
_DEFAULTS = (ExtractionPolicy.STRICT, OverwritePolicy.ERROR, DiagnosticPolicy())
_SAFEST = (ExtractionPolicy.STRICT, OverwritePolicy.ERROR, DiagnosticPolicy.STRICT)
# The runs: (read as a pipe, (extraction, overwrite, diagnostic policy)).
RUNS = {
    "trusted": (False, _TRUSTED),
    "defaults": (False, _DEFAULTS),
    "safest": (False, _SAFEST),
    "pipe_trusted": (True, _TRUSTED),
    "pipe_safest": (True, _SAFEST),
}
# A file's content is shown whole up to this many bytes, else as its size: the longer
# ones hold local headers, whose times are when the tool ran.
_SHOWN = 20


def _root() -> Path | None:
    value = os.environ.get(_ENV)
    return Path(value) if value else None


def _tree(dest: Path) -> str:
    """The files under ``dest``, and the directories with nothing in them."""
    top = os.fsencode(dest)
    found = []
    for dirpath, dirnames, filenames in os.walk(top):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                target = os.readlink(path)
                found.append((os.path.relpath(path, top), f"-> {ascii(target)[1:]}"))
                continue
            if name in dirnames:
                continue  # os.walk goes into it.
            with open(path, "rb") as file:
                data = file.read()
            shown = ascii(data.decode("latin-1"))
            if len(data) > _SHOWN:
                shown = f"{len(data)} bytes"
            found.append((os.path.relpath(path, top), shown))
        if not dirnames and not filenames and dirpath != top:
            found.append((os.path.relpath(dirpath, top) + b"/", "directory"))
    return ", ".join(
        f"{ascii(os.fsdecode(name).replace(os.sep, '/'))[1:-1]}={shown}"
        for name, shown in sorted(found)
    )


def _summary(tree: str) -> str:
    """``tree``, or its number of entries when it is long (C3-8 has 65,537)."""
    return tree if len(tree) <= 400 else f"{tree.count(', ') + 1} entries"


def extract(archive: Path, run: str, root: Path) -> str:
    """One line on what ``run`` made of ``archive``, extracted under ``root``."""
    if os.path.lexists(ABSOLUTE):
        raise RuntimeError(
            f"{ABSOLUTE} exists before the run and would count as written: remove it"
        )
    archive = archive.resolve()  # The run changes the cwd.
    pipe, (policy, overwrite, diagnostics) = RUNS[run]
    dest = root / "x" / "y" / "dest"
    dest.mkdir(parents=True)
    source = NonSeekableBytesIO(archive.read_bytes()) if pipe else archive
    config = ArchiveyConfig(diagnostic_policy=diagnostics)
    parts: list[str] = []
    codes: list[str] = []
    cwd = Path.cwd()
    os.chdir(root)  # A write relative to the cwd lands in root, outside dest.
    # An exception that is not an ArchiveyError is a bug, and fails the run.
    try:
        with open_archive_or_pipe(source, config=config, pipe=pipe) as reader:
            try:
                reader.extract_all(dest, policy=policy, overwrite=overwrite)
            finally:
                codes = sorted(code.value for code in reader.diagnostics.counts)
    except ArchiveyError as exc:
        parts.append(f"refused {type(exc).__name__}")
    finally:
        os.chdir(cwd)
    outside = [
        path
        for path in root.rglob("*")
        if not path.is_relative_to(dest) and not dest.is_relative_to(path)
    ]
    if os.path.lexists(ABSOLUTE):
        outside.append(ABSOLUTE)
    assert not outside, f"{archive.name} under {run} wrote outside: {outside}"
    parts += [_summary(_tree(dest)) or "nothing written"]
    parts += [f"[{', '.join(codes)}]"] if codes else []
    return "; ".join(parts)


def run_case(archive: Path, tmp: Path) -> dict[str, str]:
    """What every run made of ``archive``."""
    return {run: extract(archive, run, tmp / run) for run in RUNS}


def expand(numbers: str) -> Iterator[int]:
    """The numbers of ``"1-3 7"``: 1, 2, 3, 7."""
    for part in numbers.split():
        first, _, last = part.partition("-")
        yield from range(int(first), int(last or first) + 1)


def collapse(numbers: list[int]) -> str:
    """:func:`expand`'s input for ``numbers``."""
    groups: list[list[int]] = []
    for number in sorted(numbers):
        if groups and groups[-1][-1] == number - 1:
            groups[-1].append(number)
        else:
            groups.append([number])
    return " ".join(
        f"{group[0]}-{group[-1]}" if len(group) > 1 else str(group[0])
        for group in groups
    )


def load_expected() -> dict[str, Any]:
    return json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))


def cases_of(expected: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Each ZIP's stem, such as ``c4-1``, with its pinned runs."""
    return {
        f"{kind}-{number}": {
            run: line for runs, line in group["runs"].items() for run in runs.split()
        }
        for kind, groups in expected["types"].items()
        for group in groups
        for number in expand(group["zips"])
    }


_ROOT = _root()
_CASES = cases_of(load_expected()) if _ROOT is not None else {}


@pytest.mark.skipif(_ROOT is None, reason=f"set {_ENV} to ZipDiff's constructions")
def test_the_pins_cover_every_zip() -> None:
    assert _ROOT is not None
    assert {path.stem for path in _ROOT.glob("*/*.zip")} == set(_CASES)


@pytest.mark.skipif(_ROOT is None, reason=f"set {_ENV} to ZipDiff's constructions")
@pytest.mark.timeout(300)  # C3-8 has 65,537 members.
@pytest.mark.parametrize("name", _CASES)
def test_archivey_reads_the_zip_as_pinned(name: str, tmp_path: Path) -> None:
    assert _ROOT is not None
    archive = _ROOT / name.split("-")[0] / f"{name}.zip"
    assert run_case(archive, tmp_path) == _CASES[name]
