"""The context of a diagnostic: one public base class, the names that left
``archivey.diagnostics`` in 0.8.0, and the table of fields in the docs."""

from __future__ import annotations

import ast
import copy
import dataclasses
import importlib.util
import json
import pickle
import tarfile
import tomllib
import warnings
from pathlib import Path

import pytest

import archivey
import archivey.diagnostics
import archivey.formats
from archivey.diagnostics import Diagnostic, DiagnosticCode, DiagnosticContext
from archivey.internal import diagnostic_contexts

_SCRIPT = Path(__file__).parents[1] / "scripts/checks/diagnostic_fields.py"
_spec = importlib.util.spec_from_file_location("diagnostic_fields", _SCRIPT)
assert _spec is not None and _spec.loader is not None
diagnostic_fields = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(diagnostic_fields)

_PACKAGES = Path(__file__).parents[1] / "packages"
_CLASSES = DiagnosticContext.__subclasses__()


@pytest.mark.parametrize("cls", _CLASSES, ids=lambda cls: cls.__name__)
def test_every_context_answers_the_shared_fields(cls: type[DiagnosticContext]) -> None:
    context = cls()
    assert isinstance(context.kind, str)
    own = {field.name for field in dataclasses.fields(cls)}  # type: ignore[arg-type]
    for name in ("archive_name", "member_name", "member_id"):
        value = getattr(context, name)
        assert value in (None, ""), name
        # A context without the field leaves it out of the dict.
        assert (name in context.to_dict()) == (name in own)
    # Every kind is about an archive, so one that has its name elsewhere has to say so.
    assert "archive_name" in own or "archive_name" in vars(cls)
    json.dumps(context.to_dict())


def test_a_wrong_extension_names_the_archive(tmp_path: Path) -> None:
    """Its context keeps the path in ``source_name``."""
    path = tmp_path / "data.zip"
    with tarfile.open(path, "w") as tar:
        tar.addfile(tarfile.TarInfo("a"))
    seen: list[Diagnostic] = []
    with archivey.open_archive(path, on_diagnostic=seen.append):
        pass
    (context,) = [
        found.context
        for found in seen
        if found.code is DiagnosticCode.FORMAT_EXTENSION_CONFLICT
    ]
    assert context.archive_name == str(path) == context.to_dict()["source_name"]


@pytest.mark.parametrize("cls", _CLASSES, ids=lambda cls: cls.__name__)
def test_a_saved_context_names_no_internal_module(cls: type[DiagnosticContext]) -> None:
    fields = {"archive_name": "a.zip"} if "archive_name" in cls().to_dict() else {}
    context = cls(**fields)
    saved = pickle.dumps(context)
    assert b"archivey.internal" not in saved
    assert pickle.loads(saved) == copy.copy(context) == context


def test_the_old_names_warn_at_the_callers_line_and_still_work() -> None:
    old = archivey.diagnostics._LEFT_IN_0_8
    assert len(old) == 43
    for name in old:
        assert name not in archivey.diagnostics.__all__
        with pytest.warns(DeprecationWarning, match=f"{name} is deprecated") as caught:
            value = getattr(archivey.diagnostics, name)
        assert caught[0].filename == __file__
        moved = getattr(diagnostic_contexts, name, None)
        assert callable(value) if moved is None else value is moved


def test_a_star_import_binds_only_the_names_that_stay() -> None:
    """As at the package root in 0.6.0 (CHANGELOG, Breaking changes). With the old names
    in ``__all__``, every star import would warn 43 times, used or not."""
    namespace: dict[str, object] = {}
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        exec("from archivey.diagnostics import *", namespace)  # noqa: S102
    assert namespace.keys() - {"__builtins__"} == set(archivey.diagnostics.__all__)


def test_a_type_checker_sees_every_old_name() -> None:
    """It does not run ``__getattr__``, whose ``object`` could not be called."""
    tree = ast.parse(Path(archivey.diagnostics.__file__).read_text(encoding="utf-8"))
    declared: set[str] = set()
    for block in tree.body:
        if isinstance(block, ast.If) and ast.unparse(block.test) == "TYPE_CHECKING":
            for node in block.body:
                if isinstance(node, ast.ImportFrom):
                    declared |= {alias.asname or alias.name for alias in node.names}
                elif isinstance(node, ast.Assign):
                    declared |= {ast.unparse(target) for target in node.targets}
    assert archivey.diagnostics._LEFT_IN_0_8.keys() <= declared


def test_the_warning_names_the_new_place_of_a_plugin_name() -> None:
    for name, instead in archivey.diagnostics._LEFT_IN_0_8.items():
        assert (name in archivey.formats.__all__) == ("archivey.formats" in instead)


# The names ``archivey.formats`` has from interface 1.2.
_STREAM_HELPERS = {
    "ReadStream",
    "WrapperStream",
    "decoder_stream",
    "read_at_stream",
    "prefixed_stream",
    "resolve_seek",
}


def _asked_by_importers(names: set[str]) -> dict[str, tuple[int, ...]]:
    """The interface each of our packages that imports one of ``names`` from
    ``archivey.formats`` asks for in its manifest."""
    asked: dict[str, tuple[int, ...]] = {}
    for manifest in _PACKAGES.glob("*/src/*/archivey-manifest.toml"):
        imported = {
            alias.name
            for source in manifest.parent.rglob("*.py")
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
            if isinstance(node, ast.ImportFrom) and node.module == "archivey.formats"
            for alias in node.names
        }
        if imported & names:
            document = tomllib.loads(manifest.read_text(encoding="utf-8"))
            asked[manifest.parent.name] = tuple(map(int, document["api"].split(".")))
    return asked


def test_our_packages_ask_for_the_interface_that_has_the_context_classes() -> None:
    """``archivey.formats`` has them from interface 1.1, so a package that imports one
    and asks for 1.0 would be accepted by archivey 0.7 and fail to load."""
    moved = {
        name
        for name, instead in archivey.diagnostics._LEFT_IN_0_8.items()
        if "archivey.formats" in instead
    }
    asked = _asked_by_importers(moved)
    assert len(asked) == 4
    assert all(api >= (1, 1) for api in asked.values()), asked


def test_our_packages_ask_for_the_interface_that_has_the_stream_helpers() -> None:
    """The same for the stream helpers, which ``archivey.formats`` has from 1.2."""
    asked = _asked_by_importers(_STREAM_HELPERS)
    assert asked
    assert all(api >= (1, 2) for api in asked.values()), asked


def test_an_unknown_name_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="no attribute 'NoSuchContext'"):
        getattr(archivey.diagnostics, "NoSuchContext")  # noqa: B009


def test_format_path_name_gives_text() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        path_name = getattr(archivey.diagnostics, "format_path_name")  # noqa: B009
    assert path_name(None) is None
    assert path_name(diagnostic_fields.PAGE) == str(diagnostic_fields.PAGE)


def test_the_table_of_fields_is_fresh() -> None:
    page = diagnostic_fields.PAGE.read_text(encoding="utf-8")
    assert diagnostic_fields.page_with_table(page) == page, (
        "run scripts/checks/diagnostic_fields.py --write"
    )
    assert diagnostic_fields.table().count("\n") == len(_CLASSES) + 2
