"""Archivey exception hierarchy.

Two roots (intentional):

- :class:`ArchiveyError` — archive / environment / format problems. Safe to catch
  broadly when wrapping untrusted input.
- :class:`ArchiveyUsageError` — caller API misuse. Deliberately **outside** the
  ``ArchiveyError`` tree so ``except ArchiveyError`` does not hide bugs in calling
  code.

Under ``ArchiveyError`` the groups follow the cause, not the call that hit it:
:class:`OpenError` means reading never started, :class:`ReadError` means the archive's
data is bad or unreadable (a damaged header at open included), and
:class:`ExtractionError` means writing a member to disk failed; beside them sit the
feature, package, resource-limit and diagnostic errors.

A type earns a place here only when a caller would act on it differently from its
parent. Anything finer goes in the message.

Both roots **escape their message** at construction: the text call sites build
interpolates attacker-controlled member names and the paths derived from them, and
an exception message reaches a terminal by routes no single consumer configures —
including a traceback the interpreter prints on its own. See
:class:`ArchiveyError` for what stays raw and why.

Every exception in both trees survives ``pickle``, ``copy`` and ``deepcopy`` with its
``args``, message and attributes intact, so an error raised in a worker process reaches
the parent whole. As with any Python exception, ``__cause__`` and ``__context__`` are not
carried across a pickle.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from archivey.internal.overrides import override
from archivey.terminal import escape_control_chars

if TYPE_CHECKING:
    from archivey.detection_cost import TierSkip
    from archivey.diagnostics import Diagnostic, ExtractionReport
    from archivey.types import ArchiveFormat, MemberType, MissingComponent


def _set_message(exc: ArchiveyError | ArchiveyUsageError, raw: str) -> None:
    """Give ``exc`` the message ``raw``: ``raw_message``, its escaped form in
    ``message`` and ``args[0]``, and any later ``args`` kept, as the constructors set
    them. For code that rewrites an error's message (mutating ``exc`` or a copy of it
    is the caller's choice)."""
    escaped = escape_control_chars(raw)
    exc.raw_message = raw
    exc.message = escaped
    exc.args = (escaped, *exc.args[1:])


def _restore_exception(
    cls: type[BaseException],
    args: tuple[object, ...],
    state: dict[str, object] | None = None,
) -> BaseException:
    """Rebuild a pickled or copied exception without calling its ``__init__``.

    ``BaseException``'s own reduce calls ``cls(*self.args)``, which breaks the roots
    below: ``args[0]`` is the *escaped* message, so a second pass through ``__init__``
    escapes it again, and a subclass with a required keyword argument
    (:class:`DiagnosticRaisedError`) cannot be rebuilt at all. Restoring ``args`` and
    the instance state directly avoids both.

    ``__reduce__`` passes the state as the third item, not as an argument here, so
    ``pickle`` and ``copy`` record the new exception before they copy the state: a
    state that refers back to it (an ``extract_all()`` report whose result holds the
    raised error) then gets this object, not a second copy. ``state`` is accepted
    here for pickles made before that.
    """
    exc = cls.__new__(cls)
    exc.args = args
    if state is not None:
        exc.__dict__.update(state)
    return exc


class ArchiveyError(Exception):
    """Root of all Archivey exceptions.

    **The message is escaped.** Call sites build messages by interpolating
    archive-derived text — a member name, or a destination path built from one — and
    those are attacker-controlled. An exception message reaches a terminal by more
    routes than any one consumer controls: ``print(e)``, ``logging.exception``, a
    third-party error reporter, and above all an uncaught exception whose traceback
    the interpreter prints itself, whose final line is ``str(e)``. Escaping in the
    handler that displays it protects only the routes someone remembered to
    configure; escaping here protects all of them, with no configuration.

    So ``message`` is stored escaped, and that escaped form is what
    :meth:`__str__`, ``args[0]`` and ``repr()`` all render. ``raw_message`` keeps the
    text as the call site wrote it, for the one job the escaped form cannot do: being
    embedded in *another* message that will escape it in turn.

    ``archive_name``, ``member_name``, ``link_target`` and ``source_format`` stay
    **raw** too, for callers that need the real value to act on rather than to print.
    :meth:`__str__` renders the names through ``!r``, which escapes them for display in
    turn — so a name available as an attribute should **not** also be interpolated into
    the message, or it prints twice. Prefer prose plus attributes:
    ``FilterRejectionError("Symlink target escapes destination", member_name=name,
    link_target=target)``.

    ``format_unconfirmed`` is a boolean (default ``False``): ``True`` when the format
    claim rested only on a content probe with nothing corroborating it (no matching
    extension, no inner-TAR upgrade), or only on the file extension because every
    content signal declined, so a decode failure should not be read as "this known
    format truncated." Confidence is irrelevant to the flag.

    **Escape exactly once, at the outermost message.** Everything a message
    interpolates should therefore be raw when it goes in — which is what the two
    helpers are for, and why neither of them is a matter of taste:

    - a member name, link target or path → :func:`~archivey.terminal.quoted`, not
      ``!r``. ``!r`` escapes first, and this escapes the backslashes it introduced.
    - a caught exception that might be one of ours → :func:`exception_detail`, not
      ``{exc}``. It gives the unescaped text of one of ours (as :func:`raw_message_of`
      does), and the type name of an exception that has no text. A handler that
      catches only a third-party decoder's type can use ``{exc}``.
    - never ``{exc!r}`` for a caught exception: it shows Python's spelling
      (``error('unpack_from requires …')``), not what is wrong with the archive, and
      escapes one of ours a second time. When the exception's own text does not
      describe the archive (``struct.error``, ``IndexError`` from a parser), write that
      description instead and keep the original as ``__cause__``.
      ``tests/test_escaping.py`` checks this rule.

    Note this is the opposite of the rule for ``logger.*`` calls, whose records the CLI
    does **not** escape: there, ``%r`` is what makes an interpolated name inert and must
    stay.
    """

    report: ExtractionReport | None = None
    """The :class:`~archivey.ExtractionReport` of the whole call, when
    ``extract_all()`` raised this error at its end, after trying every member (under
    the default ``on_problem="finish"``, or the deprecated ``on_blocked="raise"``):
    what happened to each one, the failed and refused ones included. ``None`` on an
    error raised any other way."""

    def __init__(
        self,
        message: str,
        *,
        source_format: ArchiveFormat | None = None,
        archive_name: str | None = None,
        member_name: str | None = None,
        link_target: str | None = None,
        format_unconfirmed: bool = False,
    ) -> None:
        self.raw_message = message
        message = escape_control_chars(message)
        super().__init__(message)
        self.message = message
        self.source_format = source_format
        self.archive_name = archive_name
        self.member_name = member_name
        self.link_target = link_target
        self.format_unconfirmed = format_unconfirmed

    @override
    def __reduce__(self) -> tuple[object, ...]:
        # Pickle and copy without re-running __init__; see _restore_exception.
        return (_restore_exception, (type(self), self.args), self.__dict__)

    @override
    def __str__(self) -> str:
        parts = [self.message]
        if self.archive_name:
            parts.append(f"archive={self.archive_name!r}")
        if self.member_name:
            parts.append(f"member={self.member_name!r}")
        if self.link_target:
            parts.append(f"target={self.link_target!r}")
        if self.source_format:
            # Human label (ZIP / TAR_GZ / SEVEN_Z), not ArchiveFormat.ZIP repr.
            parts.append(f"format={self.source_format.display_name}")
        if self.format_unconfirmed:
            parts.append("format_unconfirmed=True")
        if len(parts) == 1:
            return self.message
        return f"{self.message} ({', '.join(parts[1:])})"


class OpenError(ArchiveyError):
    """Reading could not start: the source is not a recognized archive, is not seekable
    where the format needs it, or a volume is not a regular file. A volume path that is
    missing or unreadable raises its ``OSError``, as a single path does.

    A recognized archive whose header is damaged, cut short or encrypted raises a
    :class:`ReadError` subclass instead, from ``open_archive()`` as from any later call.
    """


class FormatDetectionError(OpenError):
    """Could not detect an archive format, or detected one this call cannot use.

    The second case is ``open_stream()`` on a container such as a ZIP: detection
    succeeded, but the source is not a single-file compressed stream.
    """

    unavailable_tiers: tuple[TierSkip, ...] = ()
    """The detection steps that were skipped or cut short, each a
    :class:`~archivey.detection_cost.TierSkip` with its reason, as
    :attr:`FormatInfo.unavailable_tiers <archivey.detection.FormatInfo.unavailable_tiers>`
    lists them for a format that was found.

    With a ``BUDGET_EXHAUSTED`` one, a larger ``ArchiveyConfig.detection_budget`` may
    find the format. With a ``CAPABILITY_UNAVAILABLE`` one, a step could not
    run on this source or under these limits: a source that can seek, or a larger
    ``DecoderLimits.max_decoder_memory``, may.
    With neither, the search the settings ask for was complete, for the packages that
    are installed and allowed: a probe that lacks its package answers no and is not
    listed. :func:`~archivey.format_availability` names the missing packages.
    Empty when a format was detected and this call cannot use it."""


class StreamNotSeekableError(OpenError):
    """Source is non-seekable but this format/backend needs seek."""


class ReadError(ArchiveyError):
    """The archive's data is bad or cannot be read, at open or later.

    Raised directly when an external decoder or a child process fails without saying
    why; the subclasses name the common causes.
    """


class CorruptionError(ReadError):
    """The archive's bytes are damaged: a checksum mismatch, a bad header or data block.

    Data that ends early is damage too, so :class:`TruncatedError` is a subclass and
    ``except CorruptionError`` catches it.
    """


class TruncatedError(CorruptionError):
    """The data seems to end early: the file, or a stream inside it, stops before its
    structure says it should.

    Most often the file was cut short, as by a download that stopped, so fetching it
    again or resuming the download may give a whole archive. The label is best effort,
    not a diagnosis: damage that decodes short can raise it too, and a cut that falls
    between two members, or inside a trailer no member needs, may raise nothing (the
    reader then usually reports the :class:`~archivey.DiagnosticCode`
    ``ARCHIVE_EOF_MARKER_MISSING`` or ``DIGEST_UNVERIFIABLE``).
    Catch :class:`CorruptionError` to handle damage of either kind.
    """


class StreamChecksumError(CorruptionError):
    """A whole-stream checksum failed after the stream's bytes were delivered.

    Not in the root package or this module's ``__all__``: callers catch
    :class:`CorruptionError`. Defined here so it reports a public module. A codec
    handler raises it from ``archivey.formats`` (:meth:`CodecHandler.translate_exception`)
    for a checksum over its whole stream. The name has no leading underscore because
    it is the type name a user sees in a traceback. A reader that
    tolerates a decode failure past the end of its own data (the TAR end-of-archive
    scan) re-raises this one, because the checksum covers bytes it has already handed
    out. Raised for a checksum over the whole decoded stream (or a member of it): gzip
    CRC-32 and ISIZE, zlib Adler-32, the zstd and lz4 content checksums, lzip CRC-32 and
    data size. Not for a check that covers one block, and not for xz, whose
    integrity-check failure liblzma reports with the same message as any corrupt input.
    """


class EncryptionError(ReadError):
    """Password required or wrong password."""


class LinkTargetNotFoundReason(StrEnum):
    """Why a link has no member to follow to: :attr:`LinkTargetNotFoundError.reason`."""

    NOT_RECORDED = "not_recorded"
    """The archive records no target for this link. Not damage: a writer such as
    7-Zip stores some links this way, and ``ArchiveMember.link_target_unrecorded`` is
    ``True`` for them."""

    UNREADABLE = "unreadable"
    """The archive records a target, and this read could not produce it: the data
    holding it is damaged, encrypted, or out of reach. A diagnostic on the member
    says which."""

    UNRESOLVED = "unresolved"
    """The target is known, but following it reaches no member that holds data: it
    names no member of the archive, or one the link may not use (a symlink target that
    leaves the archive root, a hardlink to a later member), or the chain of links
    loops."""


class SourceChangedError(ReadError):
    """The remote object an ``fsspec.core.OpenFile`` source names changed while
    archivey was reading it.

    A fetch inside the size read at open came back short: the object is now shorter, so
    the bytes after that point belong to another object, or to none. Over HTTP an answer
    that names another size (a ``206`` or ``416`` ``Content-Range``, a whole answer's
    ``Content-Length``) raises it too, for a longer object as well, and so does one that
    names another version (``ETag``, ``Last-Modified``). So does any replacement on S3
    or Google Cloud Storage, where archivey holds each request to the version seen at
    open, unless the store still has that version. It is not damage, so it is not a
    :class:`CorruptionError`: reopen the archive and retry. A replacement of the same
    length is not detected where answers name no version, nor a longer one where they
    name no size (``SOURCE_CHANGE_UNDETECTABLE``).
    """


class LinkTargetNotFoundError(ReadError):
    """A symlink/hardlink target, or a file copy's source, is absent from the archive.

    :attr:`reason` says why, so a caller can act on the cause without reading the
    message.
    """

    reason: LinkTargetNotFoundReason
    """Why the link has no member to follow to."""

    def __init__(
        self,
        message: str,
        *,
        reason: LinkTargetNotFoundReason,
        source_format: ArchiveFormat | None = None,
        archive_name: str | None = None,
        member_name: str | None = None,
        link_target: str | None = None,
        format_unconfirmed: bool = False,
    ) -> None:
        super().__init__(
            message,
            source_format=source_format,
            archive_name=archive_name,
            member_name=member_name,
            link_target=link_target,
            format_unconfirmed=format_unconfirmed,
        )
        self.reason = reason


class ExtractionError(ArchiveyError):
    """Error extracting a member to disk."""


class FilterRejectionError(ExtractionError):
    """A safety check refused to write the member.

    One type for every check: a path that escapes the destination (``..`` or an absolute
    path), a symlink that resolves outside it, a device node, FIFO or socket, a name the
    destination OS cannot store safely under the active policy (see
    ``docs/extracting.md``), and a name built to display as something it is not (a
    Unicode bidi override or isolate). The member is ``BLOCKED`` whichever check fired,
    and the message says which.

    ``report`` is the :class:`~archivey.ExtractionReport` of the whole call when
    ``extract_all()`` raised this at its end, after extracting every member it could
    (under the default ``on_problem="finish"``, or the deprecated
    ``on_blocked="raise"``): every refused member is in it as ``BLOCKED``.
    It is ``None`` when the error stopped the call at the first refusal
    (``on_problem="stop"``), and on the error a ``BLOCKED`` result holds.
    """

    def __init__(
        self,
        message: str,
        *,
        source_format: ArchiveFormat | None = None,
        archive_name: str | None = None,
        member_name: str | None = None,
        link_target: str | None = None,
        format_unconfirmed: bool = False,
        report: ExtractionReport | None = None,
    ) -> None:
        super().__init__(
            message,
            source_format=source_format,
            archive_name=archive_name,
            member_name=member_name,
            link_target=link_target,
            format_unconfirmed=format_unconfirmed,
        )
        self.report = report


class NameCollisionError(ExtractionError):
    """A member resolved to a destination another member of this run already claimed.

    Raised only when the caller opted in with the deprecated ``AbortOn.NAME_COLLISION``;
    without that opt-in a collision is not an error at all — ``OverwritePolicy``
    resolves it and both members' ``ExtractionResult`` records the outcome. It is raised
    for *every* non-``TRUSTED`` collision regardless of how the policy would have
    resolved it, since the trigger is the collision itself, not its resolution.
    """


class NameRewrittenError(ExtractionError):
    """A member name was rewritten: to its portable spelling, or re-rooted inside the
    destination.

    Raised only when the caller opted in with the deprecated ``AbortOn.NAME_SANITIZED``
    — a narrow escape hatch for callers who require the on-disk name to match the
    archive's byte for byte. Without the opt-in the rewrite is a success, recorded as
    ``ExtractionResult.presented_name``.
    """


class ResourceLimitError(ArchiveyError):
    """A configured resource limit was exceeded, or the system did not give a resource.

    Covers :class:`~archivey.config.ListingLimits` listing caps,
    parse-time ``max_members`` on ZIP, 7z, RAR and ISO,
    :class:`~archivey.config.ExtractionLimits` bomb guards,
    :class:`~archivey.config.DecoderLimits` caps on archive-declared decoder memory
    and key-derivation work, and :class:`~archivey.config.SpoolLimits`, the cap on
    copying a stream source to temporary storage; opening the archive from a path
    avoids that copy. A shortage of the system rather than a configured limit raises
    the subclass :class:`ResourceUnavailableError`.
    Sibling of :class:`ExtractionError` (not a subclass): these are not filter/path
    failures.
    """


class ResourceUnavailableError(ResourceLimitError):
    """The system did not give a resource the read needed; no configured limit was
    exceeded.

    Raised when a decoder or helper program is ended by SIGKILL (most often the
    out-of-memory killer), when a decoder that
    :class:`~archivey.config.ProcessIsolation` runs only in a child process cannot
    have one (a frozen application, a refused spawn), when a helper program such as
    ``unrar`` or ``unar`` cannot start because the system has no file descriptor,
    memory or process slot for it, when no thread can start to run one, when a PPMd
    decoder process cannot allocate the member's model (a container memory limit), and
    when a volume file cannot be opened because the process is out of file descriptors.
    The data may be valid: read it again with more memory, more descriptors, or where
    child processes can start. Raising a limit in the config does not help.

    A subclass of :class:`ResourceLimitError`, so code that catches that type catches
    this one too.
    """


class UnsupportedFeatureError(ArchiveyError):
    """The archive is recognized, but uses something archivey cannot handle.

    A variant, codec or layout of a known format (a Mode 2 Form 2 CD image, a segmented
    UDIF disk image, a 7z coder graph that is not a tree of chains, a multi-volume set
    where the format has none),
    or a request this archive or backend cannot serve (a password ``unrar`` cannot be
    given). The problem is the archive, not the calling code: that raises
    :class:`ArchiveyUsageError`.

    It is also raised for a format the caller's :class:`~archivey.FormatPolicy`
    (``ArchiveyConfig.formats``) does not allow. ``source_format`` is that format, and
    ``config.formats.allows(exc.source_format)`` tells this case apart.

    An unknown compression method, codec or version number read from a header with no
    checksum (a ZIP method, for example) may also mean that header is damaged. Archivey
    reports it as unsupported because it cannot tell the two apart.

    A refused ``seek()`` or ``tell()`` on a member stream is *not* this class: a member
    stream has to keep behaving like a file object, so it raises
    :exc:`io.UnsupportedOperation` (a subclass of :exc:`OSError` and :exc:`ValueError`).
    """


class PackageNotInstalledError(ArchiveyError):
    """A required optional package or external tool is absent, or the call's
    ``FormatPolicy`` turns the package off (``exclude_libraries=`` or
    ``only_libraries=``).

    Raised both when a whole format needs it (a plugin format whose package is not
    installed) and when one member does (a PPMd member without ``pyppmd``). The
    message names what to install, or for an excluded package says the policy turned
    it off.

    :attr:`missing` holds what is absent as data, so a caller can act on a refusal
    without parsing its message. A component whose ``name`` the caller's
    ``config.formats.allows_library(name)`` answers ``False`` for was refused by that
    policy, and has it as its ``reason``; any other one needs installing.
    """

    missing: tuple[MissingComponent, ...]
    """The packages and programs this raise is about, a
    :class:`~archivey.types.MissingComponent` each: the type
    :attr:`FormatAvailability.missing <archivey.types.FormatAvailability.missing>` is made of,
    though a refusal can name a component no availability query reports, such as a
    program a member read needs or a package a plugin imports for some files only.
    Usually one. When there are more, each is an alternative the message names,
    and any one of them lets the read go ahead: a stored, encrypted RAR member reads
    with a RARLAB program or with ``cryptography``. Empty only when a program was found
    but could not start, where nothing is missing to name."""

    def __init__(
        self,
        message: str,
        *,
        missing: tuple[MissingComponent, ...] = (),
        source_format: ArchiveFormat | None = None,
        archive_name: str | None = None,
        member_name: str | None = None,
        link_target: str | None = None,
        format_unconfirmed: bool = False,
    ) -> None:
        super().__init__(
            message,
            source_format=source_format,
            archive_name=archive_name,
            member_name=member_name,
            link_target=link_target,
            format_unconfirmed=format_unconfirmed,
        )
        self.missing = missing


class ArchiveyUsageError(Exception):
    """Caller misuse of the Archivey API — deliberately not an :class:`ArchiveyError`.

    ``except ArchiveyError`` wraps archive/environment problems; usage errors indicate
    a bug in calling code and must not be swallowed by those handlers.

    It covers what the argument types alone cannot rule out: calling a method the
    reader's mode forbids (``members()`` on a ``streaming=True`` reader), using a closed
    reader (also a call that was running when the reader closed), opening a second
    overlapping member stream without ``concurrent_operations=True`` (the message names
    the ``open_archive()`` call site), calling the reader beside a running pass or
    starting a pass beside another call or an open member stream, and driving the
    reader from inside one of its own callbacks, ``close()`` excepted. Those raise this
    class itself.

    A wrong argument raises it too, as a private subclass that is also a
    ``TypeError`` (an argument of a type the call cannot use: ``config="strict"``,
    ``open_archive(0)``) or a ``ValueError`` (a usable type with a value the call
    refuses: an unknown format spelling, a negative limit). So ``except TypeError``,
    ``except ValueError`` and ``except ArchiveyUsageError`` all catch a bad argument.
    The subclasses are not public names; catch the builtin or this class.

    The message is escaped on the same terms as :class:`ArchiveyError`'s. A usage
    error's text is mostly archivey's own, so the escaping is usually a no-op — but
    "mostly" is not a property worth carving an exception into, and a usage error is
    free to name the member that provoked it.

    ``refused_member_type`` marks one case by type rather than by message. It is the
    type of the member ``open()`` / ``read()`` refused because it is not a file
    (``DIRECTORY``, ``ANTI`` or ``OTHER``), and ``None`` on every other usage error.
    When the caller opened a link, it is the type of the member the link resolved to:
    a symlink to a directory gives ``MemberType.DIRECTORY``.
    """

    def __init__(
        self, message: str, *, refused_member_type: MemberType | None = None
    ) -> None:
        self.raw_message = message
        message = escape_control_chars(message)
        super().__init__(message)
        self.message = message
        self.refused_member_type = refused_member_type

    @override
    def __reduce__(self) -> tuple[object, ...]:
        # Pickle and copy without re-running __init__; see _restore_exception.
        return (_restore_exception, (type(self), self.args), self.__dict__)

    @override
    def __str__(self) -> str:
        return self.message


class PluginError(Exception):
    """A format or codec plugin broke the interface of ``archivey.formats`` while
    an archive was read: it yielded something that is not a member span, returned a
    reader of the wrong type, or called a ``ReaderContext`` method where it may not.

    This is a bug in the plugin, not damage in the archive and not a mistake in the
    code that opened it. So it is neither an :class:`ArchiveyError`, which code that
    skips bad archives catches, nor an :class:`ArchiveyUsageError`. Report it to the
    package that ships the plugin; the message names both.

    A plugin class that ``archivey.formats.register_format()`` or
    ``register_codec()`` refuses raises ``ArchiveyUsageError``: the
    call that registers it is the mistake there. An exception the plugin's own code
    raises propagates as it is, unless its ``translate_exception`` maps it.
    """

    plugin: str | None
    """The plugin's handler class, by name, or ``None`` when archivey cannot tell which
    plugin it was."""

    provider: str | None
    """The package that ships the plugin, as ``FormatInfo.provider`` reports it:
    ``None`` for a plugin the program registered without naming one."""

    # Whether a codec raised it (``internal.plugin_errors``).
    _from_codec: bool = False

    def __init__(self, message: str) -> None:
        self.raw_message = message
        self.message = escape_control_chars(message)
        super().__init__(self.message)
        self.plugin = None
        self.provider = None

    def _name(self, plugin: str, provider: str | None) -> None:
        self.plugin = plugin
        self.provider = provider

    @override
    def __reduce__(self) -> tuple[object, ...]:
        # Pickle and copy without re-running __init__; see _restore_exception.
        return (_restore_exception, (type(self), self.args), self.__dict__)

    @override
    def __str__(self) -> str:
        if self.plugin is None:
            return self.message
        package = "" if self.provider is None else f" from {self.provider}"
        named = escape_control_chars(f"{self.plugin}{package}")
        return f"{self.message} (a bug in the plugin {named})"


class _UsageTypeError(ArchiveyUsageError, TypeError):
    """A public argument of a type the call cannot use.

    Private on purpose: a caller catches ``TypeError`` or
    :class:`ArchiveyUsageError`, and neither needs a third name to do it.
    """


class _UsageValueError(ArchiveyUsageError, ValueError):
    """A public argument of a usable type whose value the call refuses.

    An unknown enum or format spelling, a negative or NaN limit, a codec name Python
    does not know. Private for the same reason as :class:`_UsageTypeError`.
    """


class DiagnosticRaisedError(ArchiveyError):
    """A diagnostic was escalated to an error via :class:`~archivey.diagnostics.DiagnosticPolicy`.

    Always-stop: extraction MUST NOT catch this as a per-member failure under
    ``on_problem="continue"``. Carries the escalated
    :class:`~archivey.diagnostics.Diagnostic`.
    """

    def __init__(
        self,
        message: str,
        *,
        diagnostic: Diagnostic,
        source_format: ArchiveFormat | None = None,
        archive_name: str | None = None,
        member_name: str | None = None,
        link_target: str | None = None,
    ) -> None:
        super().__init__(
            message,
            source_format=source_format,
            archive_name=archive_name,
            member_name=member_name,
            link_target=link_target,
        )
        self.diagnostic = diagnostic


def raw_message_of(exc: BaseException) -> str:
    """The text of ``exc`` as its call site wrote it, for embedding in a new message.

    Interpolating a caught exception into a message that will itself be escaped needs
    the *unescaped* text, or the outer escape doubles the backslashes the inner one
    wrote. Archivey's exceptions keep that text on ``raw_message``; everything else was
    never escaped and is already raw.

    Needed only where the caught type is broad enough to include one of ours — a
    ``except Exception`` around a call that may raise an ``ArchiveyError``. A handler
    catching only third-party types (``lzma.LZMAError``, ``zlib.error``) can
    interpolate the exception directly.
    """
    if isinstance(exc, (ArchiveyError, ArchiveyUsageError, PluginError)):
        return exc.raw_message
    return str(exc)


def exception_detail(exc: BaseException, *, with_type: bool = False) -> str:
    """The text to show for a caught exception inside a new archivey message.

    That is the exception's own message, unescaped (:func:`raw_message_of`), or its type
    name when it has no message, so that a message never ends at a bare colon. With
    ``with_type``, the type name comes first (``AttributeError: …``): use it where the
    text alone does not say that a Python error, not the archive, is the subject. A
    type outside ``builtins`` is named with its module (``struct.error``), since its
    bare name is often just ``error``.

    Never the ``repr``: ``error('unpack_from requires …')`` is Python's spelling, not
    a description of the archive. ``str()`` of a ``KeyError`` is the repr of its key,
    so a one-key ``KeyError`` shows the key itself.
    """
    if isinstance(exc, KeyError) and len(exc.args) == 1:
        text = str(exc.args[0])
    else:
        text = raw_message_of(exc)
    cls = type(exc)
    name = (
        cls.__qualname__
        if cls.__module__ == "builtins"
        else f"{cls.__module__}.{cls.__qualname__}"
    )
    if not text:
        return name
    return f"{name}: {text}" if with_type else text


#: The public names of this module. The most used of them are also re-exported at
#: the package root (see archivey.__all__).
__all__ = [
    "ArchiveyError",
    "ArchiveyUsageError",
    "CorruptionError",
    "DiagnosticRaisedError",
    "EncryptionError",
    "ExtractionError",
    "FilterRejectionError",
    "FormatDetectionError",
    "LinkTargetNotFoundError",
    "LinkTargetNotFoundReason",
    "NameCollisionError",
    "NameRewrittenError",
    "OpenError",
    "PackageNotInstalledError",
    "PluginError",
    "ReadError",
    "ResourceLimitError",
    "ResourceUnavailableError",
    "SourceChangedError",
    "StreamNotSeekableError",
    "TruncatedError",
    "UnsupportedFeatureError",
]
