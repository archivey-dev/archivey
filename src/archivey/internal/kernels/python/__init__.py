"""archivey's Python decoders in the API of ``archivey_speedups``.

Each module here is the Python twin of the package module of the same name, with the
classes, functions, arguments and attributes call sites use. The package's state
methods (``getstate``, ``from_state``, and ``copy`` where no call site needs it) are
left out. The twins raise archivey's errors, as the package's kernels do through
:mod:`archivey.internal.kernels.rust`.

Four kernels have no twin here: ``crc16_arc``, ``lzw``, ``lzx`` and ``zip_legacy``. Each
one's Python decoder lives with its format
(:func:`archivey.internal.backends.lha_reader.crc16_arc`; ``unix_compress_decoder`` and
``zip_methods_decoder`` in the package ``archivey-legacy-formats``, ``lzx_decoder`` in
``archivey-package-formats``).
"""
