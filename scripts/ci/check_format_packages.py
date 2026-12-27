#!/usr/bin/env python3
"""Installs archivey and its format packages (``packages/``) the ways a user can, and
checks through archivey's public API that they work together.

    python scripts/ci/check_format_packages.py

needs ``uv`` and the network. It builds the wheels, then makes one new environment for
each form:

- ``extra``: ``archivey[free-threaded]`` from its wheel, which brings the packages'
  wheels;
- ``editable``: all from this tree with ``-e``;
- ``zip``: nothing installed, the wheels on ``PYTHONPATH`` as zip files;
- ``absent``: archivey's wheel alone;
- ``oldest``: archivey's wheel with the first packages of the same minor from PyPI,
  which may be installed beside any later archivey of that minor and use names of
  archivey that are not public (``OUR_PACKAGES_USE`` in ``tests/public_names.py``).
  There is nothing to try before that minor's first release.

In each it runs this file again with ``--probe``, which imports nothing but archivey and
the standard library. In ``extra`` it then runs the packages' own tests, against the
installed wheels: this tree's ``src/`` is not on the path. A test run in the development
environment proves none of this, since archivey and the packages are all imported from
the tree there.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import runpy
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
LEGACY = "archivey-legacy-formats"
PACKAGE = "archivey-package-formats"
IMAGES = "archivey-disk-images"
DMG = "archivey-dmg"
CODECS = "archivey-compressors"
PACKAGES = (CODECS, IMAGES, DMG, LEGACY, PACKAGE)
FIXTURES = ROOT / "tests" / "fixtures" / "rpm"
# zstd is not among them: it needs a package before Python 3.14.
PAYLOADS = ("gzip", "bzip2", "xz", "lzma", "none")
MEMBERS = 13
EXTERNAL = ROOT / "tests" / "fixtures" / "external"
# A file of each other format that has one in the tree, and how many members it has.
OTHERS = {
    "xar": (EXTERNAL / "xar_bsdtar" / "gzip.xar", 6),
    "cab": (EXTERNAL / "cab_libarchive" / "test_read_format_cab_3.cab", 4),
    "ar": (ROOT / "tests" / "fixtures" / "ar" / "gnu.a", 4),
    "cpio": (ROOT / "tests" / "fixtures" / "cpio" / "gnu-newc.cpio", 13),
    "deb": (ROOT / "tests" / "fixtures" / "deb" / "hello-xz.deb", 14),
    "makeself": (ROOT / "tests" / "fixtures" / "makeself" / "gzip-2.2.0.run", 6),
}
# The same of the legacy package's formats.
OLD = {
    "lha": (EXTERNAL / "lha_lhasa" / "lha_unix114i_h2_subdir.lzh", 3),
    "arj": (EXTERNAL / "arj_310" / "method1.arj", 4),
    "zoo": (EXTERNAL / "zoo_210" / "methods.zoo", 5),
}
# The formats a package gained after its minor's first release, which ``oldest`` installs,
# and the first minor in which every release of the package reads them.
LATER = {"zoo": (0, 8)}
# The same as OLD, of the disk-image package's. The ISO is written by tests/iso_minimal.py,
# which needs the standard library only.
DISKS = {
    "squashfs": (ROOT / "tests" / "fixtures" / "squashfs" / "gzip.sqfs", 12),
}
# The same of the DMG package's.
APPLE = {
    "dmg": (EXTERNAL / "dmg_hdiutil" / "hfs-UDZO.dmg", 9),
}
# The same of the compressors that need no library.
FILES = {
    "lzo": (EXTERNAL / "lzop" / "text.txt.lzo", 1),
}
# An ELF program with an ARJ archive after it: archivey finds it on every install.
ARJ_SFX = EXTERNAL / "arj_310" / "sfx_junior"
# "compress\n" three times, as Unix compress stores it.
DOT_Z = bytes.fromhex("1f9d9063deb48123a7cc9c390a020e2c7830a14082061102")
# "snappy\n" three times, in Snappy's framing format.
DOT_SZ = bytes.fromhex("ff060000734e61507059001000007870e0291518736e617070790a360700")
# "lz4\n" in an LZ4 frame. Reading it needs the lz4 package too.
DOT_LZ4 = bytes.fromhex("04224d1868400400000000000000cd040000806c7a340a00000000")
# A ZIP whose one member zlib's blast example fills (method 10, DCL Implode).
DCL_ZIP = bytes.fromhex(
    "504b0304140000000a000000210090866b50080000000d00000001000000610004822425"
    "8f807f504b01021400140000000a000000210090866b50080000000d0000000100000000"
    "0000000000000000000000000061504b050600000000010001002f000000270000000000"
)
DCL_TEXT = b"AIAIAIAIAIAIA"
FORMS = ("extra", "editable", "zip", "absent", "oldest")
# The first minor whose packages are on PyPI.
FIRST_MINOR = (0, 7)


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


def _folder(package: str) -> Path:
    return ROOT / "packages" / package


def _module(package: str) -> str:
    return package.replace("-", "_")


def _iso() -> bytes:
    return runpy.run_path(str(ROOT / "tests" / "iso_minimal.py"))["minimal_iso"]()


def _oldest() -> list[str]:
    """The first release of each package that this archivey may be installed beside, or
    nothing when there is none before this version."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    major, minor, patch = version["project"]["version"].split(".")[:3]
    # The digits only: 0.7.0rc1 comes before 0.7.0, which is not on PyPI yet.
    first = re.match(r"\d+", patch)
    if (int(major), int(minor)) < FIRST_MINOR or first is None or int(first[0]) == 0:
        return []
    return [f"{package}=={major}.{minor}.0" for package in PACKAGES]


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="format-packages-") as name:
        work = Path(name)
        wheels = work / "wheels"
        for project in (ROOT, *map(_folder, PACKAGES)):
            _run("uv", "build", "--quiet", "--wheel", project, "--out-dir", wheels)
        [core] = wheels.glob("archivey-*.whl")
        built = {
            package: next(wheels.glob(f"{_module(package)}-*.whl"))
            for package in PACKAGES
        }
        for form in FORMS:
            print(f"\n=== {form}", flush=True)
            oldest = _oldest() if form == "oldest" else []
            if form == "oldest" and not oldest:
                print("nothing older in this minor")
                continue
            python = _environment(work / form)
            env = {}
            if form == "extra":
                wanted = f"archivey[free-threaded] @ {core.as_uri()}"
                # A constraint, so it is still the extra that asks for a package, and
                # this tree's wheel that answers: never an index's newer upload.
                ours = work / "ours.txt"
                ours.write_text(
                    "".join(f"{n} @ {w.as_uri()}\n" for n, w in built.items()),
                    encoding="utf-8",
                )
                _install(python, "--constraint", ours, wanted)
            elif form == "editable":
                editable = (part for p in PACKAGES for part in ("-e", _folder(p)))
                _install(python, "-e", ROOT, *editable)
            elif form == "zip":
                env["PYTHONPATH"] = os.pathsep.join(map(str, (core, *built.values())))
            else:
                _install(python, core, *oldest)
            _run(python, Path(__file__).resolve(), "--probe", form, env=env)
            if form == "extra":
                _install(python, "pytest", "pytest-timeout")
                for folder in map(_folder, PACKAGES):
                    _run(
                        python, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        "-c", folder / "pyproject.toml", folder / "tests",
                    )  # fmt: skip
    return 0


# -- in the new environment ------------------------------------------------------------


def _loaded() -> list[str]:
    return [
        name for name in sys.modules if name.split(".")[0] in map(_module, PACKAGES)
    ]


def _expect(what: bool, message: object) -> None:
    if not what:
        raise SystemExit(f"FAILED: {message}")


def _listed(archivey: Any, data: bytes, config: Any) -> int:
    """How many members of a damaged archive are listed before its error."""
    count = 0
    try:
        with archivey.open_archive(io.BytesIO(data), config=config) as reader:
            for _ in reader:
                count += 1
    except archivey.exceptions.ReadError:
        pass
    return count


def probe(form: str) -> None:
    import importlib.metadata
    import importlib.util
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
        asked = [(rpm, PACKAGE), (ARJ_SFX, LEGACY)]
        asked += [(path, PACKAGE) for path, _ in OTHERS.values()]
        asked += [(path, LEGACY) for path, _ in OLD.values()]
        asked += [(path, IMAGES) for path, _ in DISKS.values()]
        asked += [(path, DMG) for path, _ in APPLE.values()]
        asked += [(path, CODECS) for path, _ in FILES.values()]
        for path, package in asked:
            try:
                archivey.open_archive(path)
            except archivey.PackageNotInstalledError as exc:
                _expect(f"pip install {package}" in str(exc), exc)
            else:
                raise SystemExit(f"FAILED: {path.name} opened without the package")
        for what, data, package in (
            ("a .Z", DOT_Z, LEGACY),
            ("an ISO", _iso(), IMAGES),
            ("a .sz", DOT_SZ, CODECS),
            ("an .lz4", DOT_LZ4, f"{CODECS} lz4"),
        ):
            try:
                archivey.open_archive(io.BytesIO(data))
            except archivey.PackageNotInstalledError as exc:
                _expect(f"pip install {package}" in str(exc), exc)
            else:
                raise SystemExit(f"FAILED: {what} opened without the package")
        with archivey.open_archive(io.BytesIO(DCL_ZIP)) as reader:
            [member] = reader.members()
            try:
                reader.read(member)
            except archivey.PackageNotInstalledError as exc:
                _expect(f"pip install {LEGACY}" in str(exc), exc)
            else:
                raise SystemExit("FAILED: DCL Implode data read without the package")
        # Four methods of ZIP need the package, which is named once.
        zip_support = archivey.format_availability("zip")
        named = [part.unlocks for part in zip_support.missing if part.name == LEGACY]
        _expect(zip_support.support.name == "PARTIAL", zip_support)
        _expect(named == [("shrink", "implode", "reduce", "dcl_implode")], named)
        return

    # Found, and none of its code run by what does not need it.
    providers = {provider.name: provider for provider in list_providers()}
    _expect(set(providers) == set(PACKAGES), providers)
    for provider in providers.values():
        _expect(provider.status is ProviderStatus.LOADED, provider)
        _expect(provider.problems == (), provider)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("a.txt", b"a")
    archive.seek(0)
    with archivey.open_archive(archive) as reader:
        _expect(reader.read("a.txt") == b"a", "a ZIP reads")
    for package in PACKAGES if form != "oldest" else ():
        version = importlib.metadata.version(package)
        _expect(version == archivey.__version__, f"{package} is {version}")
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

    minor = tuple(map(int, archivey.__version__.split(".")[:2]))
    for name, (path, count) in {**OTHERS, **OLD, **DISKS, **APPLE, **FILES}.items():
        if form == "oldest" and minor < LATER.get(name, minor):
            try:
                archivey.open_archive(path)
            except archivey.PackageNotInstalledError as exc:
                _expect(f"has no format {name!r}" in str(exc), exc)
            else:
                raise SystemExit(f"FAILED: an older package opened {path.name}")
            continue
        with archivey.open_archive(path) as reader:
            members = reader.members()
            _expect(reader.format == archivey.format_availability(name).format, path)
            _expect(len(members) == count, f"{path.name}: {len(members)} members")
            for member in members:
                if member.is_file:
                    reader.read(member)

    with archivey.open_archive(ARJ_SFX) as reader:
        [member] = reader.members()
        reader.read(member)
    with archivey.open_archive(io.BytesIO(DOT_Z)) as reader:
        [member] = reader.members()
        _expect(reader.read(member) == b"compress\n" * 3, "a .Z reads")
    with archivey.open_archive(io.BytesIO(DOT_SZ)) as reader:
        [member] = reader.members()
        _expect(reader.read(member) == b"snappy\n" * 3, "a .sz reads")
    if importlib.util.find_spec("lz4") is not None:
        with archivey.open_archive(io.BytesIO(DOT_LZ4)) as reader:
            [member] = reader.members()
            _expect(reader.read(member) == b"lz4\n", "an .lz4 reads")
    with archivey.open_archive(io.BytesIO(_iso())) as reader:
        _expect(reader.format == archivey.format_availability("iso").format, "an ISO")
        reader.members()
    with archivey.open_archive(io.BytesIO(DCL_ZIP)) as reader:
        [member] = reader.members()
        _expect(reader.read(member) == DCL_TEXT, "DCL Implode data reads")

    # The salvage search, which the package reaches through names that are not public.
    # A later header is zeroed: the one ``marker`` starts, or ends 58 bytes in.
    salvaging = archivey.ArchiveyConfig(salvage=archivey.config.SalvageLimits())
    for name, marker, which, into in (
        ("ar", b"`\n", 2, 58),
        ("cpio", b"070701", 3, 0),
        ("deb", b"`\n", 1, 58),
    ):
        path, _ = OTHERS[name]
        data = bytearray(path.read_bytes())
        at = -1
        for _ in range(which + 1):
            at = data.index(marker, at + 1)
        data[at - into : at - into + 60] = bytes(60)
        listed = [_listed(archivey, bytes(data), each) for each in (None, salvaging)]
        _expect(listed[0] < listed[1], f"salvage of {path.name} listed {listed}")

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
