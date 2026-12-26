"""What the salvage searches (:mod:`.segments`) of gzip, lzip, zstd and LZ4 share: the
unit is a whole member or frame, which starts with a magic at a byte boundary, starts a
fresh decoder, and carries its check at its end. A candidate is the magic with a header
that passes, and its trial decodes the unit to that end."""

from __future__ import annotations

import io
from abc import ABC, abstractmethod
from collections.abc import Callable, Hashable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol

from archivey.exceptions import ArchiveyError, CorruptionError
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs.segments import (
    READ_BUFFER,
    TRIAL_CHUNK,
    TRIAL_FIRST_CHUNK,
    StreamSegment,
    Trial,
    decoder_work,
    segment_stream,
)
from archivey.internal.streams.decompressor_stream import DecompressorStream
from archivey.internal.streams.streamtools.slice import SlicingStream

if TYPE_CHECKING:
    from archivey.internal.config import StreamConfig
    from archivey.internal.streams.codecs.base import StreamCodec

# The most output one call of a trial decode gives, counted by ``draw`` before the next.
_TRIAL_OUTPUT = 1 << 20


class UnitDecode(Protocol):
    """The decode of one unit, for a trial."""

    @property
    def eof(self) -> bool:
        """The unit ended, and every check it carries passed."""
        ...

    def decompress(self, data: bytes, max_length: int) -> bytes:
        """The output of ``data``, at most ``max_length`` bytes of it. Output held back
        comes from further calls with ``b""``, until one returns nothing. Damage raises
        an error :meth:`WholeUnitSegments.refuses` knows."""
        ...

    def close(self) -> None: ...


class WholeUnitSegments(ABC):
    """A :class:`~.segments.StructuredCodec` whose units are whole members or frames
    (module docstring). As built here the stream has no structure step and no known
    decoded offsets; a codec overrides what it has, and says whether each unit stores
    its decoded size."""

    name: str
    unit: str
    magic: bytes
    header_bytes: int
    every_unit_checked = True
    sizes_stored: bool

    @abstractmethod
    def starts_unit(self, head: bytes) -> bool:
        """Whether ``head`` (``header_bytes`` bytes, fewer at the input's end) starts
        with a unit's header that passes."""

    @abstractmethod
    def decode_unit(self, config: StreamConfig) -> UnitDecode:
        """A decode of one unit, from its header."""

    def refuses(self, exc: Exception, config: StreamConfig) -> bool:
        """Whether ``exc``, raised by a :meth:`decode_unit` decode under ``config``,
        says the unit is damaged or cannot be decoded. Never a ``ResourceLimitError``,
        such as a dictionary over ``max_decoder_memory``: it says nothing of the data,
        so it ends the search and the caller learns which limit to raise (design §11).
        """
        return isinstance(exc, CorruptionError)

    @abstractmethod
    def stream_codec(self) -> StreamCodec: ...

    @abstractmethod
    def engine(
        self, source: BinaryIO, segment: StreamSegment, config: StreamConfig
    ) -> DecompressorStream:
        """The codec's own decoder over ``source``, which starts at ``segment`` and which it
        owns. It uses no index of the file: the sizes the units after further damage
        store are not to be trusted."""

    def candidates(self, data: bytes, first_bit: int, end_bit: int) -> list[int]:
        end = -(-end_bit // 8)
        found = []
        at = data.find(self.magic, -(-first_bit // 8))
        while 0 <= at < end:
            if self.starts_unit(data[at : at + self.header_bytes]):
                found.append(8 * at)
            at = data.find(self.magic, at + 1)
        return found

    def trial(
        self,
        read_at: Callable[[int, int], bytes],
        bit: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        input_end: int | None = None,
        memo: dict[str, Any] | None = None,
    ) -> Trial:
        """Decode the unit at ``bit`` to its end. A unit that decodes to nothing starts
        no segment: it holds nothing to recover, and would be listed as an empty
        member."""
        del memo
        start = bit // 8
        work = decoder_work(config)
        # What a trial's decoder reserves is no part of what the archive's reads used.
        config = replace(config, seekable=False, usage=None)
        unit = self.decode_unit(config)
        fed = produced = 0
        size = TRIAL_FIRST_CHUNK
        try:
            while not unit.eof:
                ask = size if max_input is None else min(size, max_input - fed)
                if input_end is not None:
                    left = input_end - start - fed
                    if left <= 0:
                        break
                    ask = min(ask, left)
                if ask <= 0:
                    return Trial(None, fed, limit_reached=True, work=work + fed)
                data = read_at(start + fed, ask)
                if not data:
                    break
                fed += len(data)
                size = min(2 * size, TRIAL_CHUNK)
                while True:
                    try:
                        out = unit.decompress(data, _TRIAL_OUTPUT)
                    except Exception as exc:
                        if from_source_callback(exc) or not self.refuses(exc, config):
                            raise
                        return Trial(None, fed, work=work + fed)
                    if not out:
                        break
                    produced += len(out)
                    if draw is not None:
                        draw(len(out))
                    if unit.eof:
                        break
                    data = b""
            passed = unit.eof and produced > 0
        finally:
            unit.close()
        if not passed:
            return Trial(None, fed, work=work + fed)
        return Trial((start, None), fed, work=work + fed, output=produced)

    def jump(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        *,
        max_input: int | None,
        draw: Callable[[int], None] | None,
        config: StreamConfig,
        memo: dict[str, Any],
        charge: Callable[[int, int, int], bool],
        failed_output: int = 0,
        draw_again: Callable[[int], None] | None = None,
    ) -> tuple[Trial, int | None] | None:
        """No structure says where the next unit starts."""
        return None

    def decoded_start(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int | None,
        found_start: int,
        token: Hashable,
        memo: dict[str, Any],
    ) -> int | None:
        """Never known: a size the failed unit stores is a field no check covers
        (design §4 of
        ``openspec/changes/archive/2026-12-23-salvage-stream-segments``)."""
        return None

    def decoded_hint(
        self,
        read_at: Callable[[int, int], bytes],
        failed_byte: int,
        failed_decoded: int,
        found_start: int,
        memo: dict[str, Any],
    ) -> int | None:
        """The failed unit's decoded start and the sizes of the lost units, added up
        (:meth:`stored_sizes`)."""
        at, decoded = failed_byte, failed_decoded
        while at < found_start:
            sizes = self.stored_sizes(read_at, at)
            if sizes is None:
                return None
            at += sizes[0]
            decoded += sizes[1]
        return decoded if at == found_start else None

    def stored_sizes(
        self, read_at: Callable[[int, int], bytes], start: int
    ) -> tuple[int, int] | None:
        """The compressed (above 0) and decoded sizes the unit at ``start`` states,
        read without decoding it; ``None`` when it does not state both."""
        return None

    def segment_flags(
        self, read_at: Callable[[int, int], bytes], start: int, token: Hashable
    ) -> tuple[bool, bool]:
        return self.every_unit_checked, self.sizes_stored

    def stream_sizes_stored(
        self, read_at: Callable[[int, int], bytes], memo: dict[str, Any]
    ) -> bool:
        return False

    def open(
        self,
        source: BinaryIO,
        segment: StreamSegment,
        config: StreamConfig,
        *,
        repeat_verdict: bool = True,
        stamp: Callable[[ArchiveyError], None] | None = None,
    ) -> BinaryIO:
        segment_config = replace(
            config, source_origin=config.source_origin + segment.compressed_start
        )

        def engine() -> BinaryIO:
            raw = SlicingStream(source, segment.compressed_start)
            return self.engine(
                io.BufferedReader(raw, buffer_size=READ_BUFFER),
                segment,
                segment_config,
            )

        return segment_stream(
            engine,
            self.stream_codec(),
            config,
            repeat_verdict=repeat_verdict,
            stamp=stamp,
        )
