#!/usr/bin/env python3
"""Read packages published today with archivey and with each format's own tool.

`.github/workflows/real-archives.yml` runs this once a day, in three steps:

- ``fetch WORK`` picks a few of the newest packages of each source in `SOURCES`,
  downloads them into ``WORK/archives`` and writes ``WORK/manifest.json``. It needs the
  network.
- ``compare WORK RESULT.json`` reads each one with archivey from the file, reads it
  again as a pipe, extracts it with the official tool, and writes the differences. It
  needs no network, and the workflow gives it none.
- ``scripts/ci/real_archives_issue.py`` puts new differences in one GitHub issue.

``check URL`` does the first two for one address, to reproduce a line of that issue.

What is compared: the names, whether each is a file, a directory or a symbolic link, the
files' sizes and SHA-256, and the link targets. Modes, owners and dates are left out:
in the run of 2026-12-27 over 3,423 archives those differences were choices (a ZIP's
exact Windows time, say) and not bugs. archivey reads the members and does not extract
them, so an extraction policy that refuses a link is not a difference.

A difference that was looked at and accepted goes in `real_archives_known.toml`.

The archives are files nobody has looked at. They get names made here, never the
server's; they are read under `ArchiveyConfig.UNTRUSTED`'s limits; and each one is read
in its own process, with a time limit. Stdlib only, except that ``read`` imports
archivey.

It needs a plain GNU tar. Some agent containers put a `tar` first on ``PATH`` that saves
an absolute symbolic link as a file, which shows here as a ``kind`` difference.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import gzip
import hashlib
import io
import json
import lzma
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

KNOWN = Path(__file__).with_name("real_archives_known.toml")

#: Archives taken from each source, how many of its newest packages they are drawn from,
#: and the largest download.
PER_SOURCE = 5
NEWEST = 200
MAX_BYTES = 20_000_000
#: The largest index read (Fedora's list of packages is 16 MB).
MAX_INDEX_BYTES = 100_000_000
#: Seconds for one read or one extraction of an archive.
TIME_LIMIT = 180
#: The official tool runs only when archivey read no more than this from the archive,
#: and no file it writes may be larger. The tools have no limits of their own.
MAX_EXTRACTED = 2 * 2**30

#: A file's entry is ("file", size, sha256), a link's ("symlink", target), a directory's
#: ("dir",). Anything else (a device, a FIFO) is ("other",).
Tree = dict[str, tuple[Any, ...]]


# --- fetch -----------------------------------------------------------------------------


def _get(url: str, limit: int = MAX_INDEX_BYTES) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"not https: {url[:200]!r}")
    request = urllib.request.Request(url, headers={"User-Agent": "real-archives/1.0"})
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except (urllib.error.HTTPError, TimeoutError, urllib.error.URLError) as e:
        if isinstance(e, urllib.error.HTTPError) and e.code < 500:
            raise
        time.sleep(5)
        response = urllib.request.urlopen(request, timeout=60)
    with response:
        if not response.url.startswith("https://"):
            raise ValueError(f"redirected away from https: {response.url[:200]!r}")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"larger than {limit} bytes")
    return data


def _json(url: str) -> Any:
    return json.loads(_get(url))


def _newest(dated: list[tuple[Any, str]]) -> list[str]:
    return [url for _, url in sorted(dated, reverse=True)[:NEWEST]]


def _quote(text: str) -> str:
    return urllib.parse.quote(text, safe="")


# Each source returns the addresses of recent packages. An entry may be a function that
# finds the address, for a feed that names only the package: only the drawn ones are
# asked.
Candidate = str | Callable[[], str]


def pypi(rng: random.Random) -> list[Candidate]:
    def pick(name: str, version: str) -> str:
        files = _json(f"https://pypi.org/pypi/{_quote(name)}/{_quote(version)}/json")
        return rng.choice([f["url"] for f in files["urls"] if f["size"] <= MAX_BYTES])

    feed = ET.fromstring(_get("https://pypi.org/rss/updates.xml"))
    titles = [t.text or "" for t in feed.iterfind("./channel/item/title")]
    pairs = [t.rsplit(" ", 1) for t in titles if " " in t]
    return [lambda n=n, v=v: pick(n, v) for n, v in pairs]


def npm(rng: random.Random) -> list[Candidate]:
    def newest(name: str) -> str:
        package = _json(f"https://registry.npmjs.org/{_quote(name)}")
        return package["versions"][package["dist-tags"]["latest"]]["dist"]["tarball"]

    changes = _json("https://replicate.npmjs.com/_changes?descending=true&limit=200")
    names = [c["id"] for c in changes["results"] if not c.get("deleted")]
    return [lambda n=n: newest(n) for n in names]


def crates(rng: random.Random) -> list[Candidate]:
    feed = ET.fromstring(_get("https://static.crates.io/rss/updates.xml"))
    links = [link.text or "" for link in feed.iterfind("./channel/item/link")]
    pairs = [link.split("/")[-2:] for link in links]
    return [
        f"https://static.crates.io/crates/{_quote(n)}/{_quote(n)}-{_quote(v)}.crate"
        for n, v in pairs
    ]


def rubygems(rng: random.Random) -> list[Candidate]:
    gems = _json("https://rubygems.org/api/v1/activity/just_updated.json")
    return [gem["gem_uri"] for gem in gems]


def go(rng: random.Random) -> list[Candidate]:
    def escape(text: str) -> str:
        # The proxy writes a capital as "!" and the small letter.
        return urllib.parse.quote(
            re.sub("[A-Z]", lambda m: "!" + m[0].lower(), text), "/!"
        )

    since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
    index = _get(
        f"https://index.golang.org/index?since={since:%Y-%m-%dT%H:%M:%SZ}&limit=500"
    )
    modules = [json.loads(line) for line in index.splitlines()]
    return [
        f"https://proxy.golang.org/{escape(m['Path'])}/@v/{escape(m['Version'])}.zip"
        for m in modules
    ]


def nuget(rng: random.Random) -> list[Candidate]:
    pages = _json("https://api.nuget.org/v3/catalog0/index.json")["items"]
    page = _json(max(pages, key=lambda p: p["commitTimeStamp"])["@id"])
    dated = []
    for item in page["items"]:
        if item["@type"] == "nuget:PackageDetails":
            name = item["nuget:id"].lower()
            version = item["nuget:version"].lower().split("+")[0]
            url = f"https://api.nuget.org/v3-flatcontainer/{name}/{version}/{name}.{version}.nupkg"
            dated.append((item["commitTimeStamp"], url))
    return [*_newest(dated)]


def conda(rng: random.Random) -> list[Candidate]:
    base = (
        f"https://conda.anaconda.org/conda-forge/{rng.choice(['noarch', 'linux-64'])}/"
    )
    index = json.loads(_get(base + "current_repodata.json"))
    packages = index["packages"] | index["packages.conda"]
    dated = [
        (p.get("timestamp", 0), base + _quote(name))
        for name, p in packages.items()
        if p["size"] <= MAX_BYTES
    ]
    return [*_newest(dated)]


def debian(rng: random.Random) -> list[Candidate]:
    # Packages built since the last archive update, a few hours old.
    base = "https://incoming.debian.org/debian-buildd/"
    index = lzma.decompress(
        _get(base + "dists/buildd-unstable/main/binary-amd64/Packages.xz")
    ).decode()
    found = re.findall(r"^Filename: (\S+)\nSize: (\d+)$", index, re.MULTILINE)
    return [base + name for name, size in found if int(size) <= MAX_BYTES]


def fedora(rng: random.Random) -> list[Candidate]:
    base = "https://dl.fedoraproject.org/pub/fedora/linux/development/rawhide/Everything/x86_64/os/"
    href = re.search(
        rb'href="([^"]*-primary\.xml\.zst)"', _get(base + "repodata/repomd.xml")
    )
    if href is None:
        raise ValueError("no primary.xml.zst in repomd.xml")
    index = subprocess.run(
        ["zstd", "-dc"],
        input=_get(base + href[1].decode()),
        check=True,
        capture_output=True,
    ).stdout
    found = re.findall(
        rb'<time file="\d+" build="(\d+)"/>\s*'
        rb'<size package="(\d+)"[^>]*>\s*<location href="([^"]+)"',
        index,
    )
    dated = [
        (int(built), base + urllib.parse.quote(path.decode()))
        for built, size, path in found
        if int(size) <= MAX_BYTES
    ]
    return [*_newest(dated)]


def alpine(rng: random.Random) -> list[Candidate]:
    base = "https://dl-cdn.alpinelinux.org/alpine/edge/community/x86_64/"
    # A signature member, then the index: gzip reads both, tarfile finds the index.
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(_get(base + "APKINDEX.tar.gz"))),
                      ignore_zeros=True) as tar:  # fmt: skip
        member = tar.extractfile("APKINDEX")
        assert member is not None
        index = member.read().decode()
    dated = []
    for block in index.split("\n\n"):
        fields = dict(line.split(":", 1) for line in block.splitlines() if ":" in line)
        if fields and int(fields["S"]) <= MAX_BYTES:
            dated.append((int(fields["t"]), f"{base}{fields['P']}-{fields['V']}.apk"))
    return [*_newest(dated)]


def arch(rng: random.Random) -> list[Candidate]:
    base = "https://geo.mirror.pkgbuild.com/extra/os/x86_64/"
    dated = []
    with tarfile.open(fileobj=io.BytesIO(_get(base + "extra.db.tar.gz"))) as tar:
        for info in tar:
            if not info.name.endswith("/desc"):
                continue
            member = tar.extractfile(info)
            assert member is not None
            lines = member.read().decode().splitlines()
            value = {k: lines[i + 1] for i, k in enumerate(lines) if k.startswith("%")}
            if int(value["%CSIZE%"]) <= MAX_BYTES:
                dated.append(
                    (int(value["%BUILDDATE%"]), base + _quote(value["%FILENAME%"]))
                )
    return [*_newest(dated)]


def aminet(rng: random.Random) -> list[Candidate]:
    page = _get("https://aminet.net/recent").decode("latin-1")
    found = re.findall(r'href="(/[\w/.+-]+\.(?:lha|lzh|zip|7z))"', page)
    return ["https://aminet.net" + path for path in sorted(set(found))]


SOURCES: dict[str, Callable[[random.Random], list[Candidate]]] = {
    f.__name__: f
    for f in (
        pypi, npm, crates, rubygems, go, nuget, conda, debian, fedora, alpine, arch, aminet,
    )
}  # fmt: skip


#: The official tool for each file ending, the longest first.
TOOLS = {
    ".tar.gz": "tar", ".tar.bz2": "tar", ".tar.xz": "tar", ".tar.zst": "tar",
    ".tgz": "tar", ".crate": "tar", ".gem": "tar", ".apk": "tar", ".tar": "tar",
    ".zip": "unzip", ".whl": "unzip", ".egg": "unzip", ".nupkg": "unzip",
    ".conda": "unzip", ".jar": "unzip",
    ".deb": "dpkg-deb", ".rpm": "rpm2cpio", ".7z": "7z", ".lha": "7z", ".lzh": "7z",
}  # fmt: skip


def ending(url: str) -> str | None:
    """The entry of `TOOLS` that ends the address, or None."""
    name = urllib.parse.urlsplit(url).path.lower()
    return next(
        (e for e in sorted(TOOLS, key=len, reverse=True) if name.endswith(e)), None
    )


def _download(url: str, source: str, folder: Path, number: int) -> dict | None:
    suffix = ending(url)
    if suffix is None:
        print(f"{source}: no tool for {url[:200]}")
        return None
    data = _get(url, MAX_BYTES)
    name = f"{source}-{number}{suffix}"
    (folder / name).write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return {"file": name, "source": source, "url": url, "sha256": digest}


def fetch(work: Path, seed: str) -> int:
    print(f"seed: {seed}")
    folder = work / "archives"
    folder.mkdir(parents=True)
    manifest, empty = [], []
    for source, candidates in SOURCES.items():
        rng = random.Random(f"{seed}/{source}")
        got = 0
        try:
            urls = candidates(rng)
            rng.shuffle(urls)
            # A few more than needed: a package can be gone, too large, or of a kind
            # with no tool here (a `.exe` on PyPI).
            for candidate in urls[: PER_SOURCE * 3]:
                if got == PER_SOURCE:
                    break
                try:
                    url = candidate if isinstance(candidate, str) else candidate()
                    entry = _download(url, source, folder, got)
                except Exception as e:  # noqa: BLE001
                    print(f"{source}: skipped one: {e!r}"[:300])
                    continue
                if entry is not None:
                    manifest.append(entry)
                    got += 1
        except Exception as e:  # noqa: BLE001
            print(f"{source}: its index was not read: {e!r}"[:300])
        print(f"{source}: {got} archives")
        if not got:
            empty.append(source)
    (work / "manifest.json").write_text(json.dumps(manifest, indent=1))
    if len(empty) * 2 >= len(SOURCES):
        print(f"half the sources or more gave nothing: {', '.join(empty)}")
        return 1
    return 0


# --- read, in its own process ----------------------------------------------------------


def _key(name: str) -> str:
    """A name as the tools write it: no leading `./` or `/`, no trailing `/`."""
    parts = [p for p in name.split("/") if p not in ("", ".")]
    return "/".join(parts)


def _printable(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode()


def read(path: Path, pipe: bool) -> dict:
    """What archivey says about an archive, as `compare` wants it."""
    import dataclasses

    import archivey
    from archivey.config import DiagnosticPolicy, FormatPolicy
    from archivey.diagnostics import DiagnosticGroup
    from archivey.exceptions import ResourceLimitError, StreamNotSeekableError

    # Every format, and a problem is reported instead of ending the read.
    config = dataclasses.replace(
        archivey.ArchiveyConfig.UNTRUSTED,
        formats=FormatPolicy(),
        diagnostic_policy=DiagnosticPolicy(),
    )
    out: dict[str, Any] = {"tree": {}, "damage": []}
    found: dict[int, tuple[Any, ...]] = {}
    try:
        with open(path, "rb") as f:
            opener = archivey.open_pipe if pipe else archivey.open_archive
            with opener(f if pipe else path, config=config) as reader:
                out["format"] = str(reader.format)
                members = []
                for member, stream in reader.stream_members():
                    members.append(member)
                    if stream is not None:
                        digest, size = hashlib.sha256(), 0
                        while chunk := stream.read(1 << 20):
                            digest.update(chunk)
                            size += len(chunk)
                        found[len(members)] = ("file", size, digest.hexdigest())
                out["damage"] = sorted(
                    str(c)
                    for c in reader.diagnostics.counts
                    if c.group is DiagnosticGroup.DAMAGE
                )
                # After the loop: a ZIP read as a pipe knows the types only then.
                for number, m in enumerate(members, 1):
                    if not m.is_current:
                        continue
                    if m.is_dir:
                        entry: tuple[Any, ...] = ("dir",)
                    elif m.type is archivey.MemberType.SYMLINK:
                        entry = ("symlink", m.link_target)
                    elif m.type is archivey.MemberType.HARDLINK:
                        entry = ("hardlink", _key(m.link_target or ""))
                    elif m.is_file:
                        entry = found.get(number, ("other",))
                    else:
                        entry = ("other",)
                    out["tree"][_key(m.name)] = entry
    except (ResourceLimitError, StreamNotSeekableError) as e:
        out["skipped"] = f"{type(e).__name__}: {e}"
    except archivey.ArchiveyError as e:
        out["error"] = f"{type(e).__name__}: {e}"
    tree = out["tree"]
    for name, entry in tree.items():
        seen = {name}
        while entry[0] == "hardlink" and entry[1] in tree and entry[1] not in seen:
            seen.add(entry[1])
            entry = tree[entry[1]]
        tree[name] = entry
    return out


# --- compare ---------------------------------------------------------------------------

_ENV = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8", "TZ": "UTC"}


def _run(
    command: list[str], cwd: Path, stdin: Any = subprocess.DEVNULL
) -> tuple[int, str]:
    try:
        done = subprocess.run(
            command, cwd=cwd, stdin=stdin, env=_ENV, capture_output=True, timeout=TIME_LIMIT,
            check=False,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return -1, f"no answer in {TIME_LIMIT} seconds"
    return done.returncode, done.stderr[-400:].decode("utf-8", "replace").strip()


def _extract(path: Path, into: Path) -> str | None:
    """Extract with the official tool. Returns its complaint, or None."""
    suffix = ending(path.name)
    assert suffix is not None
    tool, file = TOOLS[suffix], str(path)
    if tool in ("dpkg-deb", "rpm2cpio"):
        # Two programs with a file between them, so each one's exit code is seen.
        steps = {
            "dpkg-deb": [
                (["dpkg-deb", "--fsys-tarfile", file], ["tar", "-x"], into),
                (["dpkg-deb", "--ctrl-tarfile", file], ["tar", "-x"], into / "DEBIAN"),
            ],
            "rpm2cpio": [
                (["rpm2cpio", file],
                 ["cpio", "-idm", "--no-absolute-filenames", "--quiet"], into),
            ],
        }  # fmt: skip
        for first, second, folder in steps[tool]:
            folder.mkdir(exist_ok=True)
            with tempfile.TemporaryFile() as between:
                try:
                    done = subprocess.run(
                        first, stdout=between, stderr=subprocess.PIPE, env=_ENV,
                        timeout=TIME_LIMIT, check=False,
                    )  # fmt: skip
                except subprocess.TimeoutExpired:
                    return f"{first[0]}: no answer in {TIME_LIMIT} seconds"
                if done.returncode:
                    return (
                        f"{first[0]}: {done.stderr[-400:].decode('utf-8', 'replace')}"
                    )
                between.seek(0)
                code, text = _run(second, folder, between)
            if code:
                return f"{second[0]}: exit {code}: {text}"
        return None
    command = {
        "tar": ["tar", "-xf", file, "--no-same-owner"],
        "unzip": ["unzip", "-qq", "-o", file],
        "7z": ["7z", "x", "-y", "-bd", "-bso0", file],
    }[tool]
    code, text = _run(command, into)
    # unzip says 1 for a warning, with every file extracted.
    return (
        None if code == 0 or (tool == "unzip" and code == 1) else f"exit {code}: {text}"
    )


def _on_disk(root: Path) -> Tree:
    tree: Tree = {}
    for folder, folders, files in os.walk(root):
        for name in folders + files:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            entry: tuple[Any, ...]
            if stat.S_ISLNK(info.st_mode):
                entry = ("symlink", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                entry = ("dir",)
                # A directory without permission would hide what is in it.
                os.chmod(path, 0o700)
            elif stat.S_ISREG(info.st_mode):
                os.chmod(path, 0o600)
                with open(path, "rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
                entry = ("file", info.st_size, digest)
            else:
                entry = ("other",)
            tree[os.path.relpath(path, root)] = entry
    return tree


def differences(ours: Tree, theirs: Tree, other: str) -> Iterator[tuple[str, str]]:
    """(kind, detail) for each entry the two trees do not agree on."""
    parents = {str(p) for name in ours for p in Path(name).parents}
    for name in sorted(ours.keys() | theirs.keys()):
        a, b = ours.get(name), theirs.get(name)
        if a == b:
            continue
        shown = _printable(name)
        if a is None:
            # A tool makes the directories a member needs; the archive does not list
            # them.
            if b != ("dir",) or name not in parents:
                yield "missing", f"{shown}: only {other} has it"
        elif b is None:
            if a != ("other",):
                yield "extra", f"{shown}: {other} does not have it"
        elif a[0] != b[0]:
            yield "kind", f"{shown}: archivey {a[0]}, {other} {b[0]}"
        elif a[0] == "symlink":
            yield "link", _printable(f"{name}: archivey {a[1]!r}, {other} {b[1]!r}")
        else:
            yield "content", f"{shown}: archivey {a[1]} bytes, {other} {b[1]} bytes"


def _read_in_child(path: Path, cwd: Path, pipe: bool) -> dict:
    out = cwd / "read.json"
    out.unlink(missing_ok=True)
    command = [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "read",
        str(path),
        str(out),
    ]
    code, text = _run(command + ["--pipe"] * pipe, cwd)
    if code:
        return {"crash": f"exit {code}: {text}", "tree": {}, "damage": []}
    result = json.loads(out.read_text())
    # "" is the archive's own top directory, "./" in a .deb.
    result["tree"] = {k: tuple(v) for k, v in result["tree"].items() if k}
    return result


def check_one(path: Path, work: Path) -> tuple[list[tuple[str, str]], str]:
    """The findings of one archive as (kind, detail), and one word for the log."""
    findings: list[tuple[str, str]] = []
    shutil.rmtree(work, ignore_errors=True)
    (work / "tool").mkdir(parents=True)
    # archivey first: its limits stop a bomb that it can read. When it fails with an
    # error the tree is empty, and only the size limit per file and TIME_LIMIT bound
    # what the tool writes.
    ours = _read_in_child(path, work, pipe=False)
    tool = TOOLS[ending(path.name) or ""]
    if "crash" in ours:
        return [("crash", ours["crash"])], "crash"
    if "skipped" in ours:
        return [], f"skipped ({ours['skipped']})"
    size = sum(entry[1] for entry in ours["tree"].values() if entry[0] == "file")
    if size > MAX_EXTRACTED:
        return [], f"skipped ({size} bytes unpacked)"
    complaint = _extract(path, work / "tool")
    if complaint and ("error" in ours or ours["damage"]):
        return [], f"both refuse it ({complaint})"
    if complaint:
        return [("tool-refuses", f"{tool}: {complaint}")], ""
    if "error" in ours:
        return [("error", ours["error"])], ""
    findings += [
        (f"damage:{code}", f"{tool} reads it without a complaint")
        for code in ours["damage"]
    ]
    findings += differences(ours["tree"], _on_disk(work / "tool"), tool)
    piped = _read_in_child(path, work, pipe=True)
    if "skipped" not in piped:
        for problem in ("crash", "error"):
            if problem in piped:
                findings.append((f"pipe-{problem}", piped[problem]))
                break
        else:
            pairs = differences(ours["tree"], piped["tree"], "the pipe reader")
            findings += [(f"pipe-{kind}", detail) for kind, detail in pairs]
    return findings, f"{len(ours['tree'])} members"


def is_known(
    known: list[dict], source: str, suffix: str, kind: str, detail: str
) -> bool:
    """Whether an entry of `real_archives_known.toml` accepts this difference."""
    return any(
        entry.get("source", source) == source
        and entry.get("ending", suffix) == suffix
        and entry["kind"] == kind
        and re.search(entry.get("detail", ""), detail)
        for entry in known
    )


def _inside(entry: dict, unpacked: Path, folder: Path) -> list[dict]:
    """The archives in a gem or a conda package, which hold the package's files."""
    if not entry["file"].endswith((".gem", ".conda")):
        return []
    out = []
    for number, path in enumerate(sorted(unpacked.iterdir())):
        suffix = ending(path.name)
        if suffix and path.is_file() and not path.is_symlink():
            name = f"{Path(entry['file']).stem}-in{number}{suffix}"
            shutil.copyfile(path, folder / name)
            out.append({**entry, "file": name, "inside": path.name})
    return out


def _check_entry(
    entry: dict, work: Path, known: list[dict]
) -> tuple[list[str], list[dict]]:
    """Checks one archive and what `_inside` finds in it: (log lines, report entries)."""
    path = work / ("inside" if "inside" in entry else "archives") / entry["file"]
    scratch = work / "scratch" / entry["file"]
    suffix = ending(entry["file"]) or ""
    start = time.monotonic()
    findings, note = check_one(path, scratch)
    where = entry["url"] + (f" > {entry['inside']}" if "inside" in entry else "")
    log = [f"{entry['file']}: {note}, {time.monotonic() - start:.1f} s, {where}"]
    kinds: dict[str, list[str]] = {}
    for kind, detail in findings:
        if is_known(known, entry["source"], suffix, kind, detail):
            log.append(f"  known {kind}: {detail}")
        else:
            log.append(f"  {kind}: {detail}")
            kinds.setdefault(kind, []).append(detail)
    report = [
        {
            **entry,
            "ending": suffix,
            "kind": k,
            "count": len(d),
            "details": [text[:1000] for text in d[:3]],
        }
        for k, d in kinds.items()
    ]
    if "inside" not in entry:
        for inner in _inside(entry, scratch / "tool", work / "inside"):
            more_log, more_report = _check_entry(inner, work, known)
            log += more_log
            report += more_report
    shutil.rmtree(scratch, ignore_errors=True)
    return log, report


def compare(work: Path, result: Path) -> int:
    import resource

    # The child processes inherit it.
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    soft = MAX_EXTRACTED if hard == resource.RLIM_INFINITY else min(MAX_EXTRACTED, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    known = tomllib.loads(KNOWN.read_text(encoding="utf-8")).get("known", [])
    manifest = json.loads((work / "manifest.json").read_text())
    (work / "inside").mkdir(exist_ok=True)
    report: list[dict] = []
    checked = 0
    # Threads: the work is in the child processes.
    with concurrent.futures.ThreadPoolExecutor(os.cpu_count()) as pool:
        for log, found in pool.map(lambda e: _check_entry(e, work, known), manifest):
            print(*log, sep="\n")
            checked += sum(not line.startswith("  ") for line in log)
            report += found
    result.write_text(json.dumps({"checked": checked, "findings": report}, indent=1))
    print(f"{checked} archives checked, {len(report)} differences to report")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("fetch")
    sub.add_argument("work", type=Path)
    sub.add_argument(
        "--seed", default=f"{datetime.datetime.now(datetime.UTC):%Y-%m-%d}"
    )
    sub = commands.add_parser("compare")
    sub.add_argument("work", type=Path)
    sub.add_argument("result", type=Path)
    sub = commands.add_parser("check")
    sub.add_argument("url")
    sub = commands.add_parser("read")
    sub.add_argument("path", type=Path)
    sub.add_argument("result", type=Path)
    sub.add_argument("--pipe", action="store_true")
    args = parser.parse_args()
    if args.command == "fetch":
        return fetch(args.work.resolve(), args.seed)
    if args.command == "compare":
        return compare(args.work.resolve(), args.result.resolve())
    if args.command == "read":
        args.result.write_text(json.dumps(read(args.path, args.pipe)))
        return 0
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        (work / "archives").mkdir()
        entry = _download(args.url, "check", work / "archives", 0)
        if entry is None:
            return 2
        (work / "manifest.json").write_text(json.dumps([entry]))
        return compare(work, work / "result.json")


if __name__ == "__main__":
    sys.exit(main())
