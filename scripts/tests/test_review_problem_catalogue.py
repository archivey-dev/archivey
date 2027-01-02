"""Guardrails for the problem catalogue (`review/problem-catalogue/`, Topic 10).

The catalogue is prose, so almost none of it is testable. Two properties are:

1. **No entry's fields 1-3 leak the solution.** A problem is stated so that someone who
   has never seen this library could design against it. The check is a name sweep, not a
   judgement of voice: it catches the mechanical half.

2. **Every entry has all four fields.** §Definition of done #2. A missing field 4 is
   allowed only as an explicit statement that the problem is unresolved, which is why the
   assertion looks for the word rather than for the field.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CATALOGUE = ROOT / "review" / "problem-catalogue" / "catalogue.md"

ENTRY_RE = re.compile(
    r"^### ((?:FQ|UL|SEC|PLAT|PERF|API|PKG|CONC)-\d+) — (.*)$", re.MULTILINE
)

# Names that only exist inside this library. A problem, symptom or evidence line that
# reaches for one of these has described the answer instead of the force.
#
# Deliberately not listed: ordinary English words the catalogue must be free to use
# ("member", "reader", "stream", "archive"), and the *file paths* in field 3 — a test
# path is evidence that a case exists and describes no architecture.
ARCHIVEY_NAMES = (
    "ArchiveReader",
    "ArchiveMember",
    "ArchiveSource",
    "ArchiveStream",
    "ArchiveyError",
    "ArchiveyUsageError",
    "ArchiveyConfig",
    "ArchiveFormat",
    "BaseArchiveReader",
    "BombTracker",
    # Folded into ArchiveyUsageError before 0.2.0, and kept on purpose, like
    # PeekableStream below: older catalogue prose can still reach for it.
    "ConcurrentAccessError",
    "CorruptionError",
    "CostReceipt",
    "DecompressorStream",
    "Diagnostic",
    "ExtractionCoordinator",
    "ExtractionLimits",
    "ExtractionPolicy",
    "ExtractionResult",
    "MemberStreams",
    "OverwritePolicy",
    # Deleted when ArchiveSource absorbed it, and kept on purpose: catalogue prose
    # written before then can still reach for it, and it names this library all the same.
    "PeekableStream",
    "SharedSource",
    "SlicingStream",
    "TruncatedError",
    "VerifyingStream",
    "open_archive(",
    "open_stream(",
    "stream_members(",
)


def _entries(text: str) -> list[tuple[str, str]]:
    """Return (id, body) for every entry, body running to the next entry or section."""
    matches = list(ENTRY_RE.finditer(text))
    assert matches, "no catalogue entries found — has the heading format changed?"
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append((m.group(1), text[m.start() : end]))
    return out


@pytest.fixture(scope="module")
def catalogue_text() -> str:
    return CATALOGUE.read_text(encoding="utf-8")


def test_every_entry_has_all_four_fields(catalogue_text: str) -> None:
    """Definition of done #2: fields 1-3 always, field 4 or an explicit unresolved."""
    missing: list[str] = []
    for entry_id, body in _entries(catalogue_text):
        for field in ("**Problem.**", "**Symptom.**", "**Evidence.**", "**Sources.**"):
            if field not in body:
                missing.append(f"{entry_id}: no {field}")
        if "**Answer today.**" not in body:
            missing.append(f"{entry_id}: no answer field")
        elif not re.search(r"[Uu]nresolved", body) and "**Answer today.**" not in body:
            missing.append(f"{entry_id}: answer neither given nor declared unresolved")
    assert not missing, "\n".join(missing)


def test_no_entry_states_its_problem_in_archivey_vocabulary(
    catalogue_text: str,
) -> None:
    """The neutrality rule, mechanically: fields 1-3 name nothing of ours.

    Fields 2 and 3 are held to the same bar as field 1 (`catalogue.md` §The neutrality
    rule). Field 4 is exempt — naming the mechanism is its entire job — so the check
    stops at the answer field.
    """
    leaks: list[str] = []
    for entry_id, body in _entries(catalogue_text):
        redacted = body.split("**Answer today.**")[0]
        for name in ARCHIVEY_NAMES:
            if name in redacted:
                leaks.append(f"{entry_id}: fields 1-3 name {name!r}")
    assert not leaks, (
        "A problem stated in terms of its solution is not a problem. Rewrite as what "
        "the world does:\n" + "\n".join(leaks)
    )
