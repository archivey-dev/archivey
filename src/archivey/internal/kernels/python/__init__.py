"""archivey's Python decoders in the API of ``archivey_speedups``.

Each module here is the Python twin of the package module of the same name, with the
classes, functions, arguments and attributes call sites use. The package's state
methods (``getstate``, ``from_state``, and ``copy`` where no call site needs it) are
left out. The twins raise archivey's errors, as the package's kernels do through
:mod:`archivey.internal.kernels.rust`.

Four kernels have no twin here: ``crc16_arc``, ``crc32c``, ``lzw`` and ``snappy``. Each
one's Python version lives with its format, which leaves core with it
(:func:`archivey.internal.backends.lha_reader.crc16_arc`,
:mod:`archivey.internal.streams.codecs.unix_compress_decoder`,
:mod:`archivey.internal.streams.codecs.snappy_framed`). PPMd and Brotli have none at
all.
"""
