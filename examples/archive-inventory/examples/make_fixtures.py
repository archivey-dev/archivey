"""Create deterministic archives and a matching directory with the standard library."""

import argparse
import gzip
import hashlib
import io
import random
import stat
import tarfile
import zipfile
from pathlib import Path

MTIME = 1700000000
DOS_TIME = (2023, 11, 14, 22, 13, 20)


def zip_payload(target: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(target, "w") as archive:
        for name, body in members.items():
            item = zipfile.ZipInfo(name, DOS_TIME)
            item.create_system = 3
            item.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(item, body, compress_type=zipfile.ZIP_DEFLATED)


def tar_payload(target: Path, members: dict[str, bytes]) -> None:
    with (
        target.open("wb") as handle,
        gzip.GzipFile(filename="", fileobj=handle, mode="wb", mtime=0) as stream,
        tarfile.open(fileobj=stream, mode="w|") as archive,
    ):
        for name, body in reversed(list(members.items())):
            item = tarfile.TarInfo(name)
            item.mtime, item.mode, item.size = MTIME, 0o644, len(body)
            archive.addfile(item, io.BytesIO(body))


def generate(root: Path, scale: int, large_mib: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "README.md": b"# Release\n",
        "src/app.py": b"print('hello')\n",
        "assets/logo.dat": b"logo\0",
        "empty.txt": b"",
    }
    zip_payload(root / "release.zip", files)
    tar_payload(root / "release.tar.gz", files)
    updated = files.copy()
    updated["docs/logo.dat"] = updated.pop("assets/logo.dat")
    updated["src/app.py"] = b"print('hello again')\n"
    zip_payload(root / "updated.zip", updated)
    zip_payload(
        root / "nested.zip",
        {
            "README.md": files["README.md"],
            "packages/release.tar.gz": (root / "release.tar.gz").read_bytes(),
            "packages/updated.zip": (root / "updated.zip").read_bytes(),
        },
    )
    if not scale:
        return
    for count in sorted({64, scale}):
        entries = {
            f"data/{i:06}.dat": hashlib.sha256(f"fixture-{i}".encode()).digest()
            for i in range(count)
        }
        zip_payload(root / f"small-{count}.zip", entries)
        tar_payload(root / f"small-{count}.tar.gz", entries)
        directory = root / f"small-{count}-raw" / "data"
        directory.mkdir(parents=True, exist_ok=True)
        for name, body in entries.items():
            (directory.parent / name).write_bytes(body)

    if large_mib:
        rng = random.Random(4928)
        large = {f"sample-{i}.bin": rng.randbytes(large_mib << 20) for i in range(3)}
        zip_payload(root / "large.zip", large)
        tar_payload(root / "large.tar.gz", large)
        directory = root / "large-raw"
        directory.mkdir(exist_ok=True)
        for name, body in large.items():
            (directory / name).write_bytes(body)

    # Stage copies of a small release to represent a software mirror.
    bundle = (root / "release.tar.gz").read_bytes()
    zip_payload(
        root / "nested-many.zip",
        {f"packages/{i:04}.tar.gz": bundle for i in range(128)},
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument(
        "--scale",
        type=int,
        default=0,
        help="add performance fixtures with this many files",
    )
    parser.add_argument(
        "--large-mib", type=int, default=0, help="size of each of three large files"
    )
    parser.add_argument(
        "--hundred-thousand", action="store_true", help="add a 100,000-member ZIP"
    )
    args = parser.parse_args()
    generate(args.directory, args.scale, args.large_mib)
    if args.hundred_thousand:
        zip_payload(
            args.directory / "small-100000.zip",
            {f"data/{i:06}.dat": f"small value {i}".encode() for i in range(100000)},
        )


if __name__ == "__main__":
    main()
