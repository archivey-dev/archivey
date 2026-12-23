#!/usr/bin/env python3
"""Installs archivey and its format packages (``packages/``) the ways a user can, and
checks through archivey's public API that they work together.

    python scripts/ci/check_format_packages.py

needs ``uv`` and the network. It builds the wheels, then makes one new environment for
each form:

- ``extra``: ``archivey[free-threaded]`` from its wheel, which brings the package's
  wheel;
- ``editable``: both from this tree with ``-e``;
- ``zip``: nothing installed, the two wheels on ``PYTHONPATH`` as zip files;
- ``absent``: archivey's wheel alone.

In each it runs this file again with ``--probe``, which imports nothing but archivey and
the standard library. In ``extra`` it then runs the package's own tests, against the
installed wheels: this tree's ``src/`` is not on the path. A test run in the development
environment proves none of this, since archivey and the package are both imported from
the tree there.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages" / "archivey-package-formats"
MODULE = "archivey_package_formats"
FIXTURES = ROOT / "tests" / "fixtures" / "rpm"
# zstd is not among them: it needs a package before Python 3.14.
PAYLOADS = ("gzip", "bzip2", "xz", "lzma", "none")
MEMBERS = 13
EXTERNAL = ROOT / "tests" / "fixtures" / "external"
# A file of each other format that has one in the tree, and how many members it has.
OTHERS = {
    "xar": (EXTERNAL / "xar_bsdtar" / "gzip.xar", 6),
    "cab": (EXTERNAL / "cab_libarchive" / "test_read_format_cab_3.cab", 4),
    "makeself": (ROOT / "tests" / "fixtures" / "makeself" / "gzip-2.2.0.run", 6),
}
FORMS = ("extra", "editable", "zip", "absent")


def _run(*command: str | Path, env: dict[str, str] | None = None) -> None:
    print("+", *command, flush=True)
    subprocess.run(
        [str(part) for part in command],
        check=True,
        # Not the tree: an empty directory, so nothing is imported from the working one.
        cwd=tempfile.gettempdir(),
        env={**os.environ, **(env or {})},
    )


def _environment(folder: Path) -> Path:
    _run("uv", "venv", "--quiet", "--python", sys.executable, folder)
    windows = sys.platform == "win32"
    return folder / ("Scripts/python.exe" if windows else "bin/python")


def _install(python: Path, *what: str | Path) -> None:
    _run("uv", "pip", "install", "--quiet", "--python", python, *what)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="format-packages-") as name:
        work = Path(name)
        wheels = work / "wheels"
        for project in (ROOT, PACKAGE):
            _run("uv", "build", "--quiet", "--wheel", project, "--out-dir", wheels)
        [core] = wheels.glob("archivey-*.whl")
        [package] = wheels.glob(f"{MODULE}-*.whl")
        for form in FORMS:
            print(f"\n=== {form}", flush=True)
            python = _environment(work / form)
            env = {}
            if form == "extra":
                wanted = f"archivey[free-threaded] @ {core.as_uri()}"
                # A constraint, so it is still the extra that asks for the package, and
                # this tree's wheel that answers: never an index's newer upload.
                ours = work / "ours.txt"
                ours.write_text(
                    f"archivey-package-formats @ {package.as_uri()}\n", encoding="utf-8"
                )
                _install(python, "--constraint", ours, wanted)
            elif form == "editable":
                _install(python, "-e", ROOT, "-e", PACKAGE)
            elif form == "zip":
                env["PYTHONPATH"] = os.pathsep.join(map(str, (core, package)))
            else:
                _install(python, core)
            _run(python, Path(__file__).resolve(), "--probe", form, env=env)
            if form == "extra":
                _install(python, "pytest", "pytest-timeout")
                _run(
                    python, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    "-c", PACKAGE / "pyproject.toml", PACKAGE / "tests",
                )  # fmt: skip
    return 0


# -- in the new environment ------------------------------------------------------------


def _loaded() -> list[str]:
    return [name for name in sys.modules if name.split(".")[0] == MODULE]


def _expect(what: bool, message: object) -> None:
    if not what:
        raise SystemExit(f"FAILED: {message}")


def probe(form: str) -> None:
    import importlib.metadata
    import io
    import zipfile

    import archivey
    from archivey.config import ListingLimits
    from archivey.formats import ProviderStatus, list_providers

    where = archivey.__file__ or ""
    print(f"archivey {archivey.__version__} from {where}")
    in_tree = Path(where).is_relative_to(ROOT)
    _expect(in_tree == (form == "editable"), f"archivey comes from {where}")
    rpm = FIXTURES / "payload-gzip.rpm"

    if form == "absent":
        _expect(list_providers() == [], list_providers())
        for path in (rpm, *(path for path, _ in OTHERS.values())):
            try:
                archivey.open_archive(path)
            except archivey.PackageNotInstalledError as exc:
                _expect("pip install archivey-package-formats" in str(exc), exc)
            else:
                raise SystemExit(f"FAILED: {path.name} opened without the package")
        return

    # Found, and none of its code run by what does not need it.
    [provider] = list_providers()
    _expect(provider.name == "archivey-package-formats", provider)
    _expect(provider.status is ProviderStatus.LOADED, provider)
    _expect(provider.problems == (), provider)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("a.txt", b"a")
    archive.seek(0)
    with archivey.open_archive(archive) as reader:
        _expect(reader.read("a.txt") == b"a", "a ZIP reads")
    version = importlib.metadata.version("archivey-package-formats")
    _expect(version == archivey.__version__, f"the package is {version}")
    known = archivey.format_availability("rpm")
    _expect(archivey.detect_format(rpm).format == known.format, "an RPM is detected")
    _expect(_loaded() == [], f"archivey imported {_loaded()} without an RPM to read")

    # A policy that allows archivey alone keeps the package's code out.
    only = archivey.ArchiveyConfig(
        formats=archivey.FormatPolicy(providers={"archivey"})
    )
    try:
        archivey.open_archive(rpm, config=only)
    except archivey.ArchiveyError:
        _expect(_loaded() == [], f"a barred package ran: {_loaded()}")
    else:
        raise SystemExit("FAILED: a barred package opened an RPM")

    for payload in PAYLOADS:
        with archivey.open_archive(FIXTURES / f"payload-{payload}.rpm") as reader:
            members = reader.members()
            _expect(len(members) == MEMBERS, f"{payload}: {len(members)} members")
            read = [reader.read(m) for m in members if m.is_file]
            _expect(b"#!/bin/sh\necho hi\n" in read, f"{payload}: the data")

    for name, (path, count) in OTHERS.items():
        with archivey.open_archive(path) as reader:
            members = reader.members()
            _expect(reader.format == archivey.format_availability(name).format, path)
            _expect(len(members) == count, f"{path.name}: {len(members)} members")
            for member in members:
                if member.is_file:
                    reader.read(member)

    # A limit, a damaged package, and no file left open by any of it.
    small = archivey.ArchiveyConfig(listing_limits=ListingLimits(max_members=2))
    try:
        with archivey.open_archive(rpm, config=small) as reader:
            reader.members()
    except archivey.ResourceLimitError:
        pass
    else:
        raise SystemExit("FAILED: max_members did not stop the listing")
    try:
        archivey.open_archive(io.BytesIO(rpm.read_bytes()[:400]))
    except archivey.ArchiveyError:
        pass
    else:
        raise SystemExit("FAILED: a cut package opened")
    fds = Path("/proc/self/fd")
    if fds.exists():
        targets = [os.readlink(fd) for fd in fds.iterdir() if fd.is_symlink()]
        _expect(not [t for t in targets if t.endswith(".rpm")], targets)
    print(f"{form}: OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n\n")[0])
    parser.add_argument("--probe", choices=FORMS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.probe:
        probe(args.probe)
    else:
        raise SystemExit(main())
