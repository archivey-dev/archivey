"""The data passes of a RAR archive: ``stream_members`` and extraction.

A pass reads many members from one program's output instead of starting a program for
each. :class:`~.reader.RarReader` picks one and asks it for each member's stream:

- :class:`NonsolidBatches`: a nonsolid archive. Consecutive members ``unrar`` has to
  read share one run over a synthetic archive; the others are read as ``open()`` does.
- :class:`UnrarSolidPass`: a solid archive under ``unrar``. One output for the whole
  pass, and further ones for the members salvage found (:class:`FoundOutput`) and after
  a member that failed its check (:class:`RestOutputs`).
- :class:`UnarSolidPass`: a solid archive under ``unar``, always one output.

Both solid passes are a :class:`SolidPass`, which cuts the output by offset. A pass
object holds what the pass remembers between members. The reader holds everything that
outlives it and starts the programs.
"""

from __future__ import annotations

import bisect
import zlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, BinaryIO

from archivey.config import SpoolLimits
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
)
from archivey.internal.backends.rar.copy_sources import FileCopySources
from archivey.internal.backends.rar.dictionary_cost import (
    NO_DICTIONARY,
    DictionaryCost,
    larger_cost,
    pass_dictionary_costs,
    stream_dictionary_costs,
)
from archivey.internal.backends.rar.headers import (
    RarArchive,
    RarMemberInfo,
    archive_index,
    data_is_reachable,
    has_stored_digest,
    walked_members,
)
from archivey.internal.backends.rar.passwords import psw_check_usable
from archivey.internal.backends.rar.rar5 import crc_is_tweaked
from archivey.internal.backends.rar.synthetic import has_packed_data, solid_run_starts
from archivey.internal.backends.rar.unrar import close_on_error
from archivey.internal.base_reader import pass_has_data
from archivey.internal.caller_stop import refusal_after_interrupt
from archivey.internal.file_copy_pass import FileCopyPass
from archivey.internal.hashing import crc32_digest
from archivey.internal.overrides import override
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
    PasswordConfirmVerdict,
)
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    MemberStreamParts,
)
from archivey.internal.streams.streamtools import ReadOnlyIOStream, SolidBlockReader
from archivey.internal.streams.verify import raised_from_corruption
from archivey.types import ArchiveMember, HashAlgorithm, MemberType

if TYPE_CHECKING:
    from archivey.internal.backends.rar.reader import RarReader
    from archivey.internal.backends.rar.unar import UnarRarPolicy

# The packed bytes one ``unrar`` run of several members or solid streams holds at most,
# so that small ones share a start. A larger one runs alone. The reader's
# ``_SYNTHETIC_IN_PLACE_THRESHOLD`` is this size too, and says why.
RUN_BYTES = 64 * 1024 * 1024

# --- Runs --------------------------------------------------------------------------


@dataclass(slots=True)
class PassRun:
    """What one ``unrar`` run over a synthetic archive reads: whole solid streams, or
    members of a nonsolid archive.

    ``start`` is the first stream's first archive index, ``indices`` the members
    with packed data, ``packed`` their packed bytes. Only runs with the same ``key``
    are joined: a nonsolid member's password (:func:`batch_password_key`).
    """

    start: int
    indices: list[int]
    packed: int
    key: Hashable = None


def pass_run_bytes(limits: SpoolLimits) -> int:
    """The packed bytes a run of several solid streams may hold.

    ``RUN_BYTES``, so small streams share one ``unrar`` start;
    0 (one stream per run) when the spool limit leaves less than twice that, so a
    run never needs more of a small limit than its largest stream does.
    """
    limit = limits.max_bytes
    if limit is not None and limit < 2 * RUN_BYTES:
        return 0
    return RUN_BYTES


def joined_run(groups: list[PassRun], position: int, cap: int) -> tuple[PassRun, int]:
    """The run that starts at ``groups[position]``, and the position after it.

    It takes the next group while its packed bytes stay within ``cap`` and the key is
    the same; a group over ``cap`` runs alone. ``groups`` is left as it is.
    """
    first = groups[position]
    run = PassRun(first.start, list(first.indices), first.packed, first.key)
    position += 1
    while position < len(groups):
        group = groups[position]
        if group.key != run.key or run.packed + group.packed > cap:
            break
        run.indices.extend(group.indices)
        run.packed += group.packed
        position += 1
    return run, position


def joined_runs(groups: list[PassRun], cap: int) -> list[PassRun]:
    """All of ``groups`` joined into runs (:func:`joined_run`)."""
    runs: list[PassRun] = []
    position = 0
    while position < len(groups):
        run, position = joined_run(groups, position, cap)
        runs.append(run)
    return runs


class SolidPassPipe(ReadOnlyIOStream):
    """A pass's output from several ``unrar`` runs, read back to back: for a solid
    pass over a stream source, one run per run of whole solid streams
    (:class:`PassRun`), each on a synthetic archive of that run alone.

    ``next_run`` starts the next run, or returns ``None`` after the last. A run's
    file is removed as soon as its output ends, so one run is on disk at a time.
    A run that fails to start, or whose read raises, ends the pipe for good:
    starting the run after it would hand its bytes to the failed run's offsets.
    Later reads return ``b""``, so the members after it come up short, as they do
    when the single pipe over the original archive fails.
    """

    def __init__(
        self, next_run: Callable[[], tuple[BinaryIO, Callable[[], None]] | None]
    ) -> None:
        # Before the base constructor, so close() can read them if that raises.
        self._next_run = next_run
        self._current: BinaryIO | None = None
        self._cleanup: Callable[[], None] | None = None
        self._done = False
        super().__init__()

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0:
            return b""
        while True:
            if self._done:
                return b""
            try:
                if self._current is None:
                    run = self._next_run()
                    if run is None:
                        self._done = True
                        return b""
                    self._current, self._cleanup = run
                data = self._current.read(n)
                if data:
                    return data
                # The run's end: its exit code is mapped on that empty read.
                self._finish()
            except BaseException:
                self._done = True
                self._finish()
                raise

    def _finish(self) -> None:
        current, cleanup = self._current, self._cleanup
        self._current = self._cleanup = None
        try:
            if current is not None:
                current.close()
        finally:
            if cleanup is not None:
                cleanup()

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._finish()
        finally:
            self._done = True
            super().close()


# --- Nonsolid archives -------------------------------------------------------------


def batch_password_key(info: RarMemberInfo) -> Hashable:
    """What an encrypted member's password is known by, equal for members that one
    password reads, or ``None`` when nothing in its header says.

    ``rar`` writes one salt per archiving run, which has one password. In RAR5 the
    record's PswCheck then tells whether a password is that one. RAR 1.5-4 has only
    the salt, so its password is confirmed by decoding a member that has it
    (:meth:`NonsolidBatches._password`).
    """
    enc = info.file_encryption
    if enc is not None:
        if not psw_check_usable(enc):
            return None
        return enc.salt, enc.kdf_count, enc.check_value
    return info.rar3_salt


@dataclass(slots=True)
class NonsolidBatch:
    """Members of a nonsolid archive one ``unrar`` run of a pass reads together.

    ``indices`` are archive indices, ``sizes`` their unpacked sizes (the bytes
    ``unrar`` prints for each) and ``crcs`` their CRC32s. ``tainted`` is the first
    position whose output did not match its CRC32 or length, or 0 when the run
    could not be made: from there on the batch's output is not trusted to line up,
    and the members after it are read on their own.

    ``key`` is ``None`` for plaintext members, else the encryption record they share
    (:func:`batch_password_key`): one password reads them all. ``crc_transforms``
    then holds, for each member whose stored CRC32 was tweaked with that password,
    what turns the CRC32 of its bytes into the stored one; it is filled when the run
    starts.
    """

    indices: list[int]
    sizes: list[int]
    crcs: list[int]
    packed: int
    key: Hashable = None
    tainted: int | None = None
    crc_transforms: dict[int, Callable[[bytes], bytes]] = field(default_factory=dict)

    def crc_matches(self, position: int, crc: int) -> bool:
        transform = self.crc_transforms.get(position)
        if transform is not None:
            return transform(crc32_digest(crc)) == crc32_digest(self.crcs[position])
        return crc == self.crcs[position]


class CheckedRun(ReadOnlyIOStream):
    """One batch's ``unrar`` output, checked member by member against the plan.

    Each member's bytes are checked against its CRC32 as they pass, whether a
    member stream reads them or the block skips them, and the first member that
    does not match, or a run that ends early, marks the batch
    (:attr:`NonsolidBatch.tainted`): the members after it are then read on their
    own. Nothing is made up: a run that ends early reads short, so the member
    being read raises :class:`TruncatedError` as its own ``open()`` does, and output
    past the last member raises :class:`CorruptionError` on the read that
    completes it. Output past an earlier member moves the ones after it, which then
    fail their CRC32. ``inner`` is ``None`` for a run that could not be made: it
    reads nothing, tainted from the start.
    """

    def __init__(self, inner: BinaryIO | None, batch: NonsolidBatch) -> None:
        # Before the base constructor, so close() can read them if that raises.
        self._inner = inner
        self._batch = batch
        self._position = 0
        self._left = batch.sizes[0] if batch.sizes else 0
        self._crc = 0
        self._ended = inner is None
        if inner is None:
            batch.tainted = 0
        super().__init__()
        self._settle()

    def _settle(self) -> None:
        """Close the checks of every member whose bytes have all passed."""
        batch = self._batch
        while self._left == 0 and self._position < len(batch.sizes):
            if batch.tainted is None and not batch.crc_matches(
                self._position, self._crc
            ):
                batch.tainted = self._position
            self._position += 1
            self._crc = 0
            if self._position < len(batch.sizes):
                self._left = batch.sizes[self._position]

    def _read_inner(self, n: int) -> bytes:
        assert self._inner is not None
        try:
            return self._inner.read(n)
        except Exception:  # noqa: BLE001 - the members read alone report it
            # A run that fails part-way (unrar died, a bad exit) ends here; the
            # member being read comes up short, the rest are read one at a time.
            return b""

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        batch = self._batch
        if n == 0 or self._ended or self._position >= len(batch.sizes):
            return b""
        want = self._left if n is None or n < 0 else min(n, self._left)
        data = self._read_inner(want)
        if not data:
            # Ended early: this member is short, so nothing after it lines up.
            self._ended = True
            if batch.tainted is None:
                batch.tainted = self._position
            return b""
        self._crc = zlib.crc32(data, self._crc)
        self._left -= len(data)
        last = self._position == len(batch.sizes) - 1
        self._settle()
        if last and self._left == 0 and self._read_inner(1):
            self._ended = True
            if batch.tainted is None:
                batch.tainted = len(batch.sizes) - 1
            raise CorruptionError(
                "Decompressed content exceeds its declared size of "
                f"{batch.sizes[-1]} bytes."
            )
        return data

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            if self._inner is not None:
                self._inner.close()
        finally:
            super().close()


def plan_batches(reader: RarReader) -> list[NonsolidBatch]:
    """The batches a pass over a nonsolid archive reads with one ``unrar`` each.

    A batch holds consecutive members ``unrar`` would read one at a time
    (compressed, with a CRC32 and their data in reach), all plaintext or all
    encrypted under one password (:func:`batch_password_key`), up to
    :data:`RUN_BYTES` packed bytes; a member larger than that, and a batch of one,
    keep their own read. So does a member whose dictionary is over
    ``max_decoder_memory``: ``unrar`` decodes a batch's members past the one read, so
    each must fit before the run starts, and the member read alone is refused as
    ``open()`` refuses it. So does a member whose own solid flag is set: ``unrar``
    honours that flag even when the MAIN header is not solid, so in a batch it would
    decode on top of the member before it, where read alone it decodes on an empty
    window. Every other member is read as ``open()`` reads it and takes no place in a
    batch's output.
    """
    if reader._unar_policy is not None:
        return []
    limit = reader._config.decoder_limits.max_decoder_memory
    singles: list[PassRun] = []
    for index, member in enumerate(reader._members):
        info = member._raw
        if not isinstance(info, RarMemberInfo):
            continue
        key = batch_password_key(info) if info.is_encrypted else None
        if (
            member.is_file
            and info.is_payload_file()
            and has_packed_data(info)
            and not info.is_file_copy()
            and not info.file_solid
            and (
                not info.is_encrypted
                or (key is not None and not reader._decrypts_natively(info))
            )
            and not info.encryption_unknown
            and info.crc32 is not None
            # The batch's output is split by size: a member of unknown size
            # keeps its own read, which runs to the end of its data.
            and member.size is not None
            and info.unknown_compression_version() is None
            and not reader._can_direct_read(info)
            and data_is_reachable(info)
            # Under 64 MiB packed, so a RAR 1.5-4 header always holds the sizes.
            and info.compress_size <= RUN_BYTES
            and (limit is None or reader._dictionary_costs[index].count <= limit)
            and reader._missing_data_error(member, info) is None
            and reader._cut_data_error(member, info) is None
        ):
            singles.append(PassRun(index, [index], info.compress_size, key))
    batches: list[NonsolidBatch] = []
    for run in joined_runs(singles, RUN_BYTES):
        if len(run.indices) < 2:
            continue
        batch = NonsolidBatch([], [], [], run.packed, run.key)
        for index in run.indices:
            size, crc = (
                reader._members[index].size,
                reader._archive.members[index].crc32,
            )
            assert size is not None and crc is not None
            batch.indices.append(index)
            batch.sizes.append(size)
            batch.crcs.append(crc)
        batches.append(batch)
    return batches


class NonsolidBatches:
    """The pass over a nonsolid archive, with batched ``unrar`` runs.

    A member in a batch (:func:`plan_batches`) is served from its batch's output,
    demultiplexed by size as a solid pass is, unless that output stopped lining up
    before it (:class:`CheckedRun`): then it, and the rest of that batch, are read on
    their own. The reader's default pass serves every other member.

    A batch's run starts when one of its members is opened, and ends when a
    member of a later batch is: a batch whose members are all skipped costs
    nothing. Within a batch, opening a member decodes the ones before it.
    """

    def __init__(self, reader: RarReader) -> None:
        self._reader = reader
        # Each batched member's batch, position in it and offset in its output, by
        # archive index.
        self._slots: dict[int, tuple[NonsolidBatch, int, int]] = {}
        for batch in plan_batches(reader):
            offset = 0
            for position, index in enumerate(batch.indices):
                self._slots[index] = (batch, position, offset)
                offset += batch.sizes[position]
        # The batch whose run is open, its block, and the run's cleanup.
        self._current: (
            tuple[NonsolidBatch, SolidBlockReader, Callable[[], None]] | None
        ) = None

    def __bool__(self) -> bool:
        """Whether any member is read in a batch."""
        return bool(self._slots)

    def __contains__(self, member: ArchiveMember) -> bool:
        return archive_index(member) in self._slots

    def open_member(self, member: ArchiveMember) -> MemberStreamParts:
        """A batched member's data, from its batch's run or read on its own."""
        reader = self._reader
        index = archive_index(member)
        batch, position, offset = self._slots[index]
        if batch.tainted is None:
            # Every member of the batch fits the limit (the plan leaves out
            # those that do not), so this run never needs more than that.
            reader._check_dictionary_memory(member, reader._dictionary_costs[index])
            block = self._block(batch, member)
            view: BinaryIO | None = None
            if batch.tainted is None:
                # Positioning passes the members before it through their
                # checks, so it is trusted only if the batch is still clean.
                try:
                    view = block.open_member(offset, batch.sizes[position])
                except EOFError:
                    view = None  # the run ended early: tainted
            if view is not None:
                if batch.tainted is None:
                    with close_on_error(view):
                        # No unverified-read report: a plaintext member has
                        # nothing to report, and an encrypted batch runs only
                        # with a password proved for its salt (``_password``).
                        return reader._payload_parts(view, member, track_output=False)
                view.close()
        return reader._open_member(member)

    def close(self) -> None:
        """End the open run, if any."""
        if self._current is None:
            return
        _, block, cleanup = self._current
        self._current = None
        try:
            block.close()
        finally:
            cleanup()

    def _block(self, batch: NonsolidBatch, member: ArchiveMember) -> SolidBlockReader:
        if self._current is not None and self._current[0] is batch:
            return self._current[1]
        self.close()
        password = None if batch.key is None else self._password(batch, member)
        run, cleanup = self._run(batch, password)
        try:
            block = _block_over(self._reader, run)
        except BaseException:
            cleanup()
            raise
        self._current = (batch, block, cleanup)
        return block

    def _password(self, batch: NonsolidBatch, member: ArchiveMember) -> str | None:
        """The password of an encrypted ``batch``, found for ``member``, the one being
        opened, as its own read finds it: raising what that raises.

        ``None`` when nothing proves it reads the batch. A run given a wrong password
        prints nothing, or garbage, and only the member's own read tells that from
        damage. A RAR5 PswCheck, and the headers of an ``-hp`` archive, are proof; for
        any other RAR 1.5-4 member it is the CRC32 of the batch's smallest member,
        decoded once.
        """
        reader = self._reader
        password = reader._member_data_password(member)
        if password is None or reader._archive.has_header_encryption:
            return password
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if raw.file_encryption is not None:
            return password
        position = min(
            range(len(batch.sizes)),
            # A CRC32 over fewer bytes confirms nothing.
            key=lambda i: (
                batch.sizes[i] < PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
                batch.sizes[i],
            ),
        )
        reference = reader._members[batch.indices[position]]
        try:
            probe, full_check, cleanup = reader._unchecked_password_checks(reference)
            try:
                _, verdict = (full_check or probe)(password.encode("utf-8"))
            finally:
                cleanup()
        except ArchiveyError:
            return None
        return password if verdict is PasswordConfirmVerdict.CONFIRMED else None

    def _run(
        self, batch: NonsolidBatch, password: str | None
    ) -> tuple[BinaryIO, Callable[[], None]]:
        """Start ``unrar`` on ``batch``'s synthetic archive, its output held to the
        batch's plan by :class:`CheckedRun`. An encrypted batch with no ``password``
        that is known to read it, a batch whose file does not fit the spool limit, or
        whose headers cannot be written, gets a run that reads nothing, tainted: its
        members are then read one at a time, each as ``open()`` reads it. So does one
        whose file or ``unrar`` fails to start: each member read alone then raises what
        it raises."""
        reader = self._reader
        run: tuple[BinaryIO, Callable[[], None]] | None = None
        if batch.key is None or password is not None:
            members = reader._archive.members
            try:
                for position, index in enumerate(batch.indices):
                    if password is not None and crc_is_tweaked(members[index]):
                        # One password reads the whole batch (batch_password_key).
                        spec = reader._tweaked_verify_spec_for(members[index], password)
                        assert spec is not None
                        transform = spec[1][HashAlgorithm.CRC32]
                        batch.crc_transforms[position] = transform
                run = reader._run_synthetic(
                    batch.indices, password=password, solid=False
                )
            except Exception:  # noqa: BLE001 - the members read alone report it
                run = None
        if run is None:
            return CheckedRun(None, batch), lambda: None
        output, cleanup = run
        return CheckedRun(output, batch), cleanup


# --- Solid archives ----------------------------------------------------------------


@dataclass(slots=True)
class OtherOutput:
    """An ``open_fn`` a solid pass answers for a member it placed in another output
    than the pass's own (:meth:`SolidPass.place`). The errors of that member's stream
    go to :meth:`SolidPass.error_hook`'s hook, as for a member placed by offset: its
    place there depends on the members before it in the same way."""

    open: Callable[[], BinaryIO]

    def __call__(self) -> BinaryIO:
        return self.open()


# Where a payload member of a solid pass is served from: its offset in the pass's
# output, an ``open_fn`` that serves it some other way, or ``None`` to serve it exactly
# as ``open()`` does: a member the output does not hold, or one it holds but the pass
# may not read from there (no digest to check it by).
Place = int | Callable[[], BinaryIO] | None


def refusal(error: Callable[[], ArchiveyError | None]) -> Callable[[], BinaryIO]:
    """An ``open_fn`` that raises ``error()`` on the member's first read."""

    def refuse() -> BinaryIO:
        exc = error()
        assert exc is not None
        raise exc

    return refuse


class SolidPass(ABC):
    """A pass over a solid archive: one program's output, demultiplexed by offset.

    A subclass says what output to read (:meth:`spawn`) and where each member is in it
    (:meth:`place`).
    """

    def __init__(self, reader: RarReader, copies: FileCopyPass) -> None:
        self._reader = reader
        self._copies = copies
        self._sources = self._file_copy_sources()
        # The pass's output, started on the first read.
        self._block: SolidBlockReader | None = None
        # What each member's read costs in this pass, by archive index.
        self._costs = self.dictionary_costs()

    @abstractmethod
    def spawn(self) -> BinaryIO:
        """Start the program and return its output stream."""

    @abstractmethod
    def place(self, member: ArchiveMember, raw: RarMemberInfo) -> Place:
        """Where payload ``member`` is served from.

        Called once for every payload member that gets past the earlier branches of
        :meth:`open_member`, in listing order, so it may keep a running cursor (the
        ``unrar`` pass does). Never for a file copy, a non-payload member, or a member
        that runs into a missing volume (only the last member present can, so
        skipping it shifts no later offset). A cursor must advance past every member
        the output carries, whatever the answer, and never for one the output does not
        carry; either mistake would shift every later offset.
        """

    def dictionary_costs(self) -> dict[int, DictionaryCost]:
        """What each member's read costs, by archive index: one process for the whole
        pass by default."""
        return pass_dictionary_costs(self._reader._dictionary_costs)

    def error_hook(
        self, member: ArchiveMember, place: Place
    ) -> Callable[[ArchiveyError], None] | None:
        """What is given each error ``member``'s stream raises, the verifier's
        included, or ``None``."""
        return None

    def open_member(self, member: ArchiveMember) -> ArchiveStreamImpl | None:
        """``member``'s stream, or ``None`` for one without data. Called for every
        member in listing order, after the stream before it is closed."""
        reader, sources = self._reader, self._sources
        # Read straight from the archive (RAR3/4 stores the target as plain
        # member data), not through the pipe, so its offsets do not move.
        reader._read_pass_link_target(member)
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if sources is not None:
            # The driver has closed the previous member's stream: a source whose
            # last copy that was is read by nothing now.
            sources.advance()
        if raw.is_file_copy():
            if (
                sources is not None
                and member.link_target_member is not None
                and self._copies.yields(member)
            ):
                # Only the copies counted up front count down.
                sources.copy_reached(archive_index(member.link_target_member))
            return self._file_copy_stream(member)
        if member.type is MemberType.DIRECTORY:
            # ``unrar p`` writes nothing for a directory, so declared directory
            # data is not in the pipe and takes no offset in it. It is served
            # as ``open()`` serves it: sliced from the archive when stored and
            # unencrypted, refused on the first read otherwise.
            return (
                reader._lazy_member_stream(member, register=False)
                if pass_has_data(member)
                else None
            )
        if not raw.is_payload_file() or not member.is_file:
            return None
        place = self._settled_place(member, raw)
        if place is None:
            return reader._lazy_member_stream(member, register=False)
        open_fn = (
            self._at_offset(member, raw, place) if isinstance(place, int) else place
        )

        def open_checked() -> MemberStreamParts:
            # The digest checks are made after ``open_fn``, which starts the
            # process and so settles the password: a provider is not asked before
            # that, and a tweaked digest then has no key.
            stream = open_fn()
            with close_on_error(stream):
                return reader._payload_parts(stream, member, track_output=False)

        # Not registered, as the base class's pass streams are not: the pass holds
        # the live-stream slot for all of them (``_iter_stream_members``).
        return reader._wrap_member_stream(
            member.name,
            open_checked,
            size=member.size,
            track_output=False,
            seekable=False,
            on_error=self.error_hook(member, place),
        )

    def close(self) -> None:
        """End the pass's output and let go of the kept file-copy sources."""
        try:
            if self._block is not None:
                self._block.close()
        finally:
            if self._sources is not None:
                self._sources.close()

    def _output(self) -> SolidBlockReader:
        """Spawn the process on the first read into the pass, not at pass start.

        A caller that iterates the pass without reading any member — listing a
        solid RAR through ``stream_members``, or an extraction whose selector
        matches nothing — never spawns a process and is never asked for a
        password. The stream-source copy lives here too, so that caller also writes
        nothing.
        """
        if self._block is None:
            self._block = _block_over(self._reader, self.spawn(), self._sources)
        return self._block

    def _at_offset(
        self, member: ArchiveMember, raw: RarMemberInfo, offset: int
    ) -> Callable[[], BinaryIO]:
        # ``place`` gives no offset to a member of unknown size: the output is split
        # by size.
        size = member.size
        assert size is not None
        if self._sources is not None and self._sources.is_source(raw.index):
            self._sources.register(raw.index, offset, size)
        cost = self._costs[raw.index]

        def open_fn() -> BinaryIO:
            # Checked on the first read, as the spawn is: a pass that skips
            # this member is not refused for it. Verify is fused into the
            # outer ArchiveStream, so a never-opened handle skips verify on
            # close (no solid positioning, and no process, for unread members).
            self._reader._check_dictionary_memory(member, cost)
            stream = self._output().open_member(offset, size, lazy=True)
            return self._reader._watch_unverified(stream, member)

        return open_fn

    def _settled_place(self, member: ArchiveMember, raw: RarMemberInfo) -> Place:
        """:meth:`place`, or a refusal for missing, undecryptable or cut data."""
        reader = self._reader
        if reader._missing_data_error(member, raw) is not None:
            # Every member from the first missing volume on is refused here,
            # and the output ends at that volume, so leaving them out of
            # ``place`` shifts no offset a member before it is read at.
            return refusal(lambda: reader._missing_data_error(member, raw))
        place = self.place(member, raw)
        if place is None:
            return None
        # The pass has no native-decrypt or unsettled-plaintext branch: every
        # member it does not slice directly and ``place`` does not hand back
        # to ``open()`` (by answering ``None``) is served from the program's output,
        # stored encrypted ones included. So for the members that reach here this
        # one test is the whole of "a member a program would decode".
        # ``place`` still runs for a refused member, so the offsets of any member
        # listed after it do not move.
        if raw.encryption_damaged:
            return refusal(lambda: reader._encryption_damaged_error(member))
        if (
            not reader._can_direct_read(raw)
            and reader._cut_data_error(member, raw) is not None
        ):
            return refusal(lambda: reader._cut_data_error(member, raw))
        return place

    def _file_copy_sources(self) -> FileCopySources | None:
        """What the pass keeps for its file copies, or ``None`` when it keeps nothing:
        it has no copies, or it yields none of their streams."""
        copies, reader = self._copies, self._reader
        if not copies.streams:
            return None
        sources: dict[int, ArchiveMember] = {}
        counts: dict[int, int] = {}
        for m in reader._members:
            if (
                isinstance(m._raw, RarMemberInfo)
                and m._raw.is_file_copy()
                and (source := m.link_target_member) is not None
                and copies.yields(m)
            ):
                key = archive_index(source)
                sources[key] = source
                counts[key] = counts.get(key, 0) + 1
        if not sources:
            return None
        keep_source = copies.keep_source
        return FileCopySources(
            counts,
            reader._spool.try_reserve,
            reader._spool.release,
            keep=None if keep_source is None else lambda key: keep_source(sources[key]),
        )

    def _file_copy_stream(self, member: ArchiveMember) -> ArchiveStreamImpl:
        """The lazy stream for a file copy. It is not in the output: it is served from
        its source's bytes, kept as the output passed them, so the solid stream is not
        decoded again for it."""
        reader = self._reader

        def kept(source: ArchiveMember) -> BinaryIO | None:
            if self._sources is None:
                return None
            # Reaching the source may start the pass's process or decode through
            # it, so the source's dictionary is checked as its own read would be.
            key = archive_index(source)
            cost = self._costs.get(key)
            if cost is not None:
                reader._check_dictionary_memory(source, cost)
            return self._sources.open(
                key, lambda end: self._output().open_member(end, 0)
            )

        # Not registered: the pass holds the live-stream slot for all of its streams
        # (``_iter_stream_members``).
        return reader._wrap_member_stream(
            member.name,
            lambda: reader._open_file_copy(member, kept),
            size=member.size,
            # ``_open_file_copy`` returns parts; see _lazy_member_stream.
            track_output=False,
            seekable=reader._seek_declared(),
        )


def output_room(
    reader: RarReader, member: ArchiveMember, info: RarMemberInfo, size: int
) -> tuple[int, bool]:
    """How many bytes of a solid pass's output are this payload member's, by its
    header, and whether the pass may read the member from them; ``open()``'s way
    serves it otherwise.

    A member with no digest is not read from them: if it decodes to fewer bytes
    than its header says, its place in the output runs into the next member's
    bytes, and nothing would show it. Its own run ends where its output does.
    """
    if not has_packed_data(info):
        # ``unrar`` writes nothing for it, whatever size it declares.
        return 0, False
    if (
        reader._can_direct_read(info)
        and reader._stored_sizes_error(member, info) is not None
    ):
        # ``open()`` refuses it. ``unrar`` writes the smaller of the two sizes.
        return min(info.compress_size, info.file_size), False
    return size, has_stored_digest(info)


class UnrarSolidPass(SolidPass):
    """The solid pass over ``unrar p``'s output.

    ``unrar p`` writes every payload member the default walk lists, in listing order,
    so :meth:`place` keeps a cursor. For a source on disk the output is that of the
    original archive. For a stream source it is, in order of preference, one run fed
    rolling volumes, runs of whole solid streams each copied whole
    (:func:`stream_runs`), or the whole archive copied. A pass the last one would read
    keeps that copy when it fits the spool limit: rolling volumes save no disk there,
    and measured on 4,000 members of 250 B from a ``BytesIO`` they took 612 ms against
    456 ms for the whole copy, as they read every header again.
    """

    def __init__(self, reader: RarReader, copies: FileCopyPass) -> None:
        self._groups = groups = stream_groups(reader)
        runs = None if groups is None else stream_runs(reader, groups)
        self._rolling = (
            groups is not None
            and (runs is not None or not self._whole_copy_fits(reader))
            and reader._rolling_ok()
        )
        self._runs = None if self._rolling else runs
        super().__init__(reader, copies)
        # Where the next member starts in the output, or ``None`` once that is lost.
        self._offset: int | None = 0
        # Members of unknown size whose bytes sit in the output ahead of the cursor.
        self._unplaced: list[ArchiveMember] = []
        self._found = found_output(reader)
        # A member placed in the output failed its check.
        self._in_doubt = False
        # The outputs the pass reads after that, planned at the first failure.
        self._rest: RestOutputs | None = None
        self._run_starts: set[int] | None = None

    @staticmethod
    def _whole_copy_fits(reader: RarReader) -> bool:
        """Whether the copy of the whole stream source for ``unrar`` fits the spool
        limit beside the copies already charged; ``False`` when its size is not
        known and there is a limit."""
        size = reader._spool.copy_size()
        if size is None:
            return reader._config.spool_limits.max_bytes is None
        with reader._spool.lock:
            return reader._spool.budget(None).would_fit(size)

    @override
    def dictionary_costs(self) -> dict[int, DictionaryCost]:
        if self._runs is None:
            return super().dictionary_costs()
        members = self._reader._archive.members
        return stream_dictionary_costs(
            members, range(len(members)), {run.start for run in self._runs}
        )

    @override
    def spawn(self) -> BinaryIO:
        reader = self._reader
        password = reader._archive_data_password()
        if self._rolling:
            groups = self._groups
            assert groups is not None
            return reader._start_rolling(
                reader._pass_entries([i for g in groups for i in g.indices]),
                name=reader._members[groups[0].start].name,
                what="one volume of the archive's packed bytes",
                password=password,
                mask=None,
                solid=True,
                named_member=False,
                # As for the original archive's pipe (``_run_whole_archive``).
                has_hash=True,
                password_in_doubt=reader._any_password_in_doubt,
                holds_undecryptable=reader._any_encryption_damaged,
            )
        if self._runs is not None:
            return SolidPassPipe(_run_starter(reader, self._runs, password))
        return reader._run_whole_archive(password)

    @override
    def error_hook(
        self, member: ArchiveMember, place: Place
    ) -> Callable[[ArchiveyError], None] | None:
        if not isinstance(place, (int, OtherOutput)):
            return None
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)

        def note_damage(error: ArchiveyError) -> None:
            # A stored member's output is a copy of its packed bytes, so its
            # length holds when its digest fails. The verdict may come mapped to
            # a password error.
            if raised_from_corruption(error) and not self._reader._can_direct_read(raw):
                self._in_doubt = True

        return note_damage

    @override
    def place(self, member: ArchiveMember, raw: RarMemberInfo) -> Place:
        reader = self._reader
        if raw.found is not None:
            # Salvage found it past damage: the pipe over the original archive
            # holds no bytes for it, and the found output may.
            return None if self._found is None else self._found.place(member, raw)
        version = raw.unknown_compression_version()
        if version is not None:
            # ``unrar p`` writes nothing for it ("Unknown method") and raises
            # on its first read.
            return refusal(lambda: reader._unknown_compression_error(member, version))
        if raw.index in reader._solid_after_undecodable:
            # ``unrar p`` stopped at the unknown member, so the pipe holds
            # nothing for this one. Served as ``open()`` serves it: read by
            # archivey when stored, refused as unsupported otherwise.
            return None
        # ``unrar p`` writes every other payload member, in listing order.
        if self._changes_output(raw):
            self._offset = 0
            self._unplaced.clear()
        size = member.size
        if size is None:
            # The output is split by size, so a member of unknown size
            # (``_size_left_unknown``) has no place in it. It is served as
            # ``open()`` serves it, by its own run, which decodes its solid
            # stream again. The cursor waits for its size.
            self._unplaced.append(member)
            return None
        self._pass_unplaced()
        offset = self._offset
        if offset is None:
            return None
        room, sliced = output_room(reader, member, raw, size)
        self._offset = offset + room
        if not sliced:
            return None
        if self._rest is not None and self._rest.reading:
            return self._rest.place(member, raw, offset, size)
        return offset

    def _pass_unplaced(self) -> None:
        """Move the cursor past the members of unknown size before it."""
        for earlier in self._unplaced:
            if self._offset is None:
                break
            measured = self._reader._measured_size(earlier)
            # When its own read failed, nothing after it can be placed, and each later
            # member gets its own run.
            self._offset = None if measured is None else self._offset + measured
        self._unplaced.clear()

    def _changes_output(self, raw: RarMemberInfo) -> bool:
        """Whether the pass starts another output at payload member ``raw``."""
        if self._in_doubt and raw.index in self._solid_run_starts():
            # A member before this one failed its check, and a damaged solid
            # stream can decode to another length than its headers say: 22
            # bytes for 1680 were measured. The members left in that stream
            # are lost either way and fail from the output. This one starts a
            # stream that may be sound, and its place in the output is not
            # known any more. The pass leaves that output and starts one at
            # this member (:class:`RestOutputs`), so each later stream is still
            # decoded once. Where that output cannot be made the pass stays
            # in the one it has, and the later members fail from it.
            self._in_doubt = False
            if self._rest is None:
                self._rest = RestOutputs(self._reader)
            if self._rest.move_to(raw.index):
                return True
        if self._rest is None or not self._rest.ended_before(raw.index):
            return False
        # The output before it read to its end, so its packed bytes count as sound
        # for the size of this one, unless a member of it failed, which this start
        # settles.
        self._rest.move_on_to(raw.index, sound=not self._in_doubt)
        self._in_doubt = False
        return True

    def _solid_run_starts(self) -> set[int]:
        if self._run_starts is None:
            self._run_starts = solid_run_starts(
                walked_members(self._reader._archive.members)
            )
        return self._run_starts

    @override
    def close(self) -> None:
        try:
            super().close()
        finally:
            try:
                if self._found is not None:
                    self._found.close()
            finally:
                if self._rest is not None:
                    self._rest.close()


class RestOutputs:
    """The outputs a solid pass reads after a member placed in its output failed
    its check: runs of whole solid streams, one at a time, each its own ``unrar``
    output cut from offset 0. So a run that decodes to another length than its
    headers say moves no member of a later run, and no read runs into a later run.

    The work stays linear in the archive however many streams are damaged. The
    streams are listed once, so a move scans no member. And a run is copied only when
    a member is read from it, and takes the next stream only while its packed bytes
    stay within ``_sound``, the packed bytes of the runs read without a failure since
    the last one. So the first run after a failure is one stream, and each sound run
    lets the next be as large as all the runs before it together, up to
    :func:`pass_run_bytes`: a failure in a run of several streams makes the pass copy
    again less than ``_sound`` bytes, many small sound streams still share an ``unrar``
    start, and all the outputs together copy at most twice the packed bytes of the
    streams they cover.
    """

    def __init__(self, reader: RarReader) -> None:
        self._reader = reader
        # No output starts at or before ``_blocked_through``: a synthetic archive
        # cannot hold that member, or ``unrar`` would stop at it.
        self._groups, self._blocked_through = solid_streams(reader)
        self._starts = [group.start for group in self._groups]
        # The run being read, the archive index it ends before, and the position in
        # ``_groups`` after it.
        self._run: PassRun | None = None
        self._stop = 0
        self._sound = 0
        self._costs: dict[int, DictionaryCost] = {}
        # The run's output, once a member is read from it.
        self._block: SolidBlockReader | None = None

    @property
    def reading(self) -> bool:
        """Whether the pass reads one of these outputs now."""
        return self._run is not None

    def move_to(self, index: int) -> bool:
        """Start a new output at member ``index``, which starts a solid stream.
        ``False`` when a synthetic archive cannot hold the streams left: the pass then
        stays in the output it has."""
        position = bisect.bisect_left(self._starts, index)
        if index <= self._blocked_through or position == len(self._groups):
            return False
        # Nothing is known to be sound from here on, so this output holds one
        # stream.
        self._start(position, 0)
        return True

    def ended_before(self, index: int) -> bool:
        """Whether member ``index`` is past the end of the output being read."""
        return self._run is not None and index >= self._stop

    def move_on_to(self, index: int, *, sound: bool) -> None:
        """Start the next output at the stream that holds member ``index``.
        ``sound`` says no member of the one before it failed.

        That need not be the next stream: the pass places no member of a stream that
        holds only a member ``unrar p`` writes nothing for though it has packed data (a
        RAR 1.5-4 symlink, a redirect of an unknown type), and such a stream is
        stepped over."""
        assert self._run is not None
        position = bisect.bisect_right(self._starts, index) - 1
        self._start(position, self._sound + self._run.packed if sound else 0)

    def _start(self, position: int, sound: int) -> None:
        # The driver has closed every stream cut from the output before.
        self.close()
        reader, groups = self._reader, self._groups
        cap = min(sound, pass_run_bytes(reader._config.spool_limits))
        run, after = joined_run(groups, position, cap)
        members = reader._archive.members
        self._run, self._sound = run, sound
        self._stop = groups[after].start if after < len(groups) else len(members)
        self._costs = stream_dictionary_costs(
            members, range(run.start, self._stop), {run.start}
        )

    def place(
        self, member: ArchiveMember, raw: RarMemberInfo, offset: int, size: int
    ) -> OtherOutput:
        """``member``, at ``offset`` in the output being read."""
        run, cost = self._run, self._costs[raw.index]
        assert run is not None

        def open_fn() -> BinaryIO:
            self._reader._check_dictionary_memory(member, cost)
            # The driver closes a member's stream before it places the next
            # member, so the output is still this member's.
            assert self._run is run
            if self._block is None:
                self._block = _runs_block(self._reader, [run])
            stream = self._block.open_member(offset, size, lazy=True)
            return self._reader._watch_unverified(stream, member)

        return OtherOutput(open_fn)

    def close(self) -> None:
        block, self._block = self._block, None
        if block is not None:
            block.close()


class FoundOutput:
    """The output a solid pass reads the members salvage found past damage from: runs
    over synthetic archives of whole found solid streams, read back to back.

    ``places`` is each found member's offset in that output and the dictionary cost of
    reading up to it, by archive index (:func:`found_output`).
    """

    def __init__(
        self,
        reader: RarReader,
        runs: list[PassRun],
        places: dict[int, tuple[int, DictionaryCost]],
    ) -> None:
        self._reader = reader
        self._runs = runs
        self._places = places
        self._block: SolidBlockReader | None = None

    def place(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> Callable[[], BinaryIO] | None:
        """How the pass reads found ``member``; ``None`` serves it as ``open()``
        does."""
        size = member.size
        if size is None or raw.index not in self._places:
            return None
        offset, cost = self._places[raw.index]

        def open_fn() -> BinaryIO:
            self._reader._check_dictionary_memory(member, cost)
            if self._block is None:
                self._block = _runs_block(self._reader, self._runs)
            stream = self._block.open_member(offset, size, lazy=True)
            return self._reader._watch_unverified(stream, member)

        return open_fn

    def close(self) -> None:
        if self._block is not None:
            self._block.close()


def found_output(reader: RarReader) -> FoundOutput | None:
    """The second output of a solid pass, for members salvage found past damage,
    or ``None`` when no found member can come from one.

    A found member's own read decodes its solid stream, through a synthetic
    archive of it, back to the member that restarts the decoder; in a pass,
    one ``unrar`` per member decoded each stream once for each member in it.
    Here each found stream is decoded once: runs of whole streams, as for a
    stream source (:func:`stream_runs`). A stream qualifies when it starts
    at a found member a run may start at (:func:`solid_run_starts`), and every
    member in it is one the run can carry and its own read would decode: known
    size, data in reach, a known compression version, no lost bytes in its chain.
    A stream that does not qualify is read member by member, as ``open()`` reads it.
    """
    members = reader._archive.members
    starts = solid_run_starts(members)
    streams: list[list[int]] = []
    current: list[int] | None = None
    for index, info in enumerate(members):
        if info.found is None:
            current = None
            continue
        if index in starts:
            current = []
            streams.append(current)
        elif current is None:
            # Continues a stream that did not start at a found member.
            continue
        current.append(index)
    groups: list[PassRun] = []
    places: dict[int, tuple[int, DictionaryCost]] = {}
    cursor = 0
    peak = NO_DICTIONARY
    for stream in streams:
        if not all(_found_run_carries(reader, index) for index in stream):
            continue
        packed = [i for i in stream if has_packed_data(members[i])]
        if not packed:
            continue
        size = sum(members[i].compress_size for i in packed)
        groups.append(PassRun(stream[0], packed, size))
        for index in stream:
            info, member = members[index], reader._members[index]
            peak = larger_cost(peak, reader._dictionary_costs[index])
            if info.is_payload_file() and member.is_file:
                assert member.size is not None
                room, sliced = output_room(reader, member, info, member.size)
                if sliced:
                    places[index] = (cursor, peak)
                cursor += room
    if not groups:
        return None
    runs = joined_runs(groups, pass_run_bytes(reader._config.spool_limits))
    return FoundOutput(reader, runs, places)


def _found_run_carries(reader: RarReader, index: int) -> bool:
    """Whether a run of found streams can carry member ``index``, as
    :func:`found_output` asks."""
    info = reader._archive.members[index]
    member = reader._members[index]
    if info.is_file_copy() or info.encryption_unknown:
        return False
    if index in reader._solid_after_undecodable or _blocks_a_run(reader._archive, info):
        return False
    if info.is_payload_file() and member.is_file and member.size is None:
        return False
    return (
        reader._lost_chain_error(member, info) is None
        and reader._missing_data_error(member, info) is None
        and reader._cut_data_error(member, info) is None
    )


def _blocks_a_run(archive: RarArchive, info: RarMemberInfo) -> bool:
    """Whether ``info`` keeps its solid stream out of a synthetic archive: ``unrar``
    stops at an unknown compression version, its data is out of reach, or a RAR 1.5-4
    member is past the 4 GiB a synthetic header holds."""
    return (
        info.unknown_compression_version() is not None
        or not data_is_reachable(info)
        or (archive.version != 5 and info.compress_size >= 1 << 32)
    )


def solid_streams(reader: RarReader) -> tuple[list[PassRun], int]:
    """Every solid stream of the default walk, each with the archive indices of its
    members with packed data (:func:`has_packed_data`), in order, and the last archive
    index a synthetic archive cannot hold or ``unrar`` would stop at (-1 when there is
    none). The streams that start after that index are whole; the others are not to be
    used. A stream that is empty is left out."""
    members = reader._archive.members
    starts = solid_run_starts(walked_members(members))
    groups: list[PassRun] = []
    blocked_through = -1
    stream_start = -1
    group_start = -2
    for index, info in enumerate(members):
        if info.found is not None:
            # Salvage found it past damage: the pass reads it on its own
            # (:class:`FoundOutput`).
            continue
        if index in starts or stream_start < 0:
            stream_start = index
        if (
            info.unknown_compression_version() is not None
            or index in reader._solid_after_undecodable
        ):
            blocked_through = index
            continue
        if not has_packed_data(info):
            continue
        if _blocks_a_run(reader._archive, info):
            blocked_through = index
            continue
        if group_start != stream_start:
            groups.append(PassRun(stream_start, [], 0))
            group_start = stream_start
        groups[-1].indices.append(index)
        groups[-1].packed += info.compress_size
    return groups, blocked_through


def stream_groups(reader: RarReader) -> list[PassRun] | None:
    """The solid streams (:func:`solid_streams`) of a pass over a stream source.

    ``None`` reads the original archive through one pipe: a source on disk,
    which needs no copy, and the shapes whose pipe stops early (a member of an
    unknown compression version, data out of reach) or that a synthetic header
    cannot hold (a RAR 1.5-4 member past 4 GiB), copied whole for a stream
    source. ``unrar`` prints the payload members of the streams in the order
    the original archive's pipe does, so the demultiplexing offsets do not
    change.
    """
    if reader._spool.in_place:
        return None
    groups, blocked_through = solid_streams(reader)
    return groups if blocked_through < 0 and groups else None


def stream_runs(reader: RarReader, groups: list[PassRun]) -> list[PassRun] | None:
    """The runs of solid streams a pass over a stream source reads one at a time
    when it is not fed rolling volumes, each at most :func:`pass_run_bytes`.

    ``None`` reads the original archive through one pipe, copied whole: an
    archive that would be one run. That run would hold every packed member, so
    it saves no disk over the whole-archive copy, and it reads each header
    again: measured on 4,000 members of 250 B from a ``BytesIO``, 502 ms
    against 414 ms for the whole copy.
    """
    runs = joined_runs(groups, pass_run_bytes(reader._config.spool_limits))
    return runs if len(runs) > 1 else None


def _run_starter(
    reader: RarReader, runs: Iterable[PassRun], password: str | None
) -> Callable[[], tuple[BinaryIO, Callable[[], None]] | None]:
    """Start ``unrar`` on the next run's synthetic archive, or ``None`` after
    the last: the output stream and the cleanup that removes the file."""
    pending = iter(runs)

    def next_run() -> tuple[BinaryIO, Callable[[], None]] | None:
        run = next(pending, None)
        if run is None:
            return None
        return reader._run_synthetic(
            run.indices,
            password=password,
            solid=True,
            what="the packed bytes of one run of solid streams",
        )

    return next_run


def _runs_block(reader: RarReader, runs: list[PassRun]) -> SolidBlockReader:
    """The output of ``runs`` read back to back, to be cut by offset."""
    password = reader._archive_data_password()
    return _block_over(reader, SolidPassPipe(_run_starter(reader, runs, password)))


def _block_over(
    reader: RarReader, output: BinaryIO, sources: FileCopySources | None = None
) -> SolidBlockReader:
    """``output`` counted as decompressed bytes, kept for ``sources`` as it passes, and
    ready to be cut by offset. Closes ``output`` if that fails."""
    with close_on_error(output):
        tracked = reader._track_decompressed(output)
    with close_on_error(tracked):
        return SolidBlockReader(
            tracked if sources is None else sources.tee(tracked),
            refusal=refusal_after_interrupt,
        )


class UnarSolidPass(SolidPass):
    """The solid pass over one ``unar`` run.

    The offsets come from :meth:`UnarRarPolicy.solid_pass_offset` because ``unar``
    emits a different set of entries than ``unrar p`` (history rows always, RAR3/4
    symlink targets too), or only the entries the policy names. A refused member raises
    on its first read, so a pass that only lists, or skips it, is not refused.

    A member with no digest to check is not served from this run: it gets its own
    ``unar -i <index>`` run, as ``open()`` would give it. When
    ``unar`` 1.10.1 drops a member from this run (exit 0), the bytes at that
    member's offset are the next members' or stale window bytes, often enough of
    them to pass the size check; only a digest tells them from the member's. A run
    of one entry writes that entry exactly or not at all, which the size check
    catches.
    """

    def __init__(
        self, reader: RarReader, copies: FileCopyPass, policy: UnarRarPolicy
    ) -> None:
        super().__init__(reader, copies)
        self._policy = policy
        # Running byte totals of the run's members of unknown size, measured in run
        # order as later members need them: ``[i]`` covers the first ``i``.
        self._unknown_totals = [0]

    @override
    def spawn(self) -> BinaryIO:
        policy = self._policy
        # Every member read from this pipe is checked against its declared
        # size and its stored CRC32 or BLAKE2sp; a member without one is read
        # by its own run instead (``place``). unar 1.10.1 drops a compressed
        # RAR5 member when a Huffman lookup peeks past its packed data, exit 0
        # (``scripts/investigations/find_unar_probe_member.py``); the bytes
        # then read in its place are later members' or stale window bytes,
        # which the digest catches and the size check often does not. The
        # exit status adds nothing. A wrong password gives no output at all,
        # reported as such when a password was needed.
        return self._reader._run_unar(
            None,
            policy.solid_pass_indexes,
            self._reader._archive_data_password(),
            has_digest=True,
            empty_means_wrong_password=(
                policy.solid_pass_needs_password() and policy.solid_pass_emits_data()
            ),
        )

    def _unknown_bytes(self, count: int) -> int | None:
        """The bytes of the run's first ``count`` members of unknown size."""
        reader, totals = self._reader, self._unknown_totals
        while len(totals) <= count:
            info = self._policy.solid_pass_unknown[len(totals) - 1]
            measured = reader._measured_size(reader._members[info.index])
            if measured is None:
                # Its own read failed: nothing after it can be placed.
                return None
            totals.append(totals[-1] + measured)
        return totals[count]

    @override
    def place(self, member: ArchiveMember, raw: RarMemberInfo) -> Place:
        reader, policy = self._reader, self._policy
        if raw.found is not None:
            # Not in ``unar``'s run over the original archive; a stored one is
            # read by archivey, the others are refused (``member_refusal``).
            return None
        block = reader._solid_after_undecodable.get(raw.index)
        if block is not None and block.same_stream:
            # Left out of the run (``member_refusal``) and served as ``open()``
            # serves it, as in the ``unrar`` pass. A member of a later stream
            # is in the run: ``unar`` reads it.
            return None
        reason = policy.solid_pass_refusal(raw)
        if reason is not None:
            return refusal(lambda: reader._unar_refused(member, reason))
        offset = policy.solid_pass_offset(raw)
        if offset is not None:
            # The run's bytes of each earlier member of unknown size come first.
            skipped = self._unknown_bytes(policy.solid_pass_unknown_before(raw))
            offset = None if skipped is None else offset + skipped
        if offset is None or not reader._read_checks_digest(member, raw):
            # No digest would catch misplaced bytes from the shared run (above),
            # or the run has no place for the member: one of unknown size, or
            # one after a member whose own read failed (``_measured_size``).
            return lambda: reader._watch_unverified(
                reader._unar_member_spawner(member, raw, policy)(), member
            )
        return offset
