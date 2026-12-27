"""``--json``: the objects ``list``, ``hash``, ``test``, ``extract`` and ``info`` print,
one per line.

The keys are the field names of the library's own types
(:class:`~archivey.ArchiveMember`, :class:`~archivey.types.ArchiveInfo`,
:class:`~archivey.detection.FormatInfo`), and every key is always there: ``null``
means the value is unknown or not recorded. Only the keys inside ``extra`` and
``hashes`` depend on the format. Scripts depend on these objects, so removing or
renaming a key, or changing what one means, is a breaking change; adding one is not.
``tests/test_cli_json.py`` fails when a public field is neither here nor on its list of
fields left out.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TextIO

from archivey.cli.format import (
    SalvageFind,
    format_error_detail,
    format_format_label,
)
from archivey.cli.sources import redact, shown_archive
from archivey.detection import FormatInfo
from archivey.diagnostics import Diagnostic
from archivey.exceptions import ArchiveyError
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    ExtractionResult,
)

_SURROGATE = re.compile("[\ud800-\udfff]")


def write_json_line(record: Mapping[str, object], out: TextIO) -> None:
    """Print ``record`` as one line of ASCII JSON.

    ``json.dumps`` escapes everything outside printable ASCII, control characters and
    DEL included, so the line fits any output encoding and an archive's text cannot
    reach the terminal as control codes.
    """
    print(json.dumps(record), file=out)


def json_value(value: object) -> object:
    """``value`` as something JSON can hold.

    Bytes are hex digits, a time is ISO 8601 (:func:`_json_time`), and an enum is its
    value. A lone surrogate, which stands for a byte or a UTF-16 unit that is not text,
    becomes U+FFFD, because JSON parsers disagree on what to do with one. A type that an
    ``extra`` bag from elsewhere may hold and JSON has no form for is its ``str()``.
    """
    # The common cases first: a listing calls this a dozen times for each member.
    if value is None or isinstance(value, bool):
        return value
    if type(value) is str and value.isascii():
        return value
    if isinstance(value, Enum):
        return json_value(value.value)
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # JSON has no NaN or infinity, though json.dumps would write them.
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, datetime):
        return _json_time(value)
    if isinstance(value, Mapping):
        return _json_object(value)
    if isinstance(value, (Sequence, set, frozenset)):
        return [json_value(item) for item in value]
    return json_value(str(value))


def _json_object(value: Mapping[object, object]) -> dict[str, object]:
    """``value`` with text keys, sorted, and none lost.

    Two keys can become the same text, such as the names of two extended attributes
    that differ in a byte that is not text. A key that is the text already keeps it, and
    each other one gets a number: ``"a\ufffd"``, ``"a\ufffd (2)"``.
    """
    pairs = [(key, str(json_value(key))) for key in value]
    pairs.sort(key=lambda pair: (pair[0] != pair[1], str(pair[0])))
    result: dict[str, object] = {}
    # The last number given for a text, so that many equal ones stay cheap.
    numbers: dict[str, int] = {}
    for key, text in pairs:
        name = text
        while name in result:
            numbers[text] = numbers.get(text, 1) + 1
            name = f"{text} ({numbers[text]})"
        result[name] = json_value(value[key])
    return dict(sorted(result.items()))


def _json_time(value: datetime) -> str:
    """ISO 8601. ``Z`` ends a UTC time; a time stored without a zone has no suffix."""
    text = value.isoformat()
    return text.removesuffix("+00:00") + "Z" if text.endswith("+00:00") else text


def diagnostic_records(diagnostics: Sequence[Diagnostic]) -> list[object]:
    """The ``code`` and ``message`` of each diagnostic."""
    return [
        {"code": d.code.value, "message": json_value(redact(d.message))}
        for d in diagnostics
    ]


def error_record(error: BaseException) -> dict[str, object]:
    """The ``error`` of a member that failed: the exception's class name and its
    message, without the archive and member names that the object has already."""
    message = (
        redact(error.message)
        if isinstance(error, ArchiveyError)
        else format_error_detail(error)
    )
    return {"type": type(error).__name__, "message": json_value(message)}


def member_record(
    member: ArchiveMember, *, found: Mapping[int, SalvageFind] | None = None
) -> dict[str, object]:
    """The object ``list --json`` prints for ``member``.

    ``mode`` is octal text (``"0644"``), since JSON has no octal numbers;
    ``compression`` is the names of the methods, pre-filters first; ``create_system`` is
    its name in lower case, since its values are ZIP's host numbers.
    ``found_by_salvage`` is the one key that is not a field: how salvage found the
    member (``found`` maps member ids to a :class:`SalvageFind`), or ``null``.
    """
    salvaged = found.get(member.member_id) if found else None
    system = member.create_system
    return {
        "name": json_value(member.name),
        "raw_name": json_value(member.raw_name),
        "name_encoding": member.name_encoding,
        "type": member.type.value,
        "size": member.size,
        "compressed_size": member.compressed_size,
        "modified": json_value(member.modified),
        "accessed": json_value(member.accessed),
        "created": json_value(member.created),
        "ctime": json_value(member.ctime),
        "mode": None if member.mode is None else f"{member.mode:04o}",
        "uid": member.uid,
        "gid": member.gid,
        "uname": json_value(member.uname),
        "gname": json_value(member.gname),
        "link_target": json_value(member.link_target),
        "compression": [json_value(method.algo.value) for method in member.compression],
        "is_encrypted": member.is_encrypted,
        "is_current": member.is_current,
        "is_sparse": member.is_sparse,
        "comment": json_value(member.comment),
        "create_system": None if system is None else system.name.lower(),
        "windows_attrs": member.windows_attrs,
        "hashes": json_value(member.hashes),
        "extra": json_value(member.extra),
        "diagnostics": diagnostic_records(member.diagnostics),
        "found_by_salvage": None
        if salvaged is None
        else {"method": salvaged.method, "name_unknown": salvaged.name_unknown},
    }


def extraction_record(
    result: ExtractionResult,
    *,
    paths: Mapping[str, Path | None],
    found: Mapping[int, SalvageFind] | None = None,
) -> dict[str, object]:
    """The object ``extract --json`` prints for ``result``: its member's, with the
    result's own fields after it.

    ``paths`` holds the result's ``path``, ``requested_path`` and ``collided_with`` as
    they are once the command is done: the move out of the new folder changes them.
    """
    record = member_record(result.member, found=found)
    record["status"] = result.status.value
    record["path"] = json_value(paths["path"])
    record["requested_path"] = json_value(paths["requested_path"])
    record["presented_name"] = json_value(result.presented_name)
    record["rewrites"] = sorted(rewrite.value for rewrite in result.rewrites)
    record["collided_with"] = json_value(paths["collided_with"])
    record["failure_group_id"] = result.failure_group_id
    record["failure_group_size"] = result.failure_group_size
    record["kept_mode"] = (
        None if result.kept_mode is None else f"{result.kept_mode:04o}"
    )
    record["error"] = None if result.error is None else error_record(result.error)
    return record


def archive_record(
    archive: str,
    detected: FormatInfo | ArchiveFormat,
    info: ArchiveInfo | None,
    diagnostics: Sequence[Diagnostic] | None,
) -> dict[str, object]:
    """The object ``info --json`` prints.

    ``info`` is ``None`` when the format was recognised but the archive did not open:
    the keys that need an open archive are then ``null``. ``detected`` is the format
    alone where the open's error is all that is left of detection. A URL in ``path`` is
    shown without its secrets, as in every other output.
    """
    found = detected if isinstance(detected, FormatInfo) else None
    fmt = detected.format if isinstance(detected, FormatInfo) else detected
    return {
        "path": json_value(shown_archive(archive)),
        "format": format_format_label(fmt),
        "container": json_value(fmt.container.value),
        "stream": json_value(fmt.stream.value),
        "confidence": None if found is None else found.confidence.value,
        "detected_by": None if found is None else found.detected_by,
        "payload_offset": None if found is None else found.payload_offset,
        "payload_end": None if found is None else found.payload_end,
        "prefixed": None if found is None else found.prefixed,
        "format_version": None if info is None else json_value(info.format_version),
        "member_count": None if info is None else info.member_count,
        "is_solid": None if info is None else info.is_solid,
        "is_encrypted": None if info is None else info.is_encrypted,
        "is_multivolume": None if info is None else info.is_multivolume,
        "comment": None if info is None else json_value(info.comment),
        "cost": None
        if info is None
        else {
            "listing_cost": info.cost.listing_cost.value,
            "access_cost": info.cost.access_cost.value,
            "stream_capability": info.cost.stream_capability.value,
            "solid_block_count": info.cost.solid_block_count,
            "notes": json_value(info.cost.notes),
        },
        "extra": None if info is None else json_value(info.extra),
        "diagnostics": None if diagnostics is None else diagnostic_records(diagnostics),
    }
