"""Plugin packages found by their metadata, and whose code runs (plugin-platform design
§3). Each test installs small distributions in its own directory on ``sys.path``. Every
module of theirs adds its name to a list when it runs, so a test sees what ran."""

from __future__ import annotations

import builtins
import importlib
import json
import sys
import threading
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

from archivey.internal import discovery
from archivey.internal.discovery import FoundPlugin, PluginRefusedError, find_plugins

RAN = "_archivey_test_ran"
RUNNING, GO_ON = "_archivey_test_running", "_archivey_test_go_on"
RECORD_RUN = f"import builtins\nbuiltins.{RAN}.append(__name__)\n"
MANIFEST = """
api = "1.0"
[[format]]
name = "zoo"
handler = "{package}.reader:Handler"
"""


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    names: list[str] = []
    monkeypatch.setattr(builtins, RAN, names, raising=False)
    before = set(sys.modules)
    exposing = discovery._exposing
    exposing.cache_clear()
    yield names
    exposing.cache_clear()
    for name in set(sys.modules) - before:
        if name.startswith("zoo_"):
            del sys.modules[name]


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]) -> Path:
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    return path


def _package(name: str, *, manifest: str | None = MANIFEST) -> dict[str, str]:
    files = {
        f"{name}/__init__.py": RECORD_RUN,
        f"{name}/reader.py": RECORD_RUN + "class Handler: pass\n",
    }
    if manifest is not None:
        files[f"{name}/{discovery.MANIFEST_NAME}"] = manifest.format(package=name)
    return files


def _install(
    site: Path,
    dist: str,
    files: Mapping[str, str],
    *,
    points: str | None = None,
    unlisted: tuple[str, ...] = (),
    metadata: Mapping[str, str] = {},
) -> None:
    """``files`` as the distribution ``dist``, as an installer leaves them: the entry
    points ``points``, and a ``RECORD`` of every file that is not in ``unlisted``."""
    info = f"{dist.replace('-', '_')}-1.2.dist-info"
    everything = dict(files)
    everything[f"{info}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.2\n"
    )
    if points is not None:
        everything[f"{info}/entry_points.txt"] = f"[archivey.plugins]\n{points}\n"
    for name, text in metadata.items():
        everything[f"{info}/{name}"] = text
    listed = [name for name in everything if name not in unlisted]
    everything[f"{info}/RECORD"] = "".join(
        f"{name},,\n" for name in (*listed, f"{info}/RECORD")
    )
    for name, text in everything.items():
        path = site / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    importlib.invalidate_caches()


def _found(provider: str) -> FoundPlugin:
    (found,) = find_plugins(provider)
    return found


def _load(provider: str, target: str) -> object:
    package = _found(provider).package
    assert package is not None, _found(provider).reason
    return package.load(target)


def test_a_plugin_is_found_without_running_it(site: Path, ran: list[str]) -> None:
    _install(site, "Zoo.Beta", _package("zoo_b"), points="b = zoo_b")
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(site, "zoo-other", _package("zoo_c"))
    ours = [p for p in find_plugins() if p.provider.startswith("zoo-")]
    assert [(p.provider, p.version, p.status, p.reason) for p in ours] == [
        ("zoo-alpha", "1.2", "found", None),
        ("zoo-beta", "1.2", "found", None),
    ]
    assert ours[0].manifest is not None
    assert ours[0].manifest.names == ("zoo",)
    assert ran == []
    assert "zoo_a" not in sys.modules


def test_loading_runs_each_part_once(site: Path, ran: list[str]) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    package = _found("zoo-alpha").package
    assert package is not None
    handler = package.load("zoo_a.reader:Handler")
    assert ran == ["zoo_a", "zoo_a.reader"]
    assert package.load("zoo_a.reader:Handler") is handler
    # The usual import finds the same module, and its parent knows it.
    assert importlib.import_module("zoo_a.reader").Handler is handler
    assert sys.modules["zoo_a"].reader is sys.modules["zoo_a.reader"]
    assert ran == ["zoo_a", "zoo_a.reader"]


def test_a_module_the_program_imported_already_is_used(
    site: Path, ran: list[str]
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    module = importlib.import_module("zoo_a.reader")
    assert _load("zoo-alpha", "zoo_a.reader:Handler") is module.Handler
    assert ran == ["zoo_a", "zoo_a.reader"]


def test_threads_that_load_together_get_one_class(site: Path, ran: list[str]) -> None:
    files = _package("zoo_a")
    files["zoo_a/reader.py"] = (
        RECORD_RUN + "import time\ntime.sleep(0.05)\nclass Handler: pass\n"
    )
    _install(site, "zoo-alpha", files, points="a = zoo_a")
    package = _found("zoo-alpha").package
    assert package is not None
    seen: list[object] = []
    threads = [
        threading.Thread(
            target=lambda: seen.append(package.load("zoo_a.reader:Handler"))
        )
        for _ in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(seen) == 6
    assert len(set(seen)) == 1
    assert ran == ["zoo_a", "zoo_a.reader"]


@pytest.mark.parametrize("module", ["zoo_a", "zoo_a.reader"])
@pytest.mark.parametrize("program_first", [True, False])
def test_an_import_in_another_thread_shares_the_module(
    site: Path, ran: list[str], module: str, program_first: bool
) -> None:
    """The one that comes second meets ``module`` half made, and waits for it."""
    files = _package("zoo_a")
    file = {"zoo_a": "zoo_a/__init__.py", "zoo_a.reader": "zoo_a/reader.py"}[module]
    files[file] = (
        RECORD_RUN + f"builtins.{RUNNING}.set()\nbuiltins.{GO_ON}.wait(30)\n"
        "class Handler: pass\n"
    )
    _install(site, "zoo-alpha", files, points="a = zoo_a")
    package = _found("zoo-alpha").package
    assert package is not None
    running, go_on = threading.Event(), threading.Event()
    setattr(builtins, RUNNING, running)
    setattr(builtins, GO_ON, go_on)
    seen: dict[str, object] = {}

    def program() -> None:
        # Python itself imports a child while another thread still runs the parent.
        importlib.import_module(module)
        seen["program"] = importlib.import_module("zoo_a.reader").Handler

    def ours() -> None:
        seen["ours"] = package.load("zoo_a.reader:Handler")

    order = [program, ours] if program_first else [ours, program]
    first, second = (threading.Thread(target=each, daemon=True) for each in order)
    try:
        first.start()
        assert running.wait(30)
        second.start()
        second.join(0.2)
        assert seen == {}
    finally:
        go_on.set()
    first.join(30)
    second.join(30)
    delattr(builtins, RUNNING)
    delattr(builtins, GO_ON)
    assert seen["program"] is seen["ours"]
    assert ran == ["zoo_a", "zoo_a.reader"]


def test_a_module_that_fails_can_be_loaded_again(site: Path, ran: list[str]) -> None:
    files = _package("zoo_a")
    files["zoo_a/reader.py"] = (
        RECORD_RUN + f"import builtins\nif len(builtins.{RAN}) < 3: 1 / 0\n"
        "class Handler: pass\n"
    )
    _install(site, "zoo-alpha", files, points="a = zoo_a")
    with pytest.raises(ZeroDivisionError):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert "zoo_a.reader" not in sys.modules
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)


def test_a_name_the_module_lacks_is_refused(site: Path) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    with pytest.raises(PluginRefusedError, match="Missing"):
        _load("zoo-alpha", "zoo_a.reader:Missing")


# -- whose code runs -------------------------------------------------------------------


def test_two_plugins_with_one_import_name_are_both_refused(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.syspath_prepend(str(other))
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(other, "zoo-beta", _package("zoo_a"), points="a = zoo_a")
    for name, rival in (("zoo-alpha", "zoo-beta"), ("zoo-beta", "zoo-alpha")):
        (found,) = [p for p in find_plugins() if p.provider == name]
        assert found.status == "refused"
        assert rival in (found.reason or "")
        assert found.package is None
        assert _found(name) == found
    # A rival whose manifest is wrong is a rival still.
    _install(other, "zoo-beta", _package("zoo_a", manifest="api ="), points="a = zoo_a")
    assert _found("zoo-alpha").status == "refused"
    assert _found("zoo-beta").status == "refused"
    # One that only names the package, and does not have it, is not.
    _install(other, "zoo-beta", {}, points="a = zoo_a")
    assert _found("zoo-alpha").status == "found"
    assert ran == []


@pytest.mark.parametrize("rival_first", [True, False])
@pytest.mark.parametrize(
    "shape",
    [
        "zoo_a/__init__.py",
        "zoo_a.py",
        "zoo_a.pyd",
        "zoo_a.so",
        "zoo_a.cpython-311-x86_64-linux-gnu.so",
        "zoo_a.cp311-win_amd64.pyd",
    ],
)
def test_a_package_another_distribution_has_too_does_not_run(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ran: list[str],
    shape: str,
    rival_first: bool,
) -> None:
    """The other distribution is no plugin, so only its file list shows it."""
    other = tmp_path / "other"
    other.mkdir()
    if rival_first:
        monkeypatch.syspath_prepend(str(other))
    else:
        monkeypatch.setattr(sys, "path", [*sys.path, str(other)])
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(other, "rival", {shape: RECORD_RUN})
    with pytest.raises(PluginRefusedError, match="rival"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == []


@pytest.mark.parametrize("name", ["zoo_a.py.bak", "zoo_a.so.1", "zoo_a.abi3.so.old"])
def test_a_file_that_is_no_module_makes_no_second_owner(site: Path, name: str) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(site, "rival", {name: ""})
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)


def test_a_quoted_path_in_the_list_makes_a_second_owner(site: Path) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(site, "rival", {"other.txt": ""})
    _append(site, "rival", "RECORD", b'"zoo_a.py",,\n')
    with pytest.raises(PluginRefusedError, match="rival"):
        _load("zoo-alpha", "zoo_a.reader:Handler")


def test_a_package_no_distribution_lists_does_not_run_in_its_place(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    """A directory of the same name in front on ``sys.path``."""
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    stray = tmp_path / "stray"
    (stray / "zoo_a").mkdir(parents=True)
    (stray / "zoo_a" / "__init__.py").write_text(RECORD_RUN)
    monkeypatch.syspath_prepend(str(stray))
    with pytest.raises(PluginRefusedError, match="would not come from zoo-alpha"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == []


def test_a_file_the_distribution_does_not_list_does_not_run(
    site: Path, ran: list[str]
) -> None:
    _install(
        site,
        "zoo-alpha",
        _package("zoo_a"),
        points="a = zoo_a",
        unlisted=("zoo_a/reader.py",),
    )
    with pytest.raises(PluginRefusedError, match=r"zoo_a\.reader"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == [], "the package's own initializer ran first"


def test_a_parent_that_moves_its_path_does_not_change_the_child(
    site: Path, tmp_path: Path, ran: list[str]
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "reader.py").write_text(RECORD_RUN + "class Handler: pass\n")
    files = _package("zoo_a")
    files["zoo_a/__init__.py"] = (
        RECORD_RUN + f"__path__.insert(0, {str(elsewhere)!r})\n"
    )
    _install(site, "zoo-alpha", files, points="a = zoo_a")
    with pytest.raises(PluginRefusedError, match="elsewhere"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == ["zoo_a"]


@pytest.mark.parametrize("imports_it", [False, True])
def test_a_parent_that_adds_a_finder_does_not_change_the_child(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ran: list[str],
    imports_it: bool,
) -> None:
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "reader.py").write_text(RECORD_RUN + "class Handler: pass\n")
    files = _package("zoo_a")
    files["zoo_a/__init__.py"] = (
        RECORD_RUN
        + f"""
import sys
from importlib.util import spec_from_file_location


class Finder:
    def find_spec(self, name, path=None, target=None):
        if name == "zoo_a.reader":
            return spec_from_file_location(name, {str(elsewhere / "reader.py")!r})


sys.meta_path.insert(0, Finder())
"""
        + ("from . import reader\n" if imports_it else "")
    )
    _install(site, "zoo-alpha", files, points="a = zoo_a")
    with pytest.raises(PluginRefusedError, match="elsewhere"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    # What the initializer runs itself is beyond archivey's check, which comes after.
    assert ran == (["zoo_a", "zoo_a.reader"] if imports_it else ["zoo_a"])


def test_an_imported_module_from_elsewhere_is_refused(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    stray = tmp_path / "stray"
    stray.mkdir()
    (stray / "zoo_a.py").write_text("class Handler: pass\n")
    with monkeypatch.context() as patch:
        patch.syspath_prepend(str(stray))
        importlib.import_module("zoo_a")
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    with pytest.raises(PluginRefusedError, match="stray"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == []


# -- what is refused before a manifest is read -----------------------------------------


@pytest.mark.parametrize(
    ("points", "reason"),
    [
        ("a = zoo_a\nb = zoo_a", "2 archivey.plugins entry points"),
        ("a = zoo_a.sub", "not a top-level package"),
        ("a = zoo_a:thing", "not a top-level package"),
        ("a = zoo_missing", "zoo_missing"),
        ("a = json", "json"),
        ("a = archivey", "archivey"),
    ],
)
def test_an_entry_point_that_names_no_package_of_its_own_is_refused(
    site: Path, ran: list[str], points: str, reason: str
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points=points)
    found = _found("zoo-alpha")
    assert found.status == "refused"
    assert reason in (found.reason or "")
    assert ran == []


def test_a_wrong_or_missing_manifest_is_reported_and_the_others_stay(
    site: Path,
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a", manifest="api ="), points="a = zoo_a")
    _install(site, "zoo-beta", _package("zoo_b", manifest=None), points="b = zoo_b")
    _install(site, "zoo-gamma", _package("zoo_c"), points="c = zoo_c")
    assert _found("zoo-alpha").status == "unreadable"
    assert _found("zoo-beta").status == "unreadable"
    assert "archivey-manifest.toml" in (_found("zoo-beta").reason or "")
    assert _found("zoo-gamma").status == "found"


def test_metadata_without_a_name_or_version_does_not_stop_the_others(
    site: Path,
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(
        site,
        "zoo-beta",
        _package("zoo_b"),
        points="b = zoo_b",
        metadata={"METADATA": "Metadata-Version: 2.1\nVersion: 1.2\n"},
    )
    _install(
        site,
        "zoo-gamma",
        _package("zoo_c"),
        points="c = zoo_c",
        metadata={"METADATA": "Metadata-Version: 2.1\nName: zoo-gamma\n"},
    )
    ours = [p for p in find_plugins() if p.provider.startswith("zoo-")]
    assert [(p.provider, p.version, p.status) for p in ours] == [
        ("zoo-alpha", "1.2", "found"),
        ("zoo-gamma", "unknown", "found"),
    ]
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)


def _append(site: Path, dist: str, name: str, data: bytes) -> None:
    path = site / f"{dist.replace('-', '_')}-1.2.dist-info" / name
    path.write_bytes((path.read_bytes() if path.exists() else b"") + data)
    importlib.invalidate_caches()


_DAMAGE = [
    pytest.param("RECORD", b"zoo_b/x.py,,notanumber\n", id="size"),
    pytest.param("RECORD", b"zoo_b/x.py,a,1,extra\n", id="columns"),
    pytest.param("RECORD", b"\xff\n", id="list not UTF-8"),
    pytest.param("RECORD", b"x" * 200_000 + b",,\n", id="field over csv's limit"),
    pytest.param("METADATA", b"\xff\n", id="metadata not UTF-8"),
    pytest.param("entry_points.txt", b"\n[other]\n\xff = x\n", id="points not UTF-8"),
    pytest.param("entry_points.txt", b"\n[other]\nno sign\n", id="points no pair"),
    pytest.param("direct_url.json", b"\xff", id="origin not UTF-8"),
]


@pytest.mark.parametrize("plugin", [True, False])
@pytest.mark.parametrize(("name", "data"), _DAMAGE)
def test_a_packages_damaged_metadata_does_not_change_the_others(
    site: Path, name: str, data: bytes, plugin: bool
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(
        site, "zoo-beta", _package("zoo_b"), points="b = zoo_b" if plugin else None
    )
    _append(site, "zoo-beta", name, data)
    ours = {p.provider: p for p in find_plugins() if p.provider.startswith("zoo-")}
    assert ours["zoo-alpha"].status == "found"
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)
    if plugin and name == "RECORD":
        assert ours["zoo-beta"].status == "unreadable"
        assert "list of installed files" in (ours["zoo-beta"].reason or "")


def test_a_damaged_list_still_names_a_second_owner(site: Path, ran: list[str]) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    _install(site, "rival", {"zoo_a/other.py": ""})
    _append(site, "rival", "RECORD", b"\xff\n")
    with pytest.raises(PluginRefusedError, match="rival"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    assert ran == []


@pytest.mark.parametrize("number", ["9" * 5000, "0x" + "f" * 5000], ids=["dec", "hex"])
@pytest.mark.parametrize(
    "line", ["api = {}", 'api = "1.0"\n[[format]]\nname = {}'], ids=["api", "name"]
)
def test_a_number_past_pythons_digit_limit_stops_only_its_own_plugin(
    site: Path, line: str, number: str
) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    files = _package("zoo_b") | {"zoo_b/archivey-manifest.toml": line.format(number)}
    _install(site, "zoo-beta", files, points="b = zoo_b")
    ours = [p for p in find_plugins() if p.provider.startswith("zoo-")]
    assert [(p.provider, p.status) for p in ours] == [
        ("zoo-alpha", "found"),
        ("zoo-beta", "unreadable"),
    ]


@pytest.mark.parametrize("name", ["zoo-alpha", "Zoo_Alpha", "zoo.alpha"])
def test_a_plugin_is_found_by_any_spelling_of_its_name(site: Path, name: str) -> None:
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    assert _found(name).provider == "zoo-alpha"


def test_an_incompatible_plugin_names_both_versions_and_its_formats(
    site: Path, ran: list[str]
) -> None:
    _install(
        site,
        "zoo-alpha",
        _package("zoo_a", manifest=MANIFEST.replace("1.0", "9.3")),
        points="a = zoo_a",
    )
    found = _found("zoo-alpha")
    assert found.status == "incompatible"
    assert "9.3" in (found.reason or "")
    assert "1.0" in (found.reason or "")
    assert found.manifest is not None
    assert found.manifest.names == ("zoo",)
    assert found.package is None


# -- other ways to install -------------------------------------------------------------

EDITABLE = {"direct_url.json": json.dumps({"url": "x", "dir_info": {"editable": True}})}


def _editable(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pth: str,
    metadata: Mapping[str, str] = EDITABLE,
) -> None:
    source = tmp_path / "src"
    for name, text in _package("zoo_a").items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    # What ``site`` does with the file at start-up.
    monkeypatch.syspath_prepend(str(source))
    _install(
        site,
        "zoo-alpha",
        {"_zoo_alpha.pth": pth.format(source=source)},
        points="a = zoo_a",
        metadata=metadata,
    )


def test_an_editable_install_that_lists_its_directory_runs(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    _editable(site, tmp_path, monkeypatch, "# note\n{source}\n")
    assert _found("zoo-alpha").status == "found"
    assert ran == []
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)


@pytest.mark.parametrize(
    ("pth", "metadata", "reason"),
    [
        ("{source}\nimport _zoo_hook\n", EDITABLE, "runs code"),
        ("{source}\n", {}, "nothing says"),
        ("{source}\n", {"direct_url.json": '{"dir_info": []}'}, "nothing says"),
    ],
)
def test_an_editable_install_that_does_not_say_where_is_refused(
    site: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ran: list[str],
    pth: str,
    metadata: Mapping[str, str],
    reason: str,
) -> None:
    _editable(site, tmp_path, monkeypatch, pth, metadata)
    found = _found("zoo-alpha")
    assert found.status == "refused"
    assert reason in (found.reason or "")
    assert ran == []


def test_an_editable_install_counts_as_an_owner(
    site: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    _editable(site, tmp_path, monkeypatch, "{source}\n")
    _install(site, "zoo-beta", _package("zoo_a", manifest=None))
    with pytest.raises(PluginRefusedError, match="zoo-beta"):
        _load("zoo-alpha", "zoo_a.reader:Handler")
    discovery._exposing.cache_clear()
    assert set(discovery._exposing("zoo_a")) == {"zoo-alpha", "zoo-beta"}
    assert ran == []


def test_a_package_in_a_zip_file_on_the_path_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ran: list[str]
) -> None:
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    _install(unpacked, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as archive:
        for path in sorted(unpacked.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(unpacked).as_posix())
    monkeypatch.syspath_prepend(str(bundle))
    assert _found("zoo-alpha").status == "found"
    assert ran == []
    assert isinstance(_load("zoo-alpha", "zoo_a.reader:Handler"), type)
    assert ran == ["zoo_a", "zoo_a.reader"]


def test_the_listing_does_not_open_the_other_file_lists(
    site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing plugins reads the entry points and the plugins' own files. Only loading
    code asks every distribution which modules it has."""
    _install(site, "zoo-alpha", _package("zoo_a"), points="a = zoo_a")

    def refuse(package: str) -> tuple[str, ...]:
        raise AssertionError(package)

    monkeypatch.setattr(discovery, "_exposing", refuse)
    assert _found("zoo-alpha").status == "found"
