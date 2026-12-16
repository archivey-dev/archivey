"""``StreamLevel.proofs_over`` joins the stream's own proofs, the verifier's and
the layers' below in one record, for speed. It must equal the plain form,
``own.combine(verifier).combine(below)``, for every field of
:class:`VerificationProofs`: a field added to the class and to ``combine`` but not to
``proofs_over`` would be dropped at the member level, and these tests catch that.

The file also checks ``MemberVerifier.proofs`` and ``proofs_of``, which return shared
records: each must equal the record the constructor builds, so a wrong field order
fails here.
"""

from __future__ import annotations

from dataclasses import fields, replace
from types import SimpleNamespace
from typing import Any

import pytest

from archivey.internal.streams.stream_level import StreamLevel
from archivey.internal.streams.verification import NO_PROOFS, VerificationProofs
from archivey.internal.streams.verify import MemberVerifier

FIELDS = [f.name for f in fields(VerificationProofs)]
NO_VERIFIER = "no verifier"


def _level(*, ended: bool, checks: bool) -> StreamLevel:
    level = StreamLevel(checks)
    level.ended_from_start = ended
    return level


def _verifier(proofs: VerificationProofs | None) -> Any:
    return None if proofs is None else SimpleNamespace(proofs=lambda: proofs)


def _plain(
    level: StreamLevel, verifier: Any, below: VerificationProofs, frames: bool
) -> VerificationProofs:
    """The form ``proofs_over`` replaced: three records joined with ``combine``."""
    ended = level.ended_from_start
    fc, fp = level.frame_verdict(below) if frames else (False, False)
    own = VerificationProofs(
        ended=ended,
        content=(level.checks_content and ended) or fc,
        content_possible=level.checks_content or fp,
    )
    if verifier is not None:
        own = own.combine(verifier.proofs())
    return own.combine(below)


def _one(name: str | None) -> VerificationProofs:
    return NO_PROOFS if name is None else replace(NO_PROOFS, **{name: True})


@pytest.mark.parametrize("frames", [True, False])
@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("checks", [True, False])
@pytest.mark.parametrize("below_field", [None, *FIELDS])
# NO_VERIFIER: the stream has none; None: it has one that proves nothing.
@pytest.mark.parametrize("verifier_field", [NO_VERIFIER, None, *FIELDS])
def test_proofs_over_matches_combine(
    frames: bool,
    ended: bool,
    checks: bool,
    below_field: str | None,
    verifier_field: str | None,
) -> None:
    verifier = _verifier(
        None if verifier_field == NO_VERIFIER else _one(verifier_field)
    )
    level = _level(ended=ended, checks=checks)
    below = _one(below_field)
    got = level.proofs_over(below, verifier, frames=frames)
    assert got == _plain(level, verifier, below, frames)


@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("content", [True, False])
@pytest.mark.parametrize("expected", [{}, {"crc32": b"\0\0\0\0"}])
def test_verifier_proofs_match_constructor(
    ended: bool, content: bool, expected: dict[str, bytes]
) -> None:
    """``MemberVerifier.proofs`` returns a shared record per state; each must equal the
    record built from that state, with every other field left at its default."""
    verifier = object.__new__(MemberVerifier)
    verifier._ended_clean = ended
    verifier._digest_matched = content
    verifier._expected = expected
    assert verifier.proofs() == VerificationProofs(
        ended=ended, content=content, content_possible=bool(expected)
    )


@pytest.mark.parametrize("bits", range(1 << len(FIELDS)))
def test_shared_proofs_match_constructor(bits: int) -> None:
    """``proofs_of`` hands out a shared record per state: each must equal the record
    the constructor builds from the same named fields, so a wrong order in the
    table fails here, and ``combine`` and ``doubt_only`` must join field by field."""
    from archivey.internal.streams.verification import proofs_of

    values = [bool(bits >> i & 1) for i in range(len(FIELDS))]
    named = VerificationProofs(**dict(zip(FIELDS, values, strict=True)))
    assert proofs_of(*values) == named
    other = VerificationProofs(**dict(zip(FIELDS, reversed(values), strict=True)))
    joined = named.combine(other)
    for name in FIELDS:
        assert getattr(joined, name) == (getattr(named, name) or getattr(other, name))
    assert named.doubt_only() == VerificationProofs(key_in_doubt=named.key_in_doubt)
