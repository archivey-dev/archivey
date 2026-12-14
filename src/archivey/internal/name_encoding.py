"""Guess the legacy encoding of an archive's member names.

A name that is not valid UTF-8, in an archive that declares no encoding, is in some
legacy code page the archive does not name. :class:`NameEncodingGuess` reads such names
in archive order and chooses a codec once the evidence allows it.

**The model.** A hypothesis is a codec and a language that uses it (``cp932`` and
Japanese, ``cp1252`` and French, ...). Each hypothesis gives every name a probability:

- an ASCII character has the same probability under every hypothesis;
- a run of non-ASCII characters starts with one shared probability and continues with
  the language's own (high for Japanese or Russian, low for German);
- each non-ASCII character has its frequency in that language
  (``_name_encoding_tables``), an unlisted one a small floor;
- a lower-case letter directly before an upper-case one is unlikely (single-byte
  codecs only: the multi-byte ones seldom decode to cased letters).

Two more hypotheses stand for "none of these": the null one reads every high byte as one
of 128 equally likely values, and the UTF-8 one reads the name as UTF-8 that was
damaged or cut. The scores are log probabilities, summed over the names seen, so every
hypothesis is measured on the same bytes and the totals compare directly.

**The decision.** After each name, the leader is the hypothesis with the highest total.
Its margin is the distance to the best of: the null hypothesis, the UTF-8 hypothesis,
and every hypothesis that decodes the names seen so far to different text.

- Margin of at least ``_COMMIT`` (and ``_COMMIT_TWIN`` over a hypothesis with another
  codec that decodes the names so far to the same text): the codec is fixed for the rest
  of the archive, and no later name is scored.
- Margin of at least ``_SOFT``: this one name is decoded with the leader, and the next
  name decides again.
- Otherwise the name is left to the format's own fallback.

A name's answer depends only on the names before it in the archive, so a reader that
meets the names in archive order gives the same answers from a pipe as from a file,
whatever else the caller asked for. Evidence stops after ``_MAX_NAMES`` names or
``_MAX_BYTES`` bytes; an archive undecided by then keeps the format's fallback.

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
_UPPER = math.log(0.3)  # an upper-case letter scores at least this below its lower case

_COMMIT = 8.0
_COMMIT_TWIN = 4.0
_SOFT = 5.0
_MAX_NAMES = 16
_MAX_BYTES = 4096

_MULTI_BYTE = frozenset({"cp932", "euc_jp", "gbk", "cp950", "cp949"})
_UNDEFINED = -1e9  # weight of a byte a single-byte codec does not define
_HIGH_RUNS = re.compile(rb"[\x80-\xff]+")
_TEXT_RUNS = re.compile(r"[^\x00-\x7f]+")
# After `_case_classes`: a lower-case letter directly before an upper-case one, at
# least one of them not ASCII ("a"/"A" are ASCII letters, "l"/"u" the others).
_FLIPS = re.compile(rb"[al]u|lA")


class _SingleByte:
    """One single-byte codec and the languages that use it."""

    __slots__ = ("case_classes", "codec", "languages")

    def __init__(self, codec: str) -> None:
        self.codec = codec
        # Per language: (weights by byte value, log continue, log stop).
        self.languages: list[tuple[list[float], float, float]] = []
        classes = bytearray(b"o" * 256)
        for b in range(256):
            try:
                c = bytes([b]).decode(codec)
            except UnicodeDecodeError:
                continue
            if c.islower():
                classes[b] = ord("a" if b < 0x80 else "l")
            elif c.isupper():
                classes[b] = ord("A" if b < 0x80 else "u")
        self.case_classes = bytes(classes)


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
            if len("あ".encode(codec, "ignore")) == 2 or codec == "euc_jp":
                entry = multi.setdefault(codec, _MultiByte(codec))
                entry.languages.append((scores, floor, log_continue, log_stop))
                continue
            weights = [0.0] * 256
            for b in range(0x80, 0x100):
                try:
                    weights[b] = scores.get(bytes([b]).decode(codec), floor)
                except UnicodeDecodeError:
                    weights[b] = _UNDEFINED
            single.setdefault(codec, _SingleByte(codec)).languages.append(
                (weights, log_continue, log_stop)
            )
    return tuple(single.values()), tuple(multi.values())


def _decode_cut(raw: bytes, codec: str) -> str | None:
    """``raw`` decoded strictly, or ``None``.

    A name cut inside its last character (a 100-byte ustar field, a tool that cuts by
    bytes) decodes up to the cut, and the cut byte becomes a lone surrogate.
    """
    try:
        return raw.decode(codec)
    except UnicodeDecodeError as error:
        if 0 < error.start >= len(raw) - 1:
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
        self.names = 0
        self.size = 0

    def add(self, raw: bytes) -> None:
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
        self.names += 1
        self.size += len(raw)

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
            for i, (weights, log_continue, log_stop) in enumerate(codec.languages):
                score = sum(map(weights.__getitem__, high))
                if score < _UNDEFINED / 2:
                    totals[i] += refuted
                else:
                    totals[i] += (
                        base + continues * log_continue + n_runs * log_stop + score
                    )
        for multi, totals in zip(self.multi, self.multi_totals, strict=True):
            text = _decode_cut(raw, multi.codec)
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

    def leader(self) -> tuple[str, float, float]:
        """``(codec, margin, twin margin)`` of the best hypothesis.

        ``margin`` is over the null and UTF-8 hypotheses and every codec that decodes
        the names so far to other text. ``twin margin`` is over the codecs that decode
        them to the same text, which only single-byte codecs can.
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
        rival = max(self.null, self.utf8)
        twin = -math.inf
        best_text = (
            self.high_seen.decode(best_codec, "replace") if best_is_single else None
        )
        for codec_name, total, is_single in per_codec:
            if codec_name == best_codec:
                continue
            if (
                is_single
                and best_text is not None
                and self.high_seen.decode(codec_name, "replace") == best_text
            ):
                twin = max(twin, total)
            else:
                rival = max(rival, total)
        return best_codec, best - rival, best - twin


class NameEncodingGuess:
    """The guess for one archive. Feed it the archive's names in archive order.

    Thread-safe. A name fed twice gets the answer it got the first time, so a second
    walk over the same names changes nothing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._evidence: _Evidence | None = None
        self._utf8_bonus = 0.0
        # The answer for each name decided before the codec was fixed.
        self._early: dict[bytes, str | None] = {}
        self._frozen = False
        self._codec: str | None = None

    @property
    def codec(self) -> str | None:
        """The codec fixed for the archive, or ``None`` while there is none."""
        return self._codec

    def note_utf8(self, raw: bytes, text: str) -> None:
        """Record a name with non-ASCII characters that is valid UTF-8.

        Such a name is read as UTF-8 whatever the guess; it also makes a legacy code
        page less likely for the names around it.
        """
        # The cap keeps an archive of UTF-8 names from taking the lock for each one.
        if not self._frozen and self._utf8_bonus < _UTF8_VALID_CAP:
            with self._lock:
                self._utf8_bonus += _UTF8_VALID * (len(raw) - len(text))

    def decode(self, raw: bytes) -> tuple[str, str] | None:
        """``(text, codec)`` for a name that is not valid UTF-8, or ``None`` to leave
        it to the format's own fallback."""
        codec = self._codec_for(raw)
        if codec is None:
            return None
        text = _decode_cut(raw, codec)
        return None if text is None else (text, codec)

    def decode_fixed(self, raw: bytes) -> tuple[str, str] | None:
        """As :meth:`decode`, for text that is not a member's name (a link's target):
        it uses the codec fixed for the archive, if any, and adds no evidence."""
        codec = self._codec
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
            evidence.utf8 += self._utf8_bonus
            self._utf8_bonus = 0.0
            evidence.add(raw)
            codec, margin, twin_margin = evidence.leader()
            answer: str | None = None
            if margin >= _COMMIT and twin_margin >= _COMMIT_TWIN:
                answer = self._codec = codec
                self._frozen = True
            elif margin >= _SOFT:
                answer = codec
            if evidence.names >= _MAX_NAMES or evidence.size >= _MAX_BYTES:
                self._frozen = True
            if self._frozen:
                self._evidence = None
            early[raw] = answer
            return answer
