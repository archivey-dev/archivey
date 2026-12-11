"""Measure legacy ZIP fallback choices on localized Obsidian help paths.

Download the Git tree as tree.json from
https://api.github.com/repos/obsidianmd/obsidian-help/git/trees/dfcde45808a911f65e64de4337eb9d479a8d51bc?recursive=1
Run with chardet==7.7.0 and charset-normalizer==3.4.4 installed:
    python -m benchmarks.legacy_names tree.json
"""

from __future__ import annotations

import io
import json
import logging
import random
import statistics
import sys
import time
import zipfile
from collections.abc import Callable
from importlib import import_module
from pathlib import Path

import archivey
from archivey.internal.name_guess import guess

_CODECS = {
    "de": ("cp437", "cp1252"),
    "fr": ("cp850", "cp1252"),
    "ja": ("cp932", "euc_jp"),
    "ko": ("cp949",),
    "zh": ("gbk",),
    "zh-TW": ("big5",),
    "ru": ("cp866",),
}

Case = tuple[list[bytes], list[str]]
Detector = Callable[[list[bytes]], str | None]


def _decode(fn: Detector, names: list[bytes]) -> tuple[list[str], str | None]:
    legacy = []
    out = []
    for i, raw in enumerate(names):
        try:
            out.append(raw.decode())
        except UnicodeDecodeError:
            legacy.append(i)
            out.append("")
    codec = fn([names[i] for i in legacy]) if legacy else None
    for i in legacy:
        try:
            out[i] = names[i].decode(codec or "cp437")
        except (UnicodeError, LookupError):
            out[i] = names[i].decode("cp437")
    return out, codec


def _cases(paths: list[str], lang: str, codec: str) -> list[Case]:
    items = []
    for name in sorted(paths):
        if not name.startswith(lang + "/") or name.isascii():
            continue
        try:
            raw = name.encode(codec)
        except UnicodeEncodeError:
            continue
        if raw.decode(codec) == name:
            items.append((raw, name))
    random.Random(13).shuffle(items)
    return [
        (list(raw), list(names))
        for i in range(0, len(items) - 2, 3)
        for raw, names in [zip(*items[i : i + 3], strict=True)]
    ]


def _zip(raw_names: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i, raw in enumerate(raw_names):
            zf.writestr(chr(65 + i) * len(raw), b"")
    data = buf.getvalue()
    for i, raw in enumerate(raw_names):
        data = data.replace(bytes([65 + i]) * len(raw), raw)
    return data


def _list(data: bytes) -> list[str]:
    with archivey.open_archive(io.BytesIO(data)) as reader:
        return [m.name for m in reader.members()]


def _time(run: Callable[[], object], count: int) -> float:
    times = []
    for _ in range(5):
        start = time.process_time_ns()
        run()
        times.append((time.process_time_ns() - start) / 1000 / count)
    return round(statistics.median(times), 1)


def main() -> None:
    logging.disable(logging.WARNING)
    tree = json.loads(Path(sys.argv[1]).read_bytes())
    paths = [x["path"] for x in tree["tree"] if x["type"] == "blob"]
    groups = {
        codec + lang: _cases(paths, lang, codec)
        for lang, cs in _CODECS.items()
        for codec in cs
    }
    cases = [pair for group in groups.values() for pair in group]
    controls = [[f"{j}-{i}.txt".encode() for i in range(3)] for j in range(len(cases))]
    controls.extend([[n.encode() for n in names] for _, names in cases])
    print([(k, len(v)) for k, v in groups.items()])
    chardet = import_module("chardet")
    normalizer = import_module("charset_normalizer")
    detectors: dict[str, Detector] = {
        "cp437": lambda _: None,
        "first": lambda names: guess(names[0]),
        "chardet": lambda names: chardet.detect(b"\n".join(names))["encoding"],
        "normalizer": lambda names: normalizer.detect(b"\n".join(names))["encoding"],
    }
    for label, fn in detectors.items():
        counts = [
            sum(_decode(fn, a)[0] == b for a, b in group) for group in groups.values()
        ]
        false = sum(_decode(fn, a)[1] is not None for a in controls)
        cost = _time(lambda fn=fn: [_decode(fn, a) for a, _ in cases], len(cases))
        print(label, counts, sum(counts), false, cost, flush=True)
    # Check both the control gate and the simulated decoder against real ZIP reads.
    for raw_names in controls:
        with archivey.open_archive(io.BytesIO(_zip(raw_names))) as reader:
            assert [(m.name, m.name_encoding) for m in reader.members()] == [
                (name.decode(), None) for name in raw_names
            ]
    archives = [_zip(a) for a, _ in cases]
    assert all(
        _list(blob) == _decode(detectors["first"], raw)[0]
        for blob, (raw, _) in zip(archives, cases, strict=True)
    )
    print(
        "open and list", _time(lambda: [_list(blob) for blob in archives], len(cases))
    )


if __name__ == "__main__":
    main()
