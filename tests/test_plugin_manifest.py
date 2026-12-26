"""``archivey-manifest.toml`` as text: what is accepted, and what is refused with which
reason. Finding the file in an installed package is ``test_plugin_discovery.py``."""

from __future__ import annotations

import re

import pytest

from archivey.internal import manifest as manifest_module
from archivey.internal.manifest import MAX_MANIFEST_BYTES, ManifestError, read_manifest
from archivey.types import (
    ArchiveFormat,
    CompressionAlgorithm,
    ContainerFormat,
    StreamFormat,
)

ZOO = """
api = "1.0"

[[format]]
name = "zoo"
extensions = [".zoo"]
signatures = [{ offset = 20, hex = "dca7c4fd" }]
handler = "archivey_zoo.reader:ZooHandler"
"""


def _read(text: str) -> manifest_module.Manifest:
    return read_manifest(text.encode(), package="archivey_zoo")


def _zoo(line: str) -> manifest_module.Manifest:
    return _read(ZOO + line)


def test_a_format_becomes_an_entry_like_core_s_own() -> None:
    read = _read(
        ZOO
        + """
probe = "archivey_zoo.probe:is_zoo"
password = true
requires = ["zoolib", "zoo.fast"]
install_hint = "pip install zoolib"
encoding = true
non_seekable_reason = "its index is at the end"
"""
    )
    assert (read.api, read.names, read.compatible) == ((1, 0), ("zoo",), True)
    (entry,) = read.formats
    assert entry.handler == "archivey_zoo.reader:ZooHandler"
    assert entry.format == ArchiveFormat("zoo")
    assert entry.extensions == (".zoo",)
    assert entry.magic == ((20, bytes.fromhex("dca7c4fd")),)
    assert entry.probe == "archivey_zoo.probe:is_zoo"
    assert entry.supports_password
    assert entry.requires == ("zoolib", "zoo.fast")
    assert entry.install_hint == "pip install zoolib"
    assert entry.uses_encoding
    assert entry.non_seekable_reason == "its index is at the end"
    assert not entry.sequential


def test_only_the_name_and_the_handler_are_required() -> None:
    (entry,) = _read(
        'api = "1.0"\n[[format]]\nname = "zoo"\nhandler = "archivey_zoo:Zoo"\n'
    ).formats
    assert (entry.extensions, entry.magic, entry.probe) == ((), (), None)


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ('extension = ".zoo"', "'extension'"),
        ("password = 1", "password"),
        ('sequential = "yes"', "sequential"),
        ('requires = "zoolib"', "requires"),
        ('requires = ["zoo lib"]', "requires"),
        ('install_hint = ""', "install_hint"),
        ('probe = "archivey_zoo.probe"', "probe"),
        ('probe = "os:system"', "probe"),
        ('probe = "archivey_zoo2.probe:x"', "probe"),
        ('sequential = true\nnon_seekable_reason = "x"', "non_seekable_reason"),
        ("salvage = true", "salvage"),
        ('refines = "xar"', "refines"),
        ('refines = [{ format = "zoo" }]', "refines"),
        ('refines = [{ format = "x", check = "os:system" }]', "refines"),
        # Another package's format, archivey's own among them, or itself.
        ('refines = [{ format = "zip", check = "archivey_zoo:x" }]', "refines"),
        ('refines = [{ format = "zoo", check = "archivey_zoo:x" }]', "refines"),
    ],
)
def test_a_wrong_key_names_the_format_and_the_key(line: str, reason: str) -> None:
    with pytest.raises(ManifestError) as caught:
        _zoo(line)
    assert "'zoo'" in str(caught.value)
    assert reason in str(caught.value)


def test_a_narrower_format_comes_after_the_one_it_refines() -> None:
    """Formats are registered in the file's order and a check goes with the wider one's
    entry, so a manifest in the other order would lose the check without a word."""
    narrower = ZOO.replace('api = "1.0"', "").replace('"zoo"', '"zoopkg"')
    narrower = narrower.replace('".zoo"', '".zpkg"').replace("dca7c4fd", "dca7c4fe")
    narrower += 'refines = [{ format = "zoo", check = "archivey_zoo:x" }]\n'
    wider = ZOO.replace('api = "1.0"', "")
    assert [
        entry.format.container.value for entry in _read(ZOO + narrower).formats
    ] == [
        "zoo",
        "zoopkg",
    ]
    with pytest.raises(ManifestError, match="'zoo', which is no earlier format"):
        _read('api = "1.0"\n' + narrower + wider)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"dca7c4fd"', '"dca7c4f"'),
        ('"dca7c4fd"', '""'),
        ("offset = 20", "offset = -4"),
        ("offset = 20", "offset = true"),
        ("offset = 20, ", ""),
        ('[".zoo"]', '["zoo"]'),
        ('[".zoo"]', '".zoo"'),
        ('"archivey_zoo.reader:ZooHandler"', '"archivey_zoo.reader"'),
        ('"archivey_zoo.reader:ZooHandler"', '"other.reader:ZooHandler"'),
        ('"archivey_zoo.reader:ZooHandler"', '"archivey_zoo..reader:ZooHandler"'),
        ('handler = "archivey_zoo.reader:ZooHandler"', ""),
        ('name = "zoo"', 'name = "Zoo"'),
        ('name = "zoo"', "name = 3"),
        ('name = "zoo"', ""),
        ('api = "1.0"', "api = 1.0"),
        ('api = "1.0"', 'api = "1"'),
        ('api = "1.0"', 'api = "1.0.0"'),
        ('api = "1.0"', 'api = "01.0"'),
        ('api = "1.0"', ""),
        ('api = "1.0"', 'api = "1.0"\ncodecs = 1'),
        ("[[format]]", "[format]"),
        ("[[format]]", "[[format"),
    ],
)
def test_a_wrong_value_is_refused(old: str, new: str) -> None:
    assert old in ZOO
    with pytest.raises(ManifestError):
        _read(ZOO.replace(old, new, 1))


ZOZ = """
api = "1.0"

[[codec]]
name = "zoz"
extensions = [".zz1"]
signatures = [{ offset = 0, hex = "5a4f5a" }]
handler = "archivey_zoo.zoz:ZozHandler"
speedups = ["fast_zoz"]

[[method]]
name = "zoz"
handler = "archivey_zoo.zoz:RawHandler"
"""


def test_a_codec_and_a_method_may_share_a_name_with_each_other_and_a_format() -> None:
    read = _read(ZOZ + ZOO.replace('"zoo"', '"zoz"').partition("\n\n")[2])
    names = [ContainerFormat("zoz"), StreamFormat("zoz"), CompressionAlgorithm("zoz")]
    assert list(read.names) == names
    assert [type(name) for name in read.names] == [type(name) for name in names]
    codec, method = read.codecs
    assert codec.handler == "archivey_zoo.zoz:ZozHandler"
    assert codec.name == StreamFormat("zoz")
    assert (codec.extensions, codec.magic) == ((".zz1",), ((0, b"ZOZ"),))
    assert (codec.speedups, codec.requires, codec.probe) == (("fast_zoz",), (), None)
    assert method.name == CompressionAlgorithm("zoz")


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ('extensions = [".z"]', "method 'zoz' has 'extensions'"),
        ('signatures = [{ offset = 0, hex = "00" }]', "method 'zoz' has 'signatures'"),
        ('probe = "archivey_zoo.zoz:is_zoz"', "method 'zoz' has 'probe'"),
        ("password = true", "method 'zoz' has 'password'"),
        ('requires = ["x"]\nspeedups = ["x"]', "method 'zoz': speedups lists 'x'"),
        (
            '[[codec]]\nname = "zoz"\nhandler = "archivey_zoo:Z"',
            "lists a codec twice",
        ),
    ],
)
def test_a_wrong_codec_or_method_is_refused(line: str, reason: str) -> None:
    with pytest.raises(ManifestError, match=re.escape(reason)):
        _read(ZOZ + line)


def test_a_file_that_is_no_manifest_is_refused() -> None:
    for data in (
        b"",
        b"\xff\xfe",
        b'api = "1.0"',
        b"a = " + b"[" * 100_000,
        b"#" * (MAX_MANIFEST_BYTES + 1),
        (ZOO + ZOO.split("\n\n", 1)[1]).encode(),
    ):
        with pytest.raises(ManifestError):
            read_manifest(data, package="archivey_zoo")


@pytest.mark.parametrize(
    ("host", "asked", "compatible"),
    [
        ((1, 0), "1.0", True),
        ((1, 0), "1.1", False),
        ((1, 1), "1.0", True),
        ((1, 1), "1.1", True),
        ((1, 10), "1.9", True),
        ((2, 5), "1.0", False),
        ((1, 5), "2.0", False),
    ],
)
def test_the_host_s_major_is_equal_and_its_minor_not_lower(
    monkeypatch: pytest.MonkeyPatch, host: tuple[int, int], asked: str, compatible: bool
) -> None:
    monkeypatch.setattr(manifest_module, "API_VERSION", host)
    assert _read(ZOO.replace("1.0", asked, 1)).compatible is compatible


def test_the_names_are_read_for_an_api_this_archivey_does_not_offer() -> None:
    read = _read(
        ZOO.replace("1.0", "7.0", 1) + 'shape = "new"\n[[format]]\nname = "zoo2"\n'
    )
    assert not read.compatible
    assert read.names == ("zoo", "zoo2")
    assert read.formats == ()
