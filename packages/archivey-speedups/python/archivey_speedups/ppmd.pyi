from _typeshed import ReadableBuffer as Buffer

class Decompressor:
    def __init__(
        self,
        variant: int,
        order: int,
        mem_size: int,
        *,
        restore_method: int = 0,
        size: int | None = None,
    ) -> None: ...
    def decompress(self, data: Buffer, max_length: int = -1) -> bytes: ...
    def end_input(self) -> None: ...
    @property
    def eof(self) -> bool: ...
    @property
    def unused_data(self) -> bytes: ...
    @property
    def needs_input(self) -> bool: ...
