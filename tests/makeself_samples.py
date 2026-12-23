"""makeself archives built from the ones in ``fixtures/makeself``, for the tests of their
reader and archivey's own."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

DATA = Path(__file__).parent / "fixtures" / "makeself"


def split(data: bytes) -> tuple[bytes, bytes]:
    """A fixture's header and payloads."""
    skip = int(re.search(rb'^skip="([0-9]+)"$', data, re.MULTILINE).group(1))
    end = 0
    for _ in range(skip):
        end = data.index(b"\n", end) + 1
    return data[:end], data[end:]


def rebuilt(header: bytes, payloads: bytes) -> bytes:
    """``header`` with its ``skip`` line set to its line count, then ``payloads``."""
    header = re.sub(
        rb'^skip="[0-9]+"$',
        b'skip="%d"' % header.count(b"\n"),
        header,
        count=1,
        flags=re.MULTILINE,
    )
    return header + payloads


def with_payloads(payloads: list[bytes]) -> bytes:
    """The 2.7.1 fixture's header over ``payloads``, its sizes and digests listed for
    each (all-zero digests: makeself writes those where it computed none)."""
    header, _ = split((DATA / "gzip-2.7.1.run").read_bytes())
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


def with_payload(name: str, payload: bytes) -> bytes:
    """``name``'s header over ``payload``, its CRC, MD5 and sizes recomputed."""
    from archivey_package_formats import makeself

    header, _ = split((DATA / name).read_bytes())
    crc = makeself._Cksum()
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
