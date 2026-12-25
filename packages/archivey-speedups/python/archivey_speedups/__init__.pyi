from collections.abc import Mapping
from typing import Final

from _typeshed import ReadableBuffer as Buffer

from archivey_speedups import (
    adc as adc,
    bcj2 as bcj2,
    brotli as brotli,
    filters as filters,
    lzfse as lzfse,
    lzh as lzh,
    lzo1x as lzo1x,
    lzvn as lzvn,
    lzw as lzw,
    lzx as lzx,
    ppmd as ppmd,
    snappy as snappy,
    zip_legacy as zip_legacy,
    zipcrypto as zipcrypto,
)

KERNELS: Final[Mapping[str, int]]

class CodecError(ValueError): ...
class CorruptDataError(CodecError): ...
class TruncatedDataError(CodecError): ...
class UnsupportedDataError(CodecError): ...

def crc16_arc(data: Buffer, value: int = 0, /) -> int: ...
def crc32c(data: Buffer, value: int = 0, /) -> int: ...
