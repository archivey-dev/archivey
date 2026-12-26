"""The readers and codecs in archivey's own packages are written on public names only.

They left the ``archivey`` distribution for packages under ``packages/``, and each is
written as a format from outside archivey has to be: its modules import nothing from
``archivey.internal`` and read no private attribute of an archivey object. The exception
is the salvage search, for the three modules ``OUR_PACKAGES_USE`` in
``tests/public_names.py`` lists. A new module in a package is held to it with no edit
here.

An import check alone is not enough. A reader can import only public names and still
reach into ``ReaderContext`` through ``context._nest``, which no outside package can
rely on. So the test checks both.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.public_names import assert_only_public_archivey, foreign_private_reads

# Every module of the format packages, each with the others of its package: what each
# module may use beside archivey's public names.
_PACKAGES = Path(__file__).parents[1] / "packages"
PACKAGE_MODULES = {
    str(path.relative_to(_PACKAGES)): (path, tuple(root.rglob("*.py")))
    for root in sorted(_PACKAGES.glob("archivey-*/src/archivey_*"))
    for path in sorted(root.rglob("*.py"))
}


def test_a_format_packages_modules_use_public_names_only() -> None:
    assert PACKAGE_MODULES
    for path, together in PACKAGE_MODULES.values():
        assert_only_public_archivey(str(path), in_core=False)
        siblings = [each for each in together if each != path]
        assert foreign_private_reads(path, siblings=siblings) == []


def test_the_import_guard_admits_a_sibling_and_nothing_else_internal(
    tmp_path: Path,
) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from archivey.internal.backends.udif import _KOLY, parse_koly\n",
        encoding="utf-8",
    )
    assert_only_public_archivey(
        str(probe), siblings=("archivey.internal.backends.udif",)
    )
    with pytest.raises(AssertionError):
        assert_only_public_archivey(
            str(probe), siblings=("archivey.internal.backends.apfs",)
        )


def test_the_import_guard_admits_a_sibling_module_imported_from_its_package(
    tmp_path: Path,
) -> None:
    """A reader may import a sibling as a module: ``from ... import apfs``."""
    probe = tmp_path / "probe.py"
    probe.write_text("from archivey.internal.backends import apfs\n", encoding="utf-8")
    assert_only_public_archivey(
        str(probe), siblings=("archivey.internal.backends.apfs",)
    )
    with pytest.raises(AssertionError):
        assert_only_public_archivey(
            str(probe), siblings=("archivey.internal.backends.hfsplus",)
        )


def test_the_attribute_guard_admits_the_private_names_a_sibling_defines(
    tmp_path: Path,
) -> None:
    """pkg's reader reads ``self._context``, which xar's reader, its base, sets."""
    base = tmp_path / "base.py"
    base.write_text(
        "class Base:\n    def __init__(self, context):\n        self._context = context\n",
        encoding="utf-8",
    )
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f(reader, source):\n    return reader._context, source._origin\n",
        encoding="utf-8",
    )
    assert foreign_private_reads(probe, siblings=[base]) == [
        "probe.py:2 source._origin"
    ]
    assert foreign_private_reads(probe) == [
        "probe.py:2 reader._context",
        "probe.py:2 source._origin",
    ]


def test_the_import_guard_sees_an_internal_import(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from archivey.internal.registry import get_registry\n", encoding="utf-8"
    )
    with pytest.raises(AssertionError):
        assert_only_public_archivey(str(probe))


def test_the_import_guard_accepts_every_public_module(tmp_path: Path) -> None:
    """A name a public submodule lists in ``__all__`` is an allowed import, for each
    module in ``api_surface.PUBLIC_MODULES``: a ported reader that needs a cost type
    or ``sanitize_names`` imports it from its own module."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "from archivey.cost import AccessCost\n"
        "from archivey.reader import MemberPass\n"
        "from archivey.paths import sanitize_names\n"
        "from archivey.core import list_known_formats\n"
        "from archivey.format_policy import FormatPolicy\n"
        "from archivey.detection_cost import DetectionBudget\n",
        encoding="utf-8",
    )
    assert_only_public_archivey(str(probe))


def test_the_import_guard_sees_a_private_name_of_a_public_module(
    tmp_path: Path,
) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text("from archivey.formats import _not_public\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        assert_only_public_archivey(str(probe))


def test_the_attribute_guard_sees_a_read_of_a_core_private_attribute(
    tmp_path: Path,
) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def read(context, source):\n    context._nest()\n    return source._origin\n",
        encoding="utf-8",
    )
    assert foreign_private_reads(probe) == [
        "probe.py:2 context._nest",
        "probe.py:3 source._origin",
    ]


def test_the_attribute_guard_admits_the_modules_own_private_names(
    tmp_path: Path,
) -> None:
    """A module may use the private names it defines itself, on any of its own
    objects: rpm's member stream calls ``reader._next_entry`` on its reader."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "class _Reader:\n"
        "    _limit = 4\n"
        "    def __init__(self):\n"
        "        self._seen = set()\n"
        "    def _next_entry(self):\n"
        "        return self._limit, self.__class__\n"
        "def walk(reader: _Reader, context):\n"
        "    reader._seen.add(reader._next_entry())\n"
        "    return reader._limit, context._usage\n",
        encoding="utf-8",
    )
    assert foreign_private_reads(probe) == ["probe.py:9 context._usage"]


def test_the_attribute_guard_admits_the_named_tuple_api(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def move(locator):\n    return locator._replace(offset=0)\n", encoding="utf-8"
    )
    assert foreign_private_reads(probe) == []


def test_the_attribute_guard_sees_a_write_to_a_core_private_attribute(
    tmp_path: Path,
) -> None:
    """A write onto another object is a dependency on its state, and does not make
    the name the module's own: later reads of it are still reported."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "def f(context, source):\n"
        "    context._nest = 1\n"
        "    source._origin += 1\n"
        "    return context._nest\n",
        encoding="utf-8",
    )
    assert foreign_private_reads(probe) == [
        "probe.py:2 context._nest",
        "probe.py:3 source._origin",
        "probe.py:4 context._nest",
    ]
