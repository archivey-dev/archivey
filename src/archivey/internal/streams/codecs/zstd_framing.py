"""zstd frame headers (RFC 8878 §3.1.1): the magic, and the window a frame declares."""

from __future__ import annotations

FRAME_MAGIC = b"\x28\xb5\x2f\xfd"

# Magic, frame header descriptor, window descriptor, 4-byte dictionary id, 8-byte
# frame content size: the longest a frame header can be (RFC 8878 §3.1.1.1).
MAX_FRAME_HEADER_SIZE = 18


def frame_window_size(header: bytes) -> int | None:
    """The window a regular zstd frame at offset 0 of ``header`` declares.

    RFC 8878 §3.1.1.1: the window descriptor gives it, or, for a single-segment frame,
    the frame content size does. ``None`` when ``header`` does not start with a regular
    frame whose header it holds in full, or when the descriptor's reserved bit is set.
    """
    if header[: len(FRAME_MAGIC)] != FRAME_MAGIC or len(header) < 5:
        return None
    descriptor = header[4]
    if descriptor & 0x08:
        return None
    single_segment = bool(descriptor & 0x20)
    if not single_segment:
        if len(header) < 6:
            return None
        exponent, mantissa = header[5] >> 3, header[5] & 0x07
        base = 1 << (10 + exponent)
        return base + (base >> 3) * mantissa
    offset = 5 + (0, 1, 2, 4)[descriptor & 0x03]
    size_bytes = (1, 2, 4, 8)[descriptor >> 6]
    field = header[offset : offset + size_bytes]
    if len(field) < size_bytes:
        return None
    content_size = int.from_bytes(field, "little")
    return content_size + 256 if size_bytes == 2 else content_size


def frame_header_size(header: bytes) -> int | None:
    """The size of the regular zstd frame header at offset 0 of ``header``, its magic
    included; ``None`` as for :func:`frame_window_size`."""
    if frame_window_size(header) is None:
        return None
    descriptor = header[4]
    single_segment = bool(descriptor & 0x20)
    size_bytes = (1 if single_segment else 0, 2, 4, 8)[descriptor >> 6]
    return 5 + (not single_segment) + (0, 1, 2, 4)[descriptor & 0x03] + size_bytes


def frame_content_size(header: bytes) -> int | None:
    """The Frame_Content_Size a regular zstd frame at offset 0 of ``header`` declares
    (RFC 8878 §3.1.1.1.4); ``None`` when it declares none, or as for
    :func:`frame_window_size`."""
    if frame_window_size(header) is None:
        return None
    descriptor = header[4]
    single_segment = bool(descriptor & 0x20)
    size_bytes = (1 if single_segment else 0, 2, 4, 8)[descriptor >> 6]
    offset = 5 + (not single_segment) + (0, 1, 2, 4)[descriptor & 0x03]
    field = header[offset : offset + size_bytes]
    if not size_bytes or len(field) < size_bytes:
        return None
    size = int.from_bytes(field, "little")
    return size + 256 if size_bytes == 2 else size
