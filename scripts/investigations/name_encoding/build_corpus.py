"""Build the stand-in corpus and the training counts from Wikipedia title lists.

Test names are real uploaded file names (namespace 6 of each language's wiki). Where a
wiki has no local uploads, test names are a held-out tenth of its article titles with a
file extension. Training counts use the other nine tenths of the article titles
(namespace 0), so no test name is a training title.

Usage: build_corpus.py DUMPS_DIR OUT_DIR
"""

from __future__ import annotations

import itertools
import json
import random
import sys
import zlib
from collections import Counter
from pathlib import Path

DUMPS = Path(sys.argv[1])
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)

# language -> the codecs real archives of that language use
TARGETS = {
    "ja": ("cp932", "euc_jp"),
    "zh-hans": ("gbk",),
    "zh-hant": ("big5",),
    "ko": ("cp949",),
    "de": ("cp437", "cp850", "cp1252"),
    "fr": ("cp850", "cp1252"),
}
# Languages outside the five in the task: other code pages a guesser will meet.
OTHERS = {
    "ru": ("cp866", "cp1251", "koi8_r"),
    "uk": ("cp1251", "koi8_u"),
    "es": ("cp850", "cp1252"),
    "pt": ("cp850", "cp1252"),
    "it": ("cp850", "cp1252"),
    "sv": ("cp850", "cp1252"),
    "fi": ("cp850", "cp1252"),
    "pl": ("cp852", "cp1250"),
    "cs": ("cp852", "cp1250"),
    "hu": ("cp852", "cp1250"),
    "el": ("cp737", "cp1253"),
    "he": ("cp862", "cp1255"),
    "tr": ("cp857", "cp1254"),
    "ar": ("cp720", "cp1256"),
    "vi": ("cp1258",),
    "no": ("cp850", "cp1252"),
    "nl": ("cp850", "cp1252"),
    "da": ("cp850", "cp1252"),
    "ca": ("cp850", "cp1252"),
    "is": ("cp850", "cp1252"),
    "ro": ("cp852", "cp1250"),
    "hr": ("cp852", "cp1250"),
    "sk": ("cp852", "cp1250"),
    "sl": ("cp852", "cp1250"),
    "bg": ("cp866", "cp1251"),
    "sr": ("cp855", "cp1251"),
    "be": ("cp1251",),
    "lt": ("cp775", "cp1257"),
    "lv": ("cp775", "cp1257"),
    "et": ("cp775", "cp1257"),
    "th": ("cp874",),
    "fa": ("cp1256",),
}
EXTS = (".txt", ".jpg", ".png", ".pdf", ".doc", ".mp3", ".zip", ".xls", ".html", "")
SIZES = (1, 3, 10)
PER_CELL = 300


def held_out(title: str) -> bool:
    return zlib.crc32(title.encode()) % 10 == 0


def lines(path: Path):
    if not path.exists():
        return
    with path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.rstrip("\n")
            if line and "�" not in line:
                yield line


def is_kana(c: str) -> bool:
    return "ぁ" <= c <= "ヿ"


def is_han(c: str) -> bool:
    return "一" <= c <= "鿿"


def is_hangul(c: str) -> bool:
    return "가" <= c <= "힣"


def in_language(lang: str, name: str) -> bool:
    """Whether ``name`` is plausibly text of ``lang`` (wikis hold foreign names too)."""
    high = [c for c in name if not c.isascii()]
    if not high:
        return False
    if lang == "ja":
        return any(is_kana(c) or is_han(c) for c in high) and not any(
            is_hangul(c) for c in high
        )
    if lang.startswith("zh"):
        return any(is_han(c) for c in high) and not any(
            is_kana(c) or is_hangul(c) for c in high
        )
    if lang == "ko":
        return any(is_hangul(c) for c in high)
    if lang in ("ru", "uk", "bg", "sr", "be"):
        return any("Ѐ" <= c <= "ӿ" for c in high)
    if lang == "el":
        return any("Ͱ" <= c <= "Ͽ" for c in high)
    if lang == "he":
        return any("֐" <= c <= "׿" for c in high)
    if lang == "th":
        return any("\u0e00" <= c <= "\u0e7f" for c in high)
    if lang in ("ar", "fa"):
        return any("؀" <= c <= "ۿ" for c in high)
    return any(c.isalpha() for c in high)


def encodes(name: str, codec: str) -> bytes | None:
    try:
        raw = name.encode(codec)
        return raw if raw.decode(codec) == name else None
    except UnicodeError:
        return None


def zh_ok(lang: str, name: str) -> bool:
    if lang == "zh-hans":
        return encodes(name, "gb2312") is not None
    if lang == "zh-hant":
        return encodes(name, "big5") is not None
    return True


def source(lang: str) -> str:
    return "zh" if lang.startswith("zh") else lang


def test_names(lang: str) -> list[str]:
    src = source(lang)
    names = [
        n
        for n in lines(DUMPS / f"{src}-ns6.txt")
        if in_language(lang, n) and zh_ok(lang, n)
    ]
    if len(names) < 2000:
        rng = random.Random(f"ext-{lang}")
        titles = [
            t + rng.choice(EXTS)
            for t in lines(DUMPS / f"{src}-ns0.txt")
            if held_out(t) and in_language(lang, t) and zh_ok(lang, t)
        ]
        rng.shuffle(titles)
        names += titles[:20000]
    return sorted(set(names))


def folders(lang: str) -> list[str]:
    src = source(lang)
    out = [
        t
        for t in lines(DUMPS / f"{src}-ns0.txt")
        if held_out(t) and in_language(lang, t) and zh_ok(lang, t) and "/" not in t
    ]
    random.Random(f"folders-{lang}").shuffle(out)
    return out[:20000]


def write(
    set_name: str, lang: str, codec: str, archives: list[tuple[list[bytes], list[str]]]
):
    with (OUT / f"{set_name}.jsonl").open("w", encoding="utf-8") as f:
        for raw, truth in archives:
            f.write(
                json.dumps(
                    {
                        "lang": lang,
                        "codec": codec,
                        "raw": [r.hex() for r in raw],
                        "truth": truth,
                    }
                )
                + "\n"
            )


def build_cells(lang: str, codecs: tuple[str, ...], group: str) -> None:
    names = test_names(lang)
    dirs = folders(lang)
    for codec in codecs:
        pool = [n for n in names if encodes(n, codec) is not None]
        dpool = [d for d in dirs if encodes(d, codec) is not None]
        if len(pool) < 200:
            print(f"  skip {lang}/{codec}: {len(pool)} names")
            continue
        for size in SIZES:
            rng = random.Random(f"{lang}-{codec}-{size}")
            archives = []
            for i in range(PER_CELL):
                if i % 2:  # neighbours in sorted order: names that share words
                    start = rng.randrange(0, len(pool) - size + 1)
                    chosen = pool[start : start + size]
                else:
                    chosen = rng.sample(pool, size)
                if rng.random() < 0.5:
                    chosen = [n.replace("_", " ") for n in chosen]
                if dpool and rng.random() < 0.4:
                    root = rng.choice(dpool)
                    chosen = [root + "/"] + [root + "/" + n for n in chosen]
                chosen = [n for n in chosen if encodes(n, codec) is not None]
                archives.append(([n.encode(codec) for n in chosen], chosen))
            write(f"{group}.{lang}.{codec}.n{size}", lang, codec, archives)
        # Short names: 1-4 characters and an extension, 3 per archive.
        rng = random.Random(f"short-{lang}-{codec}")
        short = [
            d for d in dpool if 1 <= len(d) <= 4 and not any(c.isascii() for c in d)
        ]
        if len(short) >= 200:
            archives = []
            for _ in range(PER_CELL):
                chosen = [n + rng.choice(EXTS) for n in rng.sample(short, 3)]
                archives.append(([n.encode(codec) for n in chosen], chosen))
            write(f"{group}-short.{lang}.{codec}.n3", lang, codec, archives)
        print(
            f"  {lang}/{codec}: pool {len(pool)}, folders {len(dpool)}, short {len(short)}"
        )


def build_utf8_sets() -> None:
    """Archives whose names are UTF-8. A guesser must leave them alone.

    ``utf8``: every name valid UTF-8. ``utf8-cut``: one name cut inside its last
    character, as a 100-byte ustar field or a byte-limited tool cuts it.
    ``ascii``: ASCII names only.
    """
    for lang in (*TARGETS, "ru"):
        names = test_names(lang)
        rng = random.Random(f"utf8-{lang}")
        whole, cut = [], []
        for _ in range(PER_CELL):
            chosen = rng.sample(names, 3)
            whole.append(([n.encode() for n in chosen], chosen))
            victim = chosen[0].rsplit(".", 1)[0]
            pos = max(i for i, c in enumerate(victim) if not c.isascii())
            full = victim[: pos + 1].encode()
            cut_raw = full[: len(full) - rng.randrange(1, len(victim[pos].encode()))]
            raws = [cut_raw] + [n.encode() for n in chosen[1:]]
            cut.append(
                (raws, [cut_raw.decode("utf-8", "surrogateescape")] + chosen[1:])
            )
        write(f"utf8.{lang}.utf-8.n3", lang, "utf-8", whole)
        write(f"utf8-cut.{lang}.utf-8.n3", lang, "utf-8", cut)
    for lang in ("ja", "de", "fr"):
        names = [n for n in lines(DUMPS / f"{lang}-ns6.txt") if n.isascii()]
        rng = random.Random(f"ascii-{lang}")
        archives = []
        for _ in range(PER_CELL):
            chosen = rng.sample(names, 3)
            archives.append(([n.encode() for n in chosen], chosen))
        write(f"ascii.{lang}.ascii.n3", lang, "ascii", archives)


def training_counts() -> None:
    """Per language, from article titles not held out: the count of each non-ASCII
    character, and how many non-ASCII characters are followed by another one."""
    out = {}
    langs = sorted({source(x) for x in (*TARGETS, *OTHERS)})
    for lang in langs:
        variants = ("zh-hans", "zh-hant") if lang == "zh" else (lang,)
        stats = {v: [Counter(), 0, 0] for v in variants}
        for t in lines(DUMPS / f"{lang}-ns0.txt"):
            if t.isascii() or held_out(t):
                continue
            for v in variants:
                if not in_language(v, t) or not zh_ok(v, t):
                    continue
                # A wiki holds many foreign titles: keep those the language's own
                # code pages can store.
                if not any(encodes(t, c) for c in {**TARGETS, **OTHERS}[v]):
                    continue
                high = [ch for ch in t if not ch.isascii()]
                st = stats[v]
                st[0].update(high)
                st[1] += len(high)
                st[2] += sum(
                    not a.isascii() and not b.isascii()
                    for a, b in itertools.pairwise(t)
                )
        for v, (c, high, pairs) in stats.items():
            out[v] = {"chars": dict(c.most_common()), "high": high, "pairs": pairs}
        print(f"  counts {lang}")
    with (OUT / "char_counts.json").open("w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


if __name__ == "__main__":
    if "--counts-only" not in sys.argv:
        for lang, codecs in TARGETS.items():
            build_cells(lang, codecs, "target")
        for lang, codecs in OTHERS.items():
            build_cells(lang, codecs, "other")
        build_utf8_sets()
    training_counts()
