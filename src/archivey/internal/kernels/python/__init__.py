"""archivey's Python decoders in the API of ``archivey_speedups``.

Each module here is the Python twin of the package module of the same name, with the
classes, functions, arguments and attributes call sites use. The package's state
methods (``getstate``, ``from_state``, and ``copy`` where no call site needs it) are
left out. The twins raise archivey's errors, as the package's kernels do through
:mod:`archivey.internal.kernels.rust`.

Eleven kernels have no twin here: ``adc``, ``crc16_arc``, ``crc32c``, ``lzfse``,
``lzh``, ``lzo1x``, ``lzvn``, ``lzw``, ``lzx``, ``snappy`` and ``zip_legacy``. Each
one's Python version lives with its format: ``lha.crc16_arc``, ``lzh_decoder``,
``unix_compress_decoder`` and ``zip_methods_decoder`` in the package
``archivey-legacy-formats``, ``lzx_decoder`` in ``archivey-package-formats``,
``adc_decoder`` and ``lzfse_decoder`` in ``archivey-dmg``, ``lzo_decoder`` and
``snappy_framed`` in ``archivey-compressors``. PPMd and Brotli have none at all.
"""
