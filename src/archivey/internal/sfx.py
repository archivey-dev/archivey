"""Self-extracting (SFX) stubs: the shared scan bound, the forward scan, and the cue;
and, for the same three readers, a signature cut off by the end of the file.

A self-extracting archive is an executable stub with a real archive appended, so the
archive magic sits at some offset ``N > 0`` rather than at byte zero. Four places have
to agree on how far forward to look for it:

* :func:`archivey.internal.detection.detect_format` — the SFX scan that turns an
  executable-shaped prefix into ``(format, payload_offset)``;
* ``rar.headers._find_sfx_header`` — the RAR parser's own scan, which is what makes
  forced ``format=RAR`` work on an SFX file;
* ``sevenzip.parser.find_signature_offset`` — the 7z equivalent;
* ``zip.local_walk.LocalHeaderWalk`` — the forward ZIP walk's scan for its first local
  header, for a ZIP read from a stream it cannot seek.

They share :data:`SFX_MAX` rather than each carrying a bound of its own: separate
limits drift, and a stub the RAR parser accepts but the detector does not would be a
file that opens under ``format=RAR`` and fails under auto-detect. Raising the bound is
one edit here for all four.

Two scan entry points, because the callers differ in what they may do to the source.
A parser owns its handle and reads forward (:func:`scan_for_magic`); the detector must
not consume anything, so it works from growing peeks (:func:`iter_magic_in_prefix`).
Both keep the window bounded and neither buffers the whole of it. Both can skip a
decoy: the iterating path yields every structural match so the detector's caller can
reject it, and :func:`scan_for_magic` takes an optional :class:`HitValidator` so the
parser path returns the earliest *valid* match, falling back to the earliest identified
candidate when none validate.

:func:`executable_cue` is a **cost gate, not a correctness gate**. Its purpose is to
avoid reading up to :data:`SFX_MAX` from every source a caller opens — not to keep
false matches out. Hit validators (ZIP local-header sanity, 7z StartHeaderCRC, RAR
main-header CRC) are what reject a decoy. Widening the cue is therefore a cost
decision: ``MZ``, ELF, a ``#!`` shebang, or a Mach-O header that parses. The gate is
deliberately two-tiered — see :class:`ExecutableCue`.

:func:`is_cut_signature` and :func:`cut_signature_error` are the other side of the
same start-of-file decision: a source that ends before its signature is complete was
cut short, not a stub to scan past, and raises ``TruncatedError``.
"""

from __future__ import annotations

import struct
from collections.abc import (
    Callable,
    Container,
    Iterable,
    Iterator,
    Sequence,
    Set as AbstractSet,
)
from enum import Enum
from typing import TYPE_CHECKING, BinaryIO, Generic, NamedTuple, Protocol, TypeVar

from archivey.exceptions import CorruptionError, TruncatedError
from archivey.internal.streams.streamtools import source_byte_size

if TYPE_CHECKING:
    from archivey.formats import ReaderSource

_T = TypeVar("_T")

# How far past the start of a source the archive magic may sit before we stop looking.
# 2 MiB comfortably covers real stubs (a `rar a -sfx` ELF stub is ~250 KB, and Windows
# installer stubs are of the same order) while keeping a miss cheap and bounded.
SFX_MAX = 2 * 1024 * 1024

# Rejected-candidate cap per format, shared by both SFX scans: :func:`scan_for_magic`
# when a validator is passed, and the detector's scan over :func:`iter_magic_in_prefix`.
# A 2 MiB window of planted 6-byte decoys is otherwise an unbounded validation loop,
# and each RAR decoy can make its validator read and CRC up to 64 KiB. This is
# structural, not a ``ListingLimits`` / ``DetectionBudget`` knob: a real SFX stub does
# not carry hundreds of format magics, and the native parsers that call this have no
# detection budget. Each parser scans for one format, so the detector counts each
# format's rejections apart (:class:`HitSelector`) and caps only the formats whose
# parser scans (those that set ``ReadBackend.SFX_PARSER_SCANS``). Decoys of one format
# do not spend another's allowance, and a ZIP is never capped: its seekable reader
# finds the end of central directory from the tail and runs no scan, and the forward
# walk's scan (``zip.local_walk``) is bounded by the window alone, its validator
# reading only the header and computing no CRC. So a file of decoys means the same
# thing to detection as to a forced ``format=``. 256 is
# a starting value; raise it here if a real archive needs more.
MAX_VALIDATED_CANDIDATES = 256

# How far past its candidate origin a hit validator may read. The scan window bounds
# where a magic may *start*; a candidate that starts inside it is judged on its whole
# header, even when that header crosses the window end. It must cover every
# validator's largest peek: a ZIP local header with maximal name and extra on a source
# of unknown length (30 + 2 * 65 535 bytes), and a RAR main header at its 64 KiB cap;
# 7z reads 32 bytes. The detector extends each validator's view past ``scan_limit`` by
# this much or by ``max_scan_bytes``, whichever is smaller
# (``detection.validator_allowance``), so the budget field still bounds the tier's
# reads. Under the presets that is this constant.
VALIDATOR_PEEK_MAX = 132 * 1024

# Read granularity for the forward scan. Large enough that a full 2 MiB window is 32
# reads, small enough that a match near the front stops early.
_SCAN_CHUNK = 65536

# Peek sizes the non-consuming scan steps through. With a monotone prefix workspace each
# step reads only the delta, so a full miss costs **1×** the window in unique I/O.
# Geometric growth is about stopping early on a hit. A stub whose magic is at 250 KB —
# the size `rar a -sfx` produces — is found on the third peek.
_PEEK_STEPS = (1 << 16, 1 << 18, 1 << 20)

_MZ = b"MZ"
_ELF = b"\x7fELF"
_PE = b"PE\x00\x00"
# Offset of the PE header pointer (``e_lfanew``) in the DOS header, and the smallest
# value it can legally hold — the PE header cannot overlap the DOS header itself.
_E_LFANEW_OFFSET = 0x3C
_DOS_HEADER_SIZE = 0x40


def candidate_origin_for_hit(hit_offset: int, needle_offset: int) -> int | None:
    """Convert a needle hit at ``hit_offset`` to a candidate origin.

    Returns ``None`` when the computed origin would be negative (not a candidate).
    Kept beside :class:`ScanNeedle` / :class:`MagicHit` so backend parsers that import
    this module do not transitively pull in the detection workspace.
    """
    origin = hit_offset - needle_offset
    return origin if origin >= 0 else None


class HitOutcome(Enum):
    """Result of a format-owned scan-hit validator.

    ``NOT_THIS_FORMAT`` — identity never held (decoy magic, unparseable header).
    ``VALID`` — identity and cheap structure both hold.
    ``VALID_SHORT`` — identity and structure hold, but the archive declares an end
    before the source ends, which a decoy can do and a payload appended last does
    not. A scan keeps the first one as a fallback and looks on for a ``VALID`` hit;
    only a validator that knows where its format ends (7z, LHA) returns it, and only when
    ``remaining`` is known. Trailing bytes are legitimate (SFX configuration, a
    signature), so it is never a reject.
    ``DAMAGED`` — identity holds, structure does not (a 7z whose ``StartHeaderCRC``
    fails, or whose declared end overruns the source). A validated
    :func:`scan_for_magic` skips both non-``VALID`` grades while looking for a
    later ``VALID`` hit, then falls back to the first of them if none validate
    (so a damaged payload still reaches the parser). :func:`iter_magic_in_prefix`
    yields every structural match and lets the caller grade it. A later policy
    may treat ``DAMAGED`` as a still-identified candidate without changing this
    enum.
    """

    NOT_THIS_FORMAT = "not_this_format"
    VALID = "valid"
    VALID_SHORT = "valid_short"
    DAMAGED = "damaged"


class HitValidator(Protocol):
    """Format-owned SFX scan check: candidate-relative view plus known remaining.

    ``remaining`` is provable bytes from the *candidate origin* to source EOF
    (``workspace.remaining_known() - candidate_origin``), or ``None`` when the
    source length is unknown. It is a length, not a peek budget — do not confuse
    it with ``scan_limit``. The scan always passes it; ``None`` is a value, not
    an omitted argument.

    ``peek_more(n)`` returns fewer than ``n`` bytes when the source ends, or
    when the detector's budget clamps the view. :func:`scan_for_magic` reads the
    source forward until it holds ``n`` bytes past the candidate; the detector's
    SFX scan hands out a
    :meth:`~archivey.internal.detection_workspace.PrefixWorkspace.candidate_view`
    that reaches ``validator_allowance(budget)`` past ``scan_limit``:
    :data:`VALIDATOR_PEEK_MAX` under the presets, so a candidate near the end of
    the window is judged on the same bytes as one inside it. Under a smaller
    ``max_scan_bytes`` the view can clamp first; the workspace notes the clamp
    and the scan records ``sfx_scan`` as cut short. Either way a short peek means
    the header was not checked, so the candidate is not this format. A validator
    must not read more than :data:`VALIDATOR_PEEK_MAX`.
    """

    def __call__(
        self,
        peek_more: Callable[[int], bytes],
        remaining: int | None,
    ) -> HitOutcome: ...


class ExecutableCue(Enum):
    """How strongly a source's leading bytes say "this is a prefix worth scanning".

    The cue is a **cost gate**: it decides whether to spend the ``SFX_MAX`` window,
    not whether a hit is trustworthy. Hit validators decide that.

    ``STRONG`` means structurally confirmed — a DOS header whose ``e_lfanew`` actually
    points at a ``PE\\0\\0`` signature, an ELF identification block whose class, data
    encoding and version fields are all valid, or a Mach-O header whose ``cputype`` /
    ``filetype`` (thin) or fat arch table parse. Arbitrary data reaches this by accident
    with vanishing probability. A strong cue with no archive needle suppresses content
    probes.

    ``WEAK`` is the two- or four-byte prefix alone (``MZ``, ``\\x7fELF``, or ``#!``).
    It is enough to justify *looking* for an appended archive, but not enough to
    overrule a content probe: ``MZ`` is two bytes, and a genuine Brotli stream that
    happens to start with them must still be detectable (``format-detection``:
    "Executable-looking prefixes must not silently become a wrong stream format" is
    outcome-shaped, not "disable Brotli on ``MZ``").

    Mach-O is the exception: its magic raises **no** cue until the header parses,
    because ``ca fe ba be`` is also the Java class-file magic and a weak cue would
    still put every ``.class`` file through the scan.
    """

    NONE = "none"
    WEAK = "weak"
    STRONG = "strong"


class ScanNeedle(NamedTuple):
    """A magic needle plus the offset at which it sits *within its candidate*.

    TAR's ``ustar`` sits at candidate offset 257, so a hit at absolute ``H`` denotes a
    candidate origin of ``H - 257``. A gzip or ZIP local-header needle begins at
    candidate offset zero.
    """

    magic: bytes
    offset: int = 0


class MagicHit(NamedTuple):
    """A scan hit expressed as a candidate origin, not a raw needle position."""

    candidate_origin: int
    needle: bytes
    needle_offset: int


class ScanMiss(Enum):
    """Why :func:`scan_for_magic` returned no :class:`MagicHit`.

    ``NO_MATCH`` — no needle in the window.
    ``CAPPED`` — :data:`MAX_VALIDATED_CANDIDATES` rejections of one format, none
    ``VALID`` or ``VALID_SHORT``. ``CAPPED`` discards the damaged fallback on purpose: 256
    rejections is evidence that none of them is the payload, so the scan returns no
    origin rather than the first decoy. A ``VALID_SHORT`` hit is not a rejection
    (its header checked out), so the cap returns it rather than a miss. An uncapped
    window of rejected candidates is not a miss: those become the fallback origin
    (earliest identified), so the parser can name the damage.
    """

    NO_MATCH = "no_match"
    CAPPED = "capped"


class MagicScan(NamedTuple):
    """Outcome of :func:`scan_for_magic`.

    ``hit`` is, in order of preference: the earliest ``VALID`` candidate; the
    earliest ``VALID_SHORT`` one; the earliest identified but rejected one. ``None``
    only when there was nothing to fall back to: no needle, or the
    rejected-candidate cap fired with no ``VALID_SHORT`` hit in hand.

    ``miss`` is set iff ``hit`` is ``None``.
    """

    hit: MagicHit | None
    miss: ScanMiss | None
    rejected_count: int


def is_cut_signature(head: bytes, magics: Iterable[bytes]) -> bool:
    """Whether ``head``, every byte a source holds from where its signature starts,
    is a signature the end of the source cut off: shorter than one of ``magics`` while
    matching its start. An empty ``head`` counts, as a download that stopped before its
    first byte, the way TAR and the compressors read an empty file.

    A reader raises ``TruncatedError`` for such a source rather than "Not a …
    archive": the bytes that are there are the format's, and the file ends. Only a
    signature at the start counts; a stub followed by a cut signature is not looked
    for, as a stub can hold any bytes."""
    return any(len(head) < len(magic) and magic.startswith(head) for magic in magics)


def cut_signature_error(format_name: str, held: int) -> TruncatedError:
    """The error for a source that holds only ``held`` bytes of its signature
    (:func:`is_cut_signature`), none for an empty file."""
    if held == 0:
        return TruncatedError(f"{format_name} archive is truncated: the file is empty")
    noun = "byte" if held == 1 else "bytes"
    return TruncatedError(
        f"{format_name} archive is truncated: it holds {held} {noun}, the start of "
        "its signature"
    )


def describe_scan_miss(scan: MagicScan, *, limit: int) -> str:
    """One clause for why a validated scan returned no hit.

    Callers prefix this with their format name. ``limit`` is the scan bound they
    passed, so the message names the window the caller actually used.
    """
    if scan.miss is ScanMiss.CAPPED:
        return (
            f"stopped after {MAX_VALIDATED_CANDIDATES} rejected candidates "
            f"within the {limit}-byte self-extracting scan window"
        )
    return f"no signature within the {limit}-byte self-extracting scan window"


class HitSelector(Generic[_T]):
    """The SFX hit-selection rule both scans share, fed one graded hit at a time.

    The earliest ``VALID`` hit wins. Failing that, the first ``VALID_SHORT`` hit;
    failing that, with ``keep_damaged``, the first other hit, so a damaged payload
    still reaches the parser. A later ``VALID`` hit displaces the short one only
    when its ``key`` (the format) matches: the preference for a hit that ends at the
    end of the source is a tie-break among candidates of one format, and never
    reorders formats. Every other hit, a second short one included, is a rejection.

    Rejections are counted per ``key``, so each format gets ``cap`` of them, as each
    parser's own one-format scan does. ``cap_keys`` names the keys the cap applies
    to; ``None`` applies it to every key. Once a key reaches ``cap`` it is capped: the
    caller stops validating that key's candidates (:meth:`is_capped`), and
    :meth:`offer` ignores them. :meth:`result` then gives a ``VALID`` or short hit
    if one is held (a ``VALID_SHORT`` hit is structurally valid, not a rejection, so
    the cap does not discard it), and otherwise :attr:`ScanMiss.CAPPED`. Either way
    :attr:`capped` stays true, because the candidates the cap skipped were never
    judged.
    """

    def __init__(
        self,
        *,
        keep_damaged: bool,
        cap: int | None,
        cap_keys: Container[object] | None = None,
    ) -> None:
        self._keep_damaged = keep_damaged
        self._cap = cap
        self._cap_keys = cap_keys
        self._chosen: _T | None = None
        self._short: tuple[object, _T] | None = None
        self._fallback: _T | None = None
        self._rejected_by_key: dict[object, int] = {}
        self._capped_keys: set[object] = set()
        self.rejected = 0

    @property
    def capped(self) -> bool:
        """Whether any key reached the cap, so some candidates were never judged."""
        return bool(self._capped_keys)

    def is_capped(self, key: object) -> bool:
        """Whether ``key`` reached the cap; its later candidates are not judged."""
        return key in self._capped_keys

    def offer(self, key: object, hit: _T, outcome: HitOutcome) -> bool:
        """Grade ``hit``; ``True`` means a ``VALID`` hit decided the scan.

        A hit for a capped key is ignored. A caller that must stop once a key is
        capped checks :meth:`is_capped` itself.
        """
        if key in self._capped_keys:
            return False
        if outcome is HitOutcome.VALID:
            short = self._short
            self._chosen = short[1] if short is not None and short[0] != key else hit
            return True
        if outcome is HitOutcome.VALID_SHORT and self._short is None:
            self._short = (key, hit)
            return False
        if self._keep_damaged and self._fallback is None:
            self._fallback = hit
        self.rejected += 1
        count = self._rejected_by_key.get(key, 0) + 1
        self._rejected_by_key[key] = count
        if (
            self._cap is not None
            and count >= self._cap
            and (self._cap_keys is None or key in self._cap_keys)
        ):
            self._capped_keys.add(key)
        return False

    def result(self) -> tuple[_T | None, ScanMiss | None]:
        """The selected hit, or ``None`` and why there is none."""
        if self._chosen is not None:
            return self._chosen, None
        if self._short is not None:
            return self._short[1], None
        if self._capped_keys:
            return None, ScanMiss.CAPPED
        if self._fallback is not None:
            return self._fallback, None
        return None, ScanMiss.NO_MATCH


def executable_cue(prefix: bytes) -> ExecutableCue:
    """Classify ``prefix`` as :class:`ExecutableCue`.

    Reads only ``prefix`` — the bytes detection already peeked — so a source whose
    leading bytes are not prefix-shaped costs a handful of byte comparisons, and
    nothing here ever reaches back to the source for more.

    That bounds how strong ``STRONG`` can get: a DOS header whose ``e_lfanew`` points
    past the end of ``prefix`` grades ``WEAK``, because the ``PE\\0\\0`` it promises is not
    in hand to confirm. Exceeding what this prefix can confirm is "cannot confirm
    cheaply", never "not an executable". Real PE files put the header within a few
    hundred bytes, so this costs nothing in practice; when it does bite, the result is
    the ordinary weak-cue path (scan, then probes on a miss), never a wrong answer.
    """
    if prefix.startswith(_MZ):
        return ExecutableCue.STRONG if _is_pe(prefix) else ExecutableCue.WEAK
    if prefix.startswith(_ELF):
        return ExecutableCue.STRONG if _is_elf(prefix) else ExecutableCue.WEAK
    if prefix.startswith(b"#!"):
        return ExecutableCue.WEAK
    if _is_macho(prefix):
        return ExecutableCue.STRONG
    return ExecutableCue.NONE


def _is_pe(prefix: bytes) -> bool:
    """Whether a ``MZ`` prefix carries a DOS header pointing at a real PE signature.

    No upper bound on ``e_lfanew`` turns a large pointer into "not an executable":
    if the PE signature is not in this prefix, the cue stays ``WEAK``. Alignment is
    not required — a valid image may be unaligned.
    """
    if len(prefix) < _E_LFANEW_OFFSET + 4:
        return False
    (e_lfanew,) = struct.unpack_from("<I", prefix, _E_LFANEW_OFFSET)
    if not _DOS_HEADER_SIZE <= e_lfanew <= len(prefix) - len(_PE):
        return False
    return prefix[e_lfanew : e_lfanew + len(_PE)] == _PE


#: How many leading bytes an executable's layout is read from. Every backend reads
#: this span, and detection reads its prefix, which is the same span when
#: ``max_prefix_bytes`` is at least this long, as in every preset: forced ``format=``
#: and auto-detect then derive the same layout. A custom budget shorter than the
#: headers leaves detection with no layout, and it answers as for an unparsed stub. A
#: PE's or an ELF's headers end well inside the span; a Mach-O's load commands can run
#: past it, and then it has no layout. Detection reads nothing extra for it.
LAYOUT_PREFIX = 4096

# Offsets in the COFF file header (after ``PE\0\0``) and the optional header.
_COFF_HEADER_SIZE = 20
_PE32_MAGIC = 0x10B
_PE32_PLUS_MAGIC = 0x20B
# Optional header: SizeOfHeaders, then (NumberOfRvaAndSizes, first data directory)
# per magic.
_SIZE_OF_HEADERS = 60
_DATA_DIRECTORIES = {_PE32_MAGIC: (92, 96), _PE32_PLUS_MAGIC: (108, 112)}
SECURITY_DIRECTORY = 4
_SECTION_HEADER_SIZE = 40
# The PE format defines 16 data directories; a larger declared count adds none.
_MAX_DATA_DIRECTORIES = 16


class ExecutableLayout(NamedTuple):
    """What an executable's own headers say about the bytes appended to it.

    ``overlay_start`` is where the program's own image ends in the file (for a PE,
    the end of the furthest section's raw data, or of the headers when no section
    has raw data; for ELF and Mach-O, see :func:`executable_layout`). Anything after
    it is the *overlay*: a self-extractor's payload, an installer's data, a
    signature. ``payload_end`` is where the archive's region ends when a certificate
    table follows it: the start of a PE's Authenticode table that starts at or past
    ``overlay_start`` and runs exactly to the end of the source. ``None`` when there
    is none, the total size is not known, or the program is not a PE.
    """

    overlay_start: int
    payload_end: int | None


class PeSection(NamedTuple):
    """One entry of a PE's section table: where the section sits in memory (a size
    and an RVA) and where its bytes sit in the file (a size and an offset)."""

    virtual_size: int
    virtual_address: int
    raw_size: int
    raw_pointer: int

    def file_offset(self, rva: int, length: int) -> int | None:
        """The file offset of ``[rva, rva + length)`` when the span lies inside this
        section's bytes in the file, else ``None``."""
        start = rva - self.virtual_address
        if start < 0 or start + length > self.raw_size:
            return None
        return self.raw_pointer + start


class PeHeaders(NamedTuple):
    """The parts of a PE's headers the self-extractor code reads.

    ``data_directories`` holds the ``(address, size)`` pairs the optional header has
    room for and declares, in order: an RVA for every entry but the certificate
    table (index 4), which holds a file offset.
    """

    headers_size: int
    sections: tuple[PeSection, ...]
    data_directories: tuple[tuple[int, int], ...]

    def file_offset(self, rva: int, length: int) -> int | None:
        """The file offset of the RVA span ``[rva, rva + length)``, when one section's
        bytes in the file hold all of it."""
        for section in self.sections:
            offset = section.file_offset(rva, length)
            if offset is not None:
                return offset
        return None


def pe_headers(prefix: bytes) -> PeHeaders | None:
    """The :class:`PeHeaders` of a PE whose headers sit in ``prefix``, or ``None``.

    Reads only ``prefix[:LAYOUT_PREFIX]``. ``None`` when ``prefix`` is not a PE, or
    the optional header or the section table does not fit.
    """
    head = bytes(prefix[:LAYOUT_PREFIX])
    if not head.startswith(_MZ) or not _is_pe(head):
        return None
    (e_lfanew,) = struct.unpack_from("<I", head, _E_LFANEW_OFFSET)
    optional = e_lfanew + len(_PE) + _COFF_HEADER_SIZE
    if optional + 2 > len(head):
        return None
    (section_count,) = struct.unpack_from("<H", head, e_lfanew + len(_PE) + 2)
    (optional_size,) = struct.unpack_from("<H", head, e_lfanew + len(_PE) + 16)
    (magic,) = struct.unpack_from("<H", head, optional)
    directories = _DATA_DIRECTORIES.get(magic)
    if directories is None:
        return None
    count_at, first_at = directories
    if _SIZE_OF_HEADERS + 4 > optional_size or count_at + 4 > optional_size:
        return None
    sections_at = optional + optional_size
    if sections_at + section_count * _SECTION_HEADER_SIZE > len(head):
        return None
    (headers_size,) = struct.unpack_from("<I", head, optional + _SIZE_OF_HEADERS)
    sections = tuple(
        PeSection(
            *struct.unpack_from(
                "<IIII", head, sections_at + index * _SECTION_HEADER_SIZE + 8
            )
        )
        for index in range(section_count)
    )
    # From byte 8 of each entry: VirtualSize, VirtualAddress, SizeOfRawData,
    # PointerToRawData, the order of PeSection's fields.
    (directory_count,) = struct.unpack_from("<I", head, optional + count_at)
    room = max(0, (optional_size - first_at) // 8)
    data_directories = tuple(
        struct.unpack_from("<II", head, optional + first_at + index * 8)
        for index in range(min(directory_count, room, _MAX_DATA_DIRECTORIES))
    )
    return PeHeaders(headers_size, sections, data_directories)


def pe_layout(prefix: bytes, total_size: int | None) -> ExecutableLayout | None:
    """The :class:`ExecutableLayout` of a PE whose headers sit in ``prefix``, or ``None``.

    Reads only ``prefix[:LAYOUT_PREFIX]``, so every caller holding at least that
    many leading bytes gets the same answer. ``None`` when ``prefix`` is not a PE, a
    header or the section table does not fit, a field is out of range, or a section
    ends past ``total_size``: a layout that does not parse means "scan as before",
    never an error. The certificate entry (data directory 4) holds a file offset,
    not an RVA; it counts only when it starts at or past the overlay start and ends
    at ``total_size``. So the end is never before the overlay start, as the same
    headers declare it; nothing checks that a table starts there, so headers that
    name one inside the archive cut it, and the archive then fails to open.
    """
    headers = pe_headers(prefix)
    if headers is None:
        return None
    overlay_start = headers.headers_size
    for section in headers.sections:
        if section.raw_size:
            overlay_start = max(overlay_start, section.raw_pointer + section.raw_size)
    if total_size is None:
        return ExecutableLayout(overlay_start, None)
    if overlay_start > total_size:
        return None
    if len(headers.data_directories) <= SECURITY_DIRECTORY:
        return ExecutableLayout(overlay_start, None)
    cert_start, cert_size = headers.data_directories[SECURITY_DIRECTORY]
    if (
        cert_size
        and overlay_start <= cert_start
        and cert_start + cert_size == total_size
    ):
        return ExecutableLayout(overlay_start, cert_start)
    return ExecutableLayout(overlay_start, None)


def pe_payload_end(prefix: bytes, total_size: int | None) -> int | None:
    """Where a signed PE's certificate table starts (:attr:`ExecutableLayout.payload_end`),
    or ``None``: the common case, meaning the region runs to the end of the source."""
    layout = pe_layout(prefix, total_size)
    return None if layout is None else layout.payload_end


def read_payload_end(handle: BinaryIO, total_size: int | None) -> int | None:
    """:func:`pe_payload_end` from the first :data:`LAYOUT_PREFIX` bytes of the
    seekable ``handle``, whose byte 0 is where the archive's source starts; its
    position is restored.

    For a forced ``format=``, where detection did not read the headers, so that the
    open sees the end detection would report (``open_archive``). One read, skipped
    when the size says no certificate could fit.
    """
    if total_size is None or total_size < _DOS_HEADER_SIZE:
        return None
    position = handle.tell()
    try:
        handle.seek(0)
        head = handle.read(min(LAYOUT_PREFIX, total_size))
    finally:
        handle.seek(position)
    return pe_payload_end(head, total_size)


def overlay_start_of(source: BinaryIO) -> int | None:
    """The overlay start (:func:`executable_layout`) of the seekable ``source`` from
    its current position, or ``None``; the position is restored.

    For the RAR, 7z, LHA, ARJ and CAB parsers' scans, which judge the candidate there
    first, as detection does (``format-detection``, *Overlay start first*). One read of
    the bytes the scan reads anyway.
    """
    position = source.tell()
    try:
        head = source.read(LAYOUT_PREFIX)
    finally:
        source.seek(position)
    total = source_byte_size(source)
    remaining = None if total is None else total - position
    layout = executable_layout(head, remaining)
    return None if layout is None else layout.overlay_start


def executable_layout(prefix: bytes, total_size: int | None) -> ExecutableLayout | None:
    """The :class:`ExecutableLayout` of a PE, ELF or Mach-O program whose headers
    sit in ``prefix[:LAYOUT_PREFIX]``, or ``None``.

    A PE is read by :func:`pe_layout`. For the others the overlay start is where the
    headers the prefix holds say the image ends, and ``payload_end`` is always
    ``None``: neither format appends a signature after the image (a Mach-O code
    signature sits inside ``__LINKEDIT``).

    - ELF: the furthest end of the ELF header, the program header table, each
      segment's file bytes, and the section header table. When that table sits in
      the prefix (the Go linker's layout), each section's file bytes too, since
      non-alloc sections lie past the last segment. GNU ld writes the table last,
      past the prefix, and then it is not read. The program headers must fit in
      the prefix.
    - Thin Mach-O: the furthest end of the load commands and of each segment's file
      bytes (``LC_SEGMENT`` / ``LC_SEGMENT_64``). The load commands must fit in the
      prefix.
    - Fat Mach-O: the furthest end of an architecture's slice.

    ``None`` when the headers do not parse or do not fit, or the image ends past
    ``total_size``: a layout that does not parse means "scan as before".
    """
    head = bytes(prefix[:LAYOUT_PREFIX])
    if head.startswith(_MZ):
        return pe_layout(head, total_size)
    if head.startswith(_ELF):
        end = _elf_image_end(head)
    elif bytes(head[:4]) in _MACHO_THIN:
        endian, is_64 = _MACHO_THIN[bytes(head[:4])]
        end = (
            _thin_macho_image_end(head, endian, is_64)
            if _thin_macho_parses(head, endian, is_64)
            else None
        )
    elif bytes(head[:4]) in _MACHO_FAT:
        endian, is_64 = _MACHO_FAT[bytes(head[:4])]
        end = (
            _fat_macho_image_end(head, endian, is_64)
            if _fat_macho_parses(head, endian, is_64)
            else None
        )
    else:
        return None
    if end is None or (total_size is not None and end > total_size):
        return None
    return ExecutableLayout(end, None)


# ELF header fields after ``e_ident`` (16 bytes): (phoff, shoff, then ehsize,
# phentsize, phnum, shentsize, shnum) per class, and each program header's
# (p_offset, p_filesz) and the size those need.
_ELF_HEADER = {1: ("II", 28, 40), 2: ("QQ", 32, 52)}
_ELF_PHDR = {1: ("I", 4, "I", 16, 32), 2: ("Q", 8, "Q", 32, 56)}
_PN_XNUM = 0xFFFF
# Each section header's sh_type offset, then (sh_offset, sh_size) format and offset,
# and the size those need, per class.
_ELF_SHDR = {1: (4, "I", 16, 24), 2: (4, "Q", 24, 40)}
_SHT_NOBITS = 8


def _elf_image_end(head: bytes) -> int | None:
    """Where an ELF's image ends by the headers in ``head``, or ``None``."""
    if not _is_elf(head):
        return None
    elf_class = head[4]
    endian = "<" if head[5] == 1 else ">"
    offsets_fmt, offsets_at, sizes_at = _ELF_HEADER[elf_class]
    if sizes_at + 12 > len(head):
        return None
    phoff, shoff = struct.unpack_from(endian + offsets_fmt, head, offsets_at)
    ehsize, phentsize, phnum, shentsize, shnum = struct.unpack_from(
        endian + "5H", head, sizes_at
    )
    if phnum == _PN_XNUM or (shoff and not shnum):
        # Extended numbering: the real count sits in section 0, past the prefix.
        return None
    end = ehsize
    if phnum:
        off_fmt, off_at, size_fmt, size_at, entry_min = _ELF_PHDR[elf_class]
        if phentsize < entry_min or phoff + phnum * phentsize > len(head):
            return None
        end = max(end, phoff + phnum * phentsize)
        for index in range(phnum):
            entry = phoff + index * phentsize
            (offset,) = struct.unpack_from(endian + off_fmt, head, entry + off_at)
            (filesz,) = struct.unpack_from(endian + size_fmt, head, entry + size_at)
            if filesz:
                end = max(end, offset + filesz)
    if shoff:
        table_end = shoff + shnum * shentsize
        end = max(end, table_end)
        if table_end <= len(head):
            # The table sits in the prefix (the Go linker writes it right after the
            # program headers, and its non-alloc sections after the last segment):
            # take each section's file bytes too.
            type_at, off_fmt, off_at, entry_min = _ELF_SHDR[elf_class]
            if shentsize < entry_min:
                return None
            for index in range(shnum):
                entry = shoff + index * shentsize
                (sh_type,) = struct.unpack_from(endian + "I", head, entry + type_at)
                offset, size = struct.unpack_from(
                    endian + off_fmt * 2, head, entry + off_at
                )
                if sh_type != _SHT_NOBITS and size:
                    end = max(end, offset + size)
    return end


_LC_SEGMENT = 0x1
_LC_SEGMENT_64 = 0x19


def _thin_macho_image_end(head: bytes, endian: str, is_64: bool) -> int | None:
    """Where a thin Mach-O's image ends by the load commands in ``head``."""
    header_size = 32 if is_64 else 28
    ncmds, sizeofcmds = struct.unpack_from(endian + "II", head, 16)
    commands_end = header_size + sizeofcmds
    if commands_end > len(head):
        return None
    end = commands_end
    at = header_size
    for _ in range(ncmds):
        if at + 8 > commands_end:
            return None
        cmd, cmdsize = struct.unpack_from(endian + "II", head, at)
        if cmdsize < 8 or at + cmdsize > commands_end:
            return None
        if cmd == _LC_SEGMENT and cmdsize >= 56:
            fileoff, filesize = struct.unpack_from(endian + "II", head, at + 32)
        elif cmd == _LC_SEGMENT_64 and cmdsize >= 72:
            fileoff, filesize = struct.unpack_from(endian + "QQ", head, at + 40)
        else:
            fileoff = filesize = 0
        if filesize:
            end = max(end, fileoff + filesize)
        at += cmdsize
    return end


def _fat_macho_image_end(head: bytes, endian: str, is_64: bool) -> int:
    """Where a fat Mach-O's last slice ends; ``_fat_macho_parses`` checked the
    table."""
    (nfat_arch,) = struct.unpack_from(endian + "I", head, 4)
    arch_size = 32 if is_64 else 20
    arch_fmt = endian + ("iiQQII" if is_64 else "iiIII")
    end = 8 + nfat_arch * arch_size
    for index in range(nfat_arch):
        fields = struct.unpack_from(arch_fmt, head, 8 + index * arch_size)
        end = max(end, fields[2] + fields[3])
    return end


def _is_elf(prefix: bytes) -> bool:
    """Whether an ``\\x7fELF`` prefix carries a valid identification block.

    ``EI_CLASS`` (32/64-bit), ``EI_DATA`` (endianness) and ``EI_VERSION`` are the three
    ident fields with a closed set of legal values.
    """
    if len(prefix) < 7:
        return False
    return prefix[4] in (1, 2) and prefix[5] in (1, 2) and prefix[6] == 1


# Mach-O magics as they appear on disk. Thin ones are unique; fat ``ca fe ba be`` is
# also the Java class-file magic, which is why Mach-O raises no cue until the header
# parses — a weak match would still enroll every ``.class`` file in the scan.
_MACHO_THIN = {
    b"\xce\xfa\xed\xfe": ("<", False),  # 32-bit LE
    b"\xfe\xed\xfa\xce": (">", False),  # 32-bit BE
    b"\xcf\xfa\xed\xfe": ("<", True),  # 64-bit LE
    b"\xfe\xed\xfa\xcf": (">", True),  # 64-bit BE
}
_MACHO_FAT = {
    b"\xca\xfe\xba\xbe": (">", False),  # fat 32-bit offsets, BE
    b"\xbe\xba\xfe\xca": ("<", False),  # fat 32-bit offsets, LE
    b"\xca\xfe\xba\xbf": (">", True),  # fat 64-bit offsets, BE
    b"\xbf\xba\xfe\xca": ("<", True),  # fat 64-bit offsets, LE
}
# mach/machine.h CPU_TYPE_* values, unpacked in the file's endianness.
_MACHO_CPU_TYPES = frozenset(
    {
        1,  # VAX
        6,  # MC680x0
        7,  # X86 / I386
        0x01000007,  # X86_64
        8,  # MIPS
        10,  # MC98000
        11,  # HPPA
        12,  # ARM
        0x0100000C,  # ARM64
        0x0200000C,  # ARM64_32
        13,  # MC88000
        14,  # SPARC
        15,  # I860
        18,  # POWERPC
        0x01000012,  # POWERPC64
    }
)
# loader.h MH_* filetypes; 1–16 leaves a little room past MH_FILESET without
# accepting a zeroed or class-file field.
_MACHO_FILETYPES = range(1, 17)
_MACHO_FAT_ARCH_MAX = 16


def _is_macho(prefix: bytes) -> bool:
    """Whether ``prefix`` is a Mach-O header that parses (thin or fat).

    Magic alone is not enough — ``ca fe ba be`` is the Java class-file magic too.
    """
    if len(prefix) < 4:
        return False
    key = bytes(prefix[:4])
    thin = _MACHO_THIN.get(key)
    if thin is not None:
        return _thin_macho_parses(prefix, thin[0], thin[1])
    fat = _MACHO_FAT.get(key)
    if fat is not None:
        return _fat_macho_parses(prefix, fat[0], fat[1])
    return False


def _thin_macho_parses(prefix: bytes, endian: str, is_64: bool) -> bool:
    size = 32 if is_64 else 28
    if len(prefix) < size:
        return False
    cputype, _cpusubtype, filetype = struct.unpack_from(endian + "iiI", prefix, 4)
    return cputype in _MACHO_CPU_TYPES and filetype in _MACHO_FILETYPES


def _fat_macho_parses(prefix: bytes, endian: str, is_64: bool) -> bool:
    if len(prefix) < 8:
        return False
    (nfat_arch,) = struct.unpack_from(endian + "I", prefix, 4)
    if not 1 <= nfat_arch <= _MACHO_FAT_ARCH_MAX:
        return False
    arch_size = 32 if is_64 else 20
    table_end = 8 + nfat_arch * arch_size
    if len(prefix) < table_end:
        return False
    # fat_arch: cputype, cpusubtype, offset, size, align. fat_arch_64 widens offset
    # and size to 64 bits and appends a reserved word; the field order is the same.
    arch_fmt = endian + ("iiQQII" if is_64 else "iiIII")
    for i in range(nfat_arch):
        fields = struct.unpack_from(arch_fmt, prefix, 8 + i * arch_size)
        cputype, _cpusubtype, offset, size, align = fields[:5]
        if (
            cputype not in _MACHO_CPU_TYPES
            or size == 0
            or offset < table_end
            or align >= 32
        ):
            return False
    return True


def _normalize_needles(
    needles: Sequence[bytes | ScanNeedle],
) -> tuple[ScanNeedle, ...]:
    out: list[ScanNeedle] = []
    for n in needles:
        if isinstance(n, ScanNeedle):
            out.append(n)
        else:
            out.append(ScanNeedle(n, 0))
    return tuple(out)


class _EarliestFinder:
    """Earliest needle occurrence at or after a rising ``start``, in linear time.

    Each needle's next match is remembered, so a later :meth:`find` searches only
    past it instead of re-running ``bytes.find`` from ``start`` for every needle.
    Re-searching from each candidate would make a scan packed with one needle's
    decoys quadratic whenever another needle is absent (each miss re-reads to the
    end): about 75 s for 1 MiB of back-to-back RAR5 ids. Ties go to the needle
    listed first.

    ``data`` may grow between calls (the validated scan's window is extended by
    validator peeks) but must not otherwise change. ``start`` must not decrease.

    ``searched`` is how far a previous pass already covered. A shorter
    needle that fitted entirely in that prefix must not be re-found in the overlap
    kept for a longer sibling (RAR5's 8 bytes vs RAR4's 7, or ZIP's 4).

    ``dropped`` holds magics no longer searched for; it may grow between calls. A
    dropped needle is not searched again, so a window carpeted with its decoys costs
    only the other needles' ``bytes.find``.
    """

    def __init__(
        self,
        data: bytes | bytearray,
        needles: Sequence[ScanNeedle],
        *,
        searched: int = 0,
        dropped: Container[bytes] = frozenset(),
    ) -> None:
        self._data = data
        self._needles = needles
        self._dropped = dropped
        # Per needle: the lowest index it may match at (the ``searched`` skip).
        self._floors = [max(0, searched - (len(n.magic) - 1)) for n in needles]
        # Per needle: its next match (``-1`` for none), and ``len(data)`` when that
        # was computed. A ``-1`` goes stale only when ``data`` grows.
        self._next = [-1] * len(needles)
        self._scanned_len = [-1] * len(needles)
        self._last_start = 0

    def find(self, start: int = 0) -> tuple[int, ScanNeedle] | None:
        assert start >= self._last_start, "_EarliestFinder.find: start went back"
        self._last_start = start
        data = self._data
        size = len(data)
        best: tuple[int, ScanNeedle] | None = None
        dropped = self._dropped
        for i, needle in enumerate(self._needles):
            if needle.magic in dropped:
                continue
            found = self._next[i]
            scanned_len = self._scanned_len[i]
            if scanned_len < 0 or (found >= 0 and found < start):
                # Never searched, or the remembered match is behind ``start``.
                found = data.find(needle.magic, max(start, self._floors[i]))
                self._next[i], self._scanned_len[i] = found, size
            elif found < 0 and scanned_len != size:
                # No match in the old bytes; search only what was appended, less
                # the needle's length so a match straddling the old end is found.
                resume = max(
                    start, self._floors[i], scanned_len - (len(needle.magic) - 1)
                )
                found = data.find(needle.magic, resume)
                self._next[i], self._scanned_len[i] = found, size
            if found >= 0 and (best is None or found < best[0]):
                best = (found, needle)
        return best


class _ForwardWindow:
    """The bytes :func:`scan_for_magic` holds from a source it reads forward once.

    ``data`` is the untrimmed part of what has been read, and ``start`` is the scan
    offset of its first byte. A validator's peek may pull bytes in ahead of the scan,
    but never reads back: a peek at an origin already trimmed away returns ``b""``.
    """

    def __init__(self, source: BinaryIO) -> None:
        self._source = source
        self.data = bytearray()
        self.start = 0
        # Bytes read from the source so far, trimmed or not.
        self.consumed = 0

    def read_chunk(self, limit: int) -> None:
        """Append the next chunk, unless ``limit`` bytes have been read already."""
        if self.consumed < limit:
            chunk = self._source.read(min(_SCAN_CHUNK, limit - self.consumed))
            self.consumed += len(chunk)
            self.data.extend(chunk)

    def peek(self, n: int, *, origin: int) -> bytes:
        """The ``n`` bytes at scan offset ``origin``, reading forward as needed."""
        if n <= 0:
            return b""
        origin_in_window = origin - self.start
        if origin_in_window < 0:
            return b""
        need = origin_in_window + n
        while len(self.data) < need:
            chunk = self._source.read(min(_SCAN_CHUNK, need - len(self.data)))
            if not chunk:
                break
            self.data.extend(chunk)
            self.consumed += len(chunk)
        return bytes(self.data[origin_in_window : origin_in_window + n])

    def view(self, origin: int) -> Callable[[int], bytes]:
        """A candidate-relative ``peek_more(n)`` for a :class:`HitValidator`."""

        def view(n: int) -> bytes:
            return self.peek(n, origin=origin)

        return view

    def keep_tail(self, keep: int) -> None:
        """Drop all but the last ``keep`` bytes, so a magic that straddles the next
        chunk boundary still matches, with the bytes before it that its needle's
        offset puts in the candidate."""
        if len(self.data) > keep:
            self.start += len(self.data) - keep
            del self.data[: len(self.data) - keep]


def _judge_first_at(
    window: _ForwardWindow,
    needles: Sequence[ScanNeedle],
    first_at: int,
    *,
    limit: int,
    validator: HitValidator,
    remaining: int | None,
) -> MagicScan | None:
    """The answer at ``first_at`` when a needle there validates, else ``None``.

    Only the first needle whose magic sits at ``first_at`` is judged. For the needle
    sets the parsers pass (7z's one, and RAR4's and RAR5's, which differ at byte 6),
    no second needle can match at the same offset.
    """
    for needle in needles:
        at = needle.offset
        if first_at + at + len(needle.magic) > limit:
            continue
        if window.peek(at + len(needle.magic), origin=first_at)[at:] != needle.magic:
            continue
        outcome = validator(window.view(first_at), remaining)
        if outcome in (HitOutcome.VALID, HitOutcome.VALID_SHORT):
            return MagicScan(MagicHit(first_at, needle.magic, at), None, 0)
        break
    return None


def _remaining_from_origin(
    scan_start: int | None, origin: int, total: int | None
) -> int | None:
    """Provable bytes from ``origin`` (relative to the scan start) to source EOF.

    ``None`` when the start position or the total size is unknown. ``total`` is
    the scan-start size probe — callers compute it once, because it cannot
    change during a forward scan.
    """
    if scan_start is None or total is None:
        return None
    remaining = total - scan_start - origin
    return remaining if remaining >= 0 else None


def _scan_start_position(source: BinaryIO) -> int | None:
    try:
        return source.tell()
    except (OSError, ValueError):
        # Closed file: ValueError. Pipe/FIFO: OSError. io.UnsupportedOperation
        # subclasses both, so it does not need its own arm.
        return None


def scan_for_magic(
    source: BinaryIO,
    needles: Sequence[bytes | ScanNeedle],
    *,
    limit: int = SFX_MAX,
    validator: HitValidator | None = None,
    first_at: int | None = None,
) -> MagicScan:
    """The earliest ``needles`` match within ``limit`` bytes, as a :class:`MagicScan`.

    ``first_at`` is a candidate origin to judge before anything else: an
    executable's overlay start (:attr:`ExecutableLayout.overlay_start`), where the
    format itself says appended data begins. A ``VALID`` or ``VALID_SHORT`` hit
    there is the answer, ahead of every other needle in the window; anything else
    there leaves the scan below unchanged. It needs a ``validator``.

    The scan starts at ``source``'s **current position** and the returned candidate
    origin is relative to it. A needle counts as found only when it lies wholly inside
    the first ``limit`` bytes, so the bound is a promise about the whole magic and not
    just its first byte. A hit whose computed candidate origin would be negative is
    discarded and the scan continues.

    ``validator``, when given, is the same :class:`HitValidator` shape the detector
    uses: a candidate-relative ``peek_more(n)`` plus known remaining from that origin.
    Candidates are chosen by :class:`HitSelector` with the damaged fallback kept and
    :data:`MAX_VALIDATED_CANDIDATES` as the rejection cap. Each caller passes the
    needles of one format (the parsers of the formats that set
    ``SFX_PARSER_SCANS``). With no validator the first
    structural match wins and there is no cap.

    ``peek_more`` is served from the scan window and may pull extra bytes *forward*
    if the header extends past what has been read. It does not seek back. The source
    does not have to be seekable. The window keeps the largest :class:`ScanNeedle`
    offset's bytes behind each match, so a validator judges a candidate whose magic
    sits past its origin (LHA's method at offset 2) from that origin. ``remaining`` is
    filled from a size probe taken
    once at scan start when both ``tell()`` and the total size are known, otherwise
    ``None``.

    ``source`` is left wherever the scan stopped reading — callers reposition it from
    the returned origin. Overlapping needles are resolved by earliest start, not by
    needle order, so a caller can pass several magics (RAR4's and RAR5's ids, say) and
    get the one that actually comes first in the file.
    """
    normalized = _normalize_needles(needles)
    if not normalized:
        return MagicScan(None, ScanMiss.NO_MATCH, 0)
    # Bytes carried between chunks so a magic straddling a chunk boundary still
    # matches, and its candidate's origin (``offset`` bytes before it) is still held.
    overlap = max(len(needle.magic) for needle in normalized) - 1
    keep = overlap + max(needle.offset for needle in normalized)

    window = _ForwardWindow(source)
    search_from = 0
    # Window-relative end of the previous pass. The skip is per needle: a shorter
    # needle wholly inside the retained overlap is not re-found after the trim.
    # A *longer* sibling that was not fully inside the previous window is still
    # searched, so the same candidate origin can be validated twice — once via
    # the short needle, once via the long. Unreachable for the needle sets in
    # the tree today (7z is one needle; RAR5/RAR4 differ at byte 6).
    # ``_EarliestFinder(..., searched=)`` is the same skip ``iter_magic_in_prefix``
    # already uses.
    searched = 0
    selector: HitSelector[MagicHit] = HitSelector(
        keep_damaged=True, cap=MAX_VALIDATED_CANDIDATES
    )
    scan_start = _scan_start_position(source) if validator is not None else None
    # One probe: the total cannot change during a forward scan, and repeating it
    # inside the candidate loop is 256 metadata reads (or 512 seeks on an
    # unflushed r+b handle) for a capped scan.
    total = source_byte_size(source) if scan_start is not None else None

    def finish() -> MagicScan:
        return MagicScan(*selector.result(), selector.rejected)

    if first_at is not None and validator is not None and first_at >= 0:
        first = _judge_first_at(
            window,
            normalized,
            first_at,
            limit=limit,
            validator=validator,
            remaining=_remaining_from_origin(scan_start, first_at, total),
        )
        if first is not None:
            return first

    while True:
        window.read_chunk(limit)
        # A pass per chunk, and one more for bytes a peek already pulled in: judging
        # ``first_at`` can read up to ``limit`` before any pass ran.
        if len(window.data) <= searched:
            break

        # Rebuilt per chunk: the finder's remembered positions are window-relative,
        # and the trim below shifts them. Validator peeks inside the loop only append.
        finder = _EarliestFinder(window.data, normalized, searched=searched)
        while True:
            hit = finder.find(search_from)
            if hit is None:
                break
            index, needle = hit
            abs_pos = window.start + index
            if abs_pos + len(needle.magic) > limit:
                # This needle does not fit. A later shorter one still might
                # (needles of different lengths), so skip rather than stop.
                # Reached only when a validator peek has already pulled the
                # window past ``limit``; the main read loop never stores those
                # bytes. Two needles matching at the *same* index are a
                # different case: ``_EarliestFinder`` returns one of them and
                # ``search_from = index + 1`` skips the other even if the
                # shorter would have fitted. Unreachable for (RAR5, RAR4):
                # byte 6 differs, so they cannot match at one index.
                search_from = index + 1
                continue
            origin = candidate_origin_for_hit(abs_pos, needle.offset)
            if origin is None:
                # Negative origin — not a candidate; resume just past this decoy.
                search_from = index + 1
                continue
            found = MagicHit(origin, needle.magic, needle.offset)
            if validator is None:
                return MagicScan(found, None, 0)
            remaining = _remaining_from_origin(scan_start, origin, total)
            # One key for every hit: each caller passes the needles of one format,
            # so a later VALID hit always displaces a held short one, and the cap
            # counts that one format's rejections.
            if (
                selector.offer(None, found, validator(window.view(origin), remaining))
                or selector.capped
            ):
                return finish()
            search_from = index + 1

        search_from = 0
        window.keep_tail(keep)
        searched = len(window.data)

    return finish()


def iter_magic_in_prefix(
    peek_more: Callable[[int], bytes],
    needles: Sequence[bytes | ScanNeedle],
    *,
    limit: int = SFX_MAX,
    dropped: AbstractSet[bytes] = frozenset(),
) -> Iterator[MagicHit]:
    """Yield every in-window ``needles`` match, earliest first, as :class:`MagicHit`.

    Callers skip decoys (a candidate that fails its format-owned validator) and
    keep iterating. A caller that stops looking for a magic adds it to ``dropped``
    between yields; its later matches are not searched for, and once every needle is
    dropped the iteration ends without reading further. A negative candidate origin
    is discarded rather than yielded.
    Each match is yielded once: a shorter needle that sat wholly inside the previous
    peek is not re-emitted when the next step rewinds by the longest needle's overlap.
    ``peek_more(n)`` returns the source's first ``n`` bytes without consuming them
    (idempotent, growing supersets — a
    :class:`~archivey.internal.detection_workspace.PrefixWorkspace` view).
    """
    normalized = _normalize_needles(needles)
    if not normalized:
        return
    searched = 0

    magics = {needle.magic for needle in normalized}
    for step in (*_PEEK_STEPS, limit):
        if step <= searched:
            continue
        # The detector never gets here today: it drops only capped formats' magics
        # (those that set ``SFX_PARSER_SCANS``), and ZIP's is never capped, so it stays searched.
        if magics <= dropped:
            return
        data = peek_more(min(step, limit))
        search_from = 0
        finder = _EarliestFinder(data, normalized, searched=searched, dropped=dropped)
        while True:
            hit = finder.find(search_from)
            if hit is None:
                break
            index, needle = hit
            origin = candidate_origin_for_hit(index, needle.offset)
            if origin is not None:
                yield MagicHit(origin, needle.magic, needle.offset)
            search_from = index + 1
        if len(data) < step:
            return  # the source ended inside this peek; nothing more to search
        searched = len(data)


# ── Built-in format readers behind a stub ──────────────────────────────────────────
#
# What the LHA, ARJ and CAB readers (``archivey.formats`` built-ins that declare SFX
# magic) share: the source their hit validator reads headers from, and the scan that
# finds their payload when a forced ``format=`` opens a file whose byte 0 is not theirs.


class ShortPeek(Exception):
    """The scan's peek ends before the header does: the candidate was not checked.

    A validator turns it into ``NOT_THIS_FORMAT``, never ``DAMAGED``: a byte past the
    peek says nothing about the candidate.
    """


class PeekSource:
    """A candidate's bytes, as the self-extracting scan peeks them, behind the
    ``size`` / ``read_at`` / ``read_exact`` a reader's header code reads.

    The peek grows by doubling and is kept, so walking a candidate's headers copies
    its prefix a few times in all, not once per header read. A read past
    :data:`VALIDATOR_PEEK_MAX`, or past the peek inside a source that goes on, raises
    :class:`ShortPeek`; a read past a known end of source is ``TruncatedError``.
    """

    _FIRST_PEEK = 4096

    def __init__(self, peek_more: Callable[[int], bytes], remaining: int | None):
        self._peek_more = peek_more
        self.size = remaining
        self._peeked = b""
        self._ended = False  # the peek returned fewer bytes than asked: no more exist

    def read_at(self, offset: int, n: int) -> bytes:
        end = offset + n
        if end > VALIDATOR_PEEK_MAX:
            raise ShortPeek
        if end > len(self._peeked) and not self._ended:
            want = min(
                max(end, 2 * len(self._peeked), self._FIRST_PEEK), VALIDATOR_PEEK_MAX
            )
            self._peeked = self._peek_more(want)
            self._ended = len(self._peeked) < want
        return self._peeked[offset:end]

    def read_exact(self, offset: int, n: int) -> bytes:
        data = self.read_at(offset, n)
        if len(data) < n:
            if self.size is None or offset + n <= self.size:
                raise ShortPeek
            raise TruncatedError("the candidate ends inside its header")
        return data


def scan_reader_source(
    source: ReaderSource, needles: Sequence[ScanNeedle], validator: HitValidator
) -> MagicScan:
    """:func:`scan_for_magic` over a reader's whole ``source``, overlay start first,
    with the needles and validator detection uses, so a forced ``format=`` finds the
    payload detection would."""
    view = source.view(0)
    try:
        return scan_for_magic(
            view, needles, validator=validator, first_at=overlay_start_of(view)
        )
    finally:
        view.close()


def scan_miss_error(format_name: str, scan: MagicScan) -> CorruptionError:
    """The error for a forced ``format=`` whose scan found no candidate. ``format_name``
    is read letter by letter: a CAB, an LHA."""
    article = "an" if format_name[0] in "AEFHILMNORSX" else "a"
    return CorruptionError(
        f"Not {article} {format_name} archive: "
        + describe_scan_miss(scan, limit=SFX_MAX)
    )


def rebased_source(source: ReaderSource, origin: int) -> ReaderSource:
    """``source`` from byte ``origin`` on, as the reader's whole source. Its offsets
    count from ``origin``; :func:`file_offset` turns one back into a file offset."""
    from archivey.formats import ReaderSource

    size = source.size
    rebased = ReaderSource(
        lambda start, length: source.view(origin + start, length),
        None if size is None else size - origin,
        source.path,
        lambda offset, n: source.read_at(origin + offset, n),
    )
    rebased._origin = source._origin + origin
    rebased._program = source._program
    return rebased


def data_after_program(
    source: ReaderSource, archive_end: int, nonzero_at: int
) -> int | None:
    """Where the first non-zero byte is that comes after the cabinet in ``source``
    and does not belong to the program the cabinet is stored in, or ``None`` when
    there is none (``ProgramResources.data_after``). The search starts at
    ``nonzero_at``, the first non-zero byte after the cabinet. Without such a program
    that byte is the answer. The offsets are ``source``'s."""
    if source._program is None:
        return nonzero_at
    origin = source._origin
    found = source._program.data_after(
        origin + archive_end, origin + nonzero_at, in_section=True
    )
    return None if found is None else found - origin


def file_offset(source: object, offset: int) -> int:
    """``offset`` in ``source`` as an offset in the file, for an error message.

    A reader behind a self-extracting stub sees the archive alone, so its offsets
    count from the archive's first byte; a person reads the file from its first byte,
    stub included. Every offset a message names counts from the file's start, as the
    RAR reader's always have. ``source`` is a :class:`~archivey.formats.ReaderSource`
    or anything else a reader's header code reads (the scan's :class:`PeekSource`,
    whose errors never reach a message), which counts from 0."""
    from archivey.formats import ReaderSource

    if isinstance(source, ReaderSource):
        return source._origin + offset
    return offset
