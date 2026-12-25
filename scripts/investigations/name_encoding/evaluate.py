"""Compare name-encoding detectors on the corpus ``build_corpus.py`` wrote.

Per archive, a detector gives a codec or ``None`` for each name that is not valid
UTF-8. A name decodes with its codec when the codec decodes it strictly, and with
cp437 otherwise, which is the ZIP rule. Per archive:

- *every name right*: each name's text is the truth, whichever way it was decoded;
- *wrong guess*: some name was decoded with a guessed codec to text that is not the
  truth.

Also counted per set: the share of names that come out right.

The archives at even positions of each set were used to choose the constants of
``archivey.internal.name_encoding``. Report the odd ones (``test``).

Usage: evaluate.py CORPUS_DIR [dev|test] [detector,...]
"""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import detectors as D

FALLBACK = "cp437"
Archive = tuple[list[bytes], list[str]]


def load(corpus: Path, split: str) -> dict[str, list[Archive]]:
    sets = {}
    for path in sorted(corpus.glob("*.jsonl")):
        rows = [json.loads(line) for line in path.open(encoding="utf-8")]
        rows = [r for i, r in enumerate(rows) if (i % 2 == 0) == (split == "dev")]
        sets[path.stem] = [
            ([bytes.fromhex(h) for h in r["raw"]], r["truth"]) for r in rows
        ]
    return sets


def outcome(detector: D.Detector, raws: list[bytes], truth: list[str]):
    """``(guessed, wrong guess, every name right, names right, names)``, counting the
    names that are not valid UTF-8."""
    names = [(r, t) for r, t in zip(raws, truth, strict=True) if not r.isascii()]
    codecs = detector([r for r, _ in names])
    guessed = wrong = False
    good = total = 0
    for (raw, t), codec in zip(names, codecs, strict=True):
        if D.is_utf8(raw):
            continue
        total += 1
        text = None
        if codec:
            try:
                text = raw.decode(codec)
            except LookupError:
                guessed = wrong = True
            except UnicodeDecodeError:
                pass
            else:
                guessed = True
                wrong = wrong or text != t
        if text is None:
            text = raw.decode(FALLBACK)
        good += text == t
    return guessed, wrong, good == total, good, total


def measure(sets: dict[str, list[Archive]], keys: list[str]) -> dict:
    results: dict[str, dict[str, list[int]]] = {}
    for key in keys:
        detector = D.DETECTORS[key][1]
        results[key] = {}
        for name, archives in sets.items():
            c: defaultdict[str, int] = defaultdict(int)
            for raws, truth in archives:
                guessed, wrong, every, good, total = outcome(detector, raws, truth)
                c["guessed"] += guessed
                c["wrong"] += wrong
                c["every"] += every
                c["good"] += good
                c["names"] += total
            results[key][name] = [
                c["guessed"], c["wrong"], c["every"], c["good"], c["names"], len(archives)
            ]  # fmt: skip
        print(f"  {key}", file=sys.stderr, flush=True)
    return results


def direct_calls(sets: dict[str, list[Archive]], keys: list[str]) -> dict:
    """What a detector says when it is handed names it must never see: ASCII names and
    valid UTF-8 names. The share of archives it would then decode to other text."""
    out: dict[str, dict[str, float]] = {}
    for key in keys:
        inner = getattr(D.DETECTORS[key][1], "inner", None)
        if inner is None or key == "archivey-all":
            continue
        out[key] = {}
        for prefix in ("ascii.", "utf8."):
            bad = n = 0
            for name, archives in sets.items():
                if not name.startswith(prefix):
                    continue
                for raws, truth in archives:
                    n += 1
                    codec = inner(raws)
                    if codec:
                        try:
                            bad += [r.decode(codec) for r in raws] != truth
                        except (UnicodeDecodeError, LookupError):
                            bad += 1
            out[key][prefix] = 100 * bad / n
    return out


def costs(sets: dict[str, list[Archive]], keys: list[str]) -> dict[str, float]:
    """Microseconds per archive of the task's five languages."""
    flat = [
        [r for r in raws if not r.isascii()]
        for name, archives in sets.items()
        if name.startswith("target.")
        for raws, _ in archives
    ]
    out = {}
    for key in keys:
        detector = D.DETECTORS[key][1]
        detector(flat[0])
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            for names in flat:
                detector(names)
            best = min(best, (time.perf_counter() - start) / len(flat))
        out[key] = best * 1e6
    return out


def tables(results: dict, direct: dict, cost: dict, keys: list[str]) -> str:
    sets = sorted(next(iter(results.values())))

    def pooled(key: str, pred) -> list[int]:
        total = [0] * 6
        for name in sets:
            if pred(name):
                total = [a + b for a, b in zip(total, results[key][name], strict=True)]
        return total

    def cell(key: str, pred) -> str:
        _, wrong, every, _, _, n = pooled(key, pred)
        return f"{100 * every / n:.0f} / {100 * wrong / n:.1f}" if n else "-"

    def names_right(key: str, pred) -> str:
        _, _, _, good, names, _ = pooled(key, pred)
        return f"{100 * good / names:.0f}" if names else "-"

    def group(name: str) -> str:
        return name.split(".")[0]

    def lang(name: str) -> str:
        return name.split(".")[1]

    columns = [
        ("ja", lambda s: group(s) == "target" and lang(s) == "ja"),
        ("ko", lambda s: group(s) == "target" and lang(s) == "ko"),
        ("zh", lambda s: group(s) == "target" and lang(s).startswith("zh")),
        ("de", lambda s: group(s) == "target" and lang(s) == "de"),
        ("fr", lambda s: group(s) == "target" and lang(s) == "fr"),
    ]
    lines = [
        "Table 1. Archives with every name right % / archives with a wrong guess %.",
        "",
        "| Approach | " + " | ".join(c for c, _ in columns)
        + " | UTF-8, one name cut: guessed % | ASCII / UTF-8 names handed over"
        " directly: wrong % | µs per archive |",
        "|---|" + "---|" * (len(columns) + 3),
    ]  # fmt: skip
    for key in keys:
        row = [cell(key, pred) for _, pred in columns]
        guessed, _, _, _, _, n = pooled(key, lambda s: group(s) == "utf8-cut")
        row.append(f"{100 * guessed / n:.1f}")
        if key in direct:
            row.append(f"{direct[key]['ascii.']:.1f} / {direct[key]['utf8.']:.1f}")
        else:
            row.append("never handed over")
        row.append(f"{cost[key]:.0f}")
        lines.append(f"| {D.DETECTORS[key][0]} | " + " | ".join(row) + " |")

    lines += ["", "Table 2. Names right %, same sets.", ""]
    lines.append("| Approach | " + " | ".join(c for c, _ in columns) + " |")
    lines.append("|---|" + "---|" * len(columns))
    for key in keys:
        row = [names_right(key, pred) for _, pred in columns]
        lines.append(f"| {D.DETECTORS[key][0]} | " + " | ".join(row) + " |")

    short = [key for key in keys if key != "cp437"]
    head = "| Names | files | " + " | ".join(short) + " |"
    rule = "|---|---|" + "---|" * len(short)
    title = "Table 3. By code page and number of files (every name right % / wrong guess %)."
    lines += ["", title, "", head, rule]
    for code_lang, codec in sorted(
        {(lang(s), s.split(".")[2]) for s in sets if group(s) == "target"}
    ):
        for size in ("n1", "n3", "n10"):
            name = f"target.{code_lang}.{codec}.{size}"
            lines.append(
                f"| {code_lang} {codec} | {size[1:]} | "
                + " | ".join(cell(key, lambda s, name=name: s == name) for key in short)
                + " |"
            )
    lines += ["", "Table 4. Three names of 1 to 4 characters and an extension.", ""]
    lines += ["| Names | " + " | ".join(short) + " |", "|---|" + "---|" * len(short)]
    for name in sets:
        if group(name) == "target-short":
            lines.append(
                f"| {lang(name)} {name.split('.')[2]} | "
                + " | ".join(cell(key, lambda s, name=name: s == name) for key in short)
                + " |"
            )
    lines += ["", "Table 5. Other languages, 1, 3 and 10 files pooled.", ""]
    lines += ["| Names | " + " | ".join(short) + " |", "|---|" + "---|" * len(short)]
    for code_lang, codec in sorted(
        {(lang(s), s.split(".")[2]) for s in sets if group(s) == "other"}
    ):
        prefix = f"other.{code_lang}.{codec}."
        lines.append(
            f"| {code_lang} {codec} | "
            + " | ".join(
                cell(key, lambda s, prefix=prefix: s.startswith(prefix))
                for key in short
            )
            + " |"
        )
    lines.append(
        "| **all** | "
        + " | ".join(cell(key, lambda s: group(s) == "other") for key in short)
        + " |"
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    corpus = Path(sys.argv[1])
    split = sys.argv[2] if len(sys.argv) > 2 else "test"
    keys = sys.argv[3].split(",") if len(sys.argv) > 3 else list(D.DETECTORS)
    D.load_counts(corpus)
    sets = load(corpus, split)
    results = measure(sets, keys)
    print(tables(results, direct_calls(sets, keys), costs(sets, keys), keys))


if __name__ == "__main__":
    main()
