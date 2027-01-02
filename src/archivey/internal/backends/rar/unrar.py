"""CLI wrapper around RARLAB ``unrar`` / ``rar`` for member **payload** bytes.

No RAR structure knowledge beyond argv safety — metadata/listing is
:mod:`.parser`. Locates a RARLAB decompressor on ``PATH`` (``unrar`` first,
then the trialware writer ``rar``; not ``unrar-free`` / ``unar`` / ``7z``), or on
Windows in WinRAR's Program Files folder, and
spawns ``<binary> p`` with the password on stdin (bare ``-p``, secret not in
argv) and optional ``-n./member`` include masks. Never ``x`` / extract-to-disk.

:mod:`.reader` calls :func:`open_unrar_p` for every member read and solid pass
that runs ``unrar``, and :func:`decompress_rar3_blob` for a compressed RAR 1.5-4
comment. :func:`find_rarlab_unrar` is the 6.0 banner probe: :func:`open_unrar_p`
runs it before each spawn, :mod:`.reader` runs it to resolve
``RarDecompressor.AUTO``, and ``format_availability`` runs it through
:func:`rarlab_unrar_missing`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from archivey.exceptions import (
    PackageNotInstalledError,
    ReadError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.rar.crypto import (
    _normalize_password_utf8,
    _normalize_password_utf16le,
)
from archivey.internal.backends.rar.headers import _RAR3_FILE_PASSWORD, _RAR3_M0
from archivey.internal.backends.rar.rar3 import (
    _RAR3_FILE,
    _RAR3_FILE_SALT,
    _RAR3_LONG_BLOCK,
    _S_FILE_HDR,
    RAR3_MAX_COMMENT_SIZE,
)
from archivey.internal.backends.rar.synthetic import (
    _rar3_block,
    main_header,
    signature,
)
from archivey.internal.external.cli import (
    Banner,
    CliToolFinder,
    spawn_for_stdout,
    terminate_process,
)
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.terminal import display_path, quoted
from archivey.types import MissingComponent

# Inclusive major.minor floor. ``-n`` glob demux and ``-ver`` were checked
# against RARLAB unrar 6.02, 6.12, 6.24, and 7.00 (RAR data tests plus
# ``scripts/investigations/exploration/rar_unrar_input_matrix.py``). On 7.00, ``rar p``
# matched ``unrar p`` on the argv archivey actually spawns. 5.91 passed those
# tests too, but hangs on an anonymous-fd multi-volume probe that 6.12+
# exits 3 on — a path archivey does not use. Floor is 6.0 so Debian 12 /
# Ubuntu 22.04 apt packages work; 5.x is still refused. Parsed from the
# identification banner, not from a second spawn.
_UNRAR_VERSION_FLOOR: tuple[int, int] = (6, 0)
# The first ``unrar`` version rolling volumes were measured on.
_ROLLING_VOLUMES_FLOOR: tuple[int, int] = (7, 0)
# Prefer the freeware reader. The writer is the same vendor's decompressor
# under a different PATH name (Ubuntu ``apt install rar`` Suggests ``unrar``
# and does not put ``unrar`` on PATH).
_RARLAB_BINARY_NAMES: tuple[str, ...] = ("unrar", "rar")
# On Windows, WinRAR's installer puts both programs in its own folder and does not
# add that folder to PATH, so the finder also looks there when PATH has no usable
# program. The variables name the 64-bit and the 32-bit Program Files folders;
# writing there needs administrator rights.
_ON_WINDOWS = sys.platform == "win32"
_WINRAR_EXE_NAMES: tuple[str, ...] = ("UnRAR.exe", "Rar.exe")
_WINDOWS_PROGRAM_FILES_VARS: tuple[str, ...] = (
    "ProgramW6432",
    "ProgramFiles",
    "ProgramFiles(x86)",
)
# Bound the digit runs: an unbounded run then ``int()`` raises ``ValueError``
# past CPython's 4300-digit limit, and that must not cross ``open_archive``.
# ``[0-9]`` and ``[ \t]``, not ``\d`` and ``\s``: those match Unicode digits and
# spaces, and ``\s`` also a newline, which would pair a token with a version on the
# next line (``tests/test_src_regex_ascii.py`` holds the rule).
# ``(?<![A-Za-z])`` so ``RAR`` does not match inside ``UNRAR``.
_UNRAR_VERSION_RE = re.compile(r"(?<![A-Za-z])UNRAR[ \t]+([0-9]{1,4})\.([0-9]{1,4})")
_RAR_VERSION_RE = re.compile(r"(?<![A-Za-z])RAR[ \t]+([0-9]{1,4})\.([0-9]{1,4})")
_UNRAR_TOKEN_RE = re.compile(r"(?<![A-Za-z])UNRAR(?![A-Za-z])")
_RAR_TOKEN_RE = re.compile(r"(?<![A-Za-z])RAR(?![A-Za-z])")


# ``rar`` / ``unrar`` prepend ``switches=`` from ``~/.rarrc`` / ``~/.unrarrc``.
# Archivey builds a complete argv; ``-cfg-`` keeps those files from injecting
# ``-idq`` (empty identification banner) or ``-x`` (empty ``p`` pipe).
_RAR_DISABLE_CONFIG = "-cfg-"

# Appended to every refusal of a member unrar cannot be pointed at. unar
# addresses entries by index, so none of those reasons apply to it.
UNAR_BY_POSITION_HINT = (
    "Set RarOptions.decompressor to 'unar' to read it by position instead."
)

_NOT_INSTALLED_MSG = (
    "RARLAB unrar or rar is required to read RAR member data, but neither was found "
    "on PATH or, on Windows, in WinRAR's folder under Program Files (or the one found "
    "is not a RARLAB binary). Install RARLAB unrar or rar 6.0 or later and put it on "
    "PATH; unrar-free, 7z and 7zz are not substitutes. With "
    "RarOptions.decompressor 'auto' or 'unar', a unar 1.10 or later that "
    "passes archivey's RAR5 check reads most RAR data too; Debian and Ubuntu packages "
    "before 1.10.8+ds1-10 fail that check and are not used."
)


def _parse_unrar_banner(text: str) -> Banner:
    """Classify a banner already captured by the identification probe.

    RARLAB ``unrar`` prints ``UNRAR x.yy … Alexander Roshal``. The trialware
    writer prints ``RAR x.yy … Alexander Roshal`` (often with ``Trial version``).
    A ``RAR`` token must not match inside ``UNRAR``.
    """
    if "Alexander Roshal" not in text and "RARLAB" not in text:
        return Banner(identified=False, version=None)
    if _UNRAR_TOKEN_RE.search(text) is None and _RAR_TOKEN_RE.search(text) is None:
        return Banner(identified=False, version=None)
    match = _UNRAR_VERSION_RE.search(text) or _RAR_VERSION_RE.search(text)
    if match is None:
        return Banner(identified=True, version=None)
    return Banner(
        identified=True,
        version=(int(match.group(1)), int(match.group(2))),
    )


def program_path(value: str | os.PathLike[str] | None) -> str | None:
    """A config program path as the ``str`` the finders take (the config stores one).

    The fields hold a ``str`` once constructed, but are annotated wider so that passing
    a ``Path`` type-checks at construction; this narrows the annotation back.
    """
    return None if value is None else os.fspath(value)


def rarlab_unrar_missing(program: str | None = None) -> tuple[MissingComponent, ...]:
    """What ``format_availability(RAR)`` names when no usable RARLAB program is found.

    Without one, RAR still opens and lists, and stored members read natively, so the
    format is PARTIAL. The install hint is the refusal :func:`find_rarlab_unrar`
    raises, so the query and a member read give the same advice: nothing on ``PATH``,
    a lookalike, a RARLAB binary under the 6.0 floor, or one that did not answer the
    probe. The hint names ``unar`` as a way to read most RAR data, but finding one does
    not make RAR FULL: it is a bounded fallback that reads fewer archives.
    """
    try:
        find_rarlab_unrar(program)
    except PackageNotInstalledError as exc:
        return exc.missing
    return ()


def winrar_install_candidates() -> list[str]:
    """``UnRAR.exe`` then ``Rar.exe`` in each Program Files ``WinRAR`` folder that has them.

    Empty off Windows. Only files that exist are listed; the caller still probes
    each one's banner, as it does a ``PATH`` hit.
    """
    if not _ON_WINDOWS:
        return []
    folders: list[str] = []
    for var in _WINDOWS_PROGRAM_FILES_VARS:
        base = os.environ.get(var)
        if base:
            folders.append(os.path.join(base, "WinRAR"))
    found: list[str] = []
    seen: set[str] = set()
    for exe in _WINRAR_EXE_NAMES:
        for folder in folders:
            candidate = os.path.abspath(os.path.join(folder, exe))
            key = os.path.normcase(candidate)
            if key in seen:
                continue
            seen.add(key)
            if os.path.isfile(candidate):
                found.append(candidate)
    return found


_unrar_finder = CliToolFinder(
    display_name="RARLAB unrar or rar",
    component="unrar",
    names=_RARLAB_BINARY_NAMES,
    # Looked up at call time, so a test can replace the module function.
    fallback_candidates=lambda: winrar_install_candidates(),
    probe_args=(_RAR_DISABLE_CONFIG,),
    parse_banner=_parse_unrar_banner,
    version_floor=_UNRAR_VERSION_FLOOR,
    install_hint="Install RARLAB unrar or rar 6.0 or later and put it on PATH.",
    not_found=_NOT_INSTALLED_MSG,
    setting="RarOptions.unrar_path",
)


def find_rarlab_unrar(program: str | None = None) -> str:
    """Return path to RARLAB ``unrar`` or ``rar`` 6.0+, or raise PackageNotInstalledError.

    ``unrar`` wins when both names resolve to a usable binary. A lookalike or
    too-old ``unrar`` does not hide a usable ``rar``. ``PATH`` comes first; on
    Windows, WinRAR's own folder is tried after it (:func:`winrar_install_candidates`).
    A ``which`` miss is kept for at most a few seconds, while ``PATH`` and its folders
    are unchanged. Spawn sites still only run ``p`` (see :func:`open_unrar_p`).

    ``program`` is ``RarOptions.unrar_path``: when set, it is the only binary
    tried, neither ``PATH`` nor the WinRAR folder is searched, and it is held to the
    same identification and version floor.
    """
    return _unrar_finder.find(purpose="to read RAR member data", program=program)


def unrar_reads_rolling_volumes(program: str | None = None) -> bool:
    """Whether the ``unrar`` archivey runs reads rolling volumes (:mod:`.rolling`).

    Measured on ``unrar`` 7.00 and later only. 6.x has the same ``-vp`` code in its
    source, but no 6.x binary has been run against rolling volumes, so it keeps the
    whole copy. Raises what :func:`find_rarlab_unrar` raises.
    """
    version = _unrar_finder.version_of(find_rarlab_unrar(program))
    return version is not None and version >= _ROLLING_VOLUMES_FLOOR


def _password_arg(password: str | bytes | None) -> str:
    """Return the ``unrar`` password switch.

    Empty/absent → ``-p-`` (no password). Otherwise bare ``-p``; the password itself
    is written to the child's stdin (see :func:`open_unrar_p`) so it never appears in
    ``argv`` / ``/proc/<pid>/cmdline``.
    """
    if password is None or password == b"" or password == "":
        return "-p-"
    return "-p"


def _password_stdin_bytes(password: str | bytes, *, rar5: bool) -> bytes:
    """Encode a password for ``unrar``'s stdin, refusing one it would silently cut.

    What is sent is the password the native path hashes
    (:func:`rar.crypto._normalize_password_utf16le`): its first 127 UTF-16 code
    units, written as UTF-8. ``unrar`` truncates as well (measured on 7.00: a RAR5 archive whose
    password is 127 characters decrypts with 100 000 more appended), but its
    ``wchar_t`` is not UTF-16 on every platform, so its count may differ once a
    character outside the BMP is involved; it is handed the already-truncated
    string so the two paths cannot disagree. The truncation also
    bounds what goes into the pipe to a few hundred bytes, far below any pipe
    buffer, so :func:`open_unrar_p` can write it all before reading stdout without
    a deadlock. A password with no Unicode form raises the wrong-password
    ``EncryptionError`` the native path raises for it.

    A password whose 127-unit cut falls inside a surrogate pair has no UTF-8 form to
    write, and dropping or completing the lone half would change it. What that means
    depends on ``rar5``. RAR5 hashes UTF-8, so such a password cannot be the real one:
    it is the wrong-password ``EncryptionError`` the native RAR5 path raises. RAR 1.5-4
    hashes the UTF-16LE units directly, so the native path accepts exactly this
    password and a header CRC can prove it right; here the limit is ``unrar``'s stdin,
    not the password, so it is an ``UnsupportedFeatureError``.

    ``unrar`` reads the password as a single line that ends at the first newline or
    NUL, and discards the rest. Measured against RARLAB ``rar`` 7.00: an archive
    whose password is ``ab`` decrypts when ``"ab\\nXX"`` is supplied, and a RAR4
    member whose password is ``password`` decrypts with ``"password\\x00zz"``.
    That is a wrong password accepted, and nothing downstream can tell. The native
    header path (:func:`rar.crypto._rar3_s2k` / :func:`~rar.crypto._rar5_s2k`)
    hashes past a newline or NUL, so the same argument would also mean two
    different things on the two paths. Refuse it instead of clamping it.
    """
    if rar5:
        raw = _normalize_password_utf8(password)
    else:
        wstr = _normalize_password_utf16le(password)
        try:
            raw = wstr.decode("utf-16le").encode("utf-8")
        except UnicodeDecodeError:
            raise UnsupportedFeatureError(
                "This password cannot be passed to unrar: RAR uses only its first 127 "
                "UTF-16 code units, that limit falls inside a character, and unrar "
                "reads the password from stdin as text, which cannot carry half a "
                "character."
            ) from None
    if b"\n" in raw or b"\r" in raw:
        raise UnsupportedFeatureError(
            "A password containing a line break cannot be passed to unrar: it reads "
            "the password as one line and would silently use only the part before "
            "the break."
        )
    if b"\0" in raw:
        raise UnsupportedFeatureError(
            "A password containing a NUL character cannot be passed to unrar: it "
            "would silently use only the part before the NUL."
        )
    return raw


def _member_include_switch(member: str) -> str | bytes:
    """Build a safe ``unrar`` include-mask switch for one member name.

    A hostile archive can name a member like a switch (``-inul``) or an ``@listfile``
    argument; passed positionally those are mis-parsed by ``unrar`` (a switch, or a
    read of an attacker-chosen local file). Passing the name as the value of the ``-n``
    include-mask switch, prefixed with ``./``, neutralizes both: the leading ``-`` is
    not a switch (it is inside ``-n``) and the leading ``@`` is not a listfile (the
    value starts with ``.``). ``./`` also anchors the mask to the exact archive path
    rather than matching the basename at any depth.

    The reader sends only names with no ``*`` or ``?``: a placeholder (``m0``) in a
    synthetic archive, or a plain name that selects one member of the original
    (``RarReader._plain_mask``).
    """
    if sys.platform != "win32":
        # UTF-8 whatever this process's filesystem encoding is: the child runs
        # under a UTF-8 locale (:func:`_unrar_env`) and decodes argv with it.
        return b"-n./" + member.encode("utf-8")
    return "-n./" + member


# Locale names that select UTF-8, tried in order for unrar's environment. glibc
# 2.35+ and musl have ``C.UTF-8`` built in; older Debian-family systems ship
# ``C.utf8``; macOS has ``en_US.UTF-8``.
_UTF8_LOCALE_NAMES: tuple[str, ...] = ("C.UTF-8", "C.utf8", "en_US.UTF-8", "en_US.utf8")
# ``LC_ALL_MASK`` for ``newlocale``: every category bit. glibc refuses bits it does
# not define, so the value is per C library; musl ignores bits past its own.
_LC_ALL_MASK_LINUX = 8127
_LC_ALL_MASK_BSD = 63
_utf8_locale_lock = threading.Lock()
_utf8_locale_probed = False
_utf8_locale: str | None = None


def _probe_utf8_locale() -> str | None:
    """The first of :data:`_UTF8_LOCALE_NAMES` the C library can load, or ``None``.

    Asked with ``newlocale``, which builds a locale object without touching this
    process's own locale, so the probe is thread-safe and spawns nothing.
    """
    if sys.platform.startswith("linux"):
        mask = _LC_ALL_MASK_LINUX
    elif sys.platform == "darwin" or "bsd" in sys.platform:
        mask = _LC_ALL_MASK_BSD
    else:
        return None
    try:
        import ctypes

        libc = ctypes.CDLL(None)
        newlocale = libc.newlocale
        freelocale = libc.freelocale
    except (ImportError, OSError, AttributeError):
        return None
    newlocale.restype = ctypes.c_void_p
    newlocale.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)
    freelocale.argtypes = (ctypes.c_void_p,)
    for name in _UTF8_LOCALE_NAMES:
        handle = newlocale(mask, name.encode("ascii"), None)
        if handle:
            freelocale(handle)
            return name
    return None


def _utf8_locale_name() -> str | None:
    """:func:`_probe_utf8_locale`, run once per process."""
    global _utf8_locale, _utf8_locale_probed
    with _utf8_locale_lock:
        if not _utf8_locale_probed:
            _utf8_locale = _probe_utf8_locale()
            _utf8_locale_probed = True
        return _utf8_locale


def _unrar_env() -> dict[str, str] | None:
    """The environment for an ``unrar`` child, or ``None`` to inherit this one.

    ``unrar`` converts a Unicode member name and an argv mask to and from multibyte
    text through the C locale. Under ``LC_ALL=C`` (cron, CI, containers) a
    non-ASCII RAR5 name then never matches its own mask, and the read is reported
    truncated. ``LC_ALL`` names a UTF-8 locale instead, which is how the mask is
    encoded. Windows has no such conversion on this path and keeps its environment.
    """
    if sys.platform == "win32":
        return None
    name = _utf8_locale_name()
    if name is None:
        return None
    return {**os.environ, "LC_ALL": name}


def unrar_mask_carries_non_ascii() -> bool:
    """Whether a non-ASCII mask reaches ``unrar`` as the text it was built from.

    On Windows argv is Unicode. On POSIX the mask goes out as UTF-8 and ``unrar``
    reads it through the C locale, so it needs a UTF-8 locale (:func:`_unrar_env`);
    without one a non-ASCII mask never matches its own member.
    """
    return sys.platform == "win32" or _utf8_locale_name() is not None


def unrar_matches_names_as_windows() -> bool:
    """Whether ``unrar`` changes and compares names the way its Windows build does.

    Windows ``unrar`` converts a Unix-host name to NFC (``ConvertToPrecomposed`` in
    ``arcread.cpp``) before it compares it with a mask, and does not convert the
    mask. It compares the directory part of a mask with ``CompareStringW``, which
    ignores some code points (U+00AD, U+200B, ...) and treats canonically
    equivalent sequences as equal. ``rar.reader._plain_unrar_masks`` takes out of
    the plain set every name that is not NFC, and, when any name in the archive has
    a directory that is not printable ASCII, every name with a directory.
    """
    return sys.platform == "win32"


def unrar_expands_wildcards(path: str | Path) -> bool:
    """Whether ``unrar`` reads ``path``, given as the archive, as a wildcard mask.

    ``unrar`` expands ``*`` and ``?`` in an archive name, and ``--`` does not stop
    that: ``rep*.rar`` also opens a ``rep-a.rar`` beside it, and a FIFO that the
    mask matches blocks the open forever. Those are the only two wildcard
    characters (``IsWildcard`` in unrar's ``pathfn.cpp``; ``[`` is literal). On
    Windows it skips the ``\\\\?\\`` long-path prefix before it looks, and a
    Windows name cannot hold either character, so only that prefix is exempt.
    """
    text = str(path)
    if sys.platform == "win32" and text.startswith("\\\\?\\"):
        text = text[4:]
    return "*" in text or "?" in text


# The longest archive path that ``unrar`` is trusted to keep whole: UTF-16 code units
# on Windows, and on POSIX also bytes of the name as it reaches the filesystem. unrar
# 6.x copies the archive argument into ``wchar ArcName[NM]`` with NM 2048
# (``cmddata.cpp`` and ``extract.cpp``, unrarsrc 6.2.12), and ``wchar_t`` is UTF-16 on
# Windows. On POSIX ``File::Open`` converts the name back to bytes in ``char
# NameA[NM]`` (``WideToChar``, ``file.cpp``), so a non-ASCII path is cut at 2047
# bytes, which can be far fewer characters (measured on 6.24: a CJK path of 708 units
# and 2068 bytes opened a file at its 2046-byte prefix). Either way unrar opens
# whatever file the cut path names. Half of NM leaves margin for a path unrar makes
# absolute or derives a next volume name from.
_UNRAR_ARCHIVE_PATH_MAX = 1024

# The longest absolute archive path, in UTF-16 units, that Windows hands to ``unrar``
# with no working directory: 6.x keeps NM - 1 = 2047 units of ``ArcName`` (above),
# less room for a next volume name. A staged name is ``archive.part1.rar`` or
# ``archive.rar``, and the longest it grows to is ``archive.part999999.rar`` (the
# reader caps volumes at 999 999): 16 units cover that.
_UNRAR_WINDOWS_ARCHIVE_PATH_KEPT = 2047 - 16


# The longest member name, in UTF-16 code units, that ``unrar`` keeps whole when it
# compares it with a ``-n`` mask. ``unrar`` cuts a stored name to a fixed buffer, but
# the mask is the full argument, so a longer name matches no mask, and two names that
# share the kept prefix match one. 6.x keeps NM - 1 = 2047 ``wchar_t`` units of the
# name and of each mask (``FileName[NM]`` in ``headers.hpp``, ``CurMask[NM]`` in
# ``cmdfilter.cpp``, unrarsrc 6.2.12), and the mask carries a ``./`` prefix, so 2045
# units of name fit. 7.00 keeps 65 536 characters of both (measured on Linux: a
# 65 536-character name read alone through ``-n./<name>``, a 65 537-character one
# matched nothing), but the mask must also reach it as one argument: a Windows
# command line holds 32 767 units in all, and Linux refuses one argument over 128 KiB
# (``MAX_ARG_STRLEN``) with E2BIG. 16 384 units leave the rest of the Windows command
# line half of it, and are at most 49 152 bytes of UTF-8. ``wchar_t`` is UTF-16 on
# Windows, so the count is in UTF-16 units, which is never fewer than code points.
_UNRAR6_PLAIN_NAME_MAX = 2047 - len("./")
_UNRAR7_PLAIN_NAME_MAX = 16384


def unrar_plain_name_max(program: str | None = None) -> int:
    """The longest name, in UTF-16 units, a mask on the ``unrar`` that reads next
    selects whole (see ``_UNRAR6_PLAIN_NAME_MAX``).

    Taken from the banner version :func:`find_rarlab_unrar` probed for ``program``
    (``RarOptions.unrar_path``, or ``None`` to search). When no usable
    ``unrar`` is found, or its version did not parse, the 6.x bound applies: it is
    the smaller one, and the read that follows fails on the missing program anyway.
    """
    try:
        path = find_rarlab_unrar(program)
    except PackageNotInstalledError:
        return _UNRAR6_PLAIN_NAME_MAX
    version = _unrar_finder.version_of(path)
    if version is not None and version >= (7, 0):
        return _UNRAR7_PLAIN_NAME_MAX
    return _UNRAR6_PLAIN_NAME_MAX


def unrar_may_cut_archive_path(path: str | Path) -> bool:
    """Whether ``path`` is too long to hand to ``unrar`` as the archive.

    Measured as an absolute path, so a short relative path in a deep working
    directory counts at its full length: in UTF-16 units, and on POSIX also in the
    bytes ``os.fsencode`` gives, which is what ``unrar`` 6.x cuts there.
    """
    text = os.path.abspath(path)
    size = len(text.encode("utf-16-le", "surrogatepass")) // 2
    if sys.platform != "win32":
        size = max(size, len(os.fsencode(text)))
    return size > _UNRAR_ARCHIVE_PATH_MAX


def unrar_needs_staged_name(path: str | Path) -> bool:
    """Whether ``path`` must be staged under a fixed name before ``unrar`` reads it.

    On POSIX ``unrar`` gets the file's name alone, started in its directory
    (:func:`_unrar_archive_argument`), so only the name counts: one ``unrar``
    would expand (:func:`unrar_expands_wildcards`), or one too long to keep. On
    Windows it gets the whole path, so a wildcard or a cut anywhere in it counts
    (:func:`unrar_may_cut_archive_path`).
    """
    if sys.platform == "win32":
        return unrar_expands_wildcards(path) or unrar_may_cut_archive_path(path)
    name = os.path.basename(path)
    return unrar_expands_wildcards(name) or len(os.fsencode(name)) > (
        _UNRAR_ARCHIVE_PATH_MAX
    )


def _unrar_archive_argument(archive_path: str | Path) -> tuple[str, str | None]:
    """The archive argument for ``unrar``, and the directory to start it in.

    On POSIX ``unrar`` always starts in the archive's directory and gets the file's
    name alone, so no directory reaches its argv: ``unrar`` expands ``*`` and ``?``
    in every directory of the archive argument, and 6.x cuts a long one. A name
    that ``unrar`` would expand reaches here only as a file archivey made: the
    reader stages such a caller path (:func:`unrar_needs_staged_name`) under a
    fixed name, in the system temp directory or one made in it. A long directory
    needs no staging: ``unrar`` opens the name relative to its working
    directory, and the system resolves that with no length to cut. ``unrar``
    finds the next volume of a set beside that name. ``unrar p`` writes only to
    stdout, so the working directory changes no output location.

    Windows names cannot hold ``*`` or ``?``, so there only the length applies, and
    a working directory that long is past what ``CreateProcess`` takes, so Windows
    never sets one. The path goes over whole while ``unrar`` keeps it whole, and is
    refused past that, never handed to ``unrar`` to cut. ``_UNRAR_ARCHIVE_PATH_MAX``
    (1024) is itself a margin under the 2047-unit cut, kept for a relative path or
    an unknown next volume name; a staged path is absolute with a fixed name, so on
    Windows it is measured against ``_UNRAR_WINDOWS_ARCHIVE_PATH_KEPT`` instead.
    """
    path = str(archive_path)
    if sys.platform == "win32":
        if not unrar_may_cut_archive_path(path):
            return path, None
        whole = os.path.abspath(path)
        limit = _UNRAR_WINDOWS_ARCHIVE_PATH_KEPT
        if len(whole.encode("utf-16-le", "surrogatepass")) // 2 <= limit:
            return whole, None
        # ReadError, like a command line the system refuses (_start_error): a
        # configuration fact, not a shortage a retry could clear.
        raise ReadError(
            f"unrar cannot read {display_path(path)}: the path is longer than "
            f"{limit} characters, more than unrar keeps. Set TMP or TEMP to a "
            "shorter directory."
        )
    # A plain split, never abspath or normpath: those drop ``..`` by text, and
    # through a symlinked directory ``link/../a.rar`` names another file than the
    # one the system opens, the one archivey parsed.
    directory, name = os.path.split(path)
    if not name or unrar_expands_wildcards(name):
        # The reader stages every such name; reaching here is a bug upstream.
        raise ReadError(
            f"the archive {display_path(path)} cannot be handed to unrar: its name "
            "holds a wildcard character"
        )
    # A bare name is already in this process's working directory, which the child
    # inherits: no cwd, so no chdir that a path past PATH_MAX would fail.
    return name, directory or None


def unrar_member_refusal(member: str) -> str | None:
    """Why ``member`` is not a mask the reader sends, or ``None`` when it is one.

    The reader sends only names with no NUL, ``*`` or ``?`` that encode as UTF-8,
    and non-ASCII ones only where :func:`unrar_mask_carries_non_ascii`: a
    placeholder in a synthetic archive, or a plain name of the original archive.
    Anything else is a bug upstream, refused here rather than handed to ``unrar``.
    """
    try:
        member.encode("utf-8")
    except UnicodeEncodeError:
        return "its name is not one archivey passes to unrar as a mask"
    if any(char in member for char in "\0*?") or (
        not member.isascii() and not unrar_mask_carries_non_ascii()
    ):
        return "its name is not one archivey passes to unrar as a mask"
    return None


def decompress_rar3_blob(
    *,
    open_pipe: Callable[[Path], tuple[subprocess.Popen[bytes], BinaryIO]] | None = None,
    extract_version: int,
    compress_type: int,
    packed: bytes,
    unpacked_size: int,
    flags: int,
    crc16: int,
) -> bytes | None:
    """Decode a non-file RAR3 payload by wrapping it in a temporary RAR.

    RAR3 old-style comments hold compressed bytes inside a header, and a RAR 2.9-4
    ``CMT`` SERVICE header holds them in a block ``unrar p`` does not pipe; neither
    is a FILE block that ``unrar`` can address. A minimal one-file archive lets the
    existing RARLAB process decode that one blob. This is deliberately limited
    to metadata blobs; it does not change stream-source member reads.

    ``unrar`` can report a CRC error for the synthetic FILE because old comment
    blocks retain only a CRC16. The caller validates the comment's CRC (the CRC16,
    or a ``CMT`` header's CRC32) against the returned bytes, which is the integrity
    check the on-disk comment provides.

    ``open_pipe`` spawns the decompressor on the synthetic archive and returns
    ``(proc, stdout)`` for its only member; ``None`` means :func:`open_unrar_p`.

    An encrypted comment (the PASSWORD or SALT flag) returns ``None`` before any
    archive is built. The parser already drops one
    (``_parse_rar3_old_comment_subblocks``), so this is a second guard for direct
    callers. No available writer produces such a comment, so a decode path for it
    could not be tested.
    The synthetic FILE header sets only the flag it needs (a long block): it writes
    no salt, so it must not claim one, and it copies no other bit of the comment's
    flag word.
    """
    if unpacked_size < 0 or unpacked_size > RAR3_MAX_COMMENT_SIZE:
        return None
    if flags & (_RAR3_FILE_PASSWORD | _RAR3_FILE_SALT):
        return None
    if compress_type == _RAR3_M0:
        return packed if len(packed) == unpacked_size else None

    filename = b"data"
    file_header = _rar3_block(
        _RAR3_FILE,
        _RAR3_LONG_BLOCK,
        _S_FILE_HDR.pack(
            len(packed),
            unpacked_size,
            0,  # MS-DOS
            crc16,
            0,
            extract_version,
            compress_type,
            len(filename),
            0x20,  # DOS archive attribute
        )
        + filename,
    )
    fd, name = tempfile.mkstemp(suffix=".rar")
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as archive:
            archive.write(
                signature(4) + main_header(4, solid=False) + file_header + packed
            )
        proc, stdout = (open_pipe or open_unrar_p)(path)
        try:
            # A comment's declared unpacked length is at most
            # ``RAR3_MAX_COMMENT_SIZE``. Bound the process output so a malformed
            # blob cannot turn archive listing into an unbounded metadata read.
            data = stdout.read(unpacked_size + 1)
            if len(data) != unpacked_size:
                return None
            return data
        finally:
            try:
                stdout.close()
            finally:
                if proc.poll() is None:
                    terminate_process(proc)
    finally:
        path.unlink(missing_ok=True)


def open_unrar_p(
    archive_path: str | Path,
    *,
    password: str | bytes | None = None,
    member: str | None = None,
    version_control: bool = False,
    rar5: bool = False,
    program: str | None = None,
    usage: ResourceUsageRecorder | None = None,
    volume_pause: bool = False,
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    """Spawn ``<unrar|rar> p -inul -cfg- [-ver] [-p|-p-] [-n./member] -- archive``.

    ``volume_pause`` reads a set of rolling volumes (:mod:`.rolling`): it adds
    ``-vp`` and replaces ``-inul`` with ``-idq``, which keeps the next-volume prompt
    on stderr. stdin and stderr are then pipes the caller owns: the password, when
    there is one, is written to stdin, which stays open for the prompts' answers.

    ``program`` is ``RarOptions.unrar_path`` (see :func:`find_rarlab_unrar`).
    ``usage`` records the binary that ran, for ``ArchiveReader.backends_used``.

    ``version_control`` adds ``-ver`` so the pipe includes WinRAR file-version history
    payloads (needed for solid demux when versioned FILE rows are present, and for a
    named open of a ``path;n`` history member — the ``-n`` mask excludes history rows
    unless ``-ver`` is set).

    A named ``member`` is passed as a ``-n./`` include mask, never positionally, so a
    hostile member name cannot inject an ``unrar`` switch or ``@listfile`` argument
    (see :func:`_member_include_switch`). The child runs under a UTF-8 locale
    (:func:`_unrar_env`). ``None`` means no ``-n`` mask, so every payload member is
    piped: the solid pass wants that, and a named read must never pass it.

    When a non-empty ``password`` is given, the switch is bare ``-p`` and the password
    (plus a trailing newline) is written to the child's stdin — ``unrar`` reads it from
    stdin when redirected, keeping the secret out of ``argv``. A password containing a
    line break or a NUL is refused rather than sent, because ``unrar`` would read only
    the part before it, and a longer one is cut to the 127 UTF-16 units RAR hashes —
    see :func:`_password_stdin_bytes`, which also needs ``rar5`` (true for a RAR5
    archive) to tell a wrong password from one ``unrar``'s stdin cannot carry; the
    default gives the refusal, which claims nothing about the password. That bound is
    what lets the whole password be written before stdout is read: it always fits in the
    pipe buffer, so the write cannot block on a child that is itself blocked writing a
    full stdout.

    Reading ``stdout`` has no time bound. A read waits for as long as the child
    takes to produce bytes, and nothing here stops a child that stalls. A solid
    archive can legitimately produce no bytes for a long time while ``unrar``
    decodes the members before the target, so an idle timeout would refuse valid
    work. The only timeouts in this module are the version probe and the teardown
    in :func:`~archivey.internal.external.cli.terminate_process`.

    Returns ``(proc, stdout)``. Caller must terminate/wait/close.
    """
    unrar = find_rarlab_unrar(program)
    if usage is not None:
        usage.note_backend("program", "unrar", "RAR", unrar)
    cmd: list[str | bytes] = [
        unrar,
        "p",
        *(("-vp", "-idq") if volume_pause else ("-inul",)),
        _RAR_DISABLE_CONFIG,
    ]
    if version_control:
        cmd.append("-ver")
    pass_arg = _password_arg(password)
    cmd.append(pass_arg)
    if member is not None:
        # subprocess raises a bare ValueError for a NUL in any argument.
        refusal = unrar_member_refusal(member)
        if refusal is not None:
            raise UnsupportedFeatureError(
                f"RAR member {quoted(member)} cannot be read through unrar: {refusal}."
            )
        cmd.append(_member_include_switch(member))
    # ``--`` ends switch parsing, so an archive path starting with ``-`` (a
    # caller's ``-inul.rar``) is read as the archive and not as a switch. An
    # ``@`` prefix needs no guard: unrar reads the first non-switch argument as
    # the archive, and only later file-name arguments as listfiles.
    cmd.append("--")
    archive_arg, cwd = _unrar_archive_argument(archive_path)
    # With a cwd, a relative program would resolve against the temp directory.
    # find_rarlab_unrar returns an absolute path; keep it that way.
    assert cwd is None or os.path.isabs(unrar), unrar
    cmd.append(archive_arg)
    feed_password = pass_arg == "-p"
    # Encode before spawning: _password_stdin_bytes refuses a password unrar would
    # silently cut, and raising after Popen would leave the child and its pipes behind.
    stdin_bytes: bytes | None = None
    if feed_password:
        assert password is not None and password != b"" and password != ""
        stdin_bytes = _password_stdin_bytes(password, rar5=rar5)
    proc, stdout = spawn_for_stdout(
        cmd,
        name="unrar",
        not_started=_NOT_INSTALLED_MSG,
        stdin=subprocess.PIPE if feed_password or volume_pause else subprocess.DEVNULL,
        env=_unrar_env(),
        cwd=cwd,
        stderr=subprocess.PIPE if volume_pause else subprocess.DEVNULL,
    )
    if stdin_bytes is not None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_bytes + b"\n")
            if volume_pause:
                proc.stdin.flush()
            else:
                proc.stdin.close()
        except BrokenPipeError:
            # unrar exited before consuming the password; surface via exit-code mapping.
            pass
        except BaseException:
            # Any other failure leaves the caller without ``proc``, so nothing else
            # would ever reap it.
            try:
                stdout.close()
            finally:
                terminate_process(proc)
            raise
    return proc, stdout


@contextmanager
def close_on_error(owned: BinaryIO) -> Generator[None, None, None]:
    """Close ``owned`` if the block raises.

    ``owned`` is the stream built before the block; what the block builds on top of it
    is not closed, so wrap each new outermost stream in its own block.
    """
    try:
        yield
    except BaseException:
        owned.close()
        raise
