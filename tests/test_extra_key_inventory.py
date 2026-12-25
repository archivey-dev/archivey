"""The ``extra`` key constants match the keys backends actually write.

Any string is a legal key, so nothing in the types keeps the constants complete. This
test is that guard: the ``ExtraKey`` constants of ``archivey.types`` (the ``EXTRA_*``
ones and each format's class) must equal the keys written under ``src/archivey/``.
Deleting one constant (the check used ``zip.compress_type``) turns it red. Test-only
keys (``synthetic.header_len``) stay on an allowlist. A format handler's
``extra_keys`` must equal the keys its module writes, and cover every key the fixtures
read with. The keys of a format that a package reads are in that package's classes
(``archivey_dmg.DmgExtra``), each with its documentation, and never in archivey.

Matching is by constructor, not local name, including constructors nested in
``if`` / ``for`` / ``with`` / ``try`` and functions defined inside those
blocks: a ``MemberExtra()`` bound to ``bag`` then ``bag["zip.foo"] = 1`` is a
member write, and ``info.extra[...]`` on an ``ArchiveInfo`` parameter is an
archive-info write. An unannotated ``.extra`` (``some_info.extra[...]``) is
known to name a bag but not which one: those keys are checked against both
bags together, not guessed as member. A ``MemberExtra(...)`` /
``ArchiveInfoExtra(...)`` whose first argument is not a dict literal raises,
rather than skipping the site.

The ``Known keys:`` bullets in each bag's docstring are the published copy
(``docs/formats.md`` points at them), and say which bag a key goes in. Those keys and
type strings must match the constants.
"""

from __future__ import annotations

import ast
import contextlib
import io
import itertools
import re
import sys
import tomllib
import typing
from pathlib import Path

import pytest

import archivey.types as archivey_types
from archivey import ArchiveFormat, ArchiveyError, StreamFormat, open_archive
from archivey.formats import FormatHandler
from archivey.internal.format_table import (
    CORE_FORMATS,
    HandlerEntry,
    load,
)
from archivey.types import ArchiveInfoExtra, MemberExtra, TarExtra
from tests import moved_formats
from tests.conftest import has_package, requires
from tests.iso_minimal import minimal_iso
from tests.lzop_build import make_lzop
from tests.pkg_samples import PRODUCT as _PRODUCT

if has_package("archivey_compressors"):
    from archivey_compressors import lzop_codec

REPO_SRC = Path(__file__).resolve().parents[1] / "src" / "archivey"
PACKAGES_SRC = [
    REPO_SRC.parents[1] / "packages" / name / "src"
    for name in (
        "archivey-package-formats",
        "archivey-legacy-formats",
        "archivey-disk-images",
        "archivey-compressors",
        "archivey-dmg",
    )
]
"""The packages, each with the key classes of its formats in its top-level module."""
REPO_TESTS = Path(__file__).resolve().parents[0]

# Where key constants are: core's module, and each package's own top-level module.
_KEY_MODULES = [
    REPO_SRC / "types.py",
    *(init for source in PACKAGES_SRC for init in source.glob("*/__init__.py")),
]


def _packaged_keys() -> dict[str, tuple[str, str | None]]:
    """``DmgExtra.XATTRS`` to its key and its documentation, for every package: read
    from the source, as a package may not be installed."""
    found: dict[str, tuple[str, str | None]] = {}
    for path in _KEY_MODULES[1:]:
        for owner in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(owner, ast.ClassDef) or not owner.name.endswith("Extra"):
                continue
            for node, after in itertools.zip_longest(owner.body, owner.body[1:]):
                if not isinstance(node, ast.AnnAssign):
                    continue
                call = node.value
                assert isinstance(call, ast.Call) and isinstance(
                    call.args[0], ast.Constant
                )
                doc = after.value if isinstance(after, ast.Expr) else None
                found[f"{owner.name}.{ast.unparse(node.target)}"] = (
                    str(call.args[0].value),
                    str(doc.value) if isinstance(doc, ast.Constant) else None,
                )
    return found


_PACKAGED = _packaged_keys()
_PACKAGED_KEYS = {key for key, _ in _PACKAGED.values()}

# ``EXTRA_IS_JUNCTION`` or ``ZipExtra.COMPRESS_TYPE`` to its key.
_CONST_KEYS: dict[str, str] = {
    name: str(value)
    for name, value in vars(archivey_types).items()
    if name.startswith("EXTRA_")
} | {
    f"{owner.__name__}.{name}": str(value)
    for owner in vars(archivey_types).values()
    if isinstance(owner, type) and owner.__name__.endswith("Extra")
    for name, value in vars(owner).items()
    if name.isupper()
}
_CORE_KEYS = set(_CONST_KEYS.values())
_CONST_KEYS |= {name: key for name, (key, _) in _PACKAGED.items()}

# Written by tests, not by the library. See tests/test_codec_descriptor.py
# (`synthetic.header_len`), tests/test_data_model.py (open-bag example) and
# tests/test_format_api.py (a plugin's own `ArchiveInfo` key, `solid.blocks`).
_TEST_ONLY_EXTRA_KEYS = frozenset(
    {
        "synthetic.header_len",
        "third.party",
        "solid.blocks",
        # A plugin codec's own keys (``StoredMetadata``, test_codec_api_metadata.py).
        "toym.level",
        "toym.original_filename",
    }
)

_CTOR_KIND = {"MemberExtra": "member", "ArchiveInfoExtra": "info"}
_ANN_KIND = {
    "MemberExtra": "member",
    "ArchiveInfoExtra": "info",
    "ArchiveMember": "member_obj",
    "ArchiveInfo": "info_obj",
}

_KNOWN_KEY_BULLET = re.compile(
    r"^\s*\* ``(?P<key>[^`]+)`` \(``(?P<type>[^`]+)``\)",
    re.MULTILINE,
)


def _constant_key_types() -> dict[str, str]:
    """Each key constant's value type, as ``archivey/types.py`` writes it. Read from the
    source: ``ExtraKey[int]("...")`` keeps no type argument at runtime."""
    source = (REPO_SRC / "types.py").read_text(encoding="utf-8")
    aliases = {"SpecialFileType": _literal_as_doc(archivey_types.SpecialFileType)}
    keys: dict[str, str] = {}
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Subscript)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "ExtraKey"
        ):
            (arg,) = node.args
            assert isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            assert arg.value not in keys, f"two constants make {arg.value!r}"
            written = ast.unparse(node.func.slice)
            keys[arg.value] = aliases.get(written, written)
    return keys


def _literal_as_doc(ann: object) -> str:
    """A closed string set documents as ``"a" | "b"``, wrapped across lines when long;
    the bullet reader collapses that whitespace."""
    return " | ".join(f'"{value}"' for value in typing.get_args(ann))


def _bag_keys(mapping_cls: type) -> set[str]:
    return set(_docstring_key_types(mapping_cls))


def _docstring_key_types(mapping_cls: type) -> dict[str, str]:
    doc = mapping_cls.__doc__
    if doc is None:
        raise AssertionError(f"{mapping_cls.__name__} has no docstring")
    marker = "Known keys:"
    idx = doc.find(marker)
    if idx < 0:
        raise AssertionError(
            f"{mapping_cls.__name__} docstring has no Known keys section"
        )
    found: dict[str, str] = {}
    for match in _KNOWN_KEY_BULLET.finditer(doc[idx + len(marker) :]):
        key = match.group("key")
        if key in found:
            raise AssertionError(f"{mapping_cls.__name__} docstring repeats {key!r}")
        found[key] = " ".join(match.group("type").split())
    if not found:
        raise AssertionError(f"{mapping_cls.__name__} Known keys: section is empty")
    return found


def _assert_docs_match_constants() -> None:
    declared = _constant_key_types()
    documented = _docstring_key_types(MemberExtra)
    info = _docstring_key_types(ArchiveInfoExtra)
    both = sorted(set(documented) & set(info))
    assert not both, f"keys in both bags: {both}"
    documented |= info
    if documented != declared:
        missing = sorted(set(declared) - set(documented))
        extra = sorted(set(documented) - set(declared))
        drifted = sorted(
            k for k in set(declared) & set(documented) if declared[k] != documented[k]
        )
        raise AssertionError(
            f"Known keys drift: constants with no bullet {missing}; bullets with no "
            f"constant {extra}; types differ {drifted}"
        )


def _name_or_attr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _call_ctor(func: ast.AST) -> str | None:
    name = _name_or_attr(func)
    return name if name in _CTOR_KIND else None


def _annotation_kind(node: ast.AST | None) -> str | None:
    if node is None:
        return None
    name = _name_or_attr(node)
    return _ANN_KIND.get(name) if name is not None else None


def _value_kind(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        ctor = _call_ctor(node.func)
        return _CTOR_KIND.get(ctor) if ctor is not None else None
    if isinstance(node, ast.IfExp):
        body = _value_kind(node.body)
        orelse = _value_kind(node.orelse)
        return body if body == orelse else body or orelse
    return None


_NESTED_SCOPE = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _bind_stmt(stmt: ast.stmt, bound: dict[str, str]) -> None:
    if isinstance(stmt, ast.Assign):
        kind = _value_kind(stmt.value)
        if kind is None:
            return
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                bound[target.id] = kind
    elif (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.value is not None
    ):
        kind = _annotation_kind(stmt.annotation) or _value_kind(stmt.value)
        if kind is not None:
            bound[stmt.target.id] = kind


def _key_from_slice(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return _CONST_KEYS.get(ast.unparse(node))


def _keys_from_dict(node: ast.Dict) -> set[str]:
    keys: set[str] = set()
    for key in node.keys:
        if key is None:
            continue
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
        elif (constant := _CONST_KEYS.get(ast.unparse(key))) is not None:
            keys.add(constant)
    return keys


def _collect_ctor_keys(
    node: ast.Call, path: Path, member: set[str], info: set[str]
) -> None:
    # A codec handler's ``StoredMetadata(name_key="...")``: core writes the decoded
    # stored name to the member's ``extra`` under that key.
    func = node.func
    called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    if called == "StoredMetadata":
        for keyword in node.keywords:
            if keyword.arg != "name_key":
                continue
            for value in ast.walk(keyword.value):
                key = _key_from_slice(value)
                if key is not None:
                    member.add(key)
        return
    ctor = _call_ctor(node.func)
    if ctor is None:
        return
    bucket = member if ctor == "MemberExtra" else info
    if not node.args:
        if node.keywords:
            raise AssertionError(
                f"{path.as_posix()}: {ctor}(...) uses keyword arguments; "
                "the inventory guard cannot see its keys"
            )
        return
    arg0 = node.args[0]
    if not isinstance(arg0, ast.Dict) or node.keywords:
        raise AssertionError(
            f"{path.as_posix()}: {ctor}(...) first argument is not a dict "
            "literal; the inventory guard cannot see its keys"
        )
    bucket |= _keys_from_dict(arg0)


def _bucket_for_subscript(target: ast.AST, bound: dict[str, str]) -> str | None:
    if isinstance(target, ast.Name):
        kind = bound.get(target.id)
        if kind in {"member", "member_obj"}:
            return "member"
        if kind in {"info", "info_obj"}:
            return "info"
        return None
    if isinstance(target, ast.Attribute) and target.attr == "extra":
        owner = target.value
        if isinstance(owner, ast.Name):
            kind = bound.get(owner.id)
            if kind in {"info", "info_obj"}:
                return "info"
            if kind in {"member", "member_obj"}:
                return "member"
        # Unannotated ``.extra`` names a bag; we do not guess which. Checked
        # against both registers together so a valid archive-info key is not
        # reported as an undeclared member write.
        return "either"
    return None


def _fn_arg_bound(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, str]:
    bound: dict[str, str] = {}
    for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs):
        kind = _annotation_kind(arg.annotation)
        if kind is not None:
            bound[arg.arg] = kind
    return bound


def _bind_tree(node: ast.AST, bound: dict[str, str]) -> None:
    """Bind constructor names in this node, skipping nested function/class scopes."""
    if isinstance(node, ast.stmt):
        _bind_stmt(node, bound)
    if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
        kind = _value_kind(node.value)
        if kind is not None:
            bound[node.target.id] = kind
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _NESTED_SCOPE):
            continue
        _bind_tree(child, bound)


def _written_keys_from_tree(
    tree: ast.AST, path: Path
) -> tuple[set[str], set[str], set[str]]:
    member: set[str] = set()
    info: set[str] = set()
    either: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            _collect_ctor_keys(node, path, member, info)

    def scan_scope(body: list[ast.stmt], bound: dict[str, str]) -> None:
        local = dict(bound)
        for stmt in body:
            _bind_tree(stmt, local)

        def walk_writes(node: ast.AST) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scan_scope(node.body, {**local, **_fn_arg_bound(node)})
                return
            if isinstance(node, ast.ClassDef):
                scan_scope(node.body, local)
                return
            if isinstance(node, ast.Subscript):
                key = _key_from_slice(node.slice)
                if key is not None:
                    bucket = _bucket_for_subscript(node.value, local)
                    if bucket == "info":
                        info.add(key)
                    elif bucket == "member":
                        member.add(key)
                    elif bucket == "either":
                        either.add(key)
            for child in ast.iter_child_nodes(node):
                walk_writes(child)

        for stmt in body:
            walk_writes(stmt)

    if isinstance(tree, ast.Module):
        scan_scope(tree.body, {})
    return member, info, either


def _written_keys_from_source(
    source: str, path: Path
) -> tuple[set[str], set[str], set[str]]:
    return _written_keys_from_tree(ast.parse(source), path)


def _written_keys(*roots: Path) -> tuple[set[str], set[str], set[str]]:
    member: set[str] = set()
    info: set[str] = set()
    either: set[str] = set()
    for path in (path for root in roots for path in root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        written_member, written_info, written_either = _written_keys_from_tree(
            tree, path
        )
        member |= written_member
        info |= written_info
        either |= written_either
    return member, info, either


def _assert_keys_match_writes(
    mapping_cls: type, written: set[str], either: set[str]
) -> None:
    declared = _bag_keys(mapping_cls)
    unlisted = written - declared - _PACKAGED_KEYS
    unused = declared - written - (either & declared)
    if unlisted or unused:
        raise AssertionError(
            f"{mapping_cls.__name__}: writes with no bullet "
            f"{sorted(unlisted)}; unused bullets {sorted(unused)}"
        )


def test_member_extra_keys_match_src_writers() -> None:
    written, _, either = _written_keys(REPO_SRC, *PACKAGES_SRC)
    _assert_keys_match_writes(MemberExtra, written, either)


def test_archive_info_extra_keys_match_src_writers() -> None:
    _, written, either = _written_keys(REPO_SRC, *PACKAGES_SRC)
    _assert_keys_match_writes(ArchiveInfoExtra, written, either)


def test_unannotated_extra_keys_are_in_some_register() -> None:
    declared = _bag_keys(MemberExtra) | _bag_keys(ArchiveInfoExtra) | _PACKAGED_KEYS
    _, _, either = _written_keys(REPO_SRC, *PACKAGES_SRC)
    unknown = either - declared
    assert not unknown, f"unknown - declared {sorted(unknown)}"


def test_a_packages_keys_are_its_own() -> None:
    """A format that a package reads declares its keys there, as one from anybody else
    does, and archivey says nothing about them."""
    core = _CORE_KEYS | _bag_keys(MemberExtra) | _bag_keys(ArchiveInfoExtra)
    assert _PACKAGED_KEYS
    assert not core & _PACKAGED_KEYS
    assert [name for name, (_, doc) in _PACKAGED.items() if not doc] == []
    written = set().union(*_written_keys(*PACKAGES_SRC))
    assert written >= _PACKAGED_KEYS, _PACKAGED_KEYS - written


def test_tests_do_not_invent_undeclared_extra_keys() -> None:
    declared = _bag_keys(MemberExtra) | _bag_keys(ArchiveInfoExtra) | _PACKAGED_KEYS
    written_member, written_info, written_either = _written_keys(REPO_TESTS)
    unexpected = (
        (written_member | written_info | written_either)
        - declared
        - _TEST_ONLY_EXTRA_KEYS
    )
    assert not unexpected, (
        f"test-only extra keys missing from allowlist: {sorted(unexpected)}"
    )


def test_the_readers_name_each_key_by_its_constant() -> None:
    """A key's text is written once, by its constant: a literal elsewhere would keep its
    spelling when the constant's changes."""
    literals = [
        f"{path.name}:{line}: {key}"
        for root in (REPO_SRC, *PACKAGES_SRC)
        for path in sorted(root.rglob("*.py"))
        if path not in _KEY_MODULES
        for line, key in _literal_keys(path.read_text(encoding="utf-8"))
    ]
    assert not literals


def _literal_keys(source: str) -> list[tuple[int, str]]:
    """Each key written as text: a format's own key (``"zip.compress_type"``) anywhere,
    and any text used as the key of an ``extra`` map. A shared key has no dot, so
    elsewhere the same word may be something else (the attribute ``is_junction``)."""
    own = {key for key in _CONST_KEYS.values() if "." in key}
    found: list[ast.expr | None] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and node.value in own:
            found.append(node)
        elif isinstance(node, ast.Subscript) and _is_extra(node.value):
            found.append(node.slice)
        elif isinstance(node, ast.Compare) and any(map(_is_extra, node.comparators)):
            found.append(node.left)
        elif isinstance(node, ast.Call):
            called = node.func
            if isinstance(called, ast.Attribute) and _is_extra(called.value):
                found += node.args[:1]
            elif _call_ctor(called) and node.args:
                found += node.args[0].keys if isinstance(node.args[0], ast.Dict) else []
    return sorted(
        {
            (node.lineno, node.value)
            for node in found
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
    )


def _is_extra(node: ast.AST) -> bool:
    return _name_or_attr(node) == "extra"


@pytest.mark.parametrize(
    ("source", "keys"),
    [
        ('member.extra["special_file_type"] = kind', ["special_file_type"]),
        ('extra["is_junction"] = True', ["is_junction"]),
        ('member.extra.get("special_file_type")', ["special_file_type"]),
        ('"is_junction" in member.extra', ["is_junction"]),
        ('MemberExtra({"is_file_copy": True})', ["is_file_copy"]),
        ('KEY = "zip.compress_type"', ["zip.compress_type"]),
        ("member.extra[EXTRA_SPECIAL_FILE_TYPE] = kind", []),
        ('getattr(entry, "is_junction", None)', []),
    ],
)
def test_a_key_written_as_text_is_found(source: str, keys: list[str]) -> None:
    assert [key for _, key in _literal_keys(source)] == keys


def test_a_key_constant_is_final() -> None:
    """A key is a public constant: ``Final`` has a checker refuse assigning to it."""
    not_final = [
        ast.unparse(node)
        for path in _KEY_MODULES
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and node.value is not None
        and ast.unparse(node.value).startswith("ExtraKey[")
        and not (
            isinstance(node, ast.AnnAssign) and ast.unparse(node.annotation) == "Final"
        )
    ]
    assert not not_final


def _handler_paths() -> list[str]:
    """Where each format's handler is: core's own, and those of the installed packages."""
    paths = [entry.handler for entry in CORE_FORMATS if isinstance(entry, HandlerEntry)]
    for source in PACKAGES_SRC:
        [manifest] = source.glob("*/archivey-manifest.toml")
        if has_package(manifest.parent.name):
            tables = tomllib.loads(manifest.read_text(encoding="utf-8"))
            paths += [table["handler"] for table in tables.get("format", ())]
    return paths


# A handler whose members are built in a module beside its own: that module's keys
# count.
_LISTING_MODULES = {"dmg.py": "listing.py"}

_HANDLERS: list[tuple[type[FormatHandler], Path]] = []
for _path in _handler_paths():
    _handler = load(_path)
    assert isinstance(_handler, type) and issubclass(_handler, FormatHandler)
    _file = sys.modules[_handler.__module__].__file__
    assert _file is not None
    _HANDLERS.append((_handler, Path(_file)))


@pytest.mark.parametrize(
    ("handler", "path"),
    _HANDLERS,
    ids=[h.__name__ for h, _ in _HANDLERS],
)
def test_a_handler_declares_the_keys_its_reader_sets(
    handler: type[FormatHandler], path: Path
) -> None:
    paths = [path]
    if path.name in _LISTING_MODULES:
        paths.append(path.with_name(_LISTING_MODULES[path.name]))
    written: set[str] = set()
    for each in paths:
        written |= set().union(
            *_written_keys_from_source(each.read_text(encoding="utf-8"), each)
        )
    shared = {key for key in _CONST_KEYS.values() if "." not in key}
    assert set(handler.extra_keys) == written - shared
    assert len(set(handler.extra_keys)) == len(handler.extra_keys)


@requires("archivey_compressors")
def test_a_codec_handler_declares_the_keys_its_metadata_sets() -> None:
    path = Path(lzop_codec.__file__)
    member, info, either = _written_keys_from_source(
        path.read_text(encoding="utf-8"), path
    )
    assert set(lzop_codec.LzopHandler.extra_keys) == member
    assert not info
    assert not either


def _read_extra_keys(
    source: Path | io.BytesIO,
) -> tuple[ArchiveFormat, set[str]] | None:
    """The format ``source`` opens as, and the ``extra`` keys of its members up to the
    first damage; ``None`` when it does not open (many fixtures must not)."""
    try:
        with open_archive(source) as reader:
            keys = set(reader.info.extra)
            with contextlib.suppress(ArchiveyError):
                for member in reader:
                    keys |= set(member.extra)
            return reader.format, keys
    except ArchiveyError:
        return None


def test_every_archive_reads_with_only_the_keys_its_handler_declares() -> None:
    """The scans above see a write by its spelling in one module. This one sees what
    came out, so a key written through a variable or by another module counts too."""
    sources: list[Path | io.BytesIO] = [
        path for path in sorted((REPO_TESTS / "fixtures").rglob("*")) if path.is_file()
    ]
    # The formats the fixtures lack.
    sources += [io.BytesIO(minimal_iso()), io.BytesIO(_PRODUCT)]
    shared = {key for key in _CONST_KEYS.values() if "." not in key}
    # Each lists the members of TARs inside it, with the TAR reader's keys.
    of_a_tar = {ArchiveFormat("deb"), ArchiveFormat("makeself")}
    handlers = {handler.format: handler for handler, _ in _HANDLERS}
    read: set[ArchiveFormat] = set()
    undeclared: dict[str, set[str]] = {}
    for source in sources:
        opened = _read_extra_keys(source)
        if opened is None:
            continue
        fmt, keys = opened
        # The handler of ``.cpio.gz`` is CPIO's.
        handler = handlers.get(ArchiveFormat(fmt.container, StreamFormat.UNCOMPRESSED))
        if handler is None:
            continue
        read.add(handler.format)
        allowed = shared | set(handler.extra_keys)
        if handler.format in of_a_tar:
            allowed |= {k for name, k in vars(TarExtra).items() if name.isupper()}
        if not keys <= allowed:
            undeclared.setdefault(fmt.display_name, set()).update(keys - allowed)
    assert not undeclared
    assert read == set(handlers)


@requires("archivey_compressors")
def test_a_lzop_file_reads_with_only_the_keys_its_handler_declares() -> None:
    opened = _read_extra_keys(io.BytesIO(make_lzop(b"data", name=b"a.txt")))
    assert opened == (moved_formats.LZOP, set(lzop_codec.LzopHandler.extra_keys))


def test_docstring_keys_match_constants() -> None:
    _assert_docs_match_constants()


def test_docstring_guard_fails_if_bullet_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = MemberExtra.__doc__
    assert original is not None
    cut = original.replace("* ``zip.compress_type`` (``int``)\n", "")
    assert cut != original
    monkeypatch.setattr(MemberExtra, "__doc__", cut)
    with pytest.raises(AssertionError, match="zip.compress_type"):
        _assert_docs_match_constants()


def test_inventory_sees_renamed_local() -> None:
    member, info, either = _written_keys_from_source(
        "bag = MemberExtra()\nbag['zip.foo'] = 1\n",
        Path("probe.py"),
    )
    assert member == {"zip.foo"}
    assert not info
    assert not either

    member, info, either = _written_keys_from_source(
        "def f() -> None:\n    bag = MemberExtra()\n    bag['zip.foo'] = 1\n",
        Path("probe.py"),
    )
    assert member == {"zip.foo"}
    assert not info
    assert not either


def test_inventory_sees_bind_inside_block() -> None:
    # K16: a bag constructed inside if/for/with/try was invisible because
    # _bind_stmt only ran on the top-level statements of a scope.
    probes = (
        "def f(x):\n    if x:\n        bag = MemberExtra()\n        bag['zip.nested'] = 1\n",
        "def f():\n    for _ in ():\n        bag = MemberExtra()\n        bag['zip.nested'] = 1\n",
        (
            "def f():\n    with open(__file__):\n        bag = MemberExtra()\n"
            "        bag['zip.nested'] = 1\n"
        ),
        (
            "def f():\n    try:\n        bag = MemberExtra()\n        bag['zip.nested'] = 1\n"
            "    except Exception:\n        pass\n"
        ),
        "if True:\n    def f():\n        bag = MemberExtra()\n        bag['zip.nested'] = 1\n",
        "if (bag := MemberExtra()):\n    bag['zip.nested'] = 1\n",
    )
    for source in probes:
        member, info, either = _written_keys_from_source(source, Path("probe.py"))
        assert member == {"zip.nested"}, source
        assert not info, source
        assert not either, source


def test_inventory_classifies_archive_info_attribute() -> None:
    member, info, either = _written_keys_from_source(
        "def f(info: ArchiveInfo) -> None:\n    info.extra['7z.volume_count'] = 1\n",
        Path("probe.py"),
    )
    assert info == {"7z.volume_count"}
    assert "7z.volume_count" not in member
    assert not either


def test_inventory_unannotated_extra_is_either_bag() -> None:
    member, info, either = _written_keys_from_source(
        "some_info.extra['7z.volume_count'] = 1\n",
        Path("probe.py"),
    )
    assert either == {"7z.volume_count"}
    assert "7z.volume_count" not in member
    assert not info

    declared = _bag_keys(MemberExtra) | _bag_keys(ArchiveInfoExtra)
    member, info, either = _written_keys_from_source(
        "whatever.extra['bogus.key'] = 1\n",
        Path("probe.py"),
    )
    assert either == {"bogus.key"}
    assert either - declared == {"bogus.key"}
    assert not member
    assert not info


def test_inventory_rejects_non_literal_ctor() -> None:
    with pytest.raises(AssertionError, match="not a dict literal"):
        _written_keys_from_source("MemberExtra(collected)\n", Path("probe.py"))
