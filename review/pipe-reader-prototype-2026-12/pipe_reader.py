"""Prototype: a reader of its own for ``open_pipe()``, over the reader archivey has.

Not shipped. ``PipeArchiveReader`` wraps a ``ForwardArchiveReader`` and leaves out or
narrows every call that would hand over a member the archive has not finished
describing. ``PipeMember`` is what its pass yields in place of ``ArchiveMember``.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

import archivey
from archivey.detection import FormatInfo
from archivey.diagnostics import DiagnosticSummary, MemberListReport, VerifyReport
from archivey.reader import ArchiveStream, ForwardArchiveReader, MemberPass
from archivey.types import ArchiveMember

_LATER = (
    "PipeMember has no {name!r}: the archive may say more about this member after its "
    "data, so a pipe pass gives only name_so_far and member_id. After the pass, "
    "reader.members_report().members has it in full: keep your result by "
    "member_id and look it up there."
)


@dataclass(frozen=True, slots=True)
class PipeMember:
    """A member as a pipe shows it when its data arrives.

    ``member_id`` is the id the same member has in ``members_report()``; an id missing
    from the report is an entry the archive's index does not list. ``name_so_far`` is for
    choosing what to read: the member may turn out to be a link or an older copy, and a
    ZIP directory can gain its ``/`` later. It is not called ``name``, so that a loop
    that keys its results by ``member.name`` fails on the first member.
    """

    member_id: int
    name_so_far: str

    if not TYPE_CHECKING:
        # Hidden from type checkers, so that they flag ``member.is_file`` too.
        def __getattr__(self, name: str) -> Any:
            if not name.startswith("_") and hasattr(ArchiveMember, name):
                raise AttributeError(_LATER.format(name=name))
            raise AttributeError(f"PipeMember has no attribute {name!r}")


PipeSelector = Callable[[PipeMember], bool] | Collection[str] | None


def _observed(member: ArchiveMember) -> PipeMember:
    return PipeMember(member.member_id, member.name)


def _selector(members: PipeSelector) -> Any:
    if not callable(members):
        return members
    choose = members
    # ZIP extraction asks twice, before the data and again after the index; the first
    # answer stands, since the caller is asked about the same id and name so far.
    answers: dict[int, bool] = {}

    def ask(member: ArchiveMember) -> bool:
        if member.member_id not in answers:
            answers[member.member_id] = choose(_observed(member))
        return answers[member.member_id]

    return ask


class _Pairs(Iterator[tuple[PipeMember, "ArchiveStream | None"]]):
    def __init__(self, inner: MemberPass[tuple[ArchiveMember, ArchiveStream | None]]):
        self._inner = inner

    def __next__(self) -> tuple[PipeMember, ArchiveStream | None]:
        member, stream = next(self._inner)
        return _observed(member), stream


class ProvisionalPass:
    """The pass, as a ``with`` block: leaving it, by any way, gives the reader back."""

    def __init__(self, inner: MemberPass[tuple[ArchiveMember, ArchiveStream | None]]):
        self._inner = inner

    def __enter__(self) -> Iterator[tuple[PipeMember, ArchiveStream | None]]:
        return _Pairs(self._inner)

    def __exit__(self, *exc: object) -> None:
        self._inner.close()

    if not TYPE_CHECKING:

        def __iter__(self) -> Any:
            raise TypeError(
                "use the pass in a with block: "
                "with reader.stream_provisional_members() as entries: ..."
            )


class PipeBase:
    """What every variant shares: the calls whose answers are settled."""

    def __init__(self, reader: ForwardArchiveReader) -> None:
        self._reader = reader

    @property
    def format(self) -> archivey.ArchiveFormat:
        return self._reader.format

    @property
    def format_info(self) -> FormatInfo | None:
        return self._reader.format_info

    @property
    def diagnostics(self) -> DiagnosticSummary:
        return self._reader.diagnostics

    def members_report(self) -> MemberListReport:
        return self._reader.members_report()

    def verify_all(self) -> VerifyReport:
        return self._reader.verify_all()

    def extract_all(
        self,
        dest: Any,
        *,
        members: PipeSelector = None,
        filter: Callable[[ArchiveMember], ArchiveMember | None] | None = None,
        **options: Any,
    ) -> archivey.ExtractionReport:
        """``members`` chooses by name so far, before the data; ``filter`` runs once the
        type is known and can still refuse a member."""
        return self._reader.extract_all(
            dest,
            members=_selector(members),
            filter=filter,  # type: ignore[arg-type]
            **options,
        )

    def close(self) -> None:
        self._reader.close()

    def __exit__(self, *exc: object) -> None:
        self.close()


class PipeArchiveReader(PipeBase):
    """The proposal: a new pass name and a new member type."""

    def __enter__(self) -> Self:
        return self

    def stream_provisional_members(
        self, members: PipeSelector = None
    ) -> ProvisionalPass:
        return ProvisionalPass(self._reader.stream_members(_selector(members)))

    if not TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any:
            if name in ("stream_members", "members", "get", "open", "read"):
                raise AttributeError(_USE_PASS.format(name=name))
            raise AttributeError(f"PipeArchiveReader has no attribute {name!r}")

        def __iter__(self) -> Any:
            raise TypeError(_USE_PASS.format(name="__iter__"))


_USE_PASS = (
    "a pipe reader has no {name}(): it cannot know a member in full before the archive "
    "ends. For the data as it arrives, use `with reader.stream_provisional_members() as "
    "entries:`; for the members, use reader.members_report() (it reads to the end)."
)


def open_pipe(source: Any, **options: Any) -> PipeArchiveReader:
    parent = options.get("parent")
    if isinstance(parent, PipeBase):
        options["parent"] = parent._reader
    return PipeArchiveReader(archivey.open_pipe(source, **options))


def by_id(members: Iterable[ArchiveMember]) -> dict[int, ArchiveMember]:
    return {m.member_id: m for m in members}
