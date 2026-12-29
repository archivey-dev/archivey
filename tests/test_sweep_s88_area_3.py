"""Sweep S88, area 3 (threads and all-or-nothing extraction): failing tests.

Each test asserts the promised behavior and is an expected failure until the bug is
fixed. Nothing here changes ``src/`` or ``packages/``.
"""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest

import archivey
from archivey.exceptions import FilterRejectionError


def _file_and_link(target: str) -> io.BytesIO:
    """A TAR with the file ``x`` and the symlink ``l`` to ``target``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo("x")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"1"))
        link = tarfile.TarInfo("l")
        link.type, link.linkname = tarfile.SYMTYPE, target
        tar.addfile(link)
    buffer.seek(0)
    return buffer


@pytest.mark.skipif(os.name == "nt", reason="needs the right to create symlinks")
@pytest.mark.xfail(
    strict=True,
    raises=FilterRejectionError,
    reason="discard names its staging folder after the resolved destination, so a "
    "link back through the destination symlink's own name does not resolve there",
)
def test_s88_3_discard_refuses_a_link_through_a_symlinked_destination(
    tmp_path: Path,
) -> None:
    """Severity: low. Two modes that should agree do not.

    Promise: docs/extracting.md, "on_problem" ("discard"): the destination holds the
    whole archive, and the links it refuses are named: one that spells the full path
    of the destination (unless ``policy="trusted"``), and one that goes up two or
    more folders and comes back. dev-docs/topics/extraction.md section 9 gives the
    same two. A link that goes up one folder and comes back by the destination's name
    is created (``test_a_link_through_the_parents_names_is_refused`` in
    tests/test_extraction_discard.py holds that for a plain folder).

    When the destination is a symlink to an empty folder, a normal run creates the
    link ``../out/x`` and a discard run refuses it and extracts nothing. Only the
    ``dry_run`` text in docs/extracting.md names this shape as a limit.

    Where: src/archivey/internal/discard.py:258. The staging folder takes the name of
    the resolved destination (``real``), not the name the caller gave (``out``), so
    ``../out/x`` points at nothing while the link is checked.
    """
    for mode in ("finish", "discard"):
        work = tmp_path / mode
        (work / "real").mkdir(parents=True)
        (work / "out").symlink_to("real")
        with archivey.open_archive(_file_and_link("../out/x")) as reader:
            reader.extract_all(work / "out", on_problem=mode)
        assert (work / "out" / "l").read_bytes() == b"1", mode
