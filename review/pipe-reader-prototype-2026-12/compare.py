"""Run every comparison of the prototype: ``python compare.py`` from the repo root.

Prints Markdown tables: which copied loops go wrong silently in each design, the
hidden pairs of the plan, what type checkers say, and the cost.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tracemalloc
import warnings
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT)]
warnings.simplefilter("ignore", DeprecationWarning)
logging.disable()

import consumer  # noqa: E402
import variants  # noqa: E402
from pipe_reader import by_id, open_pipe  # noqa: E402

import archivey  # noqa: E402
from tests.streams_util import NonSeekableBytesIO, ShortReadNonSeekable  # noqa: E402
from tests.test_zip_pipe import _Hand  # noqa: E402

VARIANTS: dict[str, Callable[[Any], Any]] = {
    "A opener only": variants.open_a,
    "B new item": variants.open_b,
    "C new name": variants.open_c,
    "D both": variants.open_d,
    "E both, no `name`": variants.open_e,
}


# -- Archives --------------------------------------------------------------------------


def tar(*files: tuple[str, bytes], mode: str = "w", link: str = "") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode) as f:  # type: ignore[call-overload]
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            f.addfile(info, io.BytesIO(data))
        if link:
            info = tarfile.TarInfo(link)
            info.type, info.linkname = tarfile.SYMTYPE, files[0][0]
            f.addfile(info)
    return out.getvalue()


def zip_(*files: tuple[str, bytes], link: str = "") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as f:
        for name, data in files:
            f.writestr(name, data)
        if link:
            info = zipfile.ZipInfo(link)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            f.writestr(info, files[0][0].encode())
    return out.getvalue()


def reversed_zip() -> bytes:
    hand = _Hand()
    for name, data in (b"dup", b"first"), (b"omitted", b"ignore"), (b"dup", b"second"):
        hand.local(name, data)
    return hand.directory(2, 0)


ONE = ("a.txt", b"hello")
ARCHIVES = {
    "TAR, one file": tar(ONE),
    "ZIP, one file": zip_(ONE),
    "ZIP, a file and a symlink": zip_(ONE, link="alias"),
    "TAR, one name twice": tar(ONE, ("a.txt", b"newer")),
    "ZIP, reversed copies and an unlisted entry": reversed_zip(),
}


# -- Loops a caller copies from a file example -------------------------------------------


def digest(stream: Any) -> str:
    return hashlib.sha256(stream.read()).hexdigest()


def by_type(reader: Any, entries: Any) -> dict[str, str]:
    return {m.name: digest(s) for m, s in entries if m.is_file}


def by_stream(reader: Any, entries: Any) -> dict[str, str]:
    return {m.name: digest(s) for m, s in entries if s is not None}


LOOPS = {
    "`if member.is_file`": by_type,
    "`if stream is not None`, keyed by name": by_stream,
}


def outcome(open_: Callable[[Any], Any], loop: Any, data: bytes, method: str) -> str:
    right = dict(consumer.index_file(io.BytesIO(data)))
    try:
        with open_(NonSeekableBytesIO(data)) as reader:
            entries = getattr(reader, method)()
            if hasattr(type(entries), "__enter__"):
                with entries as opened:
                    rows = loop(reader, opened)
            else:
                rows = loop(reader, entries)
    except (AttributeError, TypeError) as exc:
        return f"raises {type(exc).__name__}"
    return "right" if rows == right else "**WRONG, silent**"


def loops() -> None:
    for method, title in (
        ("stream_members", "The loop copied unchanged, `reader.stream_members()`"),
        (
            "stream_provisional_members",
            "The same loop body after the caller changes only the method name",
        ),
    ):
        print(f"\n### {title}\n")
        print("| Loop | Archive | " + " | ".join(VARIANTS) + " |")
        print("| --- | --- |" + " --- |" * len(VARIANTS))
        for loop_name, loop in LOOPS.items():
            for name, data in ARCHIVES.items():
                cells = [
                    outcome(open_, loop, data, method) for open_ in VARIANTS.values()
                ]
                print(f"| {loop_name} | {name} | " + " | ".join(cells) + " |")


# -- The plan's hidden pairs -------------------------------------------------------------


class Tracked(io.BytesIO):
    """Can seek, and records whether anything does."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.seeks = 0

    def seek(self, *args: Any) -> int:
        self.seeks += 1
        return super().seek(*args)


def observe(source: Any) -> Any:
    """Everything a caller of the prototype sees: entries, bytes, report, codes."""
    seen: list[Any] = []
    with open_pipe(source) as reader:
        try:
            with reader.stream_provisional_members() as entries:
                for entry, stream in entries:
                    try:
                        data = None if stream is None else stream.read()
                    except archivey.ArchiveyError as exc:
                        data = type(exc).__name__
                    seen.append((entry, data))
        except archivey.ArchiveyError as exc:
            seen.append(type(exc).__name__)
        report = reader.members_report()
        members = [
            (m.member_id, m.name, m.type, m.is_current, m.member_state_final)
            for m in report.members
        ]
        codes = sorted((c.value, n) for c, n in reader.diagnostics.counts.items())
    return seen, members, type(report.error).__name__, codes


def check(name: str, ok: bool) -> None:
    print(f"| {name} | {'pass' if ok else '**FAIL**'} |")


def pairs() -> None:
    print("\n### The plan's hidden pairs, on the prototype (E)\n")
    print("| Check | Result |\n| --- | --- |")
    damaged = bytearray(zip_(ONE, ("b.txt", b"other")))
    damaged[damaged.index(b"hello")] ^= 1
    archives = {
        **ARCHIVES,
        "compressed TAR": tar(ONE, ("b", b"2" * 200_000), mode="w:gz", link="l"),
        "TAR cut in a member": tar(ONE, ("b", b"2" * 5000))[:3000],
        "ZIP with damaged data": bytes(damaged),
    }
    same = started = short = quiet = True
    for data in archives.values():
        expected = observe(NonSeekableBytesIO(data))
        tracked = Tracked(data)
        same &= observe(tracked) == expected
        quiet &= tracked.seeks == 0
        later = io.BytesIO(b"x" * 37 + data)
        later.seek(37)
        started &= observe(later) == expected
        short &= observe(ShortReadNonSeekable(data, 7)) == expected
    check(
        f"A source that can seek gives what a pipe gives ({len(archives)} archives)",
        same,
    )
    check("It is never asked to seek", quiet)
    check("The same from a start position past 0", started)
    check("The same with short reads", short)

    refused = 0
    seven = next((ROOT / "tests/fixtures").rglob("*.7z")).read_bytes()
    for source in (io.BytesIO(seven), NonSeekableBytesIO(seven)):
        try:
            open_pipe(source)
        except archivey.exceptions.StreamNotSeekableError:
            refused += 1
    check("7z is refused from both", refused == 2)

    seen, members, _, _ = observe(NonSeekableBytesIO(reversed_zip()))
    ids = [e.member_id for e, _ in seen]
    check(
        "Reversed copies: pass ids 0, 1, 2; report ids 0, 2; current `dup` is 0",
        ids == [0, 1, 2] and [(m[0], m[3]) for m in members] == [(0, True), (2, False)],
    )

    right = True
    for data in ARCHIVES.values():
        want = consumer.index_file(io.BytesIO(data))
        for index in (consumer.index_before, consumer.index_after):
            right &= sorted(index(NonSeekableBytesIO(data))) == sorted(want)
    check("The hashing program is right on every archive, before and after", right)

    data = tar(ONE, ("b.txt", b"other"), ("c.txt", b"third"))
    with open_pipe(io.BytesIO(data)) as reader:
        with reader.stream_provisional_members() as entries:
            next(entries)
        resumed = [m.name for m in reader.members_report().members]
    check(
        "Leaving early frees the reader; the report then finishes it", len(resumed) == 3
    )
    with open_pipe(io.BytesIO(data)) as reader:
        try:
            with reader.stream_provisional_members() as entries:
                next(entries)
                raise KeyError
        except KeyError:
            resumed = [m.name for m in reader.members_report().members]
    check("So does an exception in the block", len(resumed) == 3)

    with open_pipe(NonSeekableBytesIO(zip_(ONE, link="alias"))) as reader:
        with reader.stream_provisional_members() as entries:
            kept = [entry for entry, _ in entries]
        final = by_id(reader.members_report().members)
        types = [final[e.member_id].type.name for e in kept]
    check("An entry keeps its meaning after the pass", types == ["FILE", "SYMLINK"])

    asked: list[Any] = []
    with (
        tempfile.TemporaryDirectory() as dest,
        open_pipe(NonSeekableBytesIO(zip_(ONE, link="alias"))) as reader,
    ):
        reader.extract_all(
            dest,
            members=lambda e: asked.append(e) or True,  # type: ignore[func-returns-value]
            filter=lambda m: m if m.is_file else None,
        )
        written = sorted(p.name for p in Path(dest).iterdir())
    check(
        "Extraction: the selector sees entries, the filter sees the real type",
        written == ["a.txt"] and len(asked) == 2,
    )

    with open_pipe(NonSeekableBytesIO(tar(("in.zip", zip_(ONE, link="l"))))) as outer:
        with outer.stream_provisional_members() as entries:
            _, stream = next(entries)
            with open_pipe(stream, parent=outer) as inner:
                names = [m.name for m in inner.members_report().members]
    check("A nested archive opens with `parent=`", names == ["a.txt", "l"])


# -- Messages and type checkers ------------------------------------------------------------


def messages() -> None:
    print("\n### What the copied loop raises in E and B, on a TAR with one file\n")
    for name in ("E both, no `name`", "B new item"):
        try:
            with VARIANTS[name](io.BytesIO(ARCHIVES["TAR, one file"])) as reader:
                by_type(reader, reader.stream_members())
        except AttributeError as exc:
            print(f"- **{name}:** `{exc}`")


SNIPPET = """\
import io
from archivey.reader import ForwardArchiveReader
from variants import open_{v}

def helper(reader: ForwardArchiveReader) -> int:
    return 0

with open_{v}(io.BytesIO()) as reader:
    {pass_}  # loop
        print(member.is_file)  # field
        print(member.name)  # name
    helper(reader)  # helper
"""
PASSES = {
    "stream_members": "for member, stream in reader.stream_members():",
    "stream_provisional_members": (
        "with reader.stream_provisional_members() as entries:\n"
        "      for member, stream in entries:"
    ),
}


def checkers() -> None:
    print("\n### What a type checker flags in the copied loop\n")
    print("| Checker | Line | " + " | ".join(VARIANTS) + " |")
    print("| --- | --- |" + " --- |" * len(VARIANTS))
    found: dict[tuple[str, str], list[str]] = {}
    for letter in "abcde":
        for method in ("stream_members", "stream_provisional_members"):
            path = HERE / f"_snippet_{letter}.py"
            path.write_text(SNIPPET.format(v=letter, pass_=PASSES[method]))
            lines = path.read_text().splitlines()
            for tool, args in {
                "ty": [
                    "check",
                    "--output-format",
                    "concise",
                    "--extra-search-path",
                    str(HERE),
                ],
                "pyrefly": [
                    "check",
                    "--output-format",
                    "min-text",
                    "--search-path",
                    str(HERE),
                ],
            }.items():
                run = subprocess.run(
                    [str(Path(sys.executable).parent / tool), *args, str(path)],
                    capture_output=True, text=True, cwd=ROOT, check=False,
                )  # fmt: skip
                flagged = {
                    int(n) for n in re.findall(rf"{path.name}:(\d+)", run.stdout)
                }
                for mark, label in (
                    ("loop", "the method"),
                    ("field", "`member.is_file`"),
                    ("name", "`member.name`"),
                    ("helper", "a helper typed `ForwardArchiveReader`"),
                ):
                    if method == "stream_provisional_members" and mark not in (
                        "field",
                        "name",
                    ):
                        continue
                    if method == "stream_provisional_members" and letter in "ab":
                        cell = "no such method"
                        found.setdefault((tool, label + ", method renamed"), []).append(
                            cell
                        )
                        continue
                    line = next(i for i, t in enumerate(lines, 1) if f"# {mark}" in t)
                    suffix = ", method renamed" if method != "stream_members" else ""
                    found.setdefault((tool, label + suffix), []).append(
                        "error" if line in flagged else "-"
                    )
            path.unlink()
    for (tool, label), cells in found.items():
        print(f"| {tool} | {label} | " + " | ".join(cells) + " |")


# -- Cost ------------------------------------------------------------------------------------


def costs() -> None:
    print("\n### Cost: 1,500 files of 20 KB, best of 7 interleaved runs\n")
    print("| Archive | Program | First bytes | Total | Python peak |")
    print("| --- | --- | --- | --- | --- |")
    files = [(f"d/{i}.txt", bytes([i % 251]) * 20_000) for i in range(1500)]
    for name, data in {"ZIP": zip_(*files), "TAR.GZ": tar(*files, mode="w:gz")}.items():
        programs = (
            ("pipe, today", consumer.index_before, NonSeekableBytesIO),
            ("pipe, prototype", consumer.index_after, NonSeekableBytesIO),
            ("file", consumer.index_file, io.BytesIO),
        )
        firsts: dict[str, float] = {}
        totals: dict[str, float] = {}
        plain = consumer._digest
        for _ in range(7):
            for label, index, source in programs:
                first: list[float] = []

                def timed(
                    stream: Any, first: list[float] = first, plain: Any = plain
                ) -> str:
                    if not first:
                        first.append(time.perf_counter())
                    return plain(stream)

                consumer._digest = timed
                start = time.perf_counter()
                assert len(index(source(data))) == 1500
                total = time.perf_counter() - start
                consumer._digest = plain
                totals[label] = min(total, totals.get(label, total))
                firsts[label] = min(first[0] - start, firsts.get(label, total))
        for label, index, source in programs:
            tracemalloc.start()
            index(source(data))
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            print(
                f"| {name} | {label} | {firsts[label] * 1000:.1f} ms | "
                f"{totals[label]:.2f} s | {peak / 1e6:.1f} MB |"
            )


if __name__ == "__main__":
    loops()
    pairs()
    messages()
    checkers()
    costs()
