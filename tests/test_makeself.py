"""The makeself reader against archives makeself 2.2.0 to 2.7.1 wrote
(``fixtures/makeself/make-runs.sh``), and against headers this file edits: damage, and
text that tries to pass for the header's variables."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import os
import re
import tarfile
from pathlib import Path

import pytest

import archivey
from archivey import (
    ArchiveyConfig,
    ContainerFormat,
    CorruptionError,
    EncryptionError,
    FormatPolicy,
    PackageNotInstalledError,
    ResourceLimitError,
    StreamFormat,
    TruncatedError,
    UnsupportedFeatureError,
    detect_format,
    open_archive,
)
from archivey.config import DecoderLimits, ListingLimits
from archivey.diagnostics import DiagnosticCode
from archivey.formats import SequentialReader
from archivey.internal import registry
from archivey.internal.backends import makeself_reader
from archivey.internal.backends.makeself_reader import MakeselfReader
from archivey.types import BackendUse, Verification
from tests.conftest import requires_zstd
from tests.memory_util import traced_peak
from tests.streams_util import NonSeekableBytesIO

MAKESELF = archivey.ArchiveFormat.MAKESELF
DATA = Path(__file__).parent / "fixtures" / "makeself"

# What make-runs.sh packs: makeself tars the folder from inside it.
FILES = {
    "a.txt": b"hello\n",
    "sub/b.txt": b"second file\n",
    "setup.sh": b"#!/bin/sh\necho installed\n",
}


def _requires(module: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(
        importlib.util.find_spec(module) is None, reason=f"requires {module}"
    )


READABLE = [
    ("gzip-2.2.0.run", "gzip"),
    ("gzip-2.4.0.run", "gzip"),
    ("gzip-2.4.5.run", "gzip"),
    ("gzip-2.7.1.run", "gzip"),
    ("bzip2-2.7.1.run", "bzip2"),
    ("xz-2.7.1.run", "xz"),
    pytest.param("zstd-2.7.1.run", "zstd", marks=requires_zstd()),
    pytest.param("lz4-2.7.1.run", "lz4", marks=_requires("lz4")),
    pytest.param("lzo-2.7.1.run", "lzop"),
    ("nocomp-2.7.1.run", "none"),
    ("base64-2.7.1.run", "gzip"),
    ("base64-2.4.0.run", "none"),
    ("sha256-2.7.1.run", "gzip"),
]


def _contents(reader: archivey.ArchiveReader) -> dict[str, bytes]:
    return {
        member.name: reader.read(member)
        for member in reader.members()
        if member.is_file
    }


@pytest.mark.parametrize(("name", "compression"), READABLE)
def test_every_release_and_compressor_lists_and_verifies(
    name: str, compression: str
) -> None:
    version = name.removesuffix(".run").split("-")[1]
    with open_archive(DATA / name) as reader:
        assert reader.format == MAKESELF
        assert _contents(reader) == FILES
        assert reader.verify_all().failures == ()
        for member in reader.members():
            if member.is_file:
                assert member.verified is Verification.CHECKSUM, member.name
        info = reader.info
        assert info.format_version == version
        assert info.is_solid
        assert info.extra["makeself.compression"] == compression
        assert info.extra["makeself.payloads"] == 1
        assert info.extra["makeself.label"] == f"Label {version}"
        assert info.extra["makeself.script"] == "./setup.sh"
        assert info.extra["makeself.signed"] is False
        if name.startswith("base64"):
            assert info.extra["makeself.encryption"] == "base64"
        else:
            assert "makeself.encryption" not in info.extra


def test_detection_by_the_header_whatever_the_name() -> None:
    for path in DATA.glob("*.run"):
        found = detect_format(path)
        assert found.format == MAKESELF, path.name
        assert not found.prefixed
        assert found.payload_offset == 0
    data = (DATA / "gzip-2.7.1.run").read_bytes()
    assert detect_format(io.BytesIO(data)).format == MAKESELF


def test_a_pipe_reads_in_one_pass() -> None:
    data = (DATA / "xz-2.7.1.run").read_bytes()
    with open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        got = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert {k: v for k, v in got.items() if k in FILES} == FILES


def test_two_payloads_list_one_after_the_other() -> None:
    """makeself 2.4.0 --append adds a second TAR with its own size and digests."""
    with open_archive(DATA / "append-2.4.0.run") as reader:
        names = [m.name for m in reader.members() if m.is_file]
        assert names[-1] == "c.txt"
        assert set(names[:-1]) == set(FILES)
        assert reader.read("c.txt") == b"appended\n"
        assert reader.info.extra["makeself.payloads"] == 2
        assert reader.verify_all().failures == ()
        assert all(
            m.verified is Verification.CHECKSUM for m in reader.members() if m.is_file
        )


def test_extracts(tmp_path: Path) -> None:
    with open_archive(DATA / "gzip-2.7.1.run") as reader:
        reader.extract_all(tmp_path)
    for name, data in FILES.items():
        assert (tmp_path / name).read_bytes() == data
    assert os.readlink(tmp_path / "link") == "a.txt"


def test_a_gpg_payload_is_refused_by_name() -> None:
    data = _edited(
        b'decrypt_cmd="openssl enc -aes-256-cbc -d -salt -pbkdf2 -md sha256"',
        b'decrypt_cmd="gpg --yes -d"',
        name="openssl-2.7.1.run",
    )
    with pytest.raises(UnsupportedFeatureError, match="encrypted with gpg"):
        open_archive(io.BytesIO(data), password="secret")


def test_the_reader_is_a_sequential_reader() -> None:
    assert issubclass(MakeselfReader, SequentialReader)


# Damage -------------------------------------------------------------------------


def _split(data: bytes) -> tuple[bytes, bytes]:
    """A fixture's header and payloads."""
    skip = int(re.search(rb'^skip="([0-9]+)"$', data, re.MULTILINE).group(1))
    end = 0
    for _ in range(skip):
        end = data.index(b"\n", end) + 1
    return data[:end], data[end:]


def _rebuilt(header: bytes, payloads: bytes) -> bytes:
    """``header`` with its ``skip`` line set to its line count, then ``payloads``."""
    header = re.sub(
        rb'^skip="[0-9]+"$',
        b'skip="%d"' % header.count(b"\n"),
        header,
        count=1,
        flags=re.MULTILINE,
    )
    return header + payloads


def _edited(old: bytes, new: bytes, name: str = "gzip-2.7.1.run") -> bytes:
    header, payloads = _split((DATA / name).read_bytes())
    assert header.count(old) == 1, old
    return _rebuilt(header.replace(old, new), payloads)


def test_a_changed_payload_fails_its_digests() -> None:
    data = bytearray((DATA / "nocomp-2.7.1.run").read_bytes())
    data[data.rindex(b"hello\n")] = ord("j")
    with open_archive(io.BytesIO(bytes(data))) as reader:
        with pytest.raises(CorruptionError, match="CRC and MD5 do not match"):
            reader.members()
        failures = reader.verify_all().failures
        assert {m.name for m, _ in failures} == set(FILES)
        assert all("do not match" in str(e) for _, e in failures)
        for member, _ in failures:
            assert member.verified is not Verification.CHECKSUM


def test_a_cut_payload_raises_and_fails_what_it_covers() -> None:
    data = (DATA / "gzip-2.7.1.run").read_bytes()[:-30]
    with open_archive(io.BytesIO(data)) as reader:
        with pytest.raises(TruncatedError):
            reader.members()
        assert {m.name for m, _ in reader.verify_all().failures} >= {
            "a.txt",
            "setup.sh",
        }


def test_bytes_after_the_last_payload_are_reported() -> None:
    data = (DATA / "gzip-2.7.1.run").read_bytes() + b"junk"
    with open_archive(io.BytesIO(data)) as reader:
        assert _contents(reader) == FILES
        assert reader.diagnostics.counts[DiagnosticCode.ARCHIVE_TRAILING_DATA] == 1


def test_license_text_cannot_pass_for_a_variable() -> None:
    """The license is a quoted value, so lines inside it are not assignments."""
    licence = b'licensetxt="Terms.\nskip=\\"3\\"\nfilesizes=\\"1\\"\nMS_Printf()\n"'
    data = _edited(b'licensetxt=""', licence)
    with open_archive(io.BytesIO(data)) as reader:
        assert _contents(reader) == FILES


def _with_text(variable: bytes, text: bytes, name: str) -> bytes:
    """The fixture with ``text`` between the quotes of the empty ``variable``, and the
    line count kept true."""
    old = b'\n%s=""\n' % variable
    new = b'\n%s="%s"\n' % (variable, text)
    if name != "gzip-2.2.0.run":
        return _edited(old, new, name)
    data = (DATA / name).read_bytes()
    assert data.count(old) == 1
    return re.sub(
        rb"head -n ([0-9]+) ",
        lambda m: b"head -n %d " % (int(m.group(1)) + text.count(b"\n")),
        data.replace(old, new),
    )


@pytest.mark.parametrize(
    ("fixture", "variable"),
    [
        pytest.param("gzip-2.2.0.run", b"licensetxt", id="license-2.2.0"),
        pytest.param("gzip-2.7.1.run", b"helpheader", id="help-2.7.1"),
        pytest.param("gzip-2.7.1.run", b"scriptargs", id="scriptargs-2.7.1"),
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b'the "Software" is free', id="one-word"),
        pytest.param(b'provided "AS IS", so', id="phrase"),
        pytest.param(b'a "word"', id="at-the-end"),
        pytest.param(b'one "a" two "b" three', id="two-words"),
        pytest.param(b'a "b\\"c" d', id="escaped-quote-outside"),
        pytest.param(b'the "licensor\'s" and "licensee\'s" x', id="apostrophes"),
        pytest.param(b'the " #1" choice', id="comment"),
        pytest.param(b'issue "#1" of', id="number-sign-in-a-word"),
        pytest.param(b'costs "$5" now', id="dollar"),
        pytest.param(b'by "Me <me@x.org>" here', id="angle-brackets"),
    ],
)
def test_quoted_words_in_an_unescaped_text_are_read_over(
    fixture: str, variable: bytes, value: bytes
) -> None:
    """makeself 2.2.0 to 2.3.1 write the license, and 2.5.0 to 2.7.1 the help header,
    between double quotes with the text's own quotes as they are, so a quoted word
    closes and reopens the value. The script still runs."""
    data = _with_text(variable, value, fixture)
    with open_archive(io.BytesIO(data)) as reader:
        assert _contents(reader) == FILES
        assert reader.verify_all().failures == ()


@pytest.mark.parametrize("chunk", [1, 2, 7, 16 * 1024])
def test_quoted_words_in_a_text_over_several_lines(
    chunk: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (
        b'Copies of this software (the "Software") are free.\n'
        b'It is provided "AS IS", with no warranty.\n\n'
        b'The "licensor\'s\n" and the "licensee\'s" rights "\\\nend".\n'
        b'A phrase over a line end (the "Foundation\nProject") too.\n'
    )
    monkeypatch.setattr(makeself_reader, "_CHUNK", chunk)
    with open_archive(
        io.BytesIO(_with_text(b"licensetxt", text, "gzip-2.2.0.run"))
    ) as reader:
        assert _contents(reader) == FILES


@pytest.mark.parametrize(
    ("value", "match"),
    [
        # What the shell runs between the quotes could set a variable, or open a quote
        # this parse does not follow.
        pytest.param(b'a"; skip=3; b="', "where this reader does not", id="sets-skip"),
        pytest.param(b'a "`x`" b', "`", id="backtick"),
        pytest.param(b'a "$(x)" b', r"\$\(", id="command-substitution"),
        pytest.param(b'a "${x}" b', r"\$\{", id="parameter-expansion"),
        pytest.param(b"a \"$'x'\" b", r"\$'", id="ansi-c-quotes"),
        pytest.param(b'a "<<E" b', "<<", id="here-document"),
    ],
)
def test_shell_syntax_between_a_values_quoted_parts_is_refused(
    value: bytes, match: str
) -> None:
    data = _edited(b'licensetxt=""', b'licensetxt="%s"' % value)
    with pytest.raises(CorruptionError, match=match):
        open_archive(io.BytesIO(data))


@pytest.mark.parametrize("name", [b"skip", b"filesizes", b"CRCsum", b"decrypt_cmd"])
def test_a_quote_after_a_value_the_payload_needs_is_damage(name: bytes) -> None:
    header, payloads = _split((DATA / "gzip-2.7.1.run").read_bytes())
    header, count = re.subn(
        rb'^(%s="[^"]*")$' % name, rb'\1""', header, flags=re.MULTILINE
    )
    assert count == 1
    with pytest.raises(
        CorruptionError, match=f"a quote after the value of '{name.decode()}'"
    ):
        open_archive(io.BytesIO(header + payloads))


@pytest.mark.parametrize(
    ("label", "shown"),
    [
        pytest.param(b'My "Cool" App', "My Cool App", id="word"),
        pytest.param(b'A "B"\\"c\\" D', 'A B"c" D', id="escapes"),
        # The shell runs ``Tool by Acme`` as a command and leaves the label unset.
        pytest.param(b'The "Super Tool" by Acme', None, id="phrase"),
    ],
)
def test_quoted_words_in_the_label(label: bytes, shown: str | None) -> None:
    """makeself does not escape the label in any release."""
    data = _edited(b'label="Label 2.7.1"', b'label="%s"' % label)
    with open_archive(io.BytesIO(data)) as reader:
        assert _contents(reader) == FILES
        assert reader.info.extra.get("makeself.label") == shown


@pytest.mark.parametrize("chunk", [1, 16 * 1024])
@pytest.mark.parametrize(
    ("line", "shown"),
    [
        pytest.param(b'"Label"\\\n" 2.7.1"', "Label 2.7.1", id="quoted"),
        pytest.param(b'"Label"\\\n-2', "Label-2", id="bare"),
        # The shell sets the label for the command ``true`` alone.
        pytest.param(b'"Label" \\\ntrue', None, id="command"),
        pytest.param(b'"Label"-2', "Label-2", id="on-the-same-line"),
        pytest.param(b'"Label" true', None, id="command-on-the-same-line"),
        pytest.param(b'"Label"; true', "Label", id="after-a-semicolon"),
        pytest.param(b'"Label" # a note\\', "Label", id="comment-does-not-join"),
        pytest.param(b"\"a\"'b'\\\n#'y'", "ab#y", id="number-sign-in-a-word"),
        pytest.param(b"\"a\"'b'\\\n\\\n##'y'", "ab##y", id="joined-twice"),
        pytest.param(b"\"a\"'b' \\\n#'y", "ab", id="comment-on-a-joined-line"),
        pytest.param(b"\"a\"'b'\\ #'y'", "ab #y", id="after-an-escaped-blank"),
        pytest.param(b"\"a\"'-2'; true", "a-2", id="parts-then-a-semicolon"),
        pytest.param(b"\"a\"'-2' ;true 'x' y", "a-2", id="parts-then-a-command"),
        pytest.param(b'"a"\'-2\' # "note"', "a-2", id="parts-then-a-comment"),
        pytest.param(b"\"a\"'-2' \t", "a-2", id="parts-then-blanks"),
        pytest.param(b"\"a\"'-2' \\\n ; true", "a-2", id="parts-then-a-joined-line"),
        pytest.param(b"\"a\"'-2' true; true", None, id="parts-then-its-command"),
        pytest.param(b"\"a\"'-2' 'true'; true", None, id="parts-then-a-quoted-one"),
        pytest.param(b"\"a\"'-2' b=c; true", None, id="parts-then-another-value"),
        pytest.param(b"\"a\"'-2' | true", None, id="parts-then-a-pipe"),
    ],
)
def test_what_follows_the_label_on_its_line_is_read_as_the_shell_does(
    line: bytes, shown: str | None, chunk: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shown label is the one the shell sets, or none (each checked in dash)."""
    monkeypatch.setattr(makeself_reader, "_CHUNK", chunk)
    with open_archive(
        io.BytesIO(_edited(b'label="Label 2.7.1"', b"label=" + line))
    ) as reader:
        assert _contents(reader) == FILES
        assert reader.info.extra.get("makeself.label") == shown


@pytest.mark.parametrize("name", [b"skip", b"filesizes", b"CRCsum", b"decrypt_cmd"])
@pytest.mark.parametrize(
    ("rest", "found"),
    [(b"\\\\\n0", "a joined line"), (b"0", "text"), (b" true", "text")],
    ids=["joined-line", "same-word", "command"],
)
def test_more_after_a_value_the_payload_needs_is_damage(
    name: bytes, rest: bytes, found: str
) -> None:
    """The shell reads ``skip="1"2`` as 12, and so with the ``2`` on a joined line; a
    command after the value leaves the variable unset."""
    header, payloads = _split((DATA / "gzip-2.7.1.run").read_bytes())
    header, count = re.subn(
        rb'^(%s="[^"]*")$' % name, rb"\g<1>" + rest, header, flags=re.MULTILINE
    )
    assert count == 1
    with pytest.raises(
        CorruptionError, match=f"{found} after the value of '{name.decode()}'"
    ):
        open_archive(io.BytesIO(header + payloads))


def test_a_variable_set_twice_is_damage() -> None:
    data = _edited(b'totalsize="224"', b'totalsize="224"\nfilesizes="10"')
    with pytest.raises(CorruptionError, match="assigns 'filesizes' twice"):
        open_archive(io.BytesIO(data))


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'  filesizes="10"', id="indented"),
        pytest.param(b'\tfilesizes="10"', id="tab"),
        pytest.param(b': ; filesizes="10"', id="after-semicolon"),
        pytest.param(b'export filesizes="10"', id="export"),
        pytest.param(b"if true; then skip=3; fi", id="unquoted-in-if"),
        pytest.param(b'quiet="n"; label=x', id="after-another-value"),
    ],
)
def test_a_used_variable_set_where_the_parse_does_not_look_is_damage(
    line: bytes,
) -> None:
    # The shell runs these lines, so the value they set is the one makeself uses;
    # the parse does not read them as assignments, so it must refuse them.
    data = _edited(b'totalsize="224"', b'totalsize="224"\n' + line)
    with pytest.raises(CorruptionError, match="where this reader does not read it"):
        open_archive(io.BytesIO(data))


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'    print_cmd="printf"', id="indented-other-variable"),
        pytest.param(b"echo filesizes and skip", id="names-without-equals"),
        pytest.param(b'scriptargs="$script"', id="longer-name"),
        pytest.param(b"# see --skip=3 in the help", id="option-in-comment"),
        pytest.param(b"echo $skip=x", id="expansion"),
    ],
)
def test_other_lines_in_the_variables_still_read(line: bytes) -> None:
    data = _edited(b'totalsize="224"', b'totalsize="224"\n' + line)
    with open_archive(io.BytesIO(data)) as reader:
        assert _contents(reader) == FILES


@pytest.mark.parametrize(
    ("old", "new", "error", "match"),
    [
        (b'filesizes="224"', b'filesizes="22x"', CorruptionError, "not a number"),
        (b'totalsize="224"', b'totalsize="225"', CorruptionError, "not the sum"),
        (
            b'MD5="5ff768fef803869ef92ad9422d26cee0"',
            b'MD5="5ff7"',
            CorruptionError,
            "hexadecimal",
        ),
        (b'filesizes="224"\n', b"", CorruptionError, "no filesizes"),
        (
            b'MD5="5ff768fef803869ef92ad9422d26cee0"',
            b'MD5="5ff768fef803869ef92ad9422d26cee0 5ff768fef803869ef92ad9422d26cee0"',
            CorruptionError,
            "MD5 lists 2 values for 1 payload",
        ),
        (
            b'CRCsum="3396037462"',
            b'CRCsum="3396037462 1"',
            CorruptionError,
            "CRCsum lists 2 values for 1 payload",
        ),
        (
            b'SHA="' + b"0" * 64 + b'"',
            b'SHA="' + b"1" * 64 + b" " + b"1" * 64 + b'"',
            CorruptionError,
            "SHA lists 2 values for 1 payload",
        ),
        (
            b'        eval "gzip -cd"\n',
            b'        eval "brotli -d"\n',
            CorruptionError,
            "more than one way",
        ),
        (
            b'decrypt_cmd=""',
            b'decrypt_cmd="rot13"',
            UnsupportedFeatureError,
            "decrypted with 'rot13'",
        ),
    ],
)
def test_a_damaged_header_is_refused(
    old: bytes, new: bytes, error: type[Exception], match: str
) -> None:
    data = _edited(old, new)
    with pytest.raises(error, match=match):
        open_archive(io.BytesIO(data))


@pytest.mark.parametrize("field", ["skip", "filesizes", "CRCsum", "offset"])
def test_a_number_too_long_to_convert_is_damage(field: str) -> None:
    """Python's ``int()`` refuses over 4 300 digits with a bare ``ValueError``."""
    digits = b"9" * 5000
    if field == "offset":
        # makeself 2.4.0 writes the line count into the script instead of ``skip``.
        data = (DATA / "gzip-2.4.0.run").read_bytes()
        edited = re.sub(rb"head -n [0-9]+ ", b"head -n " + digits + b" ", data)
    else:
        data = (DATA / "gzip-2.7.1.run").read_bytes()
        edited = re.sub(
            rb'^%s="[^"]*"$' % field.encode(),
            b'%s="%s"' % (field.encode(), digits),
            data,
            count=1,
            flags=re.MULTILINE,
        )
    assert edited != data
    with pytest.raises(CorruptionError, match="a number of 5000 digits"):
        open_archive(io.BytesIO(edited))


def test_a_later_offset_line_too_long_to_convert_is_damage() -> None:
    data = (DATA / "gzip-2.4.0.run").read_bytes()
    first, sep, rest = data.partition(b"head -n 588 ")
    assert sep and b"head -n 588 " in rest
    rest = rest.replace(b"head -n 588 ", b"head -n " + b"9" * 5000 + b" ")
    data = first + sep + rest
    with pytest.raises(CorruptionError, match="a number of 5000 digits"):
        open_archive(io.BytesIO(data))


@pytest.mark.parametrize("skip", [b"000", b"3"])
def test_a_line_count_inside_the_variables_is_damage(skip: bytes) -> None:
    """``skip`` must cover the script it heads, the variables at least (found by the
    fuzz target: a header of no lines)."""
    data = (DATA / "gzip-2.7.1.run").read_bytes()
    assert data.count(b'skip="762"') == 1
    data = data.replace(b'skip="762"', b'skip="%s"' % skip)
    with pytest.raises(CorruptionError, match="end before its variables"):
        open_archive(io.BytesIO(data))


def test_an_unknown_compressor_is_refused_by_name() -> None:
    header, payloads = _split((DATA / "gzip-2.7.1.run").read_bytes())
    header = header.replace(b'eval "gzip -cd"', b'eval "brotli -d"')
    with pytest.raises(UnsupportedFeatureError, match="'brotli -d'"):
        open_archive(io.BytesIO(_rebuilt(header, payloads)))


def test_old_offset_lines_must_agree() -> None:
    data = (DATA / "gzip-2.4.0.run").read_bytes()
    old = b'offset=`head -n 588 "$1" | wc -c | tr -d " "`'
    assert data.count(old) == 1
    data = data.replace(old, old.replace(b"588", b"587"))
    with pytest.raises(CorruptionError, match="different lengths"):
        open_archive(io.BytesIO(data))


def test_a_header_cut_short_is_truncated() -> None:
    data = (DATA / "gzip-2.7.1.run").read_bytes()[:5000]
    with pytest.raises(TruncatedError, match="inside the 762 header lines"):
        open_archive(io.BytesIO(data))


def test_the_header_is_charged_to_max_metadata_bytes() -> None:
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=4096))
    with pytest.raises(ResourceLimitError, match="max_metadata_bytes=4096"):
        open_archive(DATA / "gzip-2.7.1.run", config=config)


def test_an_unlimited_budget_reads_a_long_license() -> None:
    """No cap of the reader's own: max_metadata_bytes alone bounds the header."""
    licence = b'licensetxt="' + b"Terms of use.\n" * (3 * 2**20 // 14) + b'"'
    data = _edited(b'licensetxt=""', licence)
    assert len(data) > 3 * 2**20
    config = ArchiveyConfig(listing_limits=ListingLimits(max_metadata_bytes=None))
    with open_archive(io.BytesIO(data), config=config) as reader:
        assert _contents(reader) == FILES


_HEADER_START = b"#!/bin/sh\n# This script was generated using Makeself 2.7.1\n"
_OLD_HEADER = (DATA / "gzip-2.4.0.run").read_bytes()
_OLD_VARIABLES = _OLD_HEADER[: _OLD_HEADER.index(b"MS_Printf()")]


@pytest.mark.parametrize(
    ("data", "error"),
    [
        pytest.param(
            _HEADER_START
            + b'label="'
            + b"x" * 79
            + b"\n"
            + (b"x" * 79 + b"\n") * 2**15,
            "before its variables end",
            id="value-over-lines-never-closed",
        ),
        pytest.param(
            _HEADER_START + b"".join(b'v%d="x"\n' % i for i in range(2**18)),
            "before its variables end",
            id="no-function",
        ),
        pytest.param(
            _HEADER_START + b'label="' + b"x" * 2**21,
            "before its variables end",
            id="value-no-newline",
        ),
        pytest.param(
            _HEADER_START + b"x" * 2**21,
            "before its variables end",
            id="line-no-newline",
        ),
        pytest.param(
            _HEADER_START + b'v="x"' + b"y" * 2**21,
            "before its variables end",
            id="after-value-no-newline",
        ),
        pytest.param(
            _HEADER_START + b'v="' + b'x"y" ' * 2**18,
            "before its variables end",
            id="quoted-words-no-newline",
        ),
        pytest.param(
            _HEADER_START + b'v="' + b'x"y"\n ' * 2**17,
            "before its variables end",
            id="quoted-words-over-lines",
        ),
        pytest.param(
            _OLD_VARIABLES + b"MS_Printf()\n{\n" + b"y" * 2**21,
            "before the script states",
            id="old-offsets-line-no-newline",
        ),
    ],
)
def test_the_header_is_read_in_one_pass(
    data: bytes, error: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each chunk is parsed once: the parse goes on from where the last one stopped,
    so a header that never ends costs time in proportion to its length. Counted as
    the bytes the parse's patterns and newline searches go over."""
    scanned = [0]

    class Counting:
        def __init__(self, pattern: re.Pattern[bytes]) -> None:
            self._pattern = pattern

        def match(self, buffer: bytearray, pos: int, *end: int) -> re.Match[bytes]:
            found = self._pattern.match(buffer, pos, *end)
            scanned[0] += (found.end() if found else pos) - pos + 1
            return found

        def search(self, buffer: bytearray, pos: int, *end: int) -> re.Match[bytes]:
            scanned[0] += (end[0] if end else len(buffer)) - pos + 1
            return self._pattern.search(buffer, pos, *end)

    for name in ("_VALUE", "_LINE_ASSIGNMENT", "_OLD_OFFSET"):
        monkeypatch.setattr(
            makeself_reader, name, Counting(getattr(makeself_reader, name))
        )

    def find(buffer: bytearray, start: int) -> int:
        found = buffer.find(b"\n", start)
        scanned[0] += (len(buffer) if found < 0 else found) - start + 1
        return found

    def rfind(buffer: bytearray, start: int) -> int:
        scanned[0] += len(buffer) - start + 1
        return buffer.rfind(b"\n", start)

    monkeypatch.setattr(makeself_reader, "_find_newline", find)
    monkeypatch.setattr(makeself_reader, "_rfind_newline", rfind)
    with pytest.raises(TruncatedError, match=error):
        open_archive(io.BytesIO(data), format=MAKESELF)
    assert scanned[0] <= 3 * len(data)


def test_base64_reads_on_after_padding_as_gnu_base64_does() -> None:
    """``base64 -d -i`` decodes text after a padded group as more base64."""
    assert makeself_reader._decode_base64(b"QQ==QUJD") == b"AABC"
    assert makeself_reader._decode_base64(b"QUJD") == b"ABC"


def test_base64_padding_inside_a_group_is_damage() -> None:
    reader = makeself_reader._Base64Reader(io.BytesIO(b"Q=Q=QUJD"), 0)
    with pytest.raises(CorruptionError, match="not valid base64"):
        reader.read()


# A forced format ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "fmt",
    [
        archivey.ArchiveFormat(ContainerFormat.TAR, StreamFormat.GZIP),
        archivey.ArchiveFormat.TAR,
        archivey.ArchiveFormat.ZIP,
    ],
)
def test_another_forced_format_fails_and_names_makeself(
    fmt: archivey.ArchiveFormat,
) -> None:
    with pytest.raises(CorruptionError, match="is a makeself archive"):
        open_archive(DATA / "gzip-2.7.1.run", format=fmt)


def test_the_hint_is_only_for_makeself() -> None:
    with pytest.raises(CorruptionError) as caught:
        open_archive(io.BytesIO(b"#!/bin/sh\necho hi\n" * 100), format="tar.gz")
    assert "makeself" not in str(caught.value)


def test_forced_makeself_reads_as_detection_does() -> None:
    with open_archive(DATA / "gzip-2.4.0.run", format=MAKESELF) as reader:
        assert _contents(reader) == FILES


# Units ----------------------------------------------------------------------------------


def test_cksum_matches_posix() -> None:
    for data, expected in ((b"123456789", 930766865), (b"", 4294967295)):
        crc = makeself_reader._Cksum()
        crc.update(data[:4])
        crc.update(data[4:])
        assert crc.value() == expected


@pytest.mark.parametrize(
    ("command", "decrypt", "expected"),
    [
        (b"gzip -cd", b"", (StreamFormat.GZIP, None)),
        (b"bzip3 -dj4", b"", (StreamFormat.BZIP3, None)),
        (b"bzip3 -dj", b"", (StreamFormat.BZIP3, None)),
        (
            b"(type compress >/dev/null 2>&1 && compress -fcd || gzip -cd)",
            b"",
            (StreamFormat.UNIX_COMPRESS, None),
        ),
        (b"cat", b"base64 --decode", (StreamFormat.UNCOMPRESSED, "base64")),
        (
            b"xz -d",
            b"openssl enc -aes-256-cbc -d -salt -pbkdf2 -md sha256",
            (StreamFormat.XZ, "openssl"),
        ),
        (b"gzip -cd", b"gpg --yes -d", (StreamFormat.GZIP, "gpg")),
        (
            b"openssl aes-256-cbc -d -a -md sha256",
            b"",
            (StreamFormat.UNCOMPRESSED, "openssl"),
        ),
        (b"gpg -d", b"", (StreamFormat.UNCOMPRESSED, "gpg")),
    ],
)
def test_payload_commands(
    command: bytes, decrypt: bytes, expected: tuple[StreamFormat, str | None]
) -> None:
    assert makeself_reader._decoders(command, decrypt) == expected


def _empty_tar_gz() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w"):
        pass
    return gzip.compress(buffer.getvalue(), mtime=0)


def _with_payloads(payloads: list[bytes]) -> bytes:
    """The 2.7.1 fixture's header over ``payloads``, its sizes and digests listed for
    each (all-zero digests: makeself writes those where it computed none)."""
    header, _ = _split((DATA / "gzip-2.7.1.run").read_bytes())
    lists = {
        b"CRCsum": b" ".join(b"0" for _ in payloads),
        b"MD5": b" ".join(b"0" * 32 for _ in payloads),
        b"SHA": b"",
        b"filesizes": b" ".join(b"%d" % len(p) for p in payloads),
        b"totalsize": b"%d" % sum(len(p) for p in payloads),
    }
    for name, value in lists.items():
        header, count = re.subn(
            rb'^%s="[^"]*"$' % name,
            lambda _, n=name, v=value: b'%s="%s"' % (n, v),
            header,
            flags=re.MULTILINE,
        )
        assert count == 1, name
    return header + b"".join(payloads)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b"Terms of use.\n" * 70_000, id="lines"),
        pytest.param(b"a" * 1_000_000, id="one-line"),
        # An escape every 3 bytes, across many chunk ends: the value's read stops
        # before an escape that a chunk end cuts and resumes there.
        pytest.param(b'a\\"' * 330_000, id="escapes"),
    ],
)
def test_a_long_value_is_read_in_memory_linear_in_it(value: bytes) -> None:
    # A regex that repeats a group with an alternation keeps state for each
    # repetition: about 150 bytes per byte of the value.
    data = _edited(b'licensetxt=""', b'licensetxt="' + value + b'"')

    def read() -> None:
        with open_archive(io.BytesIO(data)) as reader:
            assert _contents(reader) == FILES

    read()
    assert traced_peak(read) < 8 * len(data)


def test_the_payload_count_is_checked_before_the_lists_are_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each listed value becomes an object, so a long list costs memory before any
    # check on its length could run.
    parsed: list[str] = []
    real = makeself_reader._number
    real_hex = makeself_reader._hex

    def number(raw: bytes, what: str) -> int:
        parsed.append(what)
        return real(raw, what)

    def hex_digest(raw: bytes, what: str, length: int) -> bytes:
        parsed.append(what)
        return real_hex(raw, what, length)

    monkeypatch.setattr(makeself_reader, "_number", number)
    monkeypatch.setattr(makeself_reader, "_hex", hex_digest)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=10))
    with pytest.raises(ResourceLimitError, match="max_members=10"):
        open_archive(io.BytesIO(_with_payloads([_empty_tar_gz()] * 11)), config=config)
    assert "filesizes" not in parsed
    parsed.clear()
    data = _with_payloads([_empty_tar_gz()] * 2)
    data = re.sub(rb'^CRCsum="0 0"$', b'CRCsum="0 0 0"', data, flags=re.MULTILINE)
    with pytest.raises(CorruptionError, match="CRCsum lists 3 values for 2 payloads"):
        open_archive(io.BytesIO(data))
    assert "CRCsum" not in parsed
    # A SHA list of zeros may be any length (2.4.0's --append leaves it short), and
    # zeros state no digest, so a long one is accepted without being parsed.
    parsed.clear()
    data = _with_payloads([_empty_tar_gz()] * 2)
    zeros = b" ".join([b"0" * 64] * 5)
    data = re.sub(rb'^SHA=""$', b'SHA="%s"' % zeros, data, flags=re.MULTILINE)
    with open_archive(io.BytesIO(data)) as reader:
        assert reader.members() == []
    assert "SHA" not in parsed


def test_payloads_count_against_max_members() -> None:
    # Each payload builds a TAR reader, which costs far more than its few bytes of
    # header, and an empty one lists nothing for max_members to count.
    data = _with_payloads([_empty_tar_gz()] * 11)
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=10))
    with pytest.raises(ResourceLimitError, match="max_members=10"):
        open_archive(io.BytesIO(data), config=config)
    with open_archive(
        io.BytesIO(_with_payloads([_empty_tar_gz()] * 10)), config=config
    ):
        pass


def _tar(name: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _with_payload(name: str, payload: bytes) -> bytes:
    """``name``'s header over ``payload``, its CRC, MD5 and sizes recomputed."""
    header, _ = _split((DATA / name).read_bytes())
    crc = makeself_reader._Cksum()
    crc.update(payload)
    header = re.sub(
        rb'^CRCsum="[0-9]+"$', b'CRCsum="%d"' % crc.value(), header, flags=re.MULTILINE
    )
    header = re.sub(
        rb'^MD5="[0-9a-f]+"$',
        b'MD5="%s"' % hashlib.md5(payload).hexdigest().encode(),
        header,
        flags=re.MULTILINE,
    )
    for variable in (b"filesizes", b"totalsize"):
        header = re.sub(
            rb"^%s=\"[0-9]+\"$" % variable,
            b'%s="%d"' % (variable, len(payload)),
            header,
            flags=re.MULTILINE,
        )
    return header + payload


def test_a_payload_built_here_reads() -> None:
    """A header from the 2.7.1 fixture over a TAR built here, digests recomputed."""
    payload = gzip.compress(_tar("x.txt", b"xyz"), mtime=0)
    with open_archive(io.BytesIO(_with_payload("gzip-2.7.1.run", payload))) as reader:
        assert reader.read("x.txt") == b"xyz"
        assert reader.verify_all().failures == ()


# openssl ------------------------------------------------------------------------

OPENSSL = [
    "openssl-2.7.1.run",  # PBKDF2
    "openssl-2.4.5.run",  # EVP_BytesToKey with -md sha256
    "openssl-nomd-2.4.5.run",  # EVP_BytesToKey, openssl's default digest
    "openssl-2.4.0.run",  # openssl as the compressor, base64-armored, plain TAR
]


@_requires("cryptography")
@pytest.mark.parametrize("name", OPENSSL)
def test_openssl_payloads_read_with_the_password(name: str) -> None:
    with open_archive(DATA / name, password="secret") as reader:
        assert _contents(reader) == FILES
        assert reader.verify_all().failures == ()
        assert reader.info.extra["makeself.encryption"] == "openssl"


@_requires("cryptography")
@pytest.mark.parametrize("name", OPENSSL)
def test_openssl_payloads_read_from_a_pipe(name: str) -> None:
    data = (DATA / name).read_bytes()
    with open_archive(NonSeekableBytesIO(data), pipe=True, password="secret") as reader:
        got = {m.name: s.read() for m, s in reader.stream_members() if s is not None}
    assert {k: v for k, v in got.items() if k in FILES} == FILES


@_requires("cryptography")
@pytest.mark.parametrize("name", OPENSSL)
def test_a_wrong_password_is_named(name: str) -> None:
    with pytest.raises(EncryptionError, match="Wrong password for makeself"):
        open_archive(DATA / name, password="wrong")


@_requires("cryptography")
def test_no_password_asks_for_one() -> None:
    with pytest.raises(EncryptionError, match="pass password= to read it"):
        open_archive(DATA / "openssl-2.7.1.run")


@_requires("cryptography")
def test_candidates_are_tried_in_turn() -> None:
    with open_archive(
        DATA / "openssl-2.4.5.run", password=["wrong", "secret"]
    ) as reader:
        assert _contents(reader) == FILES


@_requires("cryptography")
def test_openssl_members_are_marked_encrypted() -> None:
    with open_archive(DATA / "openssl-2.7.1.run", password="secret") as reader:
        assert reader.info.is_encrypted
        files = [m for m in reader.members() if m.is_file]
        assert files
        assert all(m.is_encrypted for m in files)
    with open_archive(DATA / "base64-2.7.1.run") as reader:
        assert not reader.info.is_encrypted
        assert not any(m.is_encrypted for m in reader.members())


@_requires("cryptography")
def test_a_digest_over_ciphertext_does_not_check_the_decrypted_files() -> None:
    """The payload's MD5 and CRC cover the encrypted bytes. They report damage there,
    but only the right key makes the decrypted files right, and nothing but the TAR
    header tested it, so the files stay below ``CHECKSUM``."""
    with open_archive(DATA / "openssl-2.4.0.run", password="secret") as reader:
        files = [m for m in reader.members() if m.is_file]
        assert files
        assert all(m.verifiable is not Verification.CHECKSUM for m in files)
        assert reader.verify_all().failures == ()
        assert all(m.verified is not Verification.CHECKSUM for m in files)


@_requires("cryptography")
def test_a_later_walk_reuses_the_provider_answer() -> None:
    asked: list[int] = []

    def provider(request: archivey.config.PasswordRequest) -> bytes | None:
        asked.append(request.attempt)
        return b"secret" if len(asked) == 1 else None

    with open_archive(DATA / "openssl-2.7.1.run", password=provider) as reader:
        names = [m.name for m in reader.members() if m.is_file]
        # Reading back to front walks the payload again for each earlier member.
        for name in reversed(names):
            assert reader.read(name) == FILES[name]
    assert asked == [1]


def _evp_md5(
    password: bytes, salt: bytes, plain: bytes, pad: bytes | None = None
) -> bytes:
    """``openssl enc -aes-256-cbc -md md5`` (openssl before 1.1.0); ``pad`` in place
    of the PKCS#7 padding."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    material, block = b"", b""
    while len(material) < 48:
        block = hashlib.md5(block + password + salt).digest()
        material += block
    if pad is None:
        count = 16 - len(plain) % 16
        pad = bytes([count]) * count
    encryptor = Cipher(
        algorithms.AES(material[:32]), modes.CBC(material[32:48])
    ).encryptor()
    return b"Salted__" + salt + encryptor.update(plain + pad) + encryptor.finalize()


@_requires("cryptography")
def test_without_md_an_md5_key_reads() -> None:
    """makeself 2.4.5 without ``-md`` left the digest to openssl, md5 before 1.1.0."""
    plain = gzip.compress(_tar("x.txt", b"xyz"), mtime=0)
    payload = _evp_md5(b"secret", b"12345678", plain)
    data = _with_payload("openssl-nomd-2.4.5.run", payload)
    with open_archive(io.BytesIO(data), password="secret") as reader:
        assert reader.read("x.txt") == b"xyz"


@_requires("cryptography")
def test_damaged_padding_is_corruption() -> None:
    plain = gzip.compress(_tar("x.txt", b"xyz"), mtime=0)
    pad = bytes(16 - len(plain) % 16)  # zeros: PKCS#7 has no zero padding
    payload = _evp_md5(b"secret", b"12345678", plain, pad)
    data = _with_payload("openssl-nomd-2.4.5.run", payload)
    with (
        open_archive(io.BytesIO(data), password="secret") as reader,
        pytest.raises(CorruptionError, match="padding is damaged"),
    ):
        reader.members()


def test_a_payload_without_the_salt_header_is_corruption() -> None:
    _, payload = _split((DATA / "openssl-2.7.1.run").read_bytes())
    data = _with_payload("openssl-2.7.1.run", b"Unsalted" + payload[8:])
    with pytest.raises(CorruptionError, match="Salted__"):
        open_archive(io.BytesIO(data), password="secret")


def test_a_payload_cut_in_the_salt_is_truncated() -> None:
    data = _with_payload("openssl-2.7.1.run", b"Salted__1234")
    with pytest.raises(TruncatedError, match="salt"):
        open_archive(io.BytesIO(data), password="secret")


def test_without_cryptography_the_package_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = registry._optional
    monkeypatch.setattr(
        registry,
        "_optional",
        lambda name: None if name.startswith("cryptography") else found(name),
    )
    with pytest.raises(PackageNotInstalledError, match="cryptography"):
        open_archive(DATA / "openssl-2.7.1.run", password="secret")


def test_a_cryptography_without_its_cipher_module_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    ciphers = "cryptography.hazmat.primitives.ciphers"
    found = registry._optional
    monkeypatch.setitem(sys.modules, ciphers, None)  # its import fails
    monkeypatch.setattr(
        registry, "_optional", lambda name: None if name == ciphers else found(name)
    )
    with pytest.raises(PackageNotInstalledError, match="cryptography"):
        open_archive(DATA / "openssl-2.7.1.run", password="secret")


def test_a_policy_without_cryptography_refuses_the_encrypted_payload() -> None:
    config = ArchiveyConfig(formats=FormatPolicy(exclude_libraries={"cryptography"}))
    with pytest.raises(PackageNotInstalledError, match="turns it off"):
        open_archive(DATA / "openssl-2.7.1.run", password="secret", config=config)


@_requires("cryptography")
def test_the_decryption_is_in_the_backends_used() -> None:
    with open_archive(DATA / "openssl-2.7.1.run", password="secret") as reader:
        assert BackendUse("library", "cryptography", "AES decryption") in (
            reader.backends_used
        )


def test_the_tar_check_needs_a_valid_header_checksum() -> None:
    header = bytearray(_tar("x.txt", b"xyz")[:512])
    starts = makeself_reader._starts_payload
    assert starts(bytes(header), StreamFormat.UNCOMPRESSED)
    header[0] ^= 1
    assert not starts(bytes(header), StreamFormat.UNCOMPRESSED)
    assert not starts(bytes(512), StreamFormat.UNCOMPRESSED)


@_requires("cryptography")
def test_pbkdf2_is_charged_to_the_key_derivation_budget() -> None:
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_key_derivation_rounds=9999)
    )
    with pytest.raises(ResourceLimitError, match="MAKESELF key derivation"):
        open_archive(DATA / "openssl-2.7.1.run", password="secret", config=config)
    config = ArchiveyConfig(
        decoder_limits=DecoderLimits(max_key_derivation_rounds=10000)
    )
    with open_archive(
        DATA / "openssl-2.7.1.run", password="secret", config=config
    ) as r:
        assert _contents(r) == FILES


@_requires("cryptography")
@pytest.mark.parametrize("name", ["openssl-2.7.1.run", "openssl-2.4.5.run"])
def test_ciphertext_cut_mid_block_is_truncated(name: str) -> None:
    """Sizes and digests match the cut payload; the cut must still be seen even
    though the gzip reader above takes the first raise past the TAR's end."""
    _, payload = _split((DATA / name).read_bytes())
    data = _with_payload(name, payload[:-5])
    with (
        open_archive(io.BytesIO(data), password="secret") as reader,
        pytest.raises(TruncatedError, match="part-way through a block"),
    ):
        reader.members()


def test_base64_cut_mid_group_is_corruption() -> None:
    _, payload = _split((DATA / "base64-2.7.1.run").read_bytes())
    data = _with_payload("base64-2.7.1.run", payload.rstrip(b"\n")[:-2] + b"\n")
    with (
        open_archive(io.BytesIO(data)) as reader,
        pytest.raises(CorruptionError, match="group of four"),
    ):
        reader.members()


@_requires("cryptography")
def test_a_provider_that_gives_nothing_asks_for_a_password() -> None:
    with pytest.raises(EncryptionError, match="pass password= to read it"):
        open_archive(DATA / "openssl-2.7.1.run", password=lambda _member: None)


@pytest.mark.parametrize(
    ("flags", "taken"),
    [
        (0x90, True),
        (0x09, True),
        (0x10, True),
        (0x8C, True),
        (0x00, False),
        (0x1F, False),
        (0x11, False),
        (0x9F, False),
    ],
)
def test_the_compress_check_takes_only_the_flags_compress_writes(
    flags: int, taken: bool
) -> None:
    start = b"\x1f\x9d" + bytes([flags]) + bytes(13)
    assert makeself_reader._starts_payload(start, StreamFormat.UNIX_COMPRESS) is taken
