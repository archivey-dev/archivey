"""The guess for member names in an undeclared legacy encoding.

``archivey.internal.name_encoding`` chooses a codec for names that are not valid UTF-8
under ``ArchiveyConfig(fallback_encoding="auto")``. The measurements behind its
constants are in ``dev-docs/investigations/name-encoding-guess.md``; these tests pin the
rules.
"""

from __future__ import annotations

import dataclasses
import io
import struct
import tarfile
import zipfile
import zlib
from typing import Any

import pytest

import archivey
from archivey import ArchiveyConfig
from archivey.config import ListingLimits
from archivey.diagnostics import DiagnosticCode
from archivey.internal import name_encoding
from archivey.internal.backends.rar.parser import parse_rar_archive
from archivey.internal.name_encoding import NameEncodingGuess, NameFallback
from tests.streams_util import NonSeekableBytesIO
from tests.test_cab import LIBARCHIVE
from tests.test_iso import _build_rr_iso, _latin1_names_with_joliet_image
from tests.test_rar_reader import RAR_ID, _rar3_file_block, _rar3_main_and_end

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
    assert guess._codec == "cp932"
    # Alone, this name would say too little.
    assert guess.decode("呆.txt".encode("cp932")) == ("呆.txt", "cp932")


def test_codecs_that_read_the_names_alike_stay_open_until_the_language_shows() -> None:
    # cp1250 reads these German letters exactly as cp1252 does. The name is decoded,
    # but the codec is fixed only once the names are clearly German and not, say,
    # Hungarian, whose later names cp1252 would get wrong.
    guess = NameEncodingGuess()
    first = "Größenänderung für Übungsblätter.txt"
    assert guess.decode(first.encode("cp1252")) == (first, "cp1252")
    assert guess._codec is None
    second = "Straßenverzeichnis der Städte und Gemeinden für Fußgänger.txt"
    assert guess.decode(second.encode("cp1252")) == (second, "cp1252")
    assert guess._codec == "cp1252"


def test_one_accented_letter_is_not_enough() -> None:
    guess = NameEncodingGuess()
    assert guess.decode(b"caf\xe9.txt") is None
    assert guess._codec is None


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
    assert guess._codec == "gbk"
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


@pytest.mark.parametrize("raw", [b"foo\x81", b"foo\x81bar"])
def test_an_undefined_byte_in_a_single_byte_codec_is_no_cut(raw: bytes) -> None:
    guess = NameEncodingGuess()
    clear = "Größenänderung für Übungsblätter.txt"
    assert guess.decode(clear.encode("cp1252")) == (clear, "cp1252")
    assert guess.decode(raw) is None


def test_no_long_name_is_kept_once_the_evidence_is_closed() -> None:
    # White box: both would hold the names' bytes for the life of the reader.
    guess = NameEncodingGuess()
    guess.decode("日本語の資料フォルダ".encode("cp932") * 10_000)
    assert guess._frozen and not guess._early
    guess = NameEncodingGuess()
    text = "日本語の資料" * 10_000
    guess.note_utf8(text.encode(), text)
    assert not guess._utf8_seen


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
    assert guess._codec is None


def test_evidence_stops_after_a_cap() -> None:
    guess = NameEncodingGuess()
    for i in range(name_encoding._MAX_NAMES):
        # The same undecided word in every name: it counts once.
        assert guess.decode(b"%d caf\xe9.bin" % i) is None
    clear = "日本語の資料フォルダ.txt".encode("cp932")
    # Undecided at the cap: the format's fallback holds for the rest of the archive.
    assert guess.decode(clear) is None


def test_only_the_start_of_a_huge_name_is_scored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(name_encoding, "_MAX_BYTES", 64)
    clear = "日本語の資料フォルダ と "
    evidence = name_encoding._Evidence()
    evidence.add((clear * 50).encode("cp932"))
    start = name_encoding._Evidence()
    start.add((clear * 50).encode("cp932")[:64])
    assert evidence.words == start.words
    # The whole name is still decoded.
    guess = NameEncodingGuess()
    assert guess.decode((clear * 50).encode("cp932")) == (clear * 50, "cp932")


def test_a_word_repeated_in_many_names_counts_once() -> None:
    # Seen in a real archive: thirty names with one German word each time said a
    # little for cp1250 over cp437, and the sum looked like proof.
    guess = NameEncodingGuess()
    for i in range(40):
        assert guess.decode("dreißig".encode("cp437") + b" %d.txt" % i) is None


def test_ascii_letters_beside_another_script_are_not_a_guess() -> None:
    # "ausführen" in cp1252 reads as "ausfьhren" in cp1251.
    guess = NameEncodingGuess()
    for text in ("ausführen.txt", "Prüfung für Schüler.txt", "Übung.txt"):
        found = guess.decode(text.encode("cp1252"))
        assert found is None or found[0] == text


def test_japanese_names_from_a_chinese_pc_read_as_gbk() -> None:
    # GBK holds the kana and most kanji, and Chinese Windows wrote such archives.
    text = "日本語の資料フォルダとカタログ.txt"
    assert NameEncodingGuess().decode(text.encode("gbk")) == (text, "gbk")


def test_a_kana_name_stays_open_between_gbk_and_euc_jp() -> None:
    # The two hold the kana at the same codes, so the name is right either way, and a
    # name with kanji decides between them.
    guess = NameEncodingGuess()
    kana, kanji = "カタログとマニュアル.txt", "日本語の資料フォルダ.txt"
    found = guess.decode(kana.encode("euc_jp"))
    assert found is not None and found[0] == kana
    assert guess._codec is None
    assert guess.decode(kanji.encode("euc_jp")) == (kanji, "euc_jp")


def test_a_second_walk_adds_no_utf8_evidence() -> None:
    name = "日本語の資料.txt"
    guess = NameEncodingGuess()
    for _ in range(3):
        guess.note_utf8(name.encode(), name)
    once = NameEncodingGuess()
    once.note_utf8(name.encode(), name)
    assert guess._utf8_bonus == once._utf8_bonus


def test_text_that_is_not_a_path_is_never_guessed() -> None:
    names = NameFallback("auto")
    clear = "日本語の資料フォルダ.txt"
    assert names.decode_path(clear.encode("cp932")) == (clear, "cp932")
    assert names.decode_text("リンク先".encode("cp932")) is None


# --- through the readers ---------------------------------------------------------------


def _zip_with_raw_names(
    raw_names: list[bytes], *, reverse_directory: bool = False
) -> bytes:
    """A ZIP whose members are named ``raw_names``, stored without the UTF-8 flag."""
    buf = io.BytesIO()
    placeholders = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, raw in enumerate(raw_names):
            placeholder = f"{i:03d}".ljust(len(raw), "X")
            assert len(placeholder) == len(raw)
            zf.writestr(placeholder, b"data")
            placeholders.append(placeholder.encode())
        if reverse_directory:
            zf.filelist.reverse()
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


_AUTO = ArchiveyConfig(fallback_encoding="auto")


def _listed(
    data: bytes, config: ArchiveyConfig = _AUTO
) -> list[tuple[str, str | None]]:
    with archivey.open_archive(io.BytesIO(data), config=config) as reader:
        return [(m.name, m.name_encoding) for m in reader.members()]


def _streamed(data: bytes) -> list[tuple[str, str | None]]:
    with archivey.open_archive(
        NonSeekableBytesIO(data), pipe=True, config=_AUTO
    ) as reader:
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
        # The lone directory name "資料/" is two characters: it may be too little to
        # decide. Every name after it is guessed.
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


def test_a_name_from_a_unicode_path_field_is_still_evidence() -> None:
    # The field is in the central directory only, so a pipe guesses from the first
    # name before it can know that the field names it.
    clear, short = "日本語の資料フォルダ説明書.txt", "メモ.txt"
    raw = clear.encode("cp932")
    data = _zip_with_raw_names([raw, short.encode("cp932")])
    text = clear.encode()
    field = struct.pack("<HHBI", 0x7075, 5 + len(text), 1, zlib.crc32(raw)) + text
    entry = data.index(b"PK\x01\x02")
    patched = bytearray(data)
    struct.pack_into("<H", patched, entry + 30, len(field))
    after_name = entry + 46 + len(raw)
    patched[after_name:after_name] = field
    end = patched.index(b"PK\x05\x06")
    (size,) = struct.unpack_from("<I", patched, end + 12)
    struct.pack_into("<I", patched, end + 12, size + len(field))

    assert _listed(bytes(patched)) == [(clear, None), (short, "cp932")]
    assert _streamed(bytes(patched)) == [(clear, "cp932"), (short, "cp932")]


def test_a_listing_limit_does_not_change_a_name() -> None:
    data = _zip_with_raw_names([text.encode("cp932") for text in _JAPANESE])
    config = dataclasses.replace(_AUTO, listing_limits=ListingLimits(max_members=3))
    assert _listed(data, config=config) == _listed(data)


def test_nothing_is_guessed_unless_asked() -> None:
    text = "日本語の資料フォルダ.txt"
    raw = text.encode("cp932")
    assert _listed(_zip_with_raw_names([raw]), ArchiveyConfig()) == [
        (raw.decode("cp437"), "cp437")
    ]
    assert _listed(_tar_with_raw_names([raw], "cp932"), ArchiveyConfig()) == [
        (raw.decode("utf-8", "surrogateescape"), "surrogateescape")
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
    with archivey.open_archive(io.BytesIO(data), config=_AUTO) as reader:
        comment = reader.info.comment
        assert [m.name for m in reader.members()] == [text]
    assert comment == "日本語のコメント".encode("cp932").decode("cp437")


@pytest.mark.parametrize("link_first", [True, False])
def test_a_tar_symlink_target_is_guessed_as_the_member_it_names(
    link_first: bool,
) -> None:
    target = "日本語の資料フォルダ.txt"
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = target
    entries = [tarfile.TarInfo(target), link]
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT, encoding="cp932"
    ) as tf:
        for info in reversed(entries) if link_first else entries:
            tf.addfile(info)
    with archivey.open_archive(io.BytesIO(buf.getvalue()), config=_AUTO) as reader:
        assert reader.get(target) is not None
        assert reader.get("link").link_target == target  # type: ignore[union-attr]


def test_a_tar_owner_name_is_not_guessed() -> None:
    owner = "日本語の利用者".encode("cp932")
    info = tarfile.TarInfo("日本語の資料フォルダ.txt")
    info.uname = owner.decode("cp932")
    buf = io.BytesIO()
    with tarfile.open(
        fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT, encoding="cp932"
    ) as tf:
        tf.addfile(info)
    with archivey.open_archive(io.BytesIO(buf.getvalue()), config=_AUTO) as reader:
        [member] = reader.members()
    assert member.name_encoding == "cp932"
    assert member.uname == owner.decode("utf-8", "surrogateescape")


def test_the_guess_is_reported_on_the_member() -> None:
    text = "日本語の資料フォルダ.txt"
    data = _zip_with_raw_names([text.encode("cp932")])
    with archivey.open_archive(io.BytesIO(data), config=_AUTO) as reader:
        [member] = reader.members()
        [report] = member.diagnostics
    assert report.code is DiagnosticCode.MEMBER_NAME_FALLBACK_ENCODING
    assert report.context.fallback_encoding == "cp932"  # type: ignore[union-attr]
    assert member.raw_name == text.encode("cp932")


def test_a_rar3_archive_lists_guessed_names() -> None:
    raw_names = [text.encode("cp932") for text in _JAPANESE[1:]]
    main_header, end_header = _rar3_main_and_end()
    data = RAR_ID + main_header
    for raw in raw_names:
        data += _rar3_file_block(raw.replace(b"/", b"\\"), flags=0, pack_lo=0, unp_lo=0)
    data += end_header
    expected = [(text, "cp932") for text in _JAPANESE[1:]]
    assert _listed(data) == expected


def test_a_rar3_header_that_fails_its_crc_is_no_evidence() -> None:
    # The damaged header holds clear Russian; the names after it are Japanese.
    names = NameFallback("auto")
    main_header, end_header = _rar3_main_and_end()
    damaged = bytearray(
        _rar3_file_block(
            "Документы и фотографии.txt".encode("cp866"), flags=0, pack_lo=0, unp_lo=0
        )
    )
    damaged[0] ^= 0xFF
    raw = _JAPANESE[1].encode("cp932").replace(b"/", b"\\")
    good = _rar3_file_block(raw, flags=0, pack_lo=0, unp_lo=0)
    data = RAR_ID + main_header + bytes(damaged) + good + end_header
    parse_rar_archive(io.BytesIO(data), name_fallback=names)
    assert names.decode_path(raw) == (_JAPANESE[1].replace("/", "\\"), "cp932")


def test_a_rar3_header_that_fails_its_crc_gets_no_guessed_name() -> None:
    main_header, end_header = _rar3_main_and_end()
    blocks = [
        bytearray(
            _rar3_file_block(
                text.encode("cp932").replace(b"/", b"\\"), flags=0, pack_lo=0, unp_lo=0
            )
        )
        for text in _JAPANESE
    ]
    blocks[-1][0] ^= 0xFF
    data = RAR_ID + main_header + b"".join(blocks) + end_header
    with archivey.open_archive(io.BytesIO(data), config=_AUTO) as reader:
        found = reader.members_report().members
    assert [m.name_encoding for m in found[1:]] == ["cp932", "windows-1252"]


def test_an_iso_lists_guessed_names_and_link_targets() -> None:
    pytest.importorskip("pycdlib")
    text = "日本語の説明書.txt"
    raw = text.encode("cp932")
    placeholder = "X" * len(raw)

    def populate(iso: Any) -> None:
        iso.add_fp(io.BytesIO(b"x"), 1, "/A.TXT;1", rr_name=placeholder)
        iso.add_symlink("/L.;1", "link", placeholder)
        iso.add_symlink("/M.;1", "absolute", "/" + placeholder)
        iso.add_symlink("/N.;1", "outside", "../gone/" + placeholder)

    data = _build_rr_iso(populate).replace(placeholder.encode(), raw)
    with archivey.open_archive(io.BytesIO(data), config=_AUTO) as reader:
        members = {m.name: m for m in reader.members()}
    assert members[text].name_encoding == "cp932"
    assert members["link"].link_target == text
    assert members["absolute"].link_target == "/" + text
    assert members["outside"].link_target == "../gone/" + text


def test_an_iso_takes_the_joliet_name_before_a_guess() -> None:
    pytest.importorskip("pycdlib")
    data = _latin1_names_with_joliet_image()
    assert sorted(_listed(data)) == sorted(_listed(data, ArchiveyConfig()))


def test_a_cabinet_lists_guessed_names() -> None:
    path = LIBARCHIVE / "test_read_format_cab_filename_cp932.cab"
    with archivey.open_archive(path, config=_AUTO) as reader:
        assert [m.name for m in reader.members()] == [
            "表だよ/漢字.txt",
            "表だよ/一覧表.txt",
        ]


def test_an_archive_opened_inside_another_guesses_for_itself() -> None:
    japanese, russian = "日本語の資料フォルダ.txt", "Привет мир и документы.txt"
    inner = _tar_with_raw_names([russian.encode("cp1251")], "cp1251")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("X" * len(japanese.encode("cp932")), b"data")
        zf.writestr("inner.tar", inner)
    data = buf.getvalue().replace(
        b"X" * len(japanese.encode("cp932")), japanese.encode("cp932")
    )
    with archivey.open_archive(io.BytesIO(data), config=_AUTO) as outer:
        assert outer.members()[0].name == japanese
        with outer.open_nested("inner.tar") as nested:
            assert [m.name for m in nested.members()] == [russian]


def test_a_zip_directory_in_another_order_does_not_change_a_name() -> None:
    # The weak first name stays undecided only when it is met before the others, so the
    # order shows. A file read uses the pipe's order, not the central directory's.
    clear = "文件命名空间顶部的目录.txt"
    data = _zip_with_raw_names(
        ["呆.txt".encode("gbk"), clear.encode("gbk")], reverse_directory=True
    )
    streamed = _streamed(data)
    assert [codec for _, codec in streamed] == ["cp437", "gbk"]
    assert _listed(data) == streamed


@pytest.mark.parametrize("codec", ["cp1253", "cp737"])
def test_greek_names_in_capitals_are_not_read_as_another_script(codec: str) -> None:
    # In KOI8 the bytes are lower-case Cyrillic letters, in cp862 Hebrew ones.
    guess = NameEncodingGuess()
    texts = ["ΒΕΛΟΝΙΣΜΟΣ.JPG", "ΒΑΣΙΛΙΚΗ ΑΣΚΟΜΠΑΝΤΟΥΡΑ.txt", "ΦΩΝΗ ΜΟΥΔΡΟΥ.txt"]
    for text in texts:
        assert guess.decode(text.encode(codec)) in (None, (text, codec))
    text = "Ελληνικά έγγραφα και οδηγίες.txt"
    assert guess.decode(text.encode(codec)) == (text, codec)
