"""The makeself reader: a ``.run`` installer's shell header, then the TAR in each of its
payloads, read in one forward pass.

On-disk layout (makeself 2.2.0 and later, ``makeself-header.sh``)::

    #!/bin/sh
    # This script was generated using Makeself 2.4.5
    ...                   variable assignments: CRCsum, MD5, SHA, label, filesizes, ...
    ...                   the rest of the script, ``skip`` lines in all
    [ payload 1 ][ payload 2 ]...

The header is ``skip`` lines long, and the first payload starts after its last
newline. makeself 2.4.2 and later state it as ``skip="N"`` among the variables at the
top; 2.2.0 to 2.4.0 write the number into each ``offset=`head -n N "$0" | wc -c ...```
line of the script instead. ``filesizes`` lists the payloads' sizes in bytes, one per
payload: 2.2.0 to 2.4.0 add a payload for each ``--append``, and 2.4.2 and later
rewrite the one payload instead. ``CRCsum``, ``MD5`` and ``SHA`` list one value per
payload, all zeros where none was computed: the POSIX ``cksum`` CRC (decimal), MD5 and
SHA-256 (hexadecimal) of the payload's bytes as stored.

A payload is a TAR, compressed by the command the script pipes it through
(``eval "gzip -cd"``). makeself 2.4.2 and later may encrypt or encode the compressed
bytes too, and say how in ``decrypt_cmd``; 2.2.0 to 2.4.0 had base64, gpg and openssl
as compressors instead. archivey reads every compressor it has a codec for, base64,
and openssl's AES-256-CBC with the caller's ``password=`` (see ``_Cipher``). A gpg
payload is refused.

The header is parsed, never run. Only the variable block at the top is read as shell
(double-quoted values, which may span lines, with their backslash escapes), up to the
first function definition: a value such as the license text cannot fake a variable
after it. The payload command and the old offset lines are matched as whole lines of
the script after that block.

Every listed digest is checked over its payload's bytes when the walk reaches the
payload's end. It covers every file of that payload, so a match raises them to
``Verification.CHECKSUM`` and a mismatch makes them failures of ``verify_all()``, as
makeself refuses to run then. Handbook page: ``dev-docs/formats/makeself.md``.
"""

from __future__ import annotations

import binascii
import functools
import hashlib
import io
import re
import typing
from bisect import bisect_right
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass, field
from operator import itemgetter
from typing import TYPE_CHECKING, Any, BinaryIO, NamedTuple, Protocol, cast

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.formats import (
    DEFAULT_TRAILING_SCAN,
    ArchiveEofContext,
    ForwardStream,
    Magic,
    MemberSpan,
    NeedsPassword,
    PasswordConfirmVerdict,
    ReaderArchiveInfo,
    ReaderContext,
    ReadStream,
    SequentialFormatHandler,
    SequentialReader,
    SpanningCheck,
    WatchedTake,
)
from archivey.types import (
    ArchiveFormat,
    ArchiveInfoExtra,
    ContainerFormat,
    StreamFormat,
)
from archivey_package_formats import MakeselfExtra

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

MAGIC = b"#!/bin/sh\n# This script was generated using Makeself "
_CHUNK = 16 * 1024
_READ_SIZE = 64 * 1024
# How far apart, in decoded bytes, the places a seek in base64 text can start from are.
_NOTE_SPACING = 256 * 1024

# A function definition at the start of a line ends the variable block.
_FUNCTION = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*\(\)[ \t]*")
_ASSIGNMENT = re.compile(rb'([A-Za-z_][A-Za-z0-9_]*)="')
# A double-quoted value's text up to its closing quote, or up to the end of what is
# read; it never stops between a backslash and the byte it escapes. The repeats are
# possessive here and in the two patterns below: a repeated group with an alternation
# otherwise keeps backtracking state for each repetition, about 150 bytes for each
# byte of the value, and a value may be most of a 64 MiB header.
_VALUE = re.compile(rb'(?:[^"\\]++|\\.)*+', re.DOTALL)
# An assignment whose value closes on its line, the common case, matched at once.
_LINE_ASSIGNMENT = re.compile(
    rb'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\\n]++|\\.)*+)"([^\n]*)\n'
)
# The variables the reader uses; the others (licensetxt, the long one) are passed
# over, not kept.
_USED = frozenset(
    {
        b"CRCsum",
        b"MD5",
        b"SHA",
        b"label",
        b"script",
        b"targetdir",
        b"filesizes",
        b"totalsize",
        b"decrypt_cmd",
        b"skip",
        b"SIGNATURE",
    }
)
# The used ones that are only shown (``info.extra``). makeself writes them unescaped, so
# their value may hold quoted words; one of the others with more after its value than
# ``_VALUE_ONLY`` allows is damage.
_SHOWN = frozenset({b"label", b"script", b"targetdir"})
# The text of a shell line outside quotes, up to a quote, the line's end, or what this
# parse does not follow (a backtick, ``$(``, ``${``, ``$'``, ``<<``): matched up to and
# including the line's newline, so a lookahead always has its byte. ``#`` starts a
# comment, which runs to the line's end, only where a word could start: not after an
# escaped byte. At the start of a joined line ``_read_rest`` decides it.
_BARE = re.compile(
    rb"""(?:[^\n"'`\\$<#]++|\\.\#*+|\$(?=[^({'])|<(?=[^<])"""
    rb"""|(?<![ \t;&|()])\#|(?<=[ \t;&|()])\#[^\n]*+)*+""",
    re.DOTALL,
)
# What a word can start after, outside quotes.
_WORD_START = b" \t;&|()"
# Bare text's part of the word it goes on, and what comes after that word. The shell sets
# the variable when only blanks, then a ``;`` or a comment, follow the word. Most often a
# command does, and the shell sets the variable for that command alone: it is not kept
# then, nor in the rare case of a redirection, ``&&``, ``||`` or another assignment
# (``label="a" b=c``), though the shell keeps it there.
_WORD_REST = re.compile(rb"((?:[^ \t;&|<>()\\]++|\\.)*+)(.*)", re.DOTALL)
_WORD_GAP = re.compile(rb"(?:[ \t]|\\\n)*+")
# What may follow a value's closing quote on its line for the value to be the whole of
# what the shell sets: blanks, then a ``;`` or a comment.
_VALUE_ONLY = re.compile(rb"[ \t]*+(?:;.*|(?<=[ \t])\#.*)?", re.DOTALL)
# A plain ``NAME=`` for a used variable where the parse does not read assignments:
# indented, after a ``;`` or ``export``, unquoted. makeself writes each used variable
# at the start of its own line, so this catches a header edited by hand or by a
# careless tool. It is not every way the shell sets a variable (``for``, ``read``,
# ``eval``, ``${NAME:=...}`` are not refused): the script may still read its payload
# another way than archivey does, as threat model §4 says of every stub. Not after
# ``$`` (an expansion) or ``-`` (an option such as ``--skip=``).
_HIDDEN_ASSIGNMENT = re.compile(
    rb"(?<![A-Za-z0-9_$-])(" + b"|".join(sorted(_USED)) + rb")="
)
# The escapes the shell undoes inside double quotes, and a backslash-newline.
_ESCAPE = re.compile(rb'\\([$`"\\\n])')
# makeself 2.2.0 to 2.4.0: the header's line count, written into the script.
_OLD_OFFSET = re.compile(
    rb'^[ \t]*offset=`head -n ([0-9]+) "\$[01]" \| wc -c \| tr -d " "`[ \t]*$',
    re.MULTILINE,
)
# The command a payload is piped through, quoted for ``eval``: after a ``|``, or alone
# on its line (``MS_Decompress`` with no ``decrypt_cmd``).
_PAYLOAD_EVAL = re.compile(
    rb'(?:\| |^[ \t]+)eval "((?:[^"\\\n]++|\\.)*+)"', re.MULTILINE
)
# ``eval`` of the script's own variables (``"$script" $scriptargs``), not a command.
_VARIABLE_EVAL = (b"$", b"\\$", b'\\"')

# These four are spelled: their codecs are in packages, so ``StreamFormat`` has no
# constants for them.
_UNIX_COMPRESS = StreamFormat("Z")
_COMPRESSORS: dict[bytes, StreamFormat] = {
    b"gzip -cd": StreamFormat.GZIP,
    b"bzip2 -d": StreamFormat.BZIP2,
    b"xz -d": StreamFormat.XZ,
    b"zstd -cd": StreamFormat.ZSTD,
    b"lz4 -d": StreamFormat("lz4"),
    b"lzop -d": StreamFormat("lzo"),
    b"cat": StreamFormat.UNCOMPRESSED,
    # --compress: Unix compress where the system has it, else gzip, which reads .Z.
    b"exec 2>&-; uncompress -c || test $? -eq 2 || gzip -cd": (_UNIX_COMPRESS),
    b"(type compress >/dev/null 2>&1 && compress -fcd || gzip -cd)": (_UNIX_COMPRESS),
}
_BZIP3 = re.compile(rb"bzip3 -dj[0-9]*")
# makeself 2.2.0 to 2.4.0: encodings and ciphers in place of a compressor, over the
# plain TAR.
_OLD_BASE64 = frozenset({b"base64 -d -i", b"base64 --decode -i -"})
_OLD_GPG = frozenset({b"gpg -d", b"gpg --yes -d"})
_OLD_OPENSSL = re.compile(rb"openssl aes-256-cbc -d -a( -md sha256)?")
# makeself 2.4.2 and later: ``decrypt_cmd``, run before the compressor. ``-pbkdf2``
# since 2.6.0.
_OPENSSL = re.compile(rb"openssl enc -aes-256-cbc -d( -salt)?( -pbkdf2)?( -md sha256)?")
_BASE64 = b"base64 --decode"

_NO_CRC = 0
_ZERO_MD5 = b"0" * 32
_ZERO_SHA = b"0" * 64

_COMPRESSION_NAMES = {
    StreamFormat.GZIP: "gzip",
    StreamFormat.BZIP2: "bzip2",
    StreamFormat.XZ: "xz",
    StreamFormat.ZSTD: "zstd",
    StreamFormat("lz4"): "lz4",
    StreamFormat("lzo"): "lzop",
    StreamFormat("bz3"): "bzip3",
    _UNIX_COMPRESS: "compress",
    StreamFormat.UNCOMPRESSED: "none",
}


@dataclass
class _Header:
    version: str
    sizes: list[int]
    crcs: list[int]
    md5s: list[bytes]
    shas: list[bytes]
    compressor: StreamFormat
    encoding: str | None
    cipher: _Cipher | None
    label: bytes | None
    script: bytes | None
    target_dir: bytes | None
    signed: bool


@dataclass
class _Pending:
    """Bytes read past the header while looking for its end: the start of the
    payloads, which the payloads read first."""

    data: bytes = b""


@dataclass
class _Digests:
    crc: _Cksum | None = None
    md5: Any = None
    sha: Any = None
    hashers: list[Any] = field(default_factory=list)

    def update(self, data: bytes) -> None:
        for hasher in self.hashers:
            hasher.update(data)


class MakeselfReader(SequentialReader):
    """Walks a makeself archive: its header, then the TAR in each payload."""

    def __init__(self, context: ReaderContext) -> None:
        self._context = context
        self._extra = ArchiveInfoExtra({})
        self._version: str | None = None
        self._encrypted = False
        # PBKDF2 output by (password, salt, digest): a later walk reuses the first's.
        self._keys: dict[tuple[bytes, bytes, str], bytes] = {}

    @override
    def archive_info(self) -> ReaderArchiveInfo:
        # Every payload is one TAR read through its decoder: members share a decode.
        return ReaderArchiveInfo(
            is_solid=True,
            is_encrypted=self._encrypted,
            format_version=self._version,
            extra=self._extra,
        )

    @override
    def walk(
        self, stream: ForwardStream
    ) -> Generator[MemberSpan | NeedsPassword[_Key, Any], Any, None]:
        pending = _Pending()
        header = self._read_header(stream, pending)
        self._encrypted = header.cipher is not None
        inner = ArchiveFormat(ContainerFormat.TAR, header.compressor)
        for index, size in enumerate(header.sizes):
            digests = _digests_for(header, index)
            check = (
                self._context.spanning_check(("makeself payload", index))
                if digests.hashers
                else None
            )
            # On a seekable source the TAR reader reads the file's own bytes, through
            # the layers below if any, with random access: a member opened out of order
            # is reached through the compression's restart points (``open_nested``).
            watched = stream.take_watched(
                size, digests.update, unread=len(pending.data)
            )
            payload: _Payload | None = None
            data: BinaryIO
            if watched is not None:
                pending.data = b""
                data = stored = watched.stream
            else:
                payload = _Payload(pending, stream, size, digests.hashers, index)
                data = stored = io.BufferedReader(payload, _READ_SIZE)
            # The layer nearest the TAR, when there is one.
            top: _DecodeLayer | None = None
            try:
                if header.encoding == "base64" or (
                    header.cipher is not None and header.cipher.armored
                ):
                    top = _Base64Reader(data, index)
                    if watched is not None:
                        top.raw_size = size
                    data = io.BufferedReader(top, _READ_SIZE)
                unlocked: PasswordConfirmVerdict | None = None
                if header.cipher is not None:
                    over_stored = data is stored
                    top, unlocked = yield from self._decrypt(
                        data, header.cipher, header.compressor, index
                    )
                    if watched is not None and over_stored:
                        top.raw_size = size
                    data = io.BufferedReader(top, _READ_SIZE)
                if watched is not None and top is not None:
                    data = top.under_tar(watched)
                for span in self._context.open_nested(data, inner):
                    if check is not None:
                        # The digests cover the stored bytes: with them intact, the
                        # decrypted files are right only under the right key, which a
                        # CONFIRMED unlock alone proves.
                        check.cover(
                            span.member,
                            proves_data=unlocked
                            in (None, PasswordConfirmVerdict.CONFIRMED),
                        )
                    if unlocked is not None:
                        span.member.is_encrypted = True
                        span = span._replace(unlocked=unlocked)
                    yield span
                # To the end of every layer, so a base64 or openssl end is checked
                # whatever the TAR reader above read.
                if watched is None:
                    while data.read(_READ_SIZE):
                        pass
                elif top is not None:
                    top.check_to_end()
            except CorruptionError as e:
                # Where a layer's damage ended the TAR, that is the error.
                if top is None or top.damage is None or top.damage is e:
                    raise
                raise top.damage from e
            finally:
                if watched is not None:
                    stored.close()
            if payload is not None:
                payload.drain()
            if check is not None:
                if watched is not None:
                    watched.finish()
                self._conclude(check, header, index, digests)
        self._check_end(pending, stream)

    @staticmethod
    def _conclude(
        check: SpanningCheck, header: _Header, index: int, digests: _Digests
    ) -> None:
        """Compare payload ``index``'s digests, all its bytes counted."""
        failure = _mismatch(header, index, digests)
        if failure is not None:
            raise check.failed(failure)
        check.passed()

    def _decrypt(
        self, data: BinaryIO, cipher: _Cipher, compressor: StreamFormat, index: int
    ) -> Generator[
        NeedsPassword[_Key, Any],
        tuple[_Key, PasswordConfirmVerdict],
        tuple[_OpenSSLReader, PasswordConfirmVerdict],
    ]:
        """Payload ``index`` decrypted with the caller's password, which the walk asks
        archivey for with the ``NeedsPassword`` this yields.

        A password passes the check once the first bytes it decrypts start what the
        payload must hold: the compressor's magic, or for a TAR that is not compressed,
        a TAR header whose checksum matches. A wrong password passes that by chance
        about once in 2**24 tries or less often (2**19 for Unix compress: 16 flag
        values and two digests), which is weaker than the strength rule's CRC-32, so
        the check says ``INCONCLUSIVE``; PKCS#7 padding is checked again at the end.
        """
        head = _read_up_to(data, 16)
        if len(head) < 16 or not head.startswith(_SALTED):
            if len(head) < 16 and head[:8] == _SALTED[: len(head)]:
                raise TruncatedError(
                    f"makeself payload {index + 1}: the file ends inside its openssl "
                    "salt"
                )
            raise CorruptionError(
                f"makeself payload {index + 1} does not start with openssl's salt "
                "header (Salted__)"
            )
        salt = head[8:16]
        probe = _read_up_to(data, _probe_length(compressor))
        if len(probe) % _AES_BLOCK or len(probe) < _probe_length(compressor):
            raise TruncatedError(
                f"makeself payload {index + 1}: the file ends inside its first "
                "encrypted bytes"
            )
        self._context.require_library(
            "cryptography.hazmat.primitives.ciphers", purpose="AES decryption"
        )
        charge = self._context.charge_key_derivation

        def check(password: bytes) -> tuple[_Key | None, PasswordConfirmVerdict]:
            for key in _derive(cipher, password, salt, charge, self._keys):
                if _starts_payload(_decryptor(key).update(probe), compressor):
                    return key, PasswordConfirmVerdict.INCONCLUSIVE
            return None, PasswordConfirmVerdict.REJECTED

        key, verdict = yield NeedsPassword(f"makeself payload {index + 1}", check)
        return _OpenSSLReader(data, key, len(head), probe, index), verdict

    # The header ---------------------------------------------------------------------

    def _read_header(self, stream: ForwardStream, pending: _Pending) -> _Header:
        # The header is metadata, buffered whole: max_metadata_bytes bounds it. Each
        # step below goes on from where the last chunk left it, so the work is linear
        # in the header's length.
        limit = self._context.config.listing_limits.max_metadata_bytes
        buffer = bytearray()
        parser = _VariableParser()
        lines = _LineCounter()
        variables: dict[bytes, bytes] | None = None
        block_end = 0
        skip: int | None = None
        end: int | None = None
        scanned = 0
        # Where the search for the buffer's last newline ended, and the end of the
        # whole lines before it.
        searched = whole_end = 0
        while True:
            if variables is None and parser.feed(buffer):
                variables, block_end = parser.variables, parser.block_end
                scanned = searched = whole_end = block_end
                stated = variables.get(b"skip")
                if stated is not None:
                    skip = _number(stated, "skip")
            if variables is not None and skip is None:
                # makeself 2.2.0 to 2.4.0: the count is in the script's offset lines.
                # Whole lines only, each searched once: the last line may still
                # be arriving.
                whole_end = _rfind_newline(buffer, searched) + 1 or whole_end
                searched = len(buffer)
                found = _OLD_OFFSET.search(buffer, scanned, whole_end)
                if found is not None:
                    skip = _number(found.group(1), "the line count in the script")
                else:
                    scanned = max(scanned, whole_end)
            if skip is not None:
                end = lines.after(buffer, skip)
                if end is not None:
                    break
            if limit is not None and len(buffer) >= limit:
                raise ResourceLimitError(
                    f"makeself header longer than max_metadata_bytes={limit}"
                )
            want = _CHUNK if limit is None else min(_CHUNK, limit - len(buffer))
            chunk = stream.read(want)
            if not chunk:
                raise TruncatedError(
                    "makeself header: the file ends "
                    + (
                        "before its variables end"
                        if variables is None
                        else f"inside the {skip} header lines it states"
                        if skip is not None
                        else "before the script states the header's length"
                    )
                )
            buffer += chunk
        assert variables is not None and skip is not None
        if end < block_end:
            # The script, the variables included, is the header: a count that ends
            # inside them cannot be makeself's.
            raise CorruptionError(
                f"makeself header: it states {skip} lines, which end before its "
                "variables do"
            )
        pending.data = bytes(buffer[end:])
        return self._describe(bytes(buffer[:end]), variables, block_end, skip)

    def _describe(
        self, text: bytes, variables: dict[bytes, bytes], block_end: int, skip: int
    ) -> _Header:
        first_line_end = text.index(b"\n", len(MAGIC))
        version = text[len(MAGIC) : first_line_end].decode("ascii", "replace").strip()
        self._version = version
        body = text[block_end:]
        if b"skip" not in variables:
            # Every offset line of the script must state the same count.
            counts = {
                _number(m.group(1), "the line count in the script")
                for m in _OLD_OFFSET.finditer(body)
            }
            if counts != {skip}:
                raise CorruptionError(
                    "makeself header: its offset lines state different lengths "
                    f"({', '.join(str(c) for c in sorted(counts))} lines)"
                )
        commands = {
            _unescape(m.group(1))
            for m in _PAYLOAD_EVAL.finditer(body)
            if not m.group(1).startswith(_VARIABLE_EVAL)
        }
        if len(commands) != 1:
            raise CorruptionError(
                "makeself header: "
                + (
                    "no command to decompress the payload"
                    if not commands
                    else "the script decompresses its payload in more than one way"
                )
            )
        (command,) = commands
        decrypt = variables.get(b"decrypt_cmd", b"")
        compressor, encoding = _decoders(command, decrypt)
        cipher = _cipher(command, decrypt) if encoding == "openssl" else None
        # Each payload builds a TAR reader, which costs far more than the few bytes
        # of header that list it, and an empty one adds nothing to the member count.
        # So the payloads count against max_members too, counted before the list of
        # sizes is built: each entry is an object.
        payloads = _token_count(_required(variables, b"filesizes"))
        max_members = self._context.config.listing_limits.max_members
        if max_members is not None and payloads > max_members:
            raise ResourceLimitError(
                f"Listing limit reached: max_members={max_members} (the makeself "
                f"header lists {payloads} payloads)"
            )
        if not payloads:
            raise CorruptionError("makeself header: filesizes lists no payload")
        # makeself writes one CRC and one MD5 per payload, zeros where it computed
        # none. 2.4.0's --append leaves SHA at one entry; an entry there that is not
        # zeros could be any payload's, so only a list of zeros may be another length
        # (and is then not used). Each count is checked before its list is built.
        for name in (b"CRCsum", b"MD5"):
            listed = _token_count(_required(variables, name))
            if listed != payloads:
                raise CorruptionError(_count_mismatch(name, listed, payloads))
        sha = variables.get(b"SHA", b"")
        listed = _token_count(sha)
        if listed not in (0, payloads) and any(
            token.group() != _ZERO_SHA for token in _TOKEN.finditer(sha)
        ):
            raise CorruptionError(_count_mismatch(b"SHA", listed, payloads))
        sizes = [
            _number(t, "filesizes") for t in _required(variables, b"filesizes").split()
        ]
        total = variables.get(b"totalsize")
        if (
            total is not None
            and total.strip()
            and _number(total, "totalsize") != sum(sizes)
        ):
            raise CorruptionError(
                f"makeself header: totalsize {_shown(total)} is not the sum of "
                f"filesizes {' '.join(str(s) for s in sizes)}"
            )
        crcs = [_number(t, "CRCsum") for t in _required(variables, b"CRCsum").split()]
        md5s = [_hex(t, "MD5", 32) for t in _required(variables, b"MD5").split()]
        # A SHA list whose length is not the payload count holds only zeros (checked
        # above), which state no digest, so it is not split: it may be long.
        shas = [_hex(t, "SHA", 64) for t in sha.split()] if listed == payloads else []
        header = _Header(
            version=version,
            sizes=sizes,
            crcs=crcs,
            md5s=md5s,
            shas=shas,
            compressor=compressor,
            encoding=encoding,
            cipher=cipher,
            label=variables.get(b"label"),
            script=variables.get(b"script"),
            target_dir=variables.get(b"targetdir"),
            signed=bool(variables.get(b"SIGNATURE", b"").strip()),
        )
        self._extra = self._info(header)
        if encoding == "gpg":
            raise UnsupportedFeatureError(
                "makeself payload encrypted with gpg: archivey does not decrypt it"
            )
        return header

    def _info(self, header: _Header) -> ArchiveInfoExtra:
        decode = self._context.decode_name
        extra = ArchiveInfoExtra(
            {
                MakeselfExtra.COMPRESSION: _COMPRESSION_NAMES[header.compressor],
                MakeselfExtra.PAYLOADS: len(header.sizes),
                MakeselfExtra.SIGNED: header.signed,
            }
        )
        if header.encoding is not None:
            extra[MakeselfExtra.ENCRYPTION] = header.encoding
        if header.label:
            extra[MakeselfExtra.LABEL] = decode(header.label)
        if header.script:
            extra[MakeselfExtra.SCRIPT] = decode(header.script)
        if header.target_dir:
            extra[MakeselfExtra.TARGET_DIR] = decode(header.target_dir)
        return extra

    def _check_end(self, pending: _Pending, stream: ForwardStream) -> None:
        """After the last payload: nothing, or zeros. makeself writes nothing there
        and reads no further."""
        scanned = 0
        chunk = pending.data
        pending.data = b""
        while scanned < DEFAULT_TRAILING_SCAN:
            if not chunk:
                chunk = stream.read(min(_READ_SIZE, DEFAULT_TRAILING_SCAN - scanned))
                if not chunk:
                    return
            stripped = chunk.lstrip(b"\0")
            if stripped:
                at = scanned + len(chunk) - len(stripped)
                self._context.report(
                    DiagnosticCode.ARCHIVE_TRAILING_DATA,
                    f"makeself archive has data {at} bytes after its last payload",
                    ArchiveEofContext(
                        format="makeself",
                        expected_marker="zeros_to_eof",
                        observed_bytes=at,
                        observed_kind="nonzero",
                    ),
                )
                return
            scanned += len(chunk)
            chunk = b""


# Parsing ------------------------------------------------------------------------------


class _VariableParser:
    """The variable block's double-quoted assignments, and where the block ends (the
    start of the first function definition), read from a buffer that grows.

    A value is read as the shell reads a double-quoted word, with ``\\$``, ``\\```,
    ``\\"`` and ``\\\\`` unescaped and a backslash-newline dropped, so it may span
    lines and nothing inside it is taken for a variable. Other lines (``umask 077``,
    ``if ...``) are skipped. Only the variables in ``_USED`` are kept, so memory does
    not grow with the header. One of those assigned twice is damage: the shell would
    take the last, and a reader should not have to guess which one makeself wrote.
    So is a plain ``NAME=`` for one of them where the parse does not read it, on a
    skipped line or after another value on its line (``_HIDDEN_ASSIGNMENT``, which
    says what it does not catch).

    makeself writes some texts with their own quotes unescaped (the license before
    2.4.0, the help header since 2.5.0, the label in every release), so a quoted word
    in one closes the value and opens it again. The rest of such a line is read as the
    shell reads it, bare and quoted parts, to the newline outside quotes
    (``_read_rest``), as is that of a value a word goes on after or that a backslash
    joins to the next line. A variable that says how to read the payloads may have only
    a ``;`` or a comment after its value (``_VALUE_ONLY``), with no quote in it.

    ``feed`` goes on from where the last call stopped and reads each byte about once:
    a newline is looked for only past where the last search ended, a line is matched
    only once its newline is in, and a value that runs over lines is read on from the
    point it was read to.
    """

    def __init__(self) -> None:
        self.variables: dict[bytes, bytes] = {}
        self.block_end = 0
        self._pos = -1  # the start of the next line; -1 before the magic line ends
        self._name: bytes | None = None  # the variable whose value is being read
        self._value_start = 0
        self._value_end = 0
        self._searched = 0  # no newline between the last search's start and here
        # Reading the rest of a line whose value a quote reopens: the start of that
        # rest (-1 while not), the start of the part being read, where its read
        # stopped, and the quote it is in (0 outside quotes).
        self._rest = -1
        self._part = 0
        self._at = 0
        self._quote = 0
        # The value the shell gives a ``_SHOWN`` variable; ``None`` when it is not
        # kept, or the shell sets it for one command only. ``_word_ended`` once a blank
        # ended its word, ``_settled`` once a ``;`` or a comment ended the assignment.
        self._word: bytearray | None = None
        self._word_ended = False
        self._settled = False

    def feed(self, buffer: bytearray) -> bool:
        """Read on in ``buffer``; ``True`` once the variable block has ended."""
        if self._pos < 0:
            found = self._newline(buffer, len(MAGIC))
            if found < 0:
                return False
            self._pos = found + 1
        while True:
            if self._rest >= 0 and not self._read_rest(buffer):
                return False
            if self._name is None:
                eol = self._newline(buffer, self._pos)
                if eol < 0:
                    return False
                whole = _LINE_ASSIGNMENT.match(buffer, self._pos, eol + 1)
                if whole is not None:
                    self._name = bytes(whole.group(1))
                    self._value_start = whole.start(2)
                    self._end_value(buffer, whole.end(2), eol)
                    continue
                if _FUNCTION.fullmatch(buffer, self._pos, eol):
                    self.block_end = self._pos
                    return True
                match = _ASSIGNMENT.match(buffer, self._pos, eol)
                if match is None:
                    _refuse_hidden(buffer, self._pos, eol)
                    self._pos = eol + 1
                    continue
                self._name = bytes(match.group(1))
                self._value_start = self._value_end = match.end()
            # The value: go on from the last stop, which is never inside an escape.
            read = _VALUE.match(buffer, self._value_end)
            assert read is not None  # it matches the empty string
            stop = read.end()
            if stop >= len(buffer) or buffer[stop] != 0x22:  # no closing quote yet
                self._value_end = stop
                return False
            eol = self._newline(buffer, stop)
            if eol < 0:
                self._value_end = stop
                return False
            self._end_value(buffer, stop, eol)

    def _end_value(self, buffer: bytearray, stop: int, eol: int) -> None:
        """The value's quote closed at ``stop``, on a line that ends at ``eol``: keep
        the variable, or start on the rest of its line when a quote, a backslash that
        joins the next line or, for a used variable, other text follows it."""
        name = self._name
        assert name is not None
        after = buffer[stop + 1 : eol]
        found = None
        if any(quote in after for quote in (b'"', b"'", b"`")):
            found = "a quote"
        elif _joins_the_next(buffer, stop + 1, eol):
            found = "a joined line"
        elif name in _USED and _VALUE_ONLY.fullmatch(after) is None:
            found = "text"
        if found is not None:
            if name in _USED and name not in _SHOWN:
                raise CorruptionError(
                    f"makeself header: {found} after the value of {_shown(name)}"
                )
            self._rest = self._part = self._at = stop + 1
            self._quote = 0
            self._word = None
            self._word_ended = self._settled = False
            if name in _SHOWN:
                self._word = bytearray(_undone(buffer[self._value_start : stop]))
            return
        # makeself writes ``; export USER_PWD`` after one value.
        _refuse_hidden(after, 0, len(after))
        if name in _USED:
            self._keep(name, _undone(buffer[self._value_start : stop]))
        self._name = None
        self._pos = eol + 1

    def _read_rest(self, buffer: bytearray) -> bool:
        """Read on in the rest of a line, up to the newline outside quotes that ends
        it; ``True`` once it has ended."""
        name = self._name
        assert name is not None
        while True:
            if self._quote:
                if self._quote == 0x22:
                    read = _VALUE.match(buffer, self._at)
                    assert read is not None  # it matches the empty string
                    end = read.end()
                else:
                    end = buffer.find(self._quote, self._at)
                    end = len(buffer) if end < 0 else end
                if end >= len(buffer) or buffer[end] != self._quote:
                    self._at = end
                    return False
                if self._word is not None and not self._settled:
                    part = buffer[self._part : end]
                    if self._word_ended:
                        self._word = None  # a command's word
                    else:
                        self._word += _undone(part) if self._quote == 0x22 else part
                self._quote = 0
                self._part = self._at = end + 1
                continue
            eol = self._newline(buffer, self._at)
            if eol < 0:
                return False
            if buffer[self._at] == 0x23:
                if _starts_a_word(buffer, self._at):
                    self._at = eol  # a comment
                    continue
                if self._word is not None and not self._settled:
                    self._word += b"#"
                self._at += 1
                continue
            # With the newline, which it takes only after a backslash.
            read = _BARE.match(buffer, self._at, eol + 1)
            assert read is not None  # it matches the empty string
            end = read.end()
            self._add_bare(buffer[self._at : end])
            self._at = end
            if end > eol:
                continue  # a line that a backslash joins to the next
            if buffer[end] in b"\"'":
                self._quote = buffer[end]
                self._part = self._at = end + 1
                continue
            if end < eol:
                raise CorruptionError(
                    f"makeself header: after the value of {_shown(name)} comes shell "
                    f"syntax this reader does not read: {_shown(bytes(buffer[end : end + 2]))}"
                )
            _refuse_hidden(buffer, self._rest, eol)
            if self._word is not None:
                self._keep(name, bytes(self._word))
            self._rest = -1
            self._name = None
            self._pos = eol + 1
            return True

    def _add_bare(self, part: bytearray) -> None:
        """Take text outside quotes, whole escapes only: more of the value's word, or
        what tells whether the shell keeps the value once that word has ended."""
        if self._word is None or self._settled:
            return
        start = 0
        if not self._word_ended:
            read = _WORD_REST.fullmatch(part)
            assert read is not None  # a backslash always has its byte
            self._word += re.sub(
                rb"\\(.)", _unescape_one, read.group(1), flags=re.DOTALL
            )
            start = read.start(2)
            self._word_ended = start < len(part)
        gap = _WORD_GAP.match(part, start)
        assert gap is not None  # it matches the empty string
        after = part[gap.end() : gap.end() + 1]
        if after and after in b";#":
            self._settled = True
        elif after:
            self._word = None

    def _newline(self, buffer: bytearray, start: int) -> int:
        """The next newline from ``start``, or -1. The searches start in order, so
        the bytes an earlier one passed over are not searched again."""
        found = _find_newline(buffer, max(start, self._searched))
        self._searched = len(buffer) if found < 0 else found
        return found

    def _keep(self, name: bytes, value: bytes) -> None:
        if name in self.variables:
            raise CorruptionError(f"makeself header assigns {_shown(name)} twice")
        self.variables[name] = value


def _joins_the_next(buffer: bytearray, start: int, eol: int) -> bool:
    """Whether a backslash joins the bare text ``buffer[start:eol]`` to the next line.
    One that ends a comment does not. Text ``_BARE`` stops in counts as joined, which
    ``_read_rest`` refuses for its syntax."""
    if buffer[eol - 1] != 0x5C:
        return False
    read = _BARE.match(buffer, start, eol + 1)
    return read is not None and read.end() != eol


def _starts_a_word(buffer: bytearray, at: int) -> bool:
    """Whether a word can start at ``at``, outside quotes, looking back over the
    backslash-newlines that join its line to the ones before."""
    while buffer[at - 2 : at] == b"\\\n":
        at -= 2
    if buffer[at - 1] not in _WORD_START:
        return False
    escapes = 0
    while buffer[at - 2 - escapes] == 0x5C:
        escapes += 1
    return escapes % 2 == 0


def _undone(raw: bytes | bytearray) -> bytes:
    """A double-quoted part's text, its escapes undone."""
    return _ESCAPE.sub(_unescape_one, bytes(raw))


def _refuse_hidden(line: bytes | bytearray, start: int, end: int) -> None:
    """Refuse ``line[start:end]``, text the parse skips, when it assigns a variable
    the reader uses."""
    found = _HIDDEN_ASSIGNMENT.search(line, start, end)
    if found is not None:
        raise CorruptionError(
            f"makeself header assigns {_shown(found.group(1))} where this reader "
            "does not read it"
        )


# The header's newline searches, each over ``buffer[start:]``.
def _find_newline(buffer: bytearray, start: int) -> int:
    return buffer.find(b"\n", start)


def _rfind_newline(buffer: bytearray, start: int) -> int:
    return buffer.rfind(b"\n", start)


def _unescape_one(match: re.Match[bytes]) -> bytes:
    escaped = match.group(1)
    return b"" if escaped == b"\n" else escaped


class _LineCounter:
    """The offset after a buffer's ``lines``-th newline, counted as the buffer grows."""

    def __init__(self) -> None:
        self._counted = 0  # newlines before ``_pos``
        self._pos = 0

    def after(self, buffer: bytearray, lines: int) -> int | None:
        """That offset, or ``None`` while ``buffer`` holds fewer newlines."""
        new = buffer.count(b"\n", self._pos)
        if self._counted + new < lines:
            self._counted += new
            self._pos = len(buffer)
            return None
        pos = self._pos
        for _ in range(lines - self._counted):
            pos = buffer.index(b"\n", pos) + 1
        return pos


def _unescape(raw: bytes) -> bytes:
    """A double-quoted word's text: ``\\X`` is ``X`` for the four escapable bytes."""
    return re.sub(rb'\\([$`"\\])', rb"\1", raw)


def _decoders(command: bytes, decrypt: bytes) -> tuple[StreamFormat, str | None]:
    """The payload's compressor and its encoding or cipher, from the command the
    script pipes it through and ``decrypt_cmd``."""
    command = b" ".join(command.split())
    decrypt = b" ".join(decrypt.split())
    if command in _OLD_BASE64:
        return StreamFormat.UNCOMPRESSED, "base64"
    if command in _OLD_GPG:
        return StreamFormat.UNCOMPRESSED, "gpg"
    if _OLD_OPENSSL.fullmatch(command):
        return StreamFormat.UNCOMPRESSED, "openssl"
    compressor = _COMPRESSORS.get(command)
    if compressor is None and _BZIP3.fullmatch(command):
        compressor = StreamFormat("bz3")
    if compressor is None:
        raise UnsupportedFeatureError(
            f"makeself payload decompressed with {_shown(command)}, which archivey "
            "does not read"
        )
    if not decrypt:
        return compressor, None
    if decrypt == _BASE64:
        return compressor, "base64"
    if _OPENSSL.fullmatch(decrypt):
        return compressor, "openssl"
    if decrypt.startswith(b"gpg "):
        return compressor, "gpg"
    raise UnsupportedFeatureError(
        f"makeself payload decrypted with {_shown(decrypt)}, which archivey does not "
        "read"
    )


def _required(variables: dict[bytes, bytes], name: bytes) -> bytes:
    value = variables.get(name)
    if value is None:
        raise CorruptionError(f"makeself header has no {name.decode()} variable")
    return value


# Digits a count, size or checksum may have (:func:`_number` has the reason).
_MAX_DIGITS = 40


# One whitespace-separated entry of a list variable, as ``bytes.split()`` splits.
_TOKEN = re.compile(rb"[^ \t\n\r\f\v]++")


def _token_count(value: bytes) -> int:
    """How many entries ``value.split()`` would give, without building them."""
    return sum(1 for _ in _TOKEN.finditer(value))


def _number(raw: bytes, what: str) -> int:
    text = raw.strip()
    if not text.isdigit():
        raise CorruptionError(f"makeself header: {what} {_shown(raw)} is not a number")
    # ``int()`` raises a bare ``ValueError`` past 4 300 digits, and no count, size or
    # CRC comes near this many.
    if len(text) > _MAX_DIGITS:
        raise CorruptionError(
            f"makeself header: {what} states a number of {len(text)} digits"
        )
    return int(text)


def _hex(raw: bytes, what: str, length: int) -> bytes:
    if len(raw) != length or not all(c in b"0123456789abcdefABCDEF" for c in raw):
        raise CorruptionError(
            f"makeself header: {what} {_shown(raw)} is not {length} hexadecimal digits"
        )
    return raw.lower()


def _shown(raw: bytes) -> str:
    """Header text, quoted for a message that escapes itself (no ``!r``: the
    exception escapes control characters already)."""
    return "'" + raw.decode("utf-8", "backslashreplace") + "'"


# Payloads ----------------------------------------------------------------------------


def _count_mismatch(name: bytes, listed: int, payloads: int) -> str:
    return (
        f"makeself header: {name.decode()} lists {listed} "
        f"value{'' if listed == 1 else 's'} for {payloads} "
        f"payload{'' if payloads == 1 else 's'}"
    )


def _digests_for(header: _Header, index: int) -> _Digests:
    """The hashers for the digests the header states for payload ``index``."""
    digests = _Digests()
    if header.crcs[index] != _NO_CRC:
        digests.crc = _Cksum()
        digests.hashers.append(digests.crc)
    if header.md5s[index] != _ZERO_MD5:
        digests.md5 = hashlib.md5(usedforsecurity=False)
        digests.hashers.append(digests.md5)
    if index < len(header.shas) and header.shas[index] != _ZERO_SHA:
        digests.sha = hashlib.sha256()
        digests.hashers.append(digests.sha)
    return digests


def _mismatch(header: _Header, index: int, digests: _Digests) -> str | None:
    """What does not match among payload ``index``'s digests, or ``None``."""
    wrong = []
    if digests.crc is not None and digests.crc.value() != header.crcs[index]:
        wrong.append("CRC")
    if (
        digests.md5 is not None
        and digests.md5.hexdigest() != header.md5s[index].decode()
    ):
        wrong.append("MD5")
    if (
        digests.sha is not None
        and digests.sha.hexdigest() != header.shas[index].decode()
    ):
        wrong.append("SHA-256")
    if not wrong:
        return None
    verb = "does" if len(wrong) == 1 else "do"
    return (
        f"makeself payload {index + 1}: its {' and '.join(wrong)} {verb} not match "
        "the header's"
    )


# The bit order of each byte reversed: POSIX cksum is CRC-32 with the bits taken
# most significant first, which binascii.crc32 (least significant first) computes
# over the reversed bytes.
_REVERSED = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))


def _reverse32(value: int) -> int:
    return int(f"{value:032b}"[::-1], 2)


class _Cksum:
    """The POSIX ``cksum`` CRC: CRC-32 (polynomial 0x04C11DB7) MSB first, from 0,
    over the data and then its length (least significant byte first, as few bytes as
    it takes), inverted."""

    def __init__(self) -> None:
        # binascii.crc32's running value for a register that starts at 0.
        self._state = 0xFFFFFFFF
        self._length = 0

    def update(self, data: bytes) -> None:
        self._state = binascii.crc32(data.translate(_REVERSED), self._state)
        self._length += len(data)

    def value(self) -> int:
        length = self._length
        tail = bytearray()
        while length:
            tail.append(length & 0xFF)
            length >>= 8
        state = binascii.crc32(bytes(tail).translate(_REVERSED), self._state)
        return _reverse32(state ^ 0xFFFFFFFF) ^ 0xFFFFFFFF


class _Payload(ReadStream):
    """One payload's bytes as stored, fed to its digests as they are read: first what
    the header read left over, then the archive's next bytes."""

    def __init__(
        self,
        pending: _Pending,
        stream: ForwardStream,
        size: int,
        hashers: list[Any],
        index: int,
    ) -> None:
        super().__init__()
        self._pending = pending
        self._stream = stream
        self._left = size
        self._hashers = hashers
        self._index = index
        self._taken: BinaryIO | None = None

    @override
    def read(self, n: int = -1, /) -> bytes:
        return self._next(n)

    def _next(self, n: int) -> bytes:
        """Up to ``n`` of the payload's next bytes, fed to its digests."""
        want = min(n, self._left)
        if want == 0:
            return b""
        pending = self._pending.data
        if pending:
            data = pending[:want]
            self._pending.data = pending[want:]
        else:
            if self._taken is None:
                self._taken = self._stream.take(self._left)
            data = self._taken.read(want)
            if not data:
                raise TruncatedError(
                    f"makeself payload {self._index + 1} ends {self._left} bytes "
                    "short of the size the header states"
                )
        for hasher in self._hashers:
            hasher.update(data)
        self._left -= len(data)
        return data

    def drain(self) -> None:
        """Read what the TAR reader left of the payload, for its digests."""
        # Not ``read``: the TAR reader may have closed this stream by now.
        while self._next(_READ_SIZE):
            pass


_BASE64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
_NOT_BASE64 = bytes(sorted(set(range(256)) - set(_BASE64_ALPHABET)))


_SALTED = b"Salted__"
_PBKDF2_ROUNDS = 10000  # openssl enc's -iter default
_AES_BLOCK = 16
_KEY_IV = 32 + _AES_BLOCK


class _Key(NamedTuple):
    """An AES-256-CBC key and IV that openssl derived from a password and salt."""

    key: bytes
    iv: bytes


class _Decryptor(Protocol):
    """What ``cryptography``'s CBC decryptor gives: plain text for each whole block
    fed so far, and a ``ValueError`` from ``finalize`` when a part block is left."""

    def update(self, data: bytes) -> bytes: ...

    def finalize(self) -> bytes: ...


def _decryptor(key: _Key) -> _Decryptor:
    """An AES-256-CBC decryptor, with no padding removed. ``cryptography`` is
    imported here, after ``ReaderContext.require_library`` found it usable."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    return Cipher(algorithms.AES(key.key), modes.CBC(key.iv)).decryptor()


@dataclass(frozen=True)
class _Cipher:
    """How makeself ran ``openssl enc -aes-256-cbc`` over a payload: the key
    derivation and its digests, and whether the output is base64 (``-a``).

    openssl derives the key and IV from the password and the 8-byte salt after
    ``Salted__``: with ``-pbkdf2`` (makeself 2.6.0 and later) by PBKDF2-HMAC-SHA256
    over 10000 rounds, before that by ``EVP_BytesToKey`` with one round. That one
    uses ``-md``'s digest, SHA-256 where makeself passes ``-md sha256``; with
    ``--ssl-no-md`` it is openssl's default, MD5 before openssl 1.1.0 and SHA-256
    since, so both are tried.
    """

    pbkdf2: bool
    digests: tuple[str, ...]
    armored: bool


def _cipher(command: bytes, decrypt: bytes) -> _Cipher:
    """The openssl command of a payload ``_decoders`` named openssl."""
    old = _OLD_OPENSSL.fullmatch(b" ".join(command.split()))
    if old is not None:
        return _Cipher(False, ("sha256",) if old.group(1) else ("md5", "sha256"), True)
    new = _OPENSSL.fullmatch(b" ".join(decrypt.split()))
    assert new is not None
    if new.group(2):
        return _Cipher(True, ("sha256",), False)
    return _Cipher(False, ("sha256",) if new.group(3) else ("md5", "sha256"), False)


def _derive(
    cipher: _Cipher,
    password: bytes,
    salt: bytes,
    charge: Callable[[int], None],
    cache: dict[tuple[bytes, bytes, str], bytes],
) -> Iterator[_Key]:
    """The key and IV for each digest ``cipher`` may have used. A PBKDF2 derivation
    not in ``cache`` is charged first (``ReaderContext.charge_key_derivation``): a
    crafted header may name many payloads, one derivation each, and a second walk
    repeats the first's."""
    for digest in cipher.digests:
        if cipher.pbkdf2:
            material = cache.get((password, salt, digest), b"")
            if not material:
                charge(_PBKDF2_ROUNDS)
                material = hashlib.pbkdf2_hmac(
                    digest, password, salt, _PBKDF2_ROUNDS, _KEY_IV
                )
                cache[password, salt, digest] = material
        else:
            # EVP_BytesToKey, one round: D_i = H(D_{i-1} || password || salt).
            material = b""
            block = b""
            while len(material) < _KEY_IV:
                block = hashlib.new(digest, block + password + salt).digest()
                material += block
        yield _Key(material[:32], material[32:_KEY_IV])


# The first bytes each compressor writes, enough that a wrong key matches by chance
# about once in 2**24 or less often; Unix compress only 2**20 (its flag byte: maxbits
# 9 to 16, block mode or not).
_STARTS: dict[StreamFormat, re.Pattern[bytes]] = {
    StreamFormat.GZIP: re.compile(rb"\x1f\x8b\x08[\x00-\x1f]", re.DOTALL),
    StreamFormat.BZIP2: re.compile(rb"BZh[1-9]"),
    StreamFormat.XZ: re.compile(rb"\xfd7zXZ\x00"),
    StreamFormat.ZSTD: re.compile(rb"\x28\xb5\x2f\xfd"),
    StreamFormat("lz4"): re.compile(rb"\x04\x22\x4d\x18"),
    StreamFormat("lzo"): re.compile(rb"\x89LZO\x00\r\n\x1a\n"),
    StreamFormat("bz3"): re.compile(rb"BZ3v1"),
    # compress: the magic, then a flags byte whose two reserved bits are clear.
    _UNIX_COMPRESS: re.compile(rb"\x1f\x9d[\x09-\x10\x89-\x90]"),
}
_TAR_HEADER = 512


def _probe_length(compressor: StreamFormat) -> int:
    """The ciphertext a password is checked on: one AES block, or a TAR header."""
    return _TAR_HEADER if compressor is StreamFormat.UNCOMPRESSED else _AES_BLOCK


def _starts_payload(plain: bytes, compressor: StreamFormat) -> bool:
    """Whether ``plain`` starts what a payload in ``compressor`` starts with."""
    if compressor is not StreamFormat.UNCOMPRESSED:
        return _STARTS[compressor].match(plain) is not None
    # A TAR header: its checksum field, octal, is the sum of its bytes with the
    # field taken as spaces.
    field = plain[148:156].strip(b" \x00")
    if not field or field.strip(b"01234567"):
        return False
    return int(field, 8) == sum(plain[:148]) + sum(plain[156:_TAR_HEADER]) + 8 * 0x20


def _read_up_to(data: BinaryIO, size: int) -> bytes:
    chunks = []
    while size > 0:
        chunk = data.read(size)
        if not chunk:
            break
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


class _DecodeLayer(io.RawIOBase):
    """A layer under a payload's TAR, which seeks where the stream under it does.

    ``damage`` is what decoding met last. It is raised again on every later read: a
    reader above may take the first raise as a diagnostic (gzip past the TAR's
    end-of-archive marker), and the walk's own read to the end must still see it.

    Under a TAR reader with random access (``under_tar``) the data ends there instead,
    until ``check_to_end``."""

    _ends_at_damage = False
    # The size the header states for ``raw``, when that is a payload's stored bytes with
    # random access: they end with no error where a cut file ends
    # (``ForwardStream.take_watched``).
    raw_size: int | None = None

    def __init__(self, raw: BinaryIO, at: int, index: int) -> None:
        self._raw = raw
        self._index = index
        # The offset in ``raw`` this decodes on from.
        self._raw_at = at
        self._seeks = raw.seekable()
        self._pos = 0
        # Decoded bytes from ``_pos`` on: a view, so that dropping some copies none.
        self._out = memoryview(b"")
        self._ended = False
        self.damage: CorruptionError | None = None
        # The position to decode to again, once a seek raised, or something else than
        # damage (Ctrl-C) stopped a decode part way: nothing else here is right then.
        self._resume_at: int | None = None

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return self._seeks

    @override
    def tell(self) -> int:
        return self._pos if self._resume_at is None else self._resume_at

    @override
    def readinto(self, buffer: Any) -> int:
        self._fill()
        data = self._out[: len(buffer)]
        self._drop(len(data))
        buffer[: len(data)] = data
        return len(data)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        if not self._seeks:
            raise io.UnsupportedOperation("seek")
        before = self.tell()
        try:
            return self._seek(offset, whence)
        except BaseException:
            # Nothing moved, as a ``BufferedReader`` above takes it.
            self._resume_at = before
            raise

    def _seek(self, offset: int, whence: int) -> int:
        if self._resume_at is not None:
            self._recover(self._resume_at)
        if whence == io.SEEK_END:
            self._move(self._go_near_end)
            if self.damage is not None and self._ends_at_damage:
                # The end was not reached, so decode to where the damage ends the data:
                # from the start, since ``_pos`` may be past that place.
                self._move(functools.partial(self._go_near, 0))
            while self._fill():
                self._drop(len(self._out))
            offset += self._pos
        elif whence == io.SEEK_CUR:
            offset += self._pos
        if offset < 0:
            raise ValueError(f"negative seek position {offset}")
        if self.damage is not None or not self._pos <= offset <= self._pos + len(
            self._out
        ):
            self._move(functools.partial(self._go_near, offset))
        while self._pos < offset and self._fill():
            self._drop(min(offset - self._pos, len(self._out)))
        # Past the end when that came first: reads there give nothing.
        self._pos = offset
        return offset

    def under_tar(self, stored: WatchedTake) -> BinaryIO:
        """This over ``stored``, for ``open_nested`` to read with random access."""
        self._ends_at_damage = True
        return stored.over(cast("BinaryIO", self), lambda: self.damage)

    def check_to_end(self) -> None:
        """Decode all that no read or seek decoded yet, and raise the damage in it."""
        self._ends_at_damage = False
        self.seek(0, io.SEEK_END)

    def _move(self, go: Callable[[], None]) -> None:
        try:
            go()
        except CorruptionError as e:
            # In a layer below.
            self._out = memoryview(b"")
            self.damage = e
        else:
            self.damage = None

    def _recover(self, at: int) -> None:
        """Decode to ``at`` again after an interrupted decode or a failed seek."""
        if not self._seeks:
            raise ArchiveyUsageError(
                "this makeself payload cannot continue: a read of it was interrupted, "
                "and its source cannot seek back to decode again what that read took"
            )
        # ``_go_near`` moves in any case while ``_resume_at`` is set.
        self._move(functools.partial(self._go_near, at))
        self._resume_at = None
        try:
            while self._pos < at and self._fill():
                self._drop(min(at - self._pos, len(self._out)))
        except BaseException:
            self._resume_at = at
            raise
        # Past the end when that came first, as in ``_seek``.
        self._pos = at

    def _fill(self) -> bool:
        """Decode on until there is output; ``False`` at the end."""
        if self._resume_at is not None:
            self._recover(self._resume_at)
        if self.damage is None:
            try:
                while not self._out and not self._ended:
                    self._out = memoryview(self._decode(self._read_raw()))
            except CorruptionError as e:
                self._out = memoryview(self._before_damage())
                self.damage = e
        if self.damage is not None and not self._out:
            if self._ends_at_damage:
                return False
            raise self.damage
        return bool(self._out)

    def _drop(self, n: int) -> None:
        self._out = self._out[n:]
        self._pos += n

    def _read_raw(self) -> bytes:
        if self._seeks:
            self._raw.seek(self._raw_at)
            # One read of the layer below: ``read`` gathers more, and drops it when
            # that layer raises. The data would then end at a place that depends on
            # where the reading started.
            data = cast("io.BufferedIOBase", self._raw).read1(_READ_SIZE)
        else:
            data = self._raw.read(_READ_SIZE)
        if not data and self.raw_size is not None and self._raw_at < self.raw_size:
            raise TruncatedError(
                f"makeself payload {self._index + 1} ends "
                f"{self.raw_size - self._raw_at} bytes short of the size the header "
                "states"
            )
        self._raw_at += len(data)
        return data

    def _decode(self, chunk: bytes) -> bytes:
        """``_decode_next``, noting when it was interrupted."""
        try:
            return self._decode_next(chunk)
        except CorruptionError:
            raise
        except BaseException:
            self._resume_at = self.tell()
            raise

    def _decode_next(self, chunk: bytes) -> bytes:
        """The output of ``chunk``, the next of ``raw``, maybe none; sets ``_ended``
        at ``raw``'s end, where ``chunk`` is empty."""
        raise NotImplementedError

    def _before_damage(self) -> bytes:
        """The output of the bytes taken from ``raw`` that ``_decode_next`` still held
        when ``raw`` ended early or was damaged after them."""
        raise NotImplementedError

    def _go_near(self, target: int) -> None:
        """Move to a place at or before ``target`` that decoding can start at, or to
        the end if that is before ``target``. After ``damage`` it is a place before
        the damage."""
        raise NotImplementedError

    def _go_near_end(self) -> None:
        """Move on so that decoding to the end checks all that was not decoded yet."""
        raise NotImplementedError


class _OpenSSLReader(_DecodeLayer):
    """A payload's ``openssl enc`` output decrypted: AES-256-CBC, then the PKCS#7
    padding taken off the last block. ``first`` is the ciphertext already read of
    ``raw``, from offset ``start``.

    CBC decrypts from any block, with the encrypted block before it as the IV."""

    def __init__(
        self, raw: BinaryIO, key: _Key, start: int, first: bytes, index: int
    ) -> None:
        super().__init__(raw, start + len(first), index)
        self._key = key
        self._start = start
        self._decryptor = _decryptor(key)
        # The last decrypted block, held back until the end shows it is the last.
        self._held = self._decryptor.update(first)

    @override
    def _decode_next(self, chunk: bytes) -> bytes:
        if chunk:
            plain = self._held + self._decryptor.update(chunk)
            cut = max(0, len(plain) - _AES_BLOCK)
            self._held = plain[cut:]
            return plain[:cut]
        try:
            last = self._held + self._decryptor.finalize()
        except ValueError as e:
            raise self._cut() from e
        pad = last[-1] if last else 0
        if not 1 <= pad <= _AES_BLOCK or last[-pad:] != bytes([pad]) * pad:
            self._held = b""  # the damaged block itself
            raise CorruptionError(
                f"makeself payload {self._index + 1}: its openssl padding is damaged"
            )
        self._ended = True
        return last[:-pad]

    @override
    def _before_damage(self) -> bytes:
        # Only when the base64 below was cut after the last block does this one have the
        # padding, which then goes out too: nothing tells it from a file's bytes there,
        # and it is past the TAR's end.
        return self._held

    def _cut(self) -> TruncatedError:
        return TruncatedError(
            f"makeself payload {self._index + 1}: its openssl data ends part-way "
            "through a block"
        )

    @override
    def _go_near(self, target: int) -> None:
        block = target // _AES_BLOCK
        at = self._start + block * _AES_BLOCK
        iv = self._key.iv
        if block:
            self._raw.seek(at - _AES_BLOCK)
            # With a byte of the block to decrypt: there is none past the last.
            iv = _read_up_to(self._raw, _AES_BLOCK + 1)
        self._ended = 0 < block and len(iv) <= _AES_BLOCK
        if not self._ended:
            self._decryptor = _decryptor(self._key._replace(iv=iv[:_AES_BLOCK]))
        self._raw_at = at
        self._pos = block * _AES_BLOCK
        self._held = b""
        self._out = memoryview(b"")

    @override
    def _go_near_end(self) -> None:
        size = self._raw.seek(0, io.SEEK_END) - self._start
        if size % _AES_BLOCK:
            raise self._cut()
        self._go_near(size - _AES_BLOCK)


class _Base64Reader(_DecodeLayer):
    """A base64 payload decoded as ``base64 -d -i`` decodes it: bytes outside the
    alphabet (line breaks) are skipped, and text after a padded group of four is
    decoded on, as the start of more base64.

    Since anything may be skipped, no offset tells where the text of another is. The
    reader notes both about every ``_NOTE_SPACING`` as it decodes, and a seek goes on
    from the last note before its target, so all text before the last note was decoded.
    """

    def __init__(self, raw: BinaryIO, index: int) -> None:
        super().__init__(raw, 0, index)
        self._carry = b""
        # The offset here, the offset in ``raw``, and ``_carry`` there.
        self._notes = [(0, 0, b"")]

    @override
    def _decode_next(self, chunk: bytes) -> bytes:
        if not chunk:
            if self._carry:
                raise CorruptionError(
                    f"makeself payload {self._index + 1}: its base64 text ends "
                    "part-way through a group of four characters"
                )
            self._ended = True
            return b""
        text = self._carry + chunk.translate(None, _NOT_BASE64)
        whole = len(text) - len(text) % 4
        try:
            out = _decode_base64(text[:whole])
        except binascii.Error as e:
            raise CorruptionError(
                f"makeself payload {self._index + 1} is not valid base64"
            ) from e
        self._carry = text[whole:]
        end = self._pos + len(out)
        noted, noted_raw, _ = self._notes[-1]
        if self._seeks and (
            end - noted >= _NOTE_SPACING
            # Text that is mostly characters to skip gives little output.
            or self._raw_at - noted_raw >= 4 * _NOTE_SPACING
        ):
            self._notes.append((end, self._raw_at, self._carry))
        return out

    @override
    def _before_damage(self) -> bytes:
        # Two characters of a group of four hold one whole byte, three hold two.
        chars = self._carry.split(b"=")[0]
        return binascii.a2b_base64(chars.ljust(4, b"A"))[: len(chars) * 6 // 8]

    @override
    def _go_near(self, target: int) -> None:
        note = self._notes[bisect_right(self._notes, target, key=itemgetter(0)) - 1]
        if (
            self.damage is None
            and self._resume_at is None
            and note[0] <= self._pos <= target
            and note[1] <= self._raw_at
        ):
            # Decoding on is no further.
            return
        self._pos, self._raw_at, self._carry = note
        self._out = memoryview(b"")
        self._ended = False

    @override
    def _go_near_end(self) -> None:
        self._go_near(self._notes[-1][0])


def _decode_base64(text: bytes) -> bytes:
    """Whole groups of four from the alphabet, decoded; a group with padding ends a
    run, and the next group starts another (``binascii`` alone would drop the rest).
    Padding that is not at the end of its group is damage."""
    if b"=" not in text:
        return binascii.a2b_base64(text, strict_mode=True)
    out = []
    start = 0
    while (pad := text.find(b"=", start)) >= 0:
        end = pad - pad % 4 + 4
        out.append(binascii.a2b_base64(text[start:end], strict_mode=True))
        start = end
    out.append(binascii.a2b_base64(text[start:], strict_mode=True))
    return b"".join(out)


class MakeselfHandler(SequentialFormatHandler):
    """makeself self-extracting archives (``.run`` installers)."""

    format = ArchiveFormat("makeself")
    extra_keys = (
        MakeselfExtra.LABEL,
        MakeselfExtra.SCRIPT,
        MakeselfExtra.TARGET_DIR,
        MakeselfExtra.COMPRESSION,
        MakeselfExtra.ENCRYPTION,
        MakeselfExtra.PAYLOADS,
        MakeselfExtra.SIGNED,
    )
    magic = (Magic(0, MAGIC),)
    uses_encoding = True
    # openssl payloads take password= (``MakeselfReader._decrypt``).
    supports_password = True

    @override
    def open_sequential(self, context: ReaderContext) -> MakeselfReader:
        return MakeselfReader(context)
