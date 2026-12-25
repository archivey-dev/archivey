"""Assert the zero-dependency core: importable and functional with no third-party deps.

Run in the `core-only` CI leg, where archivey is installed with no extras and no dev
group. It proves two things the full pytest suite (which always has the dev libs) cannot:

1. importing/using the core pulls in **no** third-party runtime package, and
2. the spine works end-to-end on stdlib alone (the directory backend and gzip), and a
   format that needs a package says which.

Exits non-zero with a clear message on any violation.
"""

from __future__ import annotations

import gzip
import os
import sys
import tempfile

import archivey
from archivey import PackageNotInstalledError, open_archive

# 1. Third-party runtime packages MUST NOT be importable in a core-only install.
FORBIDDEN = (
    "backports.zstd",
    "zstandard",
    "lz4",
    "cryptography",
    "py7zr",
    "rarfile",
    "pycdlib",
    "tqdm",
    "pyppmd",
    "inflate64",
    "brotli",
    "rapidgzip",
    "indexed_bzip2",
)
present = []
for mod in FORBIDDEN:
    try:
        __import__(mod)
        present.append(mod)
    except ImportError:
        pass
if present:
    sys.exit(f"FAIL: third-party package(s) present in a core-only install: {present}")

print(f"archivey {archivey.__version__}: zero-dep core import OK")

# 2. The spine works on stdlib alone (directory backend round-trip).
with tempfile.TemporaryDirectory() as d:
    with open(os.path.join(d, "hello.txt"), "wb") as f:
        f.write(b"hi")
    with open_archive(d) as ar:
        names = [m.name for m in ar]
        if "hello.txt" not in names:
            sys.exit(f"FAIL: directory backend did not list hello.txt: {names}")
        data = ar.read("hello.txt")
        if data != b"hi":
            sys.exit(f"FAIL: directory backend read wrong data: {data!r}")

print("directory backend round-trip OK")

# 3. A compressed file the standard library decodes reads; one that a package of
# archivey's decodes is recognised, and the refusal names the package.
# The `.Z` file is ncompress's of b"hi".
_Z_HI = bytes.fromhex("1f9d9068d200")
with tempfile.TemporaryDirectory() as d:
    gz_path = os.path.join(d, "hi.gz")
    with open(gz_path, "wb") as f:
        f.write(gzip.compress(b"hi"))
    with open_archive(gz_path) as ar:
        data = ar.read(ar.members()[0])
        if data != b"hi":
            sys.exit(f"FAIL: gzip core decode wrong data: {data!r}")
    z_path = os.path.join(d, "hi.Z")
    with open(z_path, "wb") as f:
        f.write(_Z_HI)
    try:
        open_archive(z_path).close()
    except PackageNotInstalledError as exc:
        if "pip install archivey-legacy-formats" not in str(exc):
            sys.exit(f"FAIL: the refusal of a .Z file names no package: {exc}")
    else:
        sys.exit("FAIL: a .Z file opened, so a package of archivey's is installed")

print("gzip core decode OK, .Z refused with its package named")
