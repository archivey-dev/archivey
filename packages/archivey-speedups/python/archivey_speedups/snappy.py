"""Raw Snappy blocks, decoded whole to the size the block declares. Snappy's framing
format (``.sz``) wraps each block in a chunk with a CRC-32C: see
:func:`archivey_speedups.crc32c`."""

from archivey_speedups._speedups import snappy_decompress as decompress

__all__ = ["decompress"]
