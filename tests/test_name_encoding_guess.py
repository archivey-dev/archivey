"""The guess for member names in an undeclared legacy encoding.

``archivey.internal.name_encoding`` chooses a codec for names that are not valid UTF-8
when the caller gave no ``fallback_encoding``. The measurements behind its constants
are in ``dev-docs/investigations/name-encoding-guess.md``; these tests pin the rules.
"""

from __future__ import annotations

import io
import tarfile
import zipfile

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.config import ListingLimits
from archivey.internal.name_encoding import NameEncodingGuess
from tests.streams_util import NonSeekableBytesIO

# One name per code page, long enough to decide alone.
_CLEAR_NAMES = [
    ("日本語の資料フォルダ.txt", "cp932"),
    ("カタログとマニュアル.txt", "euc_jp"),
    ("中文文件说明书和安装指南.txt", "gbk"),
    ("中文檔案說明書與安裝指南.txt", "cp950"),
    ("한국어 문서와 설치 안내.txt", "cp949"),
    ("Привет мир и новые документы.txt", "cp866"),
    ("Привет мир и новые документы.txt", "cp1251"),
    ("Привет мир и новые документы.txt", "koi8_u"),
    ("Größenänderung für Übungsblätter.txt", "cp1252"),
    ("Ελληνικά έγγραφα και οδηγίες.txt", "cp1253"),
    ("מסמכים בעברית והוראות התקנה.txt", "cp1255"),
]


@pytest.mark.parametrize(("text", "codec"), _CLEAR_NAMES)
def test_a_clear_name_decides_alone(text: str, codec: str) -> None:
    assert NameEncodingGuess().decode(text.encode(codec)) == (text, codec)


def test_a_clear_name_fixes_the_codec_for_the_names_after_it() -> None:
    guess = NameEncodingGuess()
    clear = "日本語の資料フォルダ.txt"
    assert guess.decode(clear.encode("cp932")) == (clear, "cp932")
    assert guess.codec == "cp932"
    # Alone, this name would say too little.
    assert guess.decode("呆.txt".encode("cp932")) == ("呆.txt", "cp932")


def test_codecs_that_read_the_names_alike_stay_open_until_the_language_shows() -> None:
    # cp1250 reads these German letters exactly as cp1252 does. The name is decoded,
    # but the codec is fixed only once the names are clearly German and not, say,
    # Hungarian, whose later names cp1252 would get wrong.
    guess = NameEncodingGuess()
    first = "Größenänderung für Übungsblätter.txt"
    assert guess.decode(first.encode("cp1252")) == (first, "cp1252")
    assert guess.codec is None
    second = "Straßenverzeichnis der Städte und Gemeinden für Fußgänger.txt"
    assert guess.decode(second.encode("cp1252")) == (second, "cp1252")
    assert guess.codec == "cp1252"


def test_one_accented_letter_is_not_enough() -> None:
    guess = NameEncodingGuess()
    assert guess.decode(b"caf\xe9.txt") is None
    assert guess.codec is None


def test_dos_and_windows_latin_are_told_apart() -> None:
    text = "Übungsblätter für Schüler und Größenänderung.txt"
    for codec in ("cp850", "cp1252"):
        assert NameEncodingGuess().decode(text.encode(codec)) == (text, codec)


def test_a_weak_first_name_falls_back_and_later_names_decode() -> None:
    guess = NameEncodingGuess()
    weak = "呆.txt".encode("gbk")
    assert guess.decode(weak) is None
    clear = "文件命名空间顶部的目录.txt"
    assert guess.decode(clear.encode("gbk")) == (clear, "gbk")
    assert guess.codec == "gbk"
    # The first name keeps the answer it was given: a second listing of the same
    # archive must not rename a member.
    assert guess.decode(weak) is None
    assert guess.decode(clear.encode("gbk")) == (clear, "gbk")


def test_the_answer_for_a_name_depends_only_on_the_names_before_it() -> None:
    names = [
        "古墳.JPG".encode("euc_jp"),
        "不動山古墳出土埴輪.JPG".encode("euc_jp"),
        "美作市野形出土の陶棺.JPG".encode("euc_jp"),
    ]
    whole = NameEncodingGuess()
    answers = [whole.decode(raw) for raw in names]
    for count in range(1, len(names) + 1):
        prefix = NameEncodingGuess()
        assert [prefix.decode(raw) for raw in names[:count]] == answers[:count]


def test_a_name_the_fixed_codec_cannot_decode_is_left_to_the_fallback() -> None:
    guess = NameEncodingGuess()
    clear = "日本語の資料フォルダ.txt"
    assert guess.decode(clear.encode("cp932")) == (clear, "cp932")
    assert guess.decode(b"bad\x81\x20name.txt") is None


def test_a_name_cut_inside_its_last_character_keeps_the_cut_byte() -> None:
    guess = NameEncodingGuess()
    clear = "日本語の資料フォルダ"
    raw = clear.encode("cp932")
    assert guess.decode(raw) == (clear, "cp932")
    assert guess.decode(raw[:-1]) == (clear[:-1] + "\udc83", "cp932")


def test_valid_utf8_names_keep_a_cut_utf8_name_from_a_legacy_guess() -> None:
    cut = "日本語の資料フォルダ".encode()[:-1]
    # Alone, the cut name is ambiguous bytes; among UTF-8 names it is UTF-8.
    guess = NameEncodingGuess()
    for name in ("日本語の資料.txt", "カタログとマニュアル.txt"):
        guess.note_utf8(name.encode(), name)
    assert guess.decode(cut) is None
    assert guess.codec is None


def test_evidence_stops_after_sixteen_undecided_names() -> None:
    guess = NameEncodingGuess()
    for i in range(16):
        # One stray high byte each, never the same: no code page gains on the others.
        stray = bytes([0x80 + (37 * i) % 128])
        assert guess.decode(b"n%d" % i + stray + b".bin") is None
    clear = "日本語の資料フォルダ.txt".encode("cp932")
    # Undecided after the cap: the format's fallback holds for the whole archive.
    assert guess.decode(clear) is None


def test_decode_fixed_adds_no_evidence() -> None:
    guess = NameEncodingGuess()
    clear = "日本語の資料フォルダ.txt"
    assert guess.decode_fixed(clear.encode("cp932")) is None
    assert guess.codec is None
    assert guess.decode(clear.encode("cp932")) == (clear, "cp932")
    assert guess.decode_fixed("リンク先".encode("cp932")) == ("リンク先", "cp932")


# --- through the readers ---------------------------------------------------------------


def _zip_with_raw_names(raw_names: list[bytes]) -> bytes:
    """A ZIP whose members are named ``raw_names``, stored without the UTF-8 flag."""
    buf = io.BytesIO()
    placeholders = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, raw in enumerate(raw_names):
            placeholder = f"{i:03d}".ljust(len(raw), "X")
            assert len(placeholder) == len(raw)
            zf.writestr(placeholder, b"data")
            placeholders.append(placeholder.encode())
    data = buf.getvalue()
    for placeholder, raw in zip(placeholders, raw_names, strict=True):
        data = data.replace(placeholder, raw)
    return data


def _tar_with_raw_names(raw_names: list[bytes], codec: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT, encoding=codec
    ) as tf:
        for raw in raw_names:
            info = tarfile.TarInfo(raw.decode(codec))
            info.size = 4
            tf.addfile(info, io.BytesIO(b"data"))
    return buf.getvalue()


def _listed(data: bytes, **kwargs: object) -> list[tuple[str, str | None]]:
    with archivey.open_archive(io.BytesIO(data), **kwargs) as reader:  # type: ignore[arg-type]
        return [(m.name, m.name_encoding) for m in reader.members()]


def _streamed(data: bytes) -> list[tuple[str, str | None]]:
    with archivey.open_archive(NonSeekableBytesIO(data), pipe=True) as reader:
        return [(m.name, m.name_encoding) for m, _ in reader.stream_members()]


_JAPANESE = ["資料/", "資料/日本語の説明書.txt", "資料/カタログ.txt"]


@pytest.mark.parametrize(("texts", "codec"), [(_JAPANESE, "cp932")] + [
    ([text], codec) for text, codec in _CLEAR_NAMES
])  # fmt: skip
def test_a_zip_and_a_tar_list_guessed_names(texts: list[str], codec: str) -> None:
    raw_names = [text.encode(codec) for text in texts]
    expected = [text.rstrip("/") for text in texts]
    for data in (
        _zip_with_raw_names(raw_names),
        _tar_with_raw_names(raw_names, codec),
    ):
        listed = _listed(data)
        # The lone directory name "資料/" is two characters: too little to decide, so
        # it keeps the format's fallback. Every name after it is guessed.
        start = 1 if texts is _JAPANESE else 0
        assert [name for name, _ in listed[start:]] == expected[start:]
        assert {encoding for _, encoding in listed[start:]} == {codec}


def test_a_pipe_and_a_file_give_the_same_names() -> None:
    raw_names = [text.encode("cp932") for text in _JAPANESE]
    for data in (
        _zip_with_raw_names(raw_names),
        _tar_with_raw_names(raw_names, "cp932"),
    ):
        assert _streamed(data) == _listed(data)


def test_a_listing_limit_does_not_change_a_name() -> None:
    data = _zip_with_raw_names([text.encode("cp932") for text in _JAPANESE])
    config = ArchiveyConfig(listing_limits=ListingLimits(max_members=3))
    assert _listed(data, config=config) == _listed(data)


def test_a_fallback_encoding_from_the_caller_turns_the_guess_off() -> None:
    text = "日本語の資料フォルダ.txt"
    data = _zip_with_raw_names([text.encode("cp932")])
    config = ArchiveyConfig(fallback_encoding="latin-1")
    assert _listed(data, config=config) == [
        (text.encode("cp932").decode("latin-1"), "latin-1")
    ]


def test_a_valid_utf8_name_is_never_guessed() -> None:
    # 홈 in cp949 is the bytes C8 A8, which are also the UTF-8 for Ȩ. Valid UTF-8 wins
    # for that name, in an archive whose other names are guessed as cp949.
    korean = "한국어 문서와 설치 안내.txt"
    data = _zip_with_raw_names([korean.encode("cp949"), "홈.md".encode("cp949")])
    assert _listed(data) == [(korean, "cp949"), ("Ȩ.md", None)]


def test_an_undecided_archive_keeps_each_formats_fallback() -> None:
    raw = b"caf\xe9.txt"
    assert _listed(_zip_with_raw_names([raw])) == [(raw.decode("cp437"), "cp437")]
    assert _listed(_tar_with_raw_names([raw], "latin-1")) == [
        (raw.decode("utf-8", "surrogateescape"), "surrogateescape")
    ]


def test_a_zip_comment_takes_no_part_in_the_guess() -> None:
    text = "日本語の資料フォルダ.txt"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("X" * len(text.encode("cp932")), b"data")
        zf.comment = b"C" * len("日本語のコメント".encode("cp932"))
    data = buf.getvalue()
    data = data.replace(b"X" * len(text.encode("cp932")), text.encode("cp932"))
    data = data.replace(zf.comment, "日本語のコメント".encode("cp932"))
    with archivey.open_archive(io.BytesIO(data)) as reader:
        comment = reader.info.comment
        assert [m.name for m in reader.members()] == [text]
    assert comment == "日本語のコメント".encode("cp932").decode("cp437")


def test_a_tar_link_target_reads_with_the_fixed_codec() -> None:
    target = "日本語の資料フォルダ.txt"
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT, encoding="cp932"
    ) as tf:
        tf.addfile(tarfile.TarInfo(target))
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = target
        tf.addfile(link)
    with archivey.open_archive(io.BytesIO(buf.getvalue())) as reader:
        actual, alias = reader.members()
        assert actual.name == alias.link_target == target
