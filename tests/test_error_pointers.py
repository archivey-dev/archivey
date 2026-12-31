"""Errors that say what to do next: a URL given as a string, a known format archivey does
not read, a ratio limit an honest file crosses, and a zstd frame made with a raw
dictionary.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest

import archivey
from archivey import ArchiveyConfig, open_archive, open_stream
from archivey.config import DecoderLimits
from archivey.exceptions import (
    CorruptionError,
    FormatDetectionError,
    ResourceLimitError,
)
from tests.conftest import requires_zstd, zstd_backend

_ENTRY_POINTS = [open_archive, open_stream, archivey.detect_format]


@pytest.mark.parametrize("call", _ENTRY_POINTS, ids=lambda call: call.__name__)
def test_a_url_string_says_how_to_open_a_url(call: Any) -> None:
    with pytest.raises(FileNotFoundError, match=r"fsspec\.open\(url\)") as caught:
        call("https://user:secret@example.com/a.zip?sig=secret")
    # The URL whole, with its "//", and without what may be a credential.
    assert caught.value.filename == "https://example.com/a.zip"
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("htps://user:secret@host/a.zip?sig=secret", "htps://host/a.zip"),
        (
            "zip://x.txt::https://user:secret@host/a.zip?sig=secret",
            "zip://...",
        ),
        ("zip://x.txt::https://host/a.zip", "zip://x.txt::https://host/a.zip"),
        (
            "simplecache::https://user:secret@host/a.zip?sig=secret",
            "simplecache::https://host/a.zip",
        ),
        # Nothing tells a "::" in a password or a query from one between links.
        ("https://user:pa::secret@host/a.zip", "https://..."),
        ("https://user:pa::secret/word@host/a.zip", "https://..."),
        ("https://user:pa::secret://word@host/a.zip", "https://..."),
        ("https://host/a.zip?token=abc::secret", "https://..."),
        ("https://host/a.zip#abc::secret", "https://..."),
        (
            "simplecache::https://host/a.zip?token=abc::secret",
            "simplecache::https://...",
        ),
        ("zip://x::https://u:secret::secret@host/a.zip", "zip://..."),
    ],
)
def test_a_mistyped_or_chained_url_shows_no_secret(url: str, shown: str) -> None:
    with pytest.raises(FileNotFoundError) as caught:
        open_archive(url)
    assert caught.value.filename == shown
    assert "secret" not in str(caught.value)


def test_a_url_in_a_volume_list_says_how_to_open_a_url() -> None:
    urls = [f"https://user:secret@host/a.7z.00{n}?sig=secret" for n in (1, 2)]
    with pytest.raises(FileNotFoundError, match=r"fsspec\.open\(url\)") as caught:
        open_archive(urls)
    assert caught.value.filename == "https://host/a.7z.001"
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize("path", ["C://nothing.zip", "nothing.zip", "a:b//c.zip"])
def test_a_missing_local_path_is_not_taken_for_a_url(path: str) -> None:
    with pytest.raises(OSError) as caught:
        open_archive(path)
    assert "fsspec" not in str(caught.value)


def test_a_local_path_that_reads_like_a_url_still_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "ab:"
    try:
        folder.mkdir()
        with zipfile.ZipFile(folder / "x.zip", "w") as archive:
            archive.writestr("a.txt", b"a")
    except OSError:
        pytest.skip("no ':' in a file name here")
    monkeypatch.chdir(tmp_path)
    with open_archive("ab://x.zip") as archive:
        assert [m.name for m in archive.members()] == ["a.txt"]


def _ext_image() -> bytes:
    """The fields of an ext4 superblock, as mkfs.ext4 1.47 writes them."""
    head = bytearray(4096)
    head[1024 + 0x18 : 1024 + 0x1C] = (0).to_bytes(4, "little")
    head[1024 + 0x38 : 1024 + 0x3A] = b"\x53\xef"
    head[1024 + 0x3A : 1024 + 0x3C] = (1).to_bytes(2, "little")
    head[1024 + 0x4C : 1024 + 0x50] = (1).to_bytes(4, "little")
    return bytes(head)


# The first bytes of a file each tool wrote, and zeros after them.
_UNREAD = {
    "WIM": b"MSWIM\0\0\0\xd0\0\0\0\0\r\x01\0",
    "pipable WIM": b"WLPWM\0\0\0\xd0\0\0\0\0\r\x01\0",
    "VHDX": b"vhdxfileQ\0E\0M\0U\0",
    "VHD": b"conectix\0\0\0\x02\0\x01\0\0",
    "VMDK": b"KDMV\x01\0\0\0\x03\0\0\0",
    "QCOW2": b"QFI\xfb\0\0\0\x03",
    "ZPAQ": b"7kSt\xa01\x83\xd3\x8c\xb2(\xb0\xd3zPQ\x02\x01",
    "lrzip": b"LRZI\0\x06\xe0\x93\x04\0",
    "ACE": b"\x12\x34\x31\0\0\0\x90**ACE**\x14\x14",
    "StuffIt": b"SIT!\0\x01\0\0\x01\0rLau\x02",
    "ext4": _ext_image(),
}


@pytest.mark.parametrize("name", _UNREAD)
@pytest.mark.parametrize("call", _ENTRY_POINTS, ids=lambda call: call.__name__)
def test_a_format_archivey_does_not_read_is_named(call: Any, name: str) -> None:
    data = _UNREAD[name].ljust(8192, b"\0")
    with pytest.raises(FormatDetectionError) as caught:
        call(io.BytesIO(data))
    message = str(caught.value)
    assert name in message
    assert "archivey does not read" in message
    # The advice for a file with no signature does not apply.
    assert "no magic" not in message


def test_a_fixed_vhd_is_named_by_its_footer() -> None:
    """The disk comes first, and the cookie only in the last 512 bytes."""
    data = bytes(1 << 20) + _UNREAD["VHD"].ljust(512, b"\0")
    with pytest.raises(FormatDetectionError, match="a VHD disk image"):
        open_archive(io.BytesIO(data))


def test_two_bytes_alone_are_not_an_ext_image() -> None:
    head = bytearray(b"\xff" * 4096)
    head[1024 + 0x38 : 1024 + 0x3A] = b"\x53\xef"
    with pytest.raises(FormatDetectionError) as caught:
        open_archive(io.BytesIO(bytes(head)))
    assert "ext4" not in str(caught.value)


def _zip_with_zeros() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("blank.img", bytes(6 << 20))
    return out.getvalue()


def test_the_ratio_error_names_the_limit_to_raise(tmp_path: Path) -> None:
    data = _zip_with_zeros()
    pattern = r"raise DecoderLimits\.max_ratio"
    with (
        open_archive(io.BytesIO(data)) as archive,
        pytest.raises(ResourceLimitError, match=pattern),
    ):
        archive.read("blank.img")
    with (
        open_archive(io.BytesIO(data)) as archive,
        pytest.raises(ResourceLimitError, match=pattern),
    ):
        archive.extract_all(tmp_path / "out")
    # What it says works.
    config = ArchiveyConfig(decoder_limits=DecoderLimits(max_ratio=None))
    with open_archive(io.BytesIO(data), config=config) as archive:
        assert archive.read("blank.img") == bytes(6 << 20)


@requires_zstd()
def test_a_zstd_frame_with_a_raw_dictionary_mentions_the_dictionary() -> None:
    """Nothing in the frame says it needs one, so the error can only offer it."""
    zstd = zstd_backend()
    text = b"".join(b"line %d of a file\n" % i for i in range(400))
    raw = zstd.ZstdDict(text, is_raw=True)
    data = zstd.compress(text[1000:5000], zstd_dict=raw)
    with (
        open_stream(io.BytesIO(data)) as stream,
        pytest.raises(CorruptionError, match="dictionary"),
    ):
        stream.read()
