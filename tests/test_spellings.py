"""``archivey.internal.spellings``: one spelling for each entry a disk keeps under
several, on disks that join names by different rules.

The rules are simulated, as one machine has one or two of these disks. The tests that
extract onto a real one are in ``test_extraction.py``, and CI runs them on a
case-insensitive ext4.
"""

from __future__ import annotations

import os
import sys
import unicodedata
from collections.abc import Callable
from pathlib import Path

import pytest

from archivey.internal import spellings
from archivey.internal.filters import folded_name

_ACUTE = "\N{LATIN SMALL LETTER E WITH ACUTE}"
_COMPOSED = _ACUTE
_DECOMPOSED = unicodedata.normalize("NFD", _ACUTE)

_RULES: dict[str, Callable[[str], str]] = {
    "keeps-all-apart": lambda name: name,
    # APFS that tells case apart.
    "accents": lambda name: unicodedata.normalize("NFC", name),
    # NTFS.
    "case": lambda name: "".join(c.upper() if len(c.upper()) == 1 else c for c in name),
    # Linux casefold.
    "both-without-ignorables": lambda name: folded_name(
        name.replace("\N{SOFT HYPHEN}", "")
    ),
    # APFS as it comes.
    "both": folded_name,
}


class _Disk:
    """One folder of a disk that makes two names one entry when ``rule`` says so."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rule: str) -> None:
        self.rule = _RULES[rule]
        self.entries: dict[str, str] = {}
        self.questions = 0
        monkeypatch.setattr(spellings, "_same_entry", self._same_entry)
        self.spellings = spellings.Spellings(f"out{os.sep}", "out")

    def _same_entry(self, folder: str, used: str, name: str) -> bool | None:
        self.questions += 1
        if self.rule(used) not in self.entries:
            return None
        return self.rule(used) == self.rule(name)

    def settle(self, name: str) -> str:
        path = Path("out", name)
        return self.spellings.settle(path, lambda folder: folder).name

    def write(self, name: str) -> str:
        settled = self.settle(name)
        self.entries.setdefault(self.rule(settled), settled)
        return settled


@pytest.fixture(params=sorted(_RULES))
def rule(request: pytest.FixtureRequest) -> str:
    return request.param


# Names that some rule joins and another keeps apart: case, normalization, a letter
# only NTFS joins (dotless i), one that folds to two (sharp s), one whose lower case is
# ASCII (the Kelvin sign), and a character only Linux drops.
_NAMES = [
    "\N{LATIN CAPITAL LETTER E WITH ACUTE}",
    unicodedata.normalize("NFD", "\N{LATIN CAPITAL LETTER E WITH ACUTE}"),
    _COMPOSED,
    _DECOMPOSED,
    f"{_COMPOSED}\N{SOFT HYPHEN}",
    f"{_DECOMPOSED}\N{SOFT HYPHEN}",
    "i",
    "I",
    "\N{LATIN SMALL LETTER DOTLESS I}",
    "ss",
    "SS",
    "\N{LATIN SMALL LETTER SHARP S}",
    "k",
    "K",
    "\N{KELVIN SIGN}",
    "k.",
]


def test_every_name_of_an_entry_gets_the_spelling_it_was_written_under() -> None:
    # A dev dependency, and the free-threaded legs run without it.
    pytest.importorskip("hypothesis")
    from hypothesis import given, settings, strategies as st

    @settings(max_examples=300, deadline=None)
    @given(
        rule=st.sampled_from(sorted(_RULES)),
        steps=st.lists(
            st.tuples(st.sampled_from(["write", "remove"]), st.sampled_from(_NAMES)),
            max_size=25,
        ),
    )
    def check(rule: str, steps: list[tuple[str, str]]) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            disk = _Disk(monkeypatch, rule)
            for step, name in steps:
                if step == "remove":
                    disk.entries.pop(disk.rule(name), None)
                    continue
                settled = disk.write(name)
                # The run's spelling reaches the entry the member asked for ...
                assert disk.rule(settled) == disk.rule(name)
                # ... and is the one the entry was written under.
                assert settled == disk.entries[disk.rule(name)]

    check()


@pytest.mark.parametrize(
    ("rule", "steps"),
    [
        # The removed spelling held several folds, and the entry is made anew.
        pytest.param(
            "both", ["write k.", "write K", "remove k", "write k", "write K"], id="kept"
        ),
        # The name that held the widest fold is removed, beside one that stays.
        pytest.param(
            "case",
            [
                "write \N{KELVIN SIGN}",
                "write K",
                "remove \N{KELVIN SIGN}",
                "write K",
                "write k",
            ],
            id="widest",
        ),
    ],
)
def test_a_removed_spelling_is_not_found_again(
    monkeypatch: pytest.MonkeyPatch, rule: str, steps: list[str]
) -> None:
    disk = _Disk(monkeypatch, rule)
    for step, name in (text.split(" ", 1) for text in steps):
        if step == "remove":
            del disk.entries[disk.rule(name)]
        else:
            assert disk.write(name) == disk.entries[disk.rule(name)]


def test_an_accent_is_joined_beside_a_name_kept_apart_by_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a Mac volume that tells case apart, the capital holds the widest fold of both
    small letters, which are one entry."""
    disk = _Disk(monkeypatch, "accents")
    capital = "\N{LATIN CAPITAL LETTER E WITH ACUTE}"
    assert [disk.write(name) for name in (capital, _COMPOSED, _DECOMPOSED)] == [
        capital,
        _COMPOSED,
        _COMPOSED,
    ]


def test_many_spellings_of_one_name_cost_a_fixed_number_of_questions(
    monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    disk = _Disk(monkeypatch, rule)
    count = 512
    for n in range(count):
        disk.write(
            "".join(c.upper() if n >> i & 1 else c for i, c in enumerate("abcdefghi"))
        )
    assert disk.questions <= 5 * count


def test_a_path_deeper_than_the_recursion_limit_is_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk = _Disk(monkeypatch, "both")
    deep = Path("out", *["d"] * (sys.getrecursionlimit() + 100))
    settled = disk.spellings.settle(deep / "F", lambda folder: folder)
    assert settled == deep / "F"


@pytest.mark.parametrize(
    "dest",
    [
        pytest.param(".", id="here"),
        pytest.param(os.path.abspath(os.sep), id="root"),
        pytest.param("out", id="relative"),
    ],
)
def test_the_destination_itself_keeps_its_name(dest: str) -> None:
    root = Path(dest)
    prefix = os.fspath(root / "_")[:-1]
    names = spellings.Spellings(prefix, os.path.dirname(prefix))
    assert names.settle(root, lambda folder: folder) is root
    member = root / "a" / "b"
    assert names.settle(member, lambda folder: folder) is member


def test_a_folder_follows_the_spelling_that_replaces_a_gone_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``A/`` is removed and ``a/`` written: a later member in ``A/`` is in ``a/``."""
    disk = _Disk(monkeypatch, "both")
    keep = Path("out", "A", "x")
    disk.write("A")
    assert disk.spellings.settle(keep, lambda folder: folder) == keep
    disk.entries.clear()
    assert disk.write("a") == "a"
    settled = disk.spellings.settle(keep, lambda folder: folder)
    assert os.fspath(settled) == os.path.join("out", "a", "x")


def test_a_name_reached_through_a_link_is_the_name_in_the_folder_it_leads_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disk = _Disk(monkeypatch, "both")
    disk.entries[disk.rule("F")] = "F"

    def place(folder: str) -> str:
        return "real" if folder.endswith(("alias", "real")) else folder

    alias = disk.spellings.settle(Path("out", "alias", "F"), place)
    real = disk.spellings.settle(Path("out", "real", "f"), place)
    assert os.fspath(alias) == os.path.join("out", "alias", "F")
    assert os.fspath(real) == os.path.join("out", "real", "F")
