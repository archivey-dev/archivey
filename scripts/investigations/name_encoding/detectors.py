"""The detectors that ``evaluate.py`` compares.

Each takes the non-ASCII names of one archive, in archive order, and returns one codec
or ``None`` per name. A valid UTF-8 name is always read as UTF-8, whatever the detector
says. The archivey guess uses such names as evidence; the other detectors never see
them, which is their best case.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from archivey.internal import name_encoding

Detector = Callable[[list[bytes]], list[str | None]]


def is_utf8(raw: bytes) -> bool:
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def once(fn: Callable[[list[bytes]], str | None]) -> Detector:
    """A detector that gives one answer for the archive's names that are not UTF-8."""

    def run(names: list[bytes]) -> list[str | None]:
        legacy = [n for n in names if not is_utf8(n)]
        return [fn(legacy) if legacy else None] * len(names)

    run.inner = fn  # type: ignore[attr-defined]
    return run


def status_quo(names: list[bytes]) -> list[str | None]:
    return [None] * len(names)


# ---- archivey's guess, and the same scorer under two other evidence rules ----------


def archivey_in_order(names: list[bytes]) -> list[str | None]:
    """The shipped rule: a name is decided from the names up to it."""
    guess = name_encoding.NameEncodingGuess()
    out: list[str | None] = []
    for raw in names:
        if is_utf8(raw):
            guess.note_utf8(raw, raw.decode())
            out.append(None)
        else:
            decoded = guess.decode(raw)
            out.append(decoded[1] if decoded else None)
    return out


def _other_rule(names: list[bytes], *, directories_wait: bool) -> list[str | None]:
    evidence = name_encoding._Evidence()
    out: list[str | None] = []
    held: list[int] = []
    fixed: str | None = None
    frozen = False
    utf8_bonus = 0.0

    def answer() -> str | None:
        nonlocal fixed, frozen
        codec, margin, twin = evidence.leader(utf8_bonus)
        if margin >= name_encoding._COMMIT and twin >= name_encoding._COMMIT_TWIN:
            fixed, frozen = codec, True
            return codec
        return codec if margin >= name_encoding._SOFT else None

    for raw in names:
        if is_utf8(raw):
            if utf8_bonus < name_encoding._UTF8_VALID_CAP:
                utf8_bonus += name_encoding._UTF8_VALID * (len(raw) - len(raw.decode()))
            out.append(None)
            continue
        if frozen:
            out.append(fixed)
            continue
        evidence.add(raw)
        full = (
            evidence.names >= name_encoding._MAX_NAMES
            or evidence.size >= name_encoding._MAX_BYTES
        )
        if directories_wait and raw.endswith(b"/") and not full:
            held.append(len(out))
            out.append(None)
            continue
        codec = answer()
        for i in held:
            out[i] = codec
        held.clear()
        out.append(codec)
        if full and not frozen:
            fixed, frozen = codec, True
    if held:
        codec = answer()
        for i in held:
            out[i] = codec
    return out


def archivey_directories_wait(names: list[bytes]) -> list[str | None]:
    """A directory's name is decided together with the next file's name. A reader can
    do this from a pipe, because a directory has no data to pass over."""
    return _other_rule(names, directories_wait=True)


@once
def archivey_all_at_once(names: list[bytes]) -> str | None:
    """One decision from the first names of the archive, applied to every name. A
    reader of a pipe cannot do this: it must name a member before it reads the next."""
    evidence = name_encoding._Evidence()
    for raw in names[: name_encoding._MAX_NAMES]:
        evidence.add(raw)
    codec, margin, _ = evidence.leader(0.0)
    return codec if margin >= name_encoding._COMMIT else None


# ---- the branch prototype/legacy-name-scoring: an alphabet score on the first name --


@once
def prototype_first(names: list[bytes]) -> str | None:
    # Copy src/archivey/internal/name_guess.py and _alphabets.py of that branch beside
    # this file, and make name_guess import _alphabets as a top-level module.
    import name_guess  # ty: ignore[unresolved-import]

    return name_guess.guess(names[0])


# ---- PR 1663's design, written again from its design.md ----------------------------
# The investigation's own detectors.py was not available.

_CJK = ("cp932", "euc_jp", "gbk", "big5", "cp949")
_LANG = {
    "cp932": "ja",
    "euc_jp": "ja",
    "gbk": "zh-hans",
    "big5": "zh-hant",
    "cp949": "ko",
}
_TOP1000: dict[str, frozenset[str]] = {}
_LATIN_WORD = re.compile(rb"[A-Za-z][\x80-\xff][a-z]")
_RIVALS = ("cp866", "cp1251", "koi8_r", "cp737", "cp1253")


def load_counts(corpus: Path) -> None:
    counts = json.loads((corpus / "char_counts.json").read_text(encoding="utf-8"))
    for lang in set(_LANG.values()):
        _TOP1000[lang] = frozenset(list(counts[lang]["chars"])[:1000])


def _cjk_punct(c: str) -> bool:
    return "　" <= c <= "〿" or ("＀" <= c <= "￯" and not c.isalnum())


def _pr1663(names: list[bytes]) -> str | None:
    names = names[:256]
    scores = {}
    counts = {}
    for codec in _CJK:
        hit = total = 0
        ok = True
        for raw in names:
            try:
                text = raw.decode(codec)
            except UnicodeDecodeError:
                try:
                    text = raw[:-1].decode(codec)
                except UnicodeDecodeError:
                    ok = False
                    break
            for c in text:
                if not c.isascii():
                    total += 1
                    hit += c in _TOP1000[_LANG[codec]] or _cjk_punct(c)
        if ok and total:
            scores[codec] = hit / total
            counts[codec] = total
    if not scores:
        return None
    ranked = sorted(scores, key=lambda c: -scores[c])
    best = ranked[0]
    if scores[best] < 0.5 or counts[best] < 2:
        return None
    if len(ranked) > 1 and scores[best] - scores[ranked[1]] < 0.15:
        return None
    blob = b"\n".join(names)
    if len(_LATIN_WORD.findall(blob)) * 4 >= counts[best]:
        return None
    if counts[best] < 4:
        for rival in _RIVALS:
            try:
                words = re.findall(r"[^\x00-\x7f]+", blob.decode(rival))
            except UnicodeDecodeError:
                continue
            if words and all(
                w.isalpha() and (w.islower() or w.istitle()) for w in words
            ):
                return None
    return best


pr1663_all_at_once = once(_pr1663)


def pr1663_in_order(names: list[bytes]) -> list[str | None]:
    """The same scorer under that design's own evidence rule: each name is guessed
    from the names met so far. Its directory wait and its freeze after 256 names are
    left out."""
    out: list[str | None] = []
    legacy: list[bytes] = []
    for raw in names:
        if is_utf8(raw):
            out.append(None)
            continue
        legacy.append(raw)
        out.append(_pr1663(legacy))
    return out


# ---- established packages, given every name at once --------------------------------

_ALIASES = {
    "shift_jis": "cp932", "sjis": "cp932", "windows_31j": "cp932", "gb2312": "gbk",
    "euc_kr": "cp949", "uhc": "cp949", "windows_1252": "cp1252",
    "iso_8859_1": "cp1252", "ascii": None, "utf_8": None, "utf_8_sig": None,
    "ibm866": "cp866", "ibm855": "cp855", "windows_1251": "cp1251",
    "maccyrillic": "mac_cyrillic", "iso_8859_5": "iso8859_5",
    "windows_1250": "cp1250", "windows_1253": "cp1253", "windows_1255": "cp1255",
    "windows_1254": "cp1254", "iso_8859_9": "cp1254", "tis_620": "cp874",
    "iso_8859_7": "iso8859_7", "iso_8859_2": "iso8859_2",
}  # fmt: skip


def _codec_name(name: str | None) -> str | None:
    if not name:
        return None
    name = name.lower().replace("-", "_")
    return _ALIASES.get(name, name)


@once
def chardet(names: list[bytes]) -> str | None:
    import chardet  # ty: ignore[unresolved-import]

    return _codec_name(chardet.detect(b"\n".join(names))["encoding"])


@once
def charset_normalizer(names: list[bytes]) -> str | None:
    import charset_normalizer  # ty: ignore[unresolved-import]

    best = charset_normalizer.from_bytes(b"\n".join(names)).best()
    return _codec_name(best.encoding) if best else None


@once
def cchardet(names: list[bytes]) -> str | None:
    import cchardet  # ty: ignore[unresolved-import]

    return _codec_name(cchardet.detect(b"\n".join(names))["encoding"])


DETECTORS: dict[str, tuple[str, Detector]] = {
    "cp437": ("cp437 always (today)", status_quo),
    "proto": (
        "alphabet score, first name only (`prototype/legacy-name-scoring`)",
        prototype_first,
    ),
    "pr1663-all": (
        "top-1000 share, CJK only (PR 1663's scorer), all names at once",
        pr1663_all_at_once,
    ),
    "pr1663-order": (
        "top-1000 share, CJK only (PR 1663's scorer), names in order",
        pr1663_in_order,
    ),
    "chardet": ("chardet 7.7.0, all names at once", chardet),
    "charset-normalizer": (
        "charset-normalizer 3.5.3, all names at once",
        charset_normalizer,
    ),
    "cchardet": ("faust-cchardet 3.2.0 (uchardet), all names at once", cchardet),
    "archivey": ("**likelihood, names in order (this change)**", archivey_in_order),
    "archivey-dirs": (
        "likelihood, names in order, directories wait for a file",
        archivey_directories_wait,
    ),
    "archivey-all": ("likelihood, all names at once", archivey_all_at_once),
}
