"""Snappy's native packages, for the framing in ``snappy_framed``: a raw-block decoder
(compress-utils, else cramjam) and a CRC-32C (google-crc32c, else crc32c).

:class:`SnappyNative` is what ``SnappyHandler.native`` names, built by
``call.native(optional=True)`` in this process or in a decoder child. It imports
nothing from archivey, so a child loads it without archivey's package (``import
archivey.internal`` alone takes half a second there).
"""

from __future__ import annotations

import importlib
import sys
import warnings
from collections.abc import Callable
from typing import Any

# The packages for each job, in archivey's order of preference.
DECODERS = ("compress_utils", "cramjam")
CRCS = ("google_crc32c", "crc32c")


def compress_utils_has(module: Any, algorithm: str) -> bool:
    """Whether the compress-utils ``module`` decodes ``algorithm`` (``"lzo"``,
    ``"snappy"``). A copy of ``decoder_worker.compress_utils_has``: keep the two in
    step (this module imports nothing from archivey). Each algorithm is a build
    option of compress-utils, and a build without one raises ``CompressError`` for
    every input, as it does for damaged data.
    ``is_available`` is in every version archivey accepts (0.12.1 and later)."""
    try:
        return bool(module.is_available(algorithm))
    except ValueError:  # "Unknown algorithm": a name this build does not know
        return False


def _import(name: str, failed: dict[str, str]) -> Any:
    module = sys.modules.get(name)
    if module is not None:
        # Imported by an earlier stream: a stream of one chunk costs less than the
        # import machinery does.
        return module
    try:
        with warnings.catch_warnings():
            # google-crc32c warns at import when it falls back to its Python CRC,
            # which is then skipped.
            warnings.simplefilter("ignore", RuntimeWarning)
            return importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - any import failure means absent
        # Found but broken (a missing shared library raises ImportError, a bad wheel
        # anything): read as if it were absent, as ``LazyOptional.load`` does in
        # core. Only a package found on disk is imported here, so this is never a
        # plain "not installed". ``libraries_failed`` hands it to archivey, which
        # warns in the caller's process: a decoder child's log is not kept.
        failed[name] = repr(exc)
        return None


def _decoder(name: str, module: Any) -> Callable[[bytes, int], bytes | None] | None:
    """``name``'s raw-block decoder, which returns ``None`` for a block the package
    refuses, or ``None`` when ``module`` cannot decode Snappy."""
    if name == "compress_utils":
        if not compress_utils_has(module, "snappy"):
            return None
        decompress = module.decompress
        algorithm = module.Algorithm.snappy
        error = module.CompressError

        def decode_compress_utils(block: bytes, size: int) -> bytes | None:
            try:
                # expected_size is an upper bound on the output, so this cannot
                # allocate more than the varint the parent already checked.
                return decompress(block, algorithm, expected_size=size)
            except error:
                return None

        return decode_compress_utils
    decompress_raw = module.snappy.decompress_raw
    refused = module.DecompressionError

    def decode_cramjam(block: bytes, size: int) -> bytes | None:
        try:
            return bytes(decompress_raw(block))
        except refused:
            return None

    return decode_cramjam


def _crc32c(name: str, module: Any) -> Callable[[bytes], int] | None:
    """``name``'s CRC-32C, or ``None`` when it does not run in native code:
    google-crc32c imports without its C extension when that fails to load, then
    runs its own Python CRC, slower than archivey's, and says so in
    ``implementation``."""
    if name == "google_crc32c":
        if getattr(module, "implementation", None) != "c":
            return None
        google: Callable[[bytes], int] = module.value
        return google
    fallback: Callable[[bytes], int] = module.crc32c
    return fallback


class SnappyNative:
    """The first of ``libraries`` that works for each job: imported here, and a
    package that imports but cannot do the job (a compress-utils build without
    Snappy, google-crc32c without its C extension) skipped."""

    def __init__(self, libraries: tuple[str, ...]) -> None:
        self._decode: Callable[[bytes, int], bytes | None] | None = None
        self._crc: Callable[[bytes], int] | None = None
        used: list[str] = []
        failed: dict[str, str] = {}
        for name in libraries:
            if name in DECODERS and self._decode is None:
                module = _import(name, failed)
                decode = None if module is None else _decoder(name, module)
                if decode is not None:
                    self._decode = decode
                    used.append(name)
            elif name in CRCS and self._crc is None:
                module = _import(name, failed)
                crc = None if module is None else _crc32c(name, module)
                if crc is not None:
                    self._crc = crc
                    used.append(name)
        self._used = used
        self._failed = failed

    def libraries_used(self) -> list[str]:
        """The packages in use, at most one per job."""
        return self._used

    def libraries_failed(self) -> dict[str, str]:
        """The packages found but failed to import, to why."""
        return self._failed

    def chunk(self, body: bytes, size: int) -> tuple[bytes, int] | None:
        """One data chunk's work, so its bytes cross a child's pipe once each way.

        With ``size`` >= 0, ``body`` is a raw block declaring ``size`` bytes, decoded
        here; ``None`` when the decoder refuses it. With ``size`` -1, ``body`` is the
        data itself, and the data returned is empty. The CRC-32C of the data comes
        second, or -1 when no CRC package is in use."""
        if size >= 0:
            assert self._decode is not None
            data = self._decode(body, size)
            if data is None:
                return None
            out = data
        else:
            data, out = body, b""
        return out, -1 if self._crc is None else self._crc(data)
