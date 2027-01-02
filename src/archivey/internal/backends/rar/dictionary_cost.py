"""The dictionary memory ``unrar`` needs to decode a RAR member, from the headers.

The reader compares a read's cost with ``DecoderLimits.max_decoder_memory`` before it
starts a program. ``unar``'s rule is :func:`.unar.unar_dictionary_costs`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import NamedTuple

from archivey.internal.backends.rar.headers import RarArchive, RarMemberInfo
from archivey.internal.backends.rar.unar import uses_no_dictionary


class DictionaryCost(NamedTuple):
    """What one read costs in dictionary memory, and which header the cost came from.

    ``count`` is compared against ``DecoderLimits.max_decoder_memory``. ``declared``
    is the dictionary behind ``count``, and ``declarer`` the archive index of the
    member whose header declared it. ``declarer`` is -1, and ``declared`` 0, when no
    header is behind the count: a member that uses no dictionary outside a solid
    ``unrar`` walk, or one ahead of every member that does. A count of 0 does not
    imply -1 (an empty compressed member is its own declarer). Both are for the
    refusal message: under ``unrar`` the count can be smaller than ``declared``, and
    in a solid archive, a shared mask or a pass the declarer can be another member.
    Compare two costs with :func:`larger_cost`, not ``max``.
    """

    count: int
    declared: int
    declarer: int


NO_DICTIONARY = DictionaryCost(0, 0, -1)


def chain_dictionary_cost(members: list[RarMemberInfo], span: range) -> DictionaryCost:
    """:func:`unrar_dictionary_costs` for a synthetic archive holding ``span``.

    ``unrar`` decodes the chain from the stream start, so the window is the largest
    dictionary declared in it, capped at the bytes decoded to reach the target.
    """
    window = decoded = 0
    declarer = -1
    for index in span:
        info = members[index]
        if uses_no_dictionary(info):
            continue
        if info.dictionary_size > window or declarer < 0:
            window, declarer = info.dictionary_size, index
        decoded += info.file_size
    return DictionaryCost(min(window, decoded), window, declarer)


def larger_cost(a: DictionaryCost, b: DictionaryCost) -> DictionaryCost:
    """The larger count, with the declaration behind that count."""
    return b if b.count > a.count else a


def unrar_dictionary_costs(archive: RarArchive) -> list[DictionaryCost]:
    """The dictionary bytes RARLAB ``unrar`` can touch to decode each member, in order.

    Measured with ``unrar`` 7.00 (``dev-docs/formats/rar.md`` §7). ``unrar`` sizes a
    nonsolid member's window to the smaller of its declared dictionary and its
    unpacked size, and the pages fill only as output is written. A 64 KiB member
    that declares 4 GiB stays near 8 MiB resident. In a solid archive the window
    only grows: ``unrar`` keeps the largest dictionary declared by any member it
    has decoded. It decodes every earlier member, across solid streams too. A
    member that starts a new stream still paid about 300 MiB for the 1 GiB window
    and 300 MB of data ahead of it. So the count for a solid member is the smaller
    of the largest dictionary declared up to and including it and the unpacked
    bytes of those members.

    The unpacked size is a header value, as the dictionary is. When it is too
    small, the reader's own size check stops reading at that size, and ``unrar``
    then blocks on the full pipe. So the bytes written, and so the pages touched,
    stay near the declared size. A stored member, a directory and a redirect use
    no dictionary (:func:`uses_no_dictionary`) and add nothing to the window or
    to the decoded bytes. In a nonsolid archive they count 0. In a solid one they
    count the window built ahead of them, because ``unrar`` decodes every earlier
    member to reach them: measured, a stored 64 KiB member behind a 300 MB member
    declaring 1 GiB took 314 MiB resident. The walk keys on the archive's MAIN
    solid flag, as ``unrar`` does: with it set and the member's own solid flag
    clear, the read still took 314 MiB; with it clear and the member's flag set,
    ``unrar`` decoded nothing ahead (47 MiB, the parent's own). ``rar -s`` writes
    both flags on every member after the first. The reader slices a stored member
    itself whatever its solid flag, unless it is encrypted or its encryption is
    unsettled: such a member reaches ``unrar`` by name and is charged its entry
    here. Any other stored member reaches ``unrar`` only inside a solid pass.
    A RAR3 symlink does count: its target is compressed data. That is why this walk
    does not use ``is_payload_file()`` as :meth:`RarReader._solid_prefix` does.
    """
    costs: list[DictionaryCost] = []
    window = decoded = 0
    declarer = -1
    for index, info in enumerate(archive.members):
        if not archive.is_solid:
            costs.append(
                NO_DICTIONARY
                if uses_no_dictionary(info)
                else DictionaryCost(
                    min(info.dictionary_size, info.file_size),
                    info.dictionary_size,
                    index,
                )
            )
            continue
        if not uses_no_dictionary(info):
            if info.dictionary_size > window or declarer < 0:
                window, declarer = info.dictionary_size, index
            decoded += info.file_size
        costs.append(DictionaryCost(min(window, decoded), window, declarer))
    return costs


def stream_dictionary_costs(
    members: list[RarMemberInfo], span: range, starts: Collection[int]
) -> dict[int, DictionaryCost]:
    """The costs of the members ``span`` when each run of solid streams gets its own
    ``unrar``, by archive index: a member pays for its run alone.

    Within a run ``unrar`` keeps the largest window so far across streams, as it does
    over a whole solid archive, so the walk resets only at ``starts``, the archive
    indices where a run starts.
    """
    costs: dict[int, DictionaryCost] = {}
    window = decoded = 0
    declarer = -1
    for index in span:
        info = members[index]
        if index in starts:
            window = decoded = 0
            declarer = -1
        if not uses_no_dictionary(info):
            if info.dictionary_size > window or declarer < 0:
                window, declarer = info.dictionary_size, index
            decoded += info.file_size
        costs[index] = DictionaryCost(min(window, decoded), window, declarer)
    return costs


def pass_dictionary_costs(
    costs: Iterable[DictionaryCost],
) -> dict[int, DictionaryCost]:
    """Each member's own ``costs`` as one process that decodes the archive in order
    pays them, by archive index.

    A solid pass runs one process over every member, so a member's read also pays for
    the largest window an earlier member needed. ``unar`` starts a new dictionary for
    each solid stream, but the process's peak is still the largest one so far.
    """
    peak = NO_DICTIONARY
    running: dict[int, DictionaryCost] = {}
    for index, cost in enumerate(costs):
        running[index] = peak = larger_cost(peak, cost)
    return running
