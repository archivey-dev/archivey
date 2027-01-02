"""A pass over a nonsolid RAR reads encrypted members that share a password with one
``unrar`` run, and gives what reading each member on its own gives.

The fixtures hold eight compressed members: ``a.txt`` to ``e.txt`` under the password
``one`` and ``f.txt`` to ``h.txt`` under ``two``, added by a second ``rar`` run. Each
run has its own salt.
"""

from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from pathlib import Path

import pytest

from archivey import open_archive
from archivey.exceptions import ArchiveyError
from archivey.internal.backends.rar import passes as rar_passes, reader as rr
from archivey.internal.backends.rar.reader import RarReader
from tests.conftest import requires, requires_unrar_cli

_FIXTURES = Path(__file__).parent / "fixtures" / "rar"
_RUNS = _FIXTURES / "encrypted_runs"
_VERSIONS = ["rar5", "rar4"]
_NAMES = [f"{letter}.txt" for letter in "abcdefgh"]

pytestmark = requires_unrar_cli()


def _expected(name: str) -> bytes:
    index = "abcdefgh".index(name[0])
    return (f"member {index} " * (1 if index == 3 else 40 + index)).encode()


def _count_runs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    real = rr.open_unrar_p

    def spawn(path: Path, **kwargs: object) -> object:
        calls.append(kwargs.get("password"))
        return real(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rr, "open_unrar_p", spawn)
    return calls


def _outcomes(
    source: object, password: object, *, prefix: int | None = None
) -> list[tuple[str, object, list[str]]]:
    """Each member's bytes, or its error's type and message, and what its read
    reported."""
    seen: list[tuple[str, object, list[str]]] = []
    with open_archive(source, password=password) as reader:  # type: ignore[arg-type]
        for member, stream in reader.stream_members():
            assert stream is not None
            got: object
            try:
                got = stream.read(-1 if prefix is None else prefix)
                stream.close()
            except ArchiveyError as exc:
                got = (type(exc), str(exc))
            codes = [d.code.value for d in stream.diagnostics.retained]
            seen.append((member.name, got, codes))
    return seen


@pytest.mark.parametrize("version", _VERSIONS)
@pytest.mark.parametrize("stream_source", [False, True], ids=["path", "stream"])
def test_members_under_one_password_share_a_run(
    monkeypatch: pytest.MonkeyPatch, version: str, stream_source: bool
) -> None:
    path = _RUNS / f"{version}.rar"
    source: object = BytesIO(path.read_bytes()) if stream_source else path
    runs = _count_runs(monkeypatch)
    seen = _outcomes(source, ["one", "two"])
    assert [(name, data) for name, data, _ in seen] == [
        (name, _expected(name)) for name in _NAMES
    ]
    if version == "rar5":
        assert runs == ["one", "two"]
    else:
        # RAR 1.5-4 has no password check: a candidate is tried on one member per
        # group first. One at a time these eight took at least two runs each.
        assert len(runs) < 2 * len(_NAMES)
        assert runs.count("one") + runs.count("two") == len(runs)


@pytest.mark.parametrize("version", _VERSIONS)
def test_one_password_needs_at_most_one_more_run(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """The run itself, and for RAR 1.5-4 one member decoded to confirm the password."""
    path = _RUNS / f"{version}.rar"
    runs = _count_runs(monkeypatch)
    with open_archive(path, password="one") as reader:
        for member, stream in reader.stream_members():
            if stream is not None and member.name in _NAMES[:5]:
                assert stream.read() == _expected(member.name)
    assert len(runs) == (1 if version == "rar5" else 2)


@requires("cryptography")  # archivey reads the encrypted headers itself
def test_members_of_a_header_encrypted_archive_share_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headers proved the password, so nothing is decoded to confirm it."""
    path = _FIXTURES / "encrypted_header__rar4.rar"
    monkeypatch.setattr(RarReader, "_decrypts_natively", lambda self, raw: False)
    with open_archive(path, password="header_password") as reader:
        expected = {m.name: reader.read(m) for m in reader.members() if m.is_file}
    runs = _count_runs(monkeypatch)
    seen = _outcomes_of_files(path, "header_password")
    assert seen == expected
    assert len(runs) == 1


def _outcomes_of_files(path: Path, password: str) -> dict[str, bytes]:
    with open_archive(path, password=password) as reader:
        return {
            m.name: s.read()
            for m, s in reader.stream_members()
            if s is not None and m.is_file
        }


def _intact(data: bytes) -> bytes:
    return data


def _damaged(data: bytes) -> bytes:
    """``c.txt``'s packed data with its last cipher block changed."""
    with open_archive(BytesIO(data), password="one") as reader:
        raw = reader.members()[2]._raw
    assert isinstance(raw, rr.RarMemberInfo)
    out = bytearray(data)
    out[raw.data_offset + raw.compress_size - 5] ^= 0xFF
    return bytes(out)


@pytest.mark.parametrize("version", _VERSIONS)
@pytest.mark.parametrize("change", [_intact, _damaged])
@pytest.mark.parametrize("prefix", [None, 5], ids=["whole", "prefix"])
@pytest.mark.parametrize(
    "password",
    [None, "one", "two", "wrong", ["one", "two"], ["two", "one"], ["no", "nope"]],
    ids=str,
)
def test_a_batch_gives_what_reading_each_member_alone_gives(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    change: Callable[[bytes], bytes],
    prefix: int | None,
    password: object,
) -> None:
    """Bytes, errors and reports, with a missing or wrong password and with damage.

    Two differences are meant. A damaged member in a run ends in the digest mismatch,
    where alone its short output comes first or, with a RAR 1.5-4 candidate list, the
    password is doubted. And a prefix read of a RAR 1.5-4 member in a run is not
    reported as unverified: another member's CRC proved the password.
    """
    data = change((_RUNS / f"{version}.rar").read_bytes())
    batched = _outcomes(BytesIO(data), password, prefix=prefix)
    monkeypatch.setattr(rar_passes, "plan_batches", lambda reader: [])
    alone = _outcomes(BytesIO(data), password, prefix=prefix)
    # The members each password's runs serve. The damage in ``c.txt`` ends the first
    # run, so ``d.txt`` and ``e.txt`` are read alone after it.
    proved = {"one": "ab" if change is _damaged else "abcde", "two": "fgh"}.get(
        str(password), ""
    )
    for (name, got, codes), (_, got_alone, codes_alone) in zip(
        batched, alone, strict=True
    ):
        if change is _damaged and name == "c.txt":
            assert prefix is not None or not isinstance(got, bytes)
            continue
        assert got == got_alone, name
        if version == "rar4" and prefix is not None and name[0] in proved:
            assert codes_alone == ["encrypted_member_unverified"], name
            codes_alone = []
        assert codes == codes_alone, name


@pytest.mark.parametrize("version", _VERSIONS)
def test_a_provider_is_asked_no_more_than_for_each_member_alone(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    path = _RUNS / f"{version}.rar"

    def asked(answers: dict[str, str]) -> tuple[list[object], object]:
        requests: list[object] = []

        def provider(request: object) -> str | None:
            member = getattr(request, "member", None)
            name = getattr(member, "name", None)
            requests.append(name)
            return answers.get(name or "", None) if requests.count(name) == 1 else None

        seen = _outcomes(path, provider)
        return requests, seen

    answers = dict.fromkeys(_NAMES[:5], "one") | dict.fromkeys(_NAMES[5:], "two")
    for given in (answers, {}, dict.fromkeys(_NAMES, "wrong")):
        batched = asked(given)
        with monkeypatch.context() as alone:
            alone.setattr(rar_passes, "plan_batches", lambda reader: [])
            single = asked(given)
        assert batched[1] == single[1]
        assert len(batched[0]) <= len(single[0])


def test_a_password_unrar_cannot_take_is_refused_member_by_member() -> None:
    seen = _outcomes(_RUNS / "rar4.rar", "one\nmore")
    assert all("line break" in str(got) for _, got, _ in seen)
