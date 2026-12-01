"""Throwaway: find which one-byte flip crashes Python on Windows 3.14 (issue #1872).

Runs the body of test_a_one_byte_flip_in_a_volume_set_lists_what_the_default_lists
one case at a time, printing (and flushing) each step before it runs, so the last
line before a crash names the volume, offset and mode. Run with -X faulthandler.
"""

from __future__ import annotations

import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from archivey import ArchiveyError, open_archive  # noqa: E402
from tests.test_rar_salvage import _VOLUME_SETS, _write_set  # noqa: E402


def say(text: str) -> None:
    print(text, flush=True)
    sys.stderr.flush()


def main() -> None:
    say(f"python {sys.version}")
    say(f"zlib {zlib.ZLIB_VERSION} runtime {getattr(zlib, 'ZLIB_RUNTIME_VERSION', '?')}")
    say(f"zlib-ng {getattr(zlib, 'ZLIBNG_VERSION', '-')}")
    names = sys.argv[1:] or ["tinyvol_cut", "tinyvol_cut_solid"]
    for name in names:
        volumes = _VOLUME_SETS[name]()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            path = _write_set(tmp_path, volumes)
            for index, (volume_name, data) in enumerate(volumes[:-1]):
                for offset in range(0, len(data), 3):
                    flipped = bytearray(data)
                    flipped[offset] ^= 0xFF
                    (tmp_path / volume_name).write_bytes(bytes(flipped))
                    for salvage in (False, True):
                        say(f"{name} vol={index} off={offset} salvage={salvage}")
                        try:
                            with open_archive(path, salvage=salvage) as reader:
                                reader.members_report()
                        except ArchiveyError as exc:
                            say(f"  -> {type(exc).__name__}")
                        except RecursionError as exc:
                            say(f"  -> RecursionError {exc}")
                (tmp_path / volume_name).write_bytes(data)
        say(f"{name} done")


if __name__ == "__main__":
    main()
