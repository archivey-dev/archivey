"""The committed API surface file is current, and the patch-or-minor rule reads it right.

``dev-docs/api-surface.txt`` is how a pull request shows that it changes the public API,
and ``scripts/release/release.py notes`` reads the same lines to say whether a release can be a
patch (``docs/versioning.md``).
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import importlib.util
import inspect
import re
import sys
import typing
from enum import Enum
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "checks" / "api_surface.py"

_spec = importlib.util.spec_from_file_location("api_surface_script", SCRIPT)
assert _spec is not None and _spec.loader is not None
api_surface = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = api_surface
_spec.loader.exec_module(api_surface)


def test_surface_file_is_current() -> None:
    # archivey.fsspec imports fsspec, which no archivey extra installs; the legs that
    # have it check its lines.
    pytest.importorskip("fsspec", reason="archivey.fsspec needs fsspec")
    committed = api_surface.SURFACE_FILE.read_text(encoding="utf-8")
    current = api_surface.render(api_surface.surface_lines())
    assert committed == current, (
        "dev-docs/api-surface.txt is stale: run"
        " `uv run python scripts/checks/api_surface.py --write` and commit the result"
    )


def test_surface_covers_the_promised_parts() -> None:
    lines = api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))
    kinds = {line.split(" ", 1)[0] for line in lines}
    assert {"function", "class", "field", "value", "cli-verb", "cli-option"} <= kinds
    assert "cli-exit EXIT_USAGE = 2" in lines
    assert "open-enum archivey.types.CompressionAlgorithm" in lines
    assert "open-enum archivey.DiagnosticCode" in lines
    assert any(
        line.startswith("item archivey.diagnostics.ARCHIVE_INTEGRITY_CODES ")
        for line in lines
    )


_OLD = [
    "class archivey.DiagnosticCode(StrEnum)",
    "open-enum archivey.DiagnosticCode",
    "value archivey.DiagnosticCode.A = 'a'",
    "class archivey.MemberType(Enum)",
    "enum archivey.MemberType",
    "value archivey.MemberType.FILE = 'file'",
    "constant archivey.diagnostics.ARCHIVE_INTEGRITY_CODES: frozenset",
    "function archivey.open_archive(path: str) -> ArchiveReader",
]


def _classify(new: list[str]) -> tuple[list[str], list[str]]:
    return api_surface.classify(_OLD, new)


def test_unchanged_surface_needs_nothing() -> None:
    assert _classify(list(_OLD)) == ([], [])


def test_new_diagnostic_code_fits_a_patch() -> None:
    minor, patch = _classify(
        [
            *_OLD,
            "value archivey.DiagnosticCode.B = 'b'",
        ]
    )
    assert minor == []
    assert len(patch) == 1


def test_new_value_in_a_closed_enum_needs_a_minor() -> None:
    minor, patch = _classify([*_OLD, "value archivey.MemberType.PIPE = 'pipe'"])
    assert minor == ["+ value archivey.MemberType.PIPE = 'pipe'"]
    assert patch == []


def test_new_strict_code_needs_a_minor() -> None:
    line = "item archivey.diagnostics.ARCHIVE_INTEGRITY_CODES DiagnosticCode.A"
    assert _classify([*_OLD, line]) == ([f"+ {line}"], [])


def test_changed_signature_needs_a_minor() -> None:
    new = [line for line in _OLD if not line.startswith("function ")]
    new.append(
        "function archivey.open_archive(path: str, *, x: int = 0) -> ArchiveReader"
    )
    minor, patch = _classify(new)
    assert len(minor) == 2  # the old line removed, the new one added
    assert patch == []


def test_removed_enum_value_needs_a_minor() -> None:
    new = [line for line in _OLD if line != "value archivey.DiagnosticCode.A = 'a'"]
    assert _classify(new) == (["- value archivey.DiagnosticCode.A = 'a'"], [])


def test_experimental_names_are_pinned() -> None:
    # A change to these never needs a minor. Adding one takes away a promise to callers.
    assert api_surface.EXPERIMENTAL == (
        "archivey.formats",
        "archivey.speedups",
        "archivey.testing",
        "archivey.writing",
        "archivey.hashing",
        "archivey.FormatPolicy.replace",
        "archivey.types.Verification",
        "archivey.ArchiveStream.verified",
        "archivey.ArchiveStream.verifiable",
        "archivey.ArchiveStream.verify",
        "archivey.ArchiveMember.verified",
        "archivey.ArchiveMember.verifiable",
        "archivey.ForwardArchiveReader.verify_all",
        "archivey.ArchiveReader.verify_all",
        "archivey.diagnostics.VerifyReport",
        "archivey.types.BackendUse",
        "archivey.ForwardArchiveReader.backends_used",
        "archivey.ArchiveReader.backends_used",
    )


def test_a_stable_signature_naming_an_experimental_type_still_needs_a_minor() -> None:
    old = "init archivey.FormatPolicy(*, replace: Mapping | None = None) -> None"
    new = "init archivey.FormatPolicy(*) -> None"
    minor, patch = api_surface.classify([old], [new])
    assert minor == [f"- {old}", f"+ {new}"]
    assert patch == []


def test_a_change_to_an_experimental_name_fits_a_patch() -> None:
    old = [
        *_OLD,
        "module archivey.formats",
        "class archivey.formats.FormatHandler(ABC)",
        "function archivey.formats.register_format(handler: type) -> None",
        "field archivey.FormatPolicy.replace: Mapping[ContainerFormat, type]",
    ]
    new = [
        *_OLD,
        "module archivey.formats",
        "function archivey.formats.register_format(handler: type, *, x: int) -> None",
        "class archivey.formats.IndexedFormatHandler(FormatHandler)",
    ]
    minor, patch = api_surface.classify(old, new)
    assert minor == []
    assert len(patch) == 5


def test_a_stable_name_beside_an_experimental_one_still_needs_a_minor() -> None:
    # A prefix match covers the name and what is under it, not every name it begins.
    for line in (
        "function archivey.formats_list() -> list",
        "field archivey.FormatPolicy.replace_all: bool",
        "field archivey.FormatPolicy.only: frozenset",
    ):
        assert not api_surface.is_experimental(line), line
        assert _classify([*_OLD, line]) == ([f"+ {line}"], [])


def test_tuning_settings_are_pinned() -> None:
    # The list in docs/versioning.md. Adding one takes away a promise to callers.
    assert api_surface.TUNING_SETTINGS == (
        "archivey.detection_cost.FAST_BUDGET",
        "archivey.detection_cost.BALANCED_BUDGET",
        "archivey.detection_cost.THOROUGH_BUDGET",
        "archivey.detection_cost.DetectionBudget.max_prefix_bytes",
        "archivey.detection_cost.DetectionBudget.max_far_bytes",
        "archivey.detection_cost.DetectionBudget.max_scan_bytes",
        "archivey.detection_cost.DetectionBudget.max_decode_input",
        "archivey.detection_cost.DetectionBudget.max_decode_output",
        "archivey.detection_cost.DetectionBudget.completion_window_bytes",
        "archivey.detection_cost.DetectionBudget.max_probe_forward_bytes",
        "archivey.config.DecoderLimits.ratio_activation_threshold",
        "archivey.config.DecoderLimits.live_ratio_activation_threshold",
        "archivey.config.DecoderLimits.max_ppmd_held_input",
        "archivey.config.SalvageLimits.max_reported_regions",
        "archivey.config.SalvageLimits.max_search_bytes",
        "archivey.ArchiveyConfig.max_retained_diagnostic_references",
        "archivey.config.RarOptions.unar_path",
    )


def _surface() -> list[str]:
    return api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))


def _without(lines: list[str], qualname: str, *names: str) -> list[str]:
    """``lines`` as they are once ``qualname`` loses the fields ``names``."""
    result = []
    for line in lines:
        if any(line.startswith(f"field {qualname}.{name}:") for name in names):
            continue
        if line.startswith(f"init {qualname}("):
            for name in names:
                line, count = re.subn(rf"(, )?\b{name}: [^,()]*(?=[,)])", "", line)
                assert count == 1, (name, line)
        result.append(line)
    return result


@pytest.mark.parametrize(
    ("qualname", "names"),
    [
        (
            "archivey.config.DecoderLimits",
            (
                "max_ppmd_held_input",
                "ratio_activation_threshold",
                "live_ratio_activation_threshold",
            ),
        ),
        ("archivey.config.SalvageLimits", ("max_reported_regions",)),
        ("archivey.config.RarOptions", ("unar_path",)),
        ("archivey.ArchiveyConfig", ("max_retained_diagnostic_references",)),
        ("archivey.detection_cost.DetectionBudget", ("max_probe_forward_bytes",)),
    ],
)
def test_removing_a_tuning_setting(qualname: str, names: tuple[str, ...]) -> None:
    old = _surface()
    new = _without(old, qualname, *names)
    minor, patch = api_surface.classify(old, new)
    if qualname == "archivey.config.DecoderLimits":
        # ``max_ratio`` and ``max_nest_decoded_bytes`` can be passed by position, and
        # they move.
        assert [line[:7] for line in minor] == ["- init ", "+ init "]
        assert len(patch) == len(names)
    else:
        assert minor == []
        assert len(patch) == len(names) + 2


def test_a_budget_constant_may_go_in_a_patch() -> None:
    old = _surface()
    new = [line for line in old if ".FAST_BUDGET = " not in line]
    assert len(new) == len(old) - 1
    assert api_surface.classify(old, new)[0] == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "ratio_activation_threshold: int = 5242880",
            "ratio_activation_threshold: int = 7",
        ),
        ("max_ppmd_held_input: int | None = 16777216", "max_ppmd_held_input: int = 1"),
    ],
)
def test_a_tuning_default_may_change_in_a_patch(before: str, after: str) -> None:
    old = [line for line in _surface() if "DecoderLimits" in line]
    new = [line.replace(before, after) for line in old]
    minor, patch = api_surface.classify(old, new)
    assert minor == []
    assert len(patch) >= 4


def test_a_stable_parameter_beside_a_tuning_setting_still_needs_a_minor() -> None:
    old = [line for line in _surface() if line.startswith("init ")]
    for before, after in (
        ("max_ratio: float | None = 800.0", "max_ratio: float | None = 900.0"),
        ("max_ratio: float | None = 800.0", "max_ratio: float | None"),
        ("max_ratio: float | None = 800.0, ", ""),
        ("unar_path: str | os.PathLike[str] | None = None", "x: int = 0"),
    ):
        new = [line.replace(before, after) for line in old]
        minor, _ = api_surface.classify(old, new)
        assert len(minor) == 2, (before, after)


def test_every_experimental_entry_names_something() -> None:
    lines = api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))
    for name in api_surface.EXPERIMENTAL + api_surface.TUNING_SETTINGS:
        assert any(
            api_surface.is_experimental(line) and name in line for line in lines
        ), name


def test_open_enums_are_pinned() -> None:
    # A patch release may add values to these. Adding one is a promise to callers.
    lines = api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))
    assert sorted(line for line in lines if line.startswith("open-enum ")) == [
        "open-enum archivey.DiagnosticCode",
        "open-enum archivey.types.CompressionAlgorithm",
    ]
    # An entry that renders no line (a re-exported name, a typo) would do nothing.
    for name in api_surface.OPEN_ENUMS:
        assert f"open-enum {name}" in lines


def test_surface_lists_the_public_modules() -> None:
    # release.py reads these lines from the tag's file, so a module made public since
    # then shows as added.
    lines = api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))
    modules = [line.split(" ", 1)[1] for line in lines if line.startswith("module ")]
    assert modules == list(api_surface.PUBLIC_MODULES)


def test_cli_lines_say_how_an_option_is_read() -> None:
    lines = api_surface.parse(api_surface.SURFACE_FILE.read_text(encoding="utf-8"))
    assert "cli-arg cat patterns [action=Store nargs='*']" in lines


def test_modules_from_reports_a_newly_public_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An older tree whose surface file did not list archivey.terminal yet: measured with
    # that list, the module and its names show as added.
    full = api_surface.PUBLIC_MODULES
    monkeypatch.setattr(api_surface, "PUBLIC_MODULES", full)  # main() reassigns it
    old_list = tmp_path / "old-surface.txt"
    old_list.write_text(
        "".join(
            f"module {name}\n"
            for name in api_surface.PUBLIC_MODULES
            if name != "archivey.terminal"
        ),
        encoding="utf-8",
    )
    old_surface = tmp_path / "old.txt"
    assert api_surface.main(["--modules-from", str(old_list)]) == 0
    old_surface.write_text(capsys.readouterr().out, encoding="utf-8")
    assert "archivey.terminal" not in old_surface.read_text(encoding="utf-8")

    monkeypatch.setattr(api_surface, "PUBLIC_MODULES", full)
    lines = api_surface.surface_lines()
    minor, patch = api_surface.classify(
        api_surface.parse(old_surface.read_text(encoding="utf-8")), lines
    )
    assert "+ module archivey.terminal" in minor
    assert any(line.startswith("+ function archivey.terminal.") for line in minor)
    assert patch == []


# --- constructors declared for type checkers ---------------------------------------


def _unparse(node: ast.AST | None) -> str:
    assert node is not None
    return ast.unparse(node)


def _type_checking_init_classes() -> list[type]:
    """Every class under ``src/archivey`` with an ``__init__`` under ``TYPE_CHECKING``."""
    src = ROOT / "src"
    classes: list[type] = []
    for path in sorted((src / "archivey").rglob("*.py")):
        if "TYPE_CHECKING" not in path.read_text(encoding="utf-8"):
            continue
        parts = path.relative_to(src).with_suffix("").parts
        module_name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        try:
            module = importlib.import_module(module_name)
        except ImportError:  # an optional dependency this environment lacks
            continue
        for class_name in api_surface.type_checking_inits(module_name):
            classes.append(getattr(module, class_name))
    return classes


def test_the_scan_finds_the_known_typed_constructors() -> None:
    from archivey import ArchiveFormat, ArchiveyConfig

    assert {ArchiveFormat, ArchiveyConfig} <= set(_type_checking_init_classes())


@pytest.mark.parametrize(
    "cls", _type_checking_init_classes(), ids=lambda cls: cls.__qualname__
)
def test_a_type_checking_init_matches_the_generated_one(cls: type) -> None:
    """The declared ``__init__`` may widen an annotation, and change nothing else.

    A dataclass that converts a string spelling in ``__post_init__`` declares its
    constructor's wider input types in ``if TYPE_CHECKING: def __init__``, which
    ``@dataclass`` leaves alone at runtime, so the generated ``__init__`` still runs.
    The declaration is a second copy of the parameter list, and nothing else checks it:
    a field added, renamed, reordered or given a default without it would type-check
    one call and run another. Each parameter must match the generated one in name,
    kind and whether it has a default (the declaration writes every default as
    ``...``), and its annotation must be the field's own, optionally followed by
    ``| X`` for further accepted input types. Those must be a ``Literal`` alias or an
    enum, so a misspelling stays a type error; ``str`` is for the open name types only.
    """
    assert dataclasses.is_dataclass(cls)
    stub = api_surface.type_checking_inits(cls.__module__)[cls.__qualname__]
    module = sys.modules[cls.__module__]
    assert _unparse(stub.returns) == "None"
    assert not (stub.args.posonlyargs or stub.args.vararg or stub.args.kwarg)

    declared = [
        (arg, inspect.Parameter.POSITIONAL_OR_KEYWORD, default)
        for arg, default in zip(
            stub.args.args,
            [None] * (len(stub.args.args) - len(stub.args.defaults))
            + list(stub.args.defaults),
            strict=True,
        )
    ] + [
        (arg, inspect.Parameter.KEYWORD_ONLY, default)
        for arg, default in zip(
            stub.args.kwonlyargs, stub.args.kw_defaults, strict=True
        )
    ]
    # A private field (``ArchiveyConfig._on_diagnostic``) is not offered to a caller.
    generated = [
        p
        for p in inspect.signature(cls.__init__).parameters.values()
        if not p.name.startswith("_")
    ]
    assert [arg.arg for arg, _, _ in declared] == [p.name for p in generated]

    for (arg, kind, default), param in zip(declared[1:], generated[1:], strict=True):
        where = f"{cls.__qualname__}.__init__({param.name}=)"
        assert kind is param.kind, f"{where}: {kind} here, {param.kind} generated"
        has_default = param.default is not inspect.Parameter.empty
        assert (default is not None) == has_default, f"{where}: default differs"
        if default is not None:
            assert _unparse(default) == "...", f"{where}: write the default as ..."
        assert arg.annotation is not None, f"{where}: no annotation"
        annotation = _unparse(arg.annotation)
        field_type = str(param.annotation)
        assert annotation == field_type or annotation.startswith(f"{field_type} | "), (
            f"{where}: {annotation!r} does not start with the field's {field_type!r}"
        )
        named = [getattr(module, name, None) for name in annotation.split(" | ")]
        enums = [e for e in named if isinstance(e, type) and issubclass(e, Enum)]
        spellings = {
            spelling
            for enum in enums
            for member in enum
            for spelling in (str(member.value), str(member.value).replace("_", "-"))
        }
        for extra in annotation.removeprefix(field_type).split(" | ")[1:]:
            accepted = getattr(module, extra, None)
            is_literal = typing.get_origin(accepted) is typing.Literal
            is_enum = isinstance(accepted, type) and issubclass(accepted, Enum)
            if extra == "str" and field_type in ("ContainerFormat", "StreamFormat"):
                # An open name takes any string, so there is no list to write.
                continue
            assert is_literal or is_enum, (
                f"{where}: {extra!r} is not a Literal alias or an enum"
            )
            if is_literal:
                # The alias must spell the parameter's own enum, not another one: a
                # mis-paired alias would type-check a refused value and reject a
                # documented one.
                foreign = set(typing.get_args(accepted)) - spellings
                assert not foreign, (
                    f"{where}: {extra!r} has {sorted(foreign)}, which no enum in "
                    f"{annotation!r} spells"
                )
