"""Choose a fallback for unlabelled legacy member names."""

from __future__ import annotations

from itertools import pairwise

from archivey.internal import _alphabets

_SCRIPTS = {
    "cp932": _alphabets.JA,
    "euc_jp": _alphabets.JA,
    "gbk": _alphabets.ZH,
    "big5": _alphabets.ZH_HANT,
    "cp949": _alphabets.KO,
}


def _score(text: str, codec: str) -> int:
    """Count script evidence. Scores rank readings of the same bytes only.

    One familiar East Asian character weighs about as much as two accented
    letters. Kana are more distinctive than Han. An unfamiliar character in
    the expected script earns little, and an unexpected script rules it out.
    """
    letters = "".join(c for c in text if not c.isascii())
    if codec in ("cp437", "cp1252"):
        if not all(c in "éèêëàâäîïôöùûüÿçœßáíóúñæøå" for c in letters.lower()):
            return 0
        # An accent followed by an ASCII letter suggests a word. A trailing
        # run of high bytes alone could equally be one multibyte character.
        if not any(
            not a.isascii() and b.isascii() and b.isalpha() for a, b in pairwise(text)
        ):
            return 0
        return max(10, 6 * len(letters))
    if codec == "cp866":
        if not all("а" <= c <= "я" or c == "ё" for c in letters.lower()):
            return 0
        if len(letters) < 4 or not any(c in "аеёиоуыэюя" for c in letters.lower()):
            return 0
        return 4 * len(letters)
    score = 0
    alphabet = _SCRIPTS[codec]
    for c in letters:
        if c in alphabet:
            score += 10
        elif codec in ("cp932", "euc_jp") and "ぁ" <= c <= "ヾ":
            score += 12
        elif (
            "、" <= c <= "】"
            or "！" <= c <= "～"
            or ("가" <= c <= "힣" if codec == "cp949" else "一" <= c <= "龥")
        ):
            score += 2
        else:
            return 0
    # Hangul syllables are in groups of 28 final consonant forms. Prefer
    # common endings (including no consonant). For Chinese, give the common
    # blocks in GB2312 and Big5 a small advantage over rare characters.
    if codec == "cp949":
        score += sum(
            3
            for c in letters
            if "가" <= c <= "힣"
            and (ord(c) - 0xAC00) % 28 in (0, 1, 4, 8, 16, 17, 19, 20, 21)
        )
    elif codec == "gbk":
        score += sum(2 for b in letters.encode("gbk")[::2] if 0xB0 <= b <= 0xD7)
    elif codec == "big5":
        score += sum(2 for b in letters.encode("big5")[::2] if 0xA4 <= b <= 0xC5)
    return score


def guess(raw: bytes) -> str | None:
    """Score the first name that failed UTF-8 validation."""
    # Never cut a path through a multibyte character. Skip an oversized
    # sample instead. All readers have already tried UTF-8 on the full name.
    if len(raw) > 512 or raw.isascii():
        return None
    best = second = 0
    winner = None
    for codec in ("cp437", "cp1252", "cp866", *_SCRIPTS):
        try:
            text = raw.decode(codec)
        except UnicodeDecodeError:
            continue
        score = _score(text, codec)
        if score > best:
            second, best, winner = best, score, codec
        elif score > second:
            second = score
    # Require one strong signal and at least one weak signal of separation.
    return winner if best >= 10 and best - second >= 2 else None


class LegacyNames:
    """Keep one decision per reader, including a decision to abstain.

    A pipe must expose a name before it can read the next header. Use the same
    evidence on seekable archives so a listing limit cannot change the answer.
    """

    def __init__(self) -> None:
        self._decided = False
        self.codec: str | None = None

    def decode(self, raw: bytes) -> tuple[str, str] | None:
        """Try a legacy name after UTF-8 and explicit encodings have been ruled out."""
        if not self._decided:
            self.codec = guess(raw)
            self._decided = True
        if self.codec is not None:
            try:
                return raw.decode(self.codec), self.codec
            except UnicodeDecodeError:
                # A mixed archive can refute the guess for an individual name.
                pass
        return None
