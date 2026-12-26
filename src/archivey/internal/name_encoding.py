"""Decode member names that are not valid UTF-8, and guess their legacy encoding.

:class:`NameFallback` is what a reader uses: the caller's ``fallback_encoding``, the
guess when that is ``"auto"``, or nothing. The rest of the module is the guess.

A name that is not valid UTF-8, in an archive that declares no encoding, is in some
legacy code page the archive does not name. :class:`NameEncodingGuess` reads such names
in archive order and chooses a codec once the evidence allows it.

**The model.** A hypothesis is a codec and a language that uses it (``cp932`` and
Japanese, ``cp1252`` and French, ...). Each hypothesis gives every word a probability:

- an ASCII character has the same probability under every hypothesis;
- a run of non-ASCII characters starts with one shared probability and continues with
  the language's own (high for Japanese or Russian, low for German);
- each non-ASCII character has its frequency in that language
  (``_name_encoding_tables``), an unlisted one a small floor;
- in a single-byte codec, two things a wrong code page produces are unlikely: a
  lower-case letter directly before an upper-case one, and an ASCII letter beside a
  letter of another script (``ausfьhren``). The multi-byte codecs seldom decode to
  either.

Two more hypotheses stand for "none of these": the null one reads every high byte as one
of 128 equally likely values, and the UTF-8 one reads the name as UTF-8 that was
damaged or cut. The scores are log probabilities, summed over the words seen, so every
hypothesis is measured on the same bytes and the totals compare directly. A word counts
once however many names hold it: a hundred files in one folder are one piece of evidence
about the folder's name.

**The decision.** After each name, the leader is the hypothesis with the highest total.
Its margin is the distance to the best of: the null hypothesis, the UTF-8 hypothesis,
and every hypothesis that decodes the names seen so far to different text. A
single-byte codec has no margin until two different high bytes were seen: one accented
letter fits several code pages.

- Margin of at least ``_COMMIT`` (and ``_COMMIT_TWIN`` over a hypothesis with another
  codec that decodes the names so far to the same text): the codec is fixed for the rest
  of the archive, and no later name is scored.
- Margin of at least ``_SOFT``: this one name is decoded with the leader, and the next
  name decides again.
- Otherwise the name is left to the format's own fallback.

A name's answer depends only on the names before it in the archive, so a reader that
meets the names in archive order gives the same answers from a pipe as from a file,
whatever else the caller asked for. Evidence stops after ``_MAX_NAMES`` names or
``_MAX_BYTES`` bytes, and the answer for the last of those names holds for the rest.

The measurements behind the constants are in
``dev-docs/investigations/name-encoding-guess.md``.
"""

from __future__ import annotations

import math
import re
import threading
from functools import cache

# Log probabilities, in nats.
_RUN_START = math.log(0.3)  # a run of non-ASCII characters starts here
_ASCII = -3.8  # one given ASCII character
_NULL_BYTE = math.log(1 / 128) - 1.0  # null hypothesis: one given high byte
_NULL_CONTINUE = math.log(0.5)  # null hypothesis: a high byte follows a high byte
_REFUTED = 12.0  # how far below the null a name scores that the codec cannot decode
_UTF8_CHAR = -10.0  # UTF-8 hypothesis: one given non-ASCII character
_UTF8_BAD_BYTE = math.log(1 / 128) - 3.0  # UTF-8 hypothesis: a byte that is not UTF-8
_UTF8_VALID = 5.0  # a valid UTF-8 name, per byte beyond one in each character
_UTF8_VALID_CAP = 200.0  # the most that valid UTF-8 names add before a legacy name
_CASE_FLIP = math.log(0.02)  # a lower-case letter directly before an upper-case one
_MIXED_SCRIPT = math.log(0.05)  # an ASCII letter beside a letter of another script
_UPPER = math.log(0.3)  # an upper-case letter scores at least this below its lower case
_ALL_UPPER = math.log(0.1)  # a name whose Greek or Cyrillic letters are all capitals

_COMMIT = 8.0
_COMMIT_TWIN = 4.0
_SOFT = 4.5
_MIN_LETTERS = 2  # distinct high bytes a single-byte codec needs
_MAX_NAMES = 256
_MAX_BYTES = 32768

_MULTI_BYTE = frozenset({"cp932", "euc_jp", "gbk", "cp950", "cp949"})
_UNDEFINED = -1e9  # weight of a byte a single-byte codec does not define
_HIGH_RUNS = re.compile(rb"[\x80-\xff]+")
_TEXT_RUNS = re.compile(r"[^\x00-\x7f]+")
# After `_case_classes`: a lower-case letter directly before an upper-case one, at
# least one of them not ASCII ("a"/"A" are ASCII letters, "l"/"u" the others).
_FLIPS = re.compile(rb"[al]u|lA")
# After `_script_classes`: an ASCII letter beside a letter that is not Latin.
_MIXES = re.compile(rb"a(?=n)|n(?=a)")
# A word: no multi-byte codec here uses a byte under 0x40 inside a character.
_WORDS = re.compile(rb"[\x40-\xff]+")


def _not_latin(c: str) -> bool:
    """Whether the letter ``c`` is of a script other than Latin."""
    # The first Greek letter; Latin Extended Additional (Vietnamese) is above it.
    return c >= "\u0370" and not "\u1e00" <= c <= "\u1eff"


class _SingleByte:
    """One single-byte codec and the languages that use it."""

    __slots__ = ("case_classes", "codec", "languages", "script_classes")

    def __init__(self, codec: str) -> None:
        self.codec = codec
        # Per language: (weights by byte value, the same for text in capitals, log
        # continue, log stop).
        self.languages: list[tuple[list[float], list[float] | None, float, float]] = []
        classes = bytearray(b"o" * 256)
        scripts = bytearray(b"o" * 256)
        for b in range(256):
            try:
                c = bytes([b]).decode(codec)
            except UnicodeDecodeError:
                continue
            if c.isalpha():
                scripts[b] = ord("a" if b < 0x80 else "n" if _not_latin(c) else "o")
            if c.islower():
                classes[b] = ord("a" if b < 0x80 else "l")
            elif c.isupper():
                classes[b] = ord("A" if b < 0x80 else "u")
        self.case_classes = bytes(classes)
        # ``None`` for a Latin code page, whose letters all mix with ASCII ones.
        self.script_classes = bytes(scripts) if b"n" in scripts else None


class _MultiByte:
    """One multi-byte codec and the languages that use it."""

    __slots__ = ("codec", "languages")

    def __init__(self, codec: str) -> None:
        self.codec = codec
        # Per language: (score by character, floor, log continue, log stop).
        self.languages: list[tuple[dict[str, float], float, float, float]] = []


@cache
def _hypotheses() -> tuple[tuple[_SingleByte, ...], tuple[_MultiByte, ...]]:
    """The codecs with their language tables, built on first use (about 20 ms)."""
    from archivey.internal._name_encoding_tables import LANGUAGES, STEP

    single: dict[str, _SingleByte] = {}
    multi: dict[str, _MultiByte] = {}
    for codecs, continues, floor_steps, first, runs, chars in LANGUAGES.values():
        floor = floor_steps * STEP
        scores: dict[str, float] = {}
        position = 0
        for offset, count in enumerate(runs):
            score = (first - offset) * STEP
            for c in chars[position : position + count]:
                scores[c] = score
            position += count
        # Names from DOS are often all upper case, and the training titles rarely
        # are, so an upper-case letter borrows from its lower case.
        for c, score in list(scores.items()):
            upper = c.upper()
            if upper != c and len(upper) == 1:
                scores[upper] = max(scores.get(upper, floor), score + _UPPER)
        log_continue = math.log(continues)
        log_stop = math.log(1 - continues)
        for codec in codecs:
            if codec in _MULTI_BYTE:
                multi.setdefault(codec, _MultiByte(codec)).languages.append(
                    (scores, floor, log_continue, log_stop)
                )
                continue
            weights = [0.0] * 256
            for b in range(0x80, 0x100):
                try:
                    weights[b] = scores.get(bytes([b]).decode(codec), floor)
                except UnicodeDecodeError:
                    weights[b] = _UNDEFINED
            entry = single.setdefault(codec, _SingleByte(codec))
            capitals = None
            if entry.script_classes is not None and b"u" in entry.case_classes:
                # Capitals score as their lower case, which scores nothing: a Greek
                # name in capitals would else read better as lower-case Cyrillic.
                capitals = [
                    floor
                    if kind == ord("l")
                    else scores.get(bytes([b]).decode(codec).lower(), floor)
                    if kind == ord("u")
                    else weights[b]
                    for b, kind in enumerate(entry.case_classes)
                ]
            entry.languages.append((weights, capitals, log_continue, log_stop))
    return tuple(single.values()), tuple(multi.values())


def _decode_cut(raw: bytes, codec: str) -> str | None:
    """``raw`` decoded strictly, or ``None``.

    A name cut inside its last character (a 100-byte ustar field, a tool that cuts by
    bytes) decodes up to the cut, and the cut byte becomes a lone surrogate. Only a
    multi-byte codec has such a cut; a byte a single-byte one leaves undefined refutes
    it.
    """
    try:
        return raw.decode(codec)
    except UnicodeDecodeError as error:
        if codec in _MULTI_BYTE and 0 < error.start >= len(raw) - 1:
            try:
                return raw[: error.start].decode(codec) + raw[error.start :].decode(
                    "ascii", "surrogateescape"
                )
            except UnicodeDecodeError:
                pass
    return None


class _Evidence:
    """The running totals of every hypothesis over the names fed so far."""

    def __init__(self) -> None:
        self.single, self.multi = _hypotheses()
        self.single_totals = [[0.0] * len(s.languages) for s in self.single]
        self.multi_totals = [[0.0] * len(m.languages) for m in self.multi]
        self.null = 0.0
        self.utf8 = 0.0
        self.high_seen = b""  # each high byte value seen, once
        # Pairs of multi-byte codecs that decoded some name to different text.
        self.multi_differ: set[frozenset[str]] = set()
        self.words: set[bytes] = set()  # the words scored
        self.names = 0
        self.size = 0

    def add(self, name: bytes) -> None:
        """Add a name's words. A word counts once per archive: names that share a
        folder or a title are not separate evidence, and counting them so would let one
        ambiguous letter, repeated, decide the codec."""
        self.names += 1
        self.size += len(name)
        # A PAX record can hold a name of many megabytes; its start says enough.
        name = name[:_MAX_BYTES]
        new = [w for w in _WORDS.findall(name) if not w.isascii()]
        new = [w for w in dict.fromkeys(new) if w not in self.words]
        if not new:
            return
        self.words.update(new)
        # The last word stays last: only a name's end can be cut inside a character.
        raw = b" ".join(new)
        runs = _HIGH_RUNS.findall(raw)
        high = b"".join(runs)
        n_runs = len(runs)
        n_high = len(high)
        ascii_part = (len(raw) - n_high) * _ASCII
        continues = n_high - n_runs
        null = (
            ascii_part
            + n_runs * (_RUN_START + _NULL_CONTINUE)
            + continues * _NULL_CONTINUE
            + n_high * _NULL_BYTE
        )
        self.null += null

        as_utf8 = raw.decode("utf-8", "surrogateescape")
        utf8_high = "".join(_TEXT_RUNS.findall(as_utf8))
        bad = sum(["\udc80" <= c <= "\udcff" for c in utf8_high])
        self.utf8 += (
            (len(as_utf8) - len(utf8_high)) * _ASCII
            + (len(utf8_high) - bad) * _UTF8_CHAR
            + bad * _UTF8_BAD_BYTE
        )

        self.high_seen = bytes(set(self.high_seen + high))
        shared = ascii_part + n_runs * _RUN_START
        refuted = null - _REFUTED
        for codec, totals in zip(self.single, self.single_totals, strict=True):
            flips = len(_FLIPS.findall(raw.translate(codec.case_classes)))
            base = shared + flips * _CASE_FLIP
            if codec.script_classes is not None:
                mixes = len(_MIXES.findall(raw.translate(codec.script_classes)))
                base += mixes * _MIXED_SCRIPT
            for i, (weights, capitals, log_continue, log_stop) in enumerate(
                codec.languages
            ):
                score = sum(map(weights.__getitem__, high))
                if capitals is not None:
                    upper = sum(map(capitals.__getitem__, high)) + _ALL_UPPER
                    score = max(score, upper)
                if score < _UNDEFINED / 2:
                    totals[i] += refuted
                else:
                    totals[i] += (
                        base + continues * log_continue + n_runs * log_stop + score
                    )
        texts: dict[str, str | None] = {}
        for multi, totals in zip(self.multi, self.multi_totals, strict=True):
            text = _decode_cut(raw, multi.codec)
            for other, other_text in texts.items():
                if text != other_text:
                    self.multi_differ.add(frozenset((multi.codec, other)))
            texts[multi.codec] = text
            if text is None:
                for i in range(len(totals)):
                    totals[i] += refuted
                continue
            text_runs = _TEXT_RUNS.findall(text)
            text_high = "".join(text_runs)
            n_text_runs = len(text_runs)
            base = (len(text) - len(text_high)) * _ASCII + n_text_runs * _RUN_START
            text_continues = len(text_high) - n_text_runs
            for i, (scores, floor, log_continue, log_stop) in enumerate(
                multi.languages
            ):
                get = scores.get
                totals[i] += (
                    base
                    + text_continues * log_continue
                    + n_text_runs * log_stop
                    + sum([get(c, floor) for c in text_high])
                )

    def leader(self, utf8_bonus: float) -> tuple[str, float, float]:
        """``(codec, margin, twin margin)`` of the best hypothesis. ``utf8_bonus`` is
        what the valid UTF-8 names met so far add to the UTF-8 hypothesis.

        ``margin`` is over the null and UTF-8 hypotheses and every codec that decodes
        the names so far to other text. ``twin margin`` is over the codecs that decode
        them to the same text: code pages that share the letters seen, or GBK and
        EUC-JP, which share the kana.
        """
        best = -math.inf
        best_codec = ""
        best_is_single = False
        per_codec: list[tuple[str, float, bool]] = []
        for codec, totals in zip(self.single, self.single_totals, strict=True):
            per_codec.append((codec.codec, max(totals), True))
        for multi, totals in zip(self.multi, self.multi_totals, strict=True):
            per_codec.append((multi.codec, max(totals), False))
        for codec_name, total, is_single in per_codec:
            if total > best:
                best, best_codec, best_is_single = total, codec_name, is_single
        rival = max(self.null, self.utf8 + utf8_bonus)
        twin = -math.inf
        best_text = (
            self.high_seen.decode(best_codec, "replace") if best_is_single else None
        )
        for codec_name, total, is_single in per_codec:
            if codec_name == best_codec:
                continue
            if is_single != best_is_single:
                same_text = False
            elif best_text is None:
                same_text = frozenset((codec_name, best_codec)) not in self.multi_differ
            else:
                same_text = self.high_seen.decode(codec_name, "replace") == best_text
            if same_text:
                twin = max(twin, total)
            else:
                rival = max(rival, total)
        margin = best - rival
        if best_is_single and len(self.high_seen) < _MIN_LETTERS:
            margin = min(margin, 0.0)
        return best_codec, margin, best - twin


AUTO = "auto"
"""The ``fallback_encoding`` that asks for the guess instead of naming a codec."""


class NameFallback:
    """What decodes one archive's stored paths that are not valid UTF-8, before the
    format's own fallback: the caller's codec, the guess (``"auto"``), or nothing.

    Each reader makes one and keeps it for its whole life. A reader tries UTF-8 itself
    and comes here with the rest:

    - :meth:`decode_path` for a member's name, and for a link's target stored beside
      the names. Under ``"auto"`` these are the evidence, so a reader decodes them in
      the order it lists the members, from a pipe as from a file.
    - :meth:`decode_text` for any other text (a comment, a user name). It is never
      guessed: some of it is read when the caller asks, and what it says must not
      depend on when that is.
    """

    __slots__ = ("_guess", "codec")

    def __init__(self, encoding: str | None) -> None:
        self.codec = None if encoding == AUTO else encoding
        """The caller's codec; ``None`` under ``"auto"`` too."""
        self._guess = NameEncodingGuess() if encoding == AUTO else None

    @property
    def guesses(self) -> bool:
        """Whether the caller asked for the guess."""
        return self._guess is not None

    def decode_path(self, raw: bytes) -> tuple[str, str] | None:
        """``(text, codec)`` for a stored path that is not valid UTF-8, or ``None`` to
        leave it to the format's own fallback."""
        if self._guess is not None:
            return self._guess.decode(raw)
        return self.decode_text(raw)

    def decode_text(self, raw: bytes) -> tuple[str, str] | None:
        """As :meth:`decode_path`, for text that is not a path."""
        codec = self.codec
        if codec is None:
            return None
        try:
            return raw.decode(codec, "surrogateescape"), codec
        except UnicodeError:
            # ``surrogateescape`` can escape only a byte of 0x80 or more, so a codec
            # that does not read ASCII bytes as ASCII can still fail: ``utf-16`` on an
            # odd byte count, ``utf-32`` on a code point out of range, ``utf-7`` on a
            # ``+`` shift that ends badly. ``idna`` refuses the handler outright. Such
            # text decodes as it would with no ``fallback_encoding``.
            return None

    def note_utf8(self, raw: bytes, text: str) -> None:
        """Record a path that decoded as UTF-8, as evidence for the guess."""
        if self._guess is not None and len(text) != len(raw):
            self._guess.note_utf8(raw, text)


NO_NAME_FALLBACK = NameFallback(None)
"""No codec and no guess. It holds no state, so every reader may share it."""


class NameEncodingGuess:
    """The guess for one archive. Feed it the archive's names in archive order.

    Thread-safe. A name fed twice gets the answer it got the first time, so a second
    walk over the same names changes nothing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._evidence: _Evidence | None = None
        self._utf8_bonus = 0.0
        self._utf8_seen: set[bytes] = set()
        # The answer for each name decided before the codec was fixed.
        self._early: dict[bytes, str | None] = {}
        self._frozen = False
        self._codec: str | None = None

    def note_utf8(self, raw: bytes, text: str) -> None:
        """Record a name with non-ASCII characters that is valid UTF-8.

        Such a name is read as UTF-8 whatever the guess; it also makes a legacy code
        page less likely for the names around it. Each name counts once, so a second
        walk over the same names adds nothing.
        """
        # The cap keeps an archive of UTF-8 names from taking the lock for each one,
        # and bounds the names held here.
        if not self._frozen and self._utf8_bonus < _UTF8_VALID_CAP:
            with self._lock:
                if self._frozen or self._utf8_bonus >= _UTF8_VALID_CAP:
                    return
                if raw not in self._utf8_seen:
                    self._utf8_seen.add(raw)
                    self._utf8_bonus += _UTF8_VALID * (len(raw) - len(text))
                if self._utf8_bonus >= _UTF8_VALID_CAP:
                    # Nothing reads the names again: the bonus is at its cap.
                    self._utf8_seen.clear()

    def decode(self, raw: bytes) -> tuple[str, str] | None:
        """``(text, codec)`` for a name that is not valid UTF-8, or ``None`` to leave
        it to the format's own fallback."""
        codec = self._codec_for(raw)
        if codec is None:
            return None
        text = _decode_cut(raw, codec)
        return None if text is None else (text, codec)

    def _codec_for(self, raw: bytes) -> str | None:
        early = self._early
        if self._frozen:
            # No lock: nothing changes after the freeze.
            return early.get(raw, self._codec)
        with self._lock:
            if raw in early:
                return early[raw]
            if self._frozen:
                return self._codec
            evidence = self._evidence
            if evidence is None:
                evidence = self._evidence = _Evidence()
            evidence.add(raw)
            codec, margin, twin_margin = evidence.leader(self._utf8_bonus)
            answer = codec if margin >= _SOFT else None
            if (
                (margin >= _COMMIT and twin_margin >= _COMMIT_TWIN)
                or evidence.names >= _MAX_NAMES
                or evidence.size >= _MAX_BYTES
            ):
                # No more evidence: what decodes this name decodes the rest. So the
                # name, which can be very long, is not kept in ``early``.
                self._codec = answer
                self._evidence = None
                self._utf8_seen.clear()
                # Last: from here on the fields are read without the lock.
                self._frozen = True
            else:
                early[raw] = answer
            return answer
