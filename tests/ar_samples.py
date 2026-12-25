"""ar archives built member by member, for the tests of the reader and archivey's own."""

from __future__ import annotations


def ar(*members: tuple[bytes, bytes]) -> bytes:
    """An ar archive of (name field, data) pairs, the name field written as given."""
    out = bytearray(b"!<arch>\n")
    for name, data in members:
        out += name.ljust(16) + b"0".ljust(12) + b"0".ljust(6) + b"0".ljust(6)
        out += b"644".ljust(8) + str(len(data)).encode().ljust(10) + b"`\n" + data
        out += b"\n" * (len(data) & 1)
    return bytes(out)


def header(name: bytes, size: int) -> bytes:
    """The header of a member, as GNU ar writes it, over ``size`` bytes of data."""
    return (
        name.ljust(16)
        + b"0".ljust(12)
        + b"0".ljust(6)
        + b"0".ljust(6)
        + b"100644".ljust(8)
        + str(size).encode().ljust(10)
        + b"`\n"
    )


LONG = [f"a_rather_long_member_name_{i}.o" for i in range(3)]
AR_FILES = [
    ("short1.o", b"x" * 101),
    *[(n, b"y" * (50 + i)) for i, n in enumerate(LONG)],
]
AR_FILES += [("short2.o", b"z" * 33), ("short3.o", b"w" * 64)]


def gnu_ar(files: list[tuple[str, bytes]] = AR_FILES) -> tuple[bytes, dict[str, int]]:
    """A GNU ar archive with a long-name table, and where each header starts (the
    table's under ``"//"``)."""
    table = b""
    fields: dict[str, bytes] = {}
    for name, _data in files:
        if len(name) > 15:
            fields[name] = b"/%d" % len(table)
            table += name.encode() + b"/\n"
        else:
            fields[name] = name.encode() + b"/"
    out = bytearray(b"!<arch>\n")
    offsets: dict[str, int] = {}
    entries: list[tuple[str, bytes, bytes]] = [("//", b"//", table)] if table else []
    entries += [(name, fields[name], data) for name, data in files]
    for key, field, data in entries:
        offsets[key] = len(out)
        out += header(field, len(data)) + data + b"\n" * (len(data) & 1)
    return bytes(out), offsets


def archive_with_offsets(
    files: list[tuple[str, bytes]],
) -> tuple[bytes, dict[str, int]]:
    """An archive of ``files``, and the offset of each one's header by its name."""
    out = bytearray(b"!<arch>\n")
    offsets = {}
    for name, data in files:
        short = name.rsplit("/", 1)[-1].encode() + b"/"
        offsets[short.decode()[:-1]] = len(out)
        out += header(short, len(data)) + data + b"\n" * (len(data) % 2)
    return bytes(out), offsets
