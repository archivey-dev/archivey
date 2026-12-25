"""Child-process side of the isolated native decoders (``codecs/decoder_child.py``).

A native decoder can take the whole process down on hostile input, and no ``try`` can
catch that. ``ArchiveyConfig.process_isolation`` decides which decoders run in a child
process instead: pyppmd and rapidgzip by default, every native decoder under
``NATIVE_DECODERS``, archivey-speedups' decoding kernels included. The child runs this
file as a script (``python -P decoder_worker.py``), owns one decoder object at a time,
and answers one request at a time; the parent keeps all the decoding logic.

rapidgzip's child runs this file too (``python -P decoder_worker.py rapidgzip
[bzip2]``), which loads ``rapidgzip_worker.py`` by path and hands it this module, so
the two share the frame, the error payload and the helpers below. rapidgzip has its own
messages because it is a seekable stream that reads its source through the parent, not
a decompressor object.

This file imports nothing from ``archivey``: importing any ``archivey`` module imports
the whole package, which takes longer than decoding a small member. At the top it
imports only a few small standard-library modules (``tests/test_worker_scripts.py``
lists them), so the parent, which imports it for the constants, pays almost nothing;
each codec's library is imported inside its loader, so a child imports only the codec
it is asked for.

Protocol. Every frame in both directions is ``FRAME`` (tag, integer argument, payload
size), all little-endian, then the payload.

Parent to child:

- ``OPEN``: payload ``marshal.dumps((codec, args, kwargs))``. The child replies once
  after importing the codec's library and once after building the decoder with
  ``args`` and ``kwargs``. pyppmd's constructor allocates the model the archive
  declares, and a child that dies or raises between the two replies failed
  allocating (pyppmd before 1.3.2 aborted there rather than raise).
- ``CALL``: argument the size of a ``marshal.dumps((method, args, kwargs, has_data))``
  header at the start of the payload; the rest of the payload is the input, passed as
  the first argument when ``has_data``.
- ``GET``: payload an attribute name; the reply's output is that attribute's bytes.
- ``CLOSE``: drop the decoder. No reply; the next message is an ``OPEN``.

Child to parent, one per request (two per ``OPEN``):

- ``OK``: argument the size of a ``marshal``ed state dict at the start of the payload,
  then the output bytes. The state holds ``eof``, ``needs_input``, a ``result`` that is
  not bytes, and the lengths (not the bytes) of ``unused_data`` and ``unconsumed_tail``:
  both are the end of input the parent sent, so the parent rebuilds them from its copy.
  For archivey-speedups it also holds a ``report`` of the kernel's attributes
  (:class:`_Codecs`).
- ``ERR``: payload ``ERROR_SEPARATOR``-joined module, qualified type name, errno (or
  empty) and message, UTF-8. See :func:`error_payload`.

The parent closes stdin to end the child.

The frames travel on the descriptors the child started with as stdin and stdout, which
``main`` moves to new numbers before it serves: descriptors 0 and 1 then read and write
the null device, so a native decoder that reads stdin or writes to stdout touches no
frame.
"""

from __future__ import annotations

import importlib
import marshal
import signal
import struct
import sys

# Not ``typing.TYPE_CHECKING``: importing ``typing`` takes about 6 ms, on every child start.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import IO, Any

# The payload size is 64 bits: a held PPMd member goes to the child in one request,
# and ``max_ppmd_held_input=None`` puts no bound on it.
FRAME = struct.Struct("<BqQ")
# The range of FRAME's integer argument, its signed 64-bit ``q``.
ARG_MIN, ARG_MAX = -(1 << 63), (1 << 63) - 1

# Parent to child.
OPEN, CALL, GET, CLOSE = 1, 2, 3, 4
# Child to parent.
OK, ERR = 1, 2

ERROR_SEPARATOR = "\n"

# The command-line argument that runs rapidgzip's worker instead of this one.
RAPIDGZIP_ARG = "rapidgzip"


_READ_STEP = 1 << 20


def read_exact_or_none(
    stream: IO[bytes], size: int, *, step: int | None = _READ_STEP
) -> bytes | None:
    """``size`` bytes from ``stream``, or ``None`` if it ends first. Both ends of every
    child's pipes read frames with it.

    The parent reads a reply in ``step``-sized pieces: a buffered read allocates what it
    is asked for up front, and a reply's size is only as true as the child that wrote
    it. The pieces cost the parent one extra copy of each reply. A worker reads what
    the trusted parent sent with ``step=None``, in one read, so its peak memory stays
    one payload."""
    if step is None:
        data = stream.read(size) if size else b""
        return data if len(data) == size else None
    parts: list[bytes] = []
    while size:
        chunk = stream.read(min(size, step))
        if not chunk:
            return None
        parts.append(chunk)
        size -= len(chunk)
    return b"".join(parts)


def error_payload(exc: BaseException) -> bytes:
    """The ``ERR`` payload for ``exc``: its type's module and qualified name, its
    ``errno`` (or empty) and its message, joined by ``ERROR_SEPARATOR``."""
    cls = type(exc)
    module, name = cls.__module__, cls.__qualname__
    message = str(exc)
    if isinstance(exc, UnicodeDecodeError) and isinstance(exc.object, bytes):
        # rapidgzip quotes an input byte in some messages ("... magic string 'BZh' ...
        # with \xf2 ..."). When that byte is not UTF-8, the message fails to decode on
        # its way to Python, and this error holds the message's bytes. The message is
        # the decoder's error, so it is reported as one, readable.
        module, name = "builtins", "RuntimeError"
        message = exc.object.decode("utf-8", "replace")
    errno = getattr(exc, "errno", None)
    fields = (module, name, "" if errno is None else str(errno), message)
    return ERROR_SEPARATOR.join(fields).encode("utf-8", "replace")


def parse_error_payload(payload: bytes) -> tuple[str, str, int | None, str]:
    """``(module, name, errno, message)`` from an ``ERR`` payload."""
    text = payload.decode("utf-8", "replace")
    module, _, rest = text.partition(ERROR_SEPARATOR)
    name, _, rest = rest.partition(ERROR_SEPARATOR)
    errno_text, _, message = rest.partition(ERROR_SEPARATOR)
    try:
        errno = int(errno_text) if errno_text else None
    except ValueError:
        errno = None
    return module, name, errno, message


def disable_core_dumps() -> None:
    """Ask the system not to write a core dump when this process crashes.

    A crash here is expected on corrupt or hostile input (the reason this process
    exists), so a core is useless, and it is large: about the size of the model or
    dictionary the archive declared, or, for rapidgzip, its whole address space of
    several GB. ``RLIMIT_CORE`` of 0 stops a core file but not a core piped to a crash
    handler (``core_pattern`` starting with ``|``: apport, systemd-coredump), which the
    kernel feeds whatever the limit while this process stays alive with its pipes open
    and the parent waits: measured, 2 to 4 s per rapidgzip abort with a handler that
    only drains the pipe. Linux skips the dump entirely for a process that is not
    dumpable.

    Best effort: anything missing (no ``resource`` on Windows, a Python built without
    ``ctypes``, no ``prctl``) is skipped.
    """
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            pr_set_dumpable = 4
            ctypes.CDLL(None).prctl(pr_set_dumpable, 0, 0, 0, 0)
        except (ImportError, OSError, AttributeError):
            pass


def prepare_child() -> None:
    """What every worker does first: no core dumps, and no reaction to Ctrl-C.

    A terminal's Ctrl-C signals the whole foreground process group, this child too.
    The parent decides what an interrupt means.
    """
    disable_core_dumps()
    signal.signal(signal.SIGINT, signal.SIG_IGN)


# Codec loaders: each imports its library and returns the constructor ``OPEN`` calls.
# The imports stay inside the functions so a child imports only its own codec. The
# optional libraries go through ``import_module``: several have no type stubs.


def _load_zlib() -> Callable[..., Any]:
    import zlib

    return zlib.decompressobj


def _load_bz2() -> Callable[..., Any]:
    import bz2

    return bz2.BZ2Decompressor


def _load_lzma() -> Callable[..., Any]:
    import lzma

    return lzma.LZMADecompressor


def _load_zstd() -> Callable[..., Any]:
    try:
        zstd = importlib.import_module("compression.zstd")  # 3.14+
    except ImportError:
        zstd = importlib.import_module("backports.zstd")
    return zstd.ZstdDecompressor


def _load_lz4_frame() -> Callable[..., Any]:
    return importlib.import_module("lz4.frame").LZ4FrameDecompressor


def _load_lz4_block() -> Callable[..., Any]:
    # A function, not an object: the "decoder" is the module, and CALL runs
    # ``decompress`` on it.
    block = importlib.import_module("lz4.block")
    return lambda: block


def _load_inflate64() -> Callable[..., Any]:
    return importlib.import_module("inflate64").Inflater


def _load_ppmd7() -> Callable[..., Any]:
    return importlib.import_module("pyppmd").Ppmd7Decoder


def _load_ppmd8() -> Callable[..., Any]:
    return importlib.import_module("pyppmd").Ppmd8Decoder


class KernelPanic(Exception):
    """A Rust panic in an archivey-speedups kernel. PyO3 raises ``PanicException``, a
    ``BaseException`` that ``_serve`` would not report, so :class:`_Codecs` raises this
    instead, and the parent rebuilds it as a panic (``kernels.child.ChildPanic``)."""


def _kernel_call(function: Callable[..., Any], args: Any, kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except Exception:
        raise
    except BaseException as exc:
        if type(exc).__name__ == "PanicException":
            raise KernelPanic(str(exc)) from None
        raise


class _Codecs:
    """archivey-speedups' decoding kernels, one kernel object at a time.

    ``build`` makes the object from its dotted name in the package (such as
    ``"lzw.Decompressor"`` or ``"lzx.Decompressor"``); every other ``CALL``
    runs that object's method of the same name. :meth:`report` goes with each reply
    (``_state``): the attributes the parent's wrappers read after each call, so that
    reading one costs no round trip.
    """

    # The kernel attributes reported with each reply, where the kernel has them.
    REPORTED = (
        "truncation",
        "header_params",
        "nine_bit_widens",
        "clear_offsets",
        "output_size",
        "total_in",
        "total_out",
    )

    def __init__(self, module: Any) -> None:
        self._module = module
        self._kernel: Any = None

    def kernels(self) -> dict[str, int]:
        """The package's ``KERNELS`` table."""
        return dict(self._module.KERNELS)

    def build(self, name: str, args: list[Any], kwargs: dict[str, Any]) -> None:
        self._kernel = None
        target = self._module
        for part in name.split("."):
            target = getattr(target, part)
        self._kernel = _kernel_call(target, args, kwargs)

    def lzo1x(self, block: bytes, out_size: int | None, max_size: int | None) -> bytes:
        """One LZO1X block: the package's ``lzo1x.decompress``."""
        return self._one_shot("lzo1x", block, out_size, max_size)

    def adc(self, data: bytes, out_size: int | None, max_size: int | None) -> bytes:
        """One ADC run: the package's ``adc.decompress``."""
        return self._one_shot("adc", data, out_size, max_size)

    def lzfse(self, data: bytes, out_size: int | None, max_size: int | None) -> bytes:
        """One LZFSE stream: the package's ``lzfse.decompress``."""
        return self._one_shot("lzfse", data, out_size, max_size)

    def lzvn(self, data: bytes, out_size: int | None, max_size: int | None) -> bytes:
        """Raw LZVN: the package's ``lzvn.decompress``."""
        return self._one_shot("lzvn", data, out_size, max_size)

    def snappy(self, block: bytes, out_size: int | None, max_size: int | None) -> bytes:
        """One raw Snappy block: the package's ``snappy.decompress``."""
        return self._one_shot("snappy", block, out_size, max_size)

    def _one_shot(
        self, kernel: str, data: bytes, out_size: int | None, max_size: int | None
    ) -> bytes:
        """``kernel.decompress(data, ...)``, given ``out_size`` or ``max_size``."""
        decompress = getattr(self._module, kernel).decompress
        sizes = {"out_size": out_size, "max_size": max_size}
        given = {name: size for name, size in sizes.items() if size is not None}
        return _kernel_call(decompress, (data,), given)

    def report(self) -> dict[str, object]:
        report: dict[str, object] = {}
        for name in self.REPORTED:
            value = getattr(self._kernel, name, _MISSING)
            if value is not _MISSING:
                report[name] = value
        return report

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        value = getattr(self._kernel, name)
        if not callable(value):
            return value
        return lambda *args, **kwargs: _kernel_call(value, args, kwargs)


_MISSING = object()


def _load_archivey_speedups() -> Callable[..., Any]:
    module = importlib.import_module("archivey_speedups")
    return lambda: _Codecs(module)


LOADERS: dict[str, Callable[[], Callable[..., Any]]] = {
    "zlib": _load_zlib,
    "bz2": _load_bz2,
    "lzma": _load_lzma,
    "zstd": _load_zstd,
    "lz4.frame": _load_lz4_frame,
    "lz4.block": _load_lz4_block,
    "inflate64": _load_inflate64,
    "ppmd7": _load_ppmd7,
    "ppmd8": _load_ppmd8,
    "archivey_speedups": _load_archivey_speedups,
}

# The prefix of a codec name that is a package codec's native object
# (``CodecHandler.native``): ``"native:bz3.backends:BZ3Decompressor"``.
NATIVE_PREFIX = "native:"


def _load_native(target: str) -> Callable[..., Any]:
    """The object ``"module:Name"`` names (``Name`` may be dotted), imported here:
    a package codec's native decoder class, or a worker class of its package. With
    ``|<file>`` after it, the module is run from that file: one of an installed
    plugin's own, which the parent checked."""
    target, _, path = target.partition("|")
    module_name, _, name = target.partition(":")
    found: Any = (
        _run_file(module_name, path) if path else _import_native_module(module_name)
    )
    for part in name.split("."):
        found = getattr(found, part)
    return found


def _import_native_module(module_name: str) -> Any:
    """``module_name`` imported, or, in a child for a module of archivey's own (the
    worker class of a codec still in core until it moves to its package, such as
    mozlz4's), loaded from its file: importing it as ``archivey.…`` imports the whole
    package first. Such a module imports no ``archivey`` module itself. The parent,
    which resolves a path with this code too, has ``archivey`` imported already and
    imports the module as usual."""
    if module_name.partition(".")[0] != "archivey" or "archivey" in sys.modules:
        return importlib.import_module(module_name)
    import os

    # This file is ``archivey/internal/streams/codecs/decoder_worker.py``.
    top = os.path.abspath(__file__)
    for _ in range(5):
        top = os.path.dirname(top)
    return _run_file(module_name, os.path.join(top, *module_name.split(".")) + ".py")


def _run_file(module_name: str, path: str) -> Any:
    """``module_name`` run from ``path``, without its package, which would import all of
    archivey. Such a module imports only the libraries it needs. ``path`` may be in a
    ZIP file on ``sys.path``, as ``<file>.zip/<entry>``."""
    import importlib.util as importlib_util
    import os

    found = sys.modules.get(module_name)
    if found is not None:
        return found
    if os.path.isfile(path):
        spec = importlib_util.spec_from_file_location(module_name, path)
    else:
        spec = _spec_in_zip(module_name, path)
    if spec is None or spec.loader is None:
        raise ModuleNotFoundError(f"No module named {module_name}", name=module_name)
    module = importlib_util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # As importlib does: a failed import leaves no half-made module behind.
        sys.modules.pop(module_name, None)
        raise
    return module


def _spec_in_zip(module_name: str, path: str) -> Any:
    """The spec of ``module_name`` at ``path`` inside a ZIP file, or ``None`` when no
    ZIP file has a module there, or has another file for it."""
    import os
    import zipimport

    folder = os.path.dirname(path)
    if os.path.basename(path) == "__init__.py":
        folder = os.path.dirname(folder)
    try:
        spec = zipimport.zipimporter(folder).find_spec(module_name)
    except zipimport.ZipImportError:
        return None
    return spec if spec is not None and spec.origin == path else None


def _methods(decoder: object) -> list[str]:
    """The public methods of ``decoder``."""
    return sorted(
        name
        for name in dir(decoder)
        if not name.startswith("_") and callable(getattr(decoder, name, None))
    )


# Codecs whose decoder's ``unused_data`` is not part of the state, because reading it
# changes it: pyppmd builds that value once, on its first read after ``eof``, and keeps
# it, so read at an early ``eof`` it would go stale. The parent asks with ``GET``.
_ASK_FOR_UNUSED = frozenset({"ppmd7", "ppmd8"})
# What an ``OK`` reply's state reports, by kind: boolean attributes and input suffixes
# (sent as their length; see the module docstring).
_FLAGS = ("eof", "needs_input")
_SUFFIXES = ("unused_data", "unconsumed_tail")


def _state(
    codec: str, decoder: object, result: object, data: bytes | None = None
) -> dict[str, object]:
    """The state dict of an ``OK`` reply: what the parent's proxy needs to answer
    ``eof`` and the rest without a round trip, plus a ``result`` that is not bytes.

    ``data`` is the input the call was given. A package object's
    ``unconsumed_tail`` that is not the end of it (the call's first bytes were not
    its input, or it had none) is sent as bytes, since the parent cannot cut it
    from its copy. A package object's ``unused_data`` is always sent as bytes: the
    parent rebuilds a length only as its old copy grown by the end of the input,
    and a package may replace the value instead (lz4.frame after ``reset()``). It
    is empty until a stream ends and short after, so the bytes cost little."""
    native = codec.startswith(NATIVE_PREFIX)
    state: dict[str, object] = {}
    for name in _FLAGS:
        value = getattr(decoder, name, None)
        # An int too: under PyPy 3.11.17, backports.zstd's ``eof`` (a C ``bool``
        # member) reads ``False`` before a frame ends and the int 1 after it.
        if isinstance(value, int):
            state[name] = bool(value)
    if codec not in _ASK_FOR_UNUSED:
        for name in _SUFFIXES:
            value = getattr(decoder, name, False)
            if isinstance(value, bytes):
                state[name] = (
                    value
                    if native
                    and (
                        name == "unused_data"
                        or (value and not (data and data.endswith(value)))
                    )
                    else len(value)
                )
            elif value is None:  # lz4.frame keeps None until it has some
                state[name] = None
    if result is not None and not isinstance(result, bytes):
        state["result"] = result
    elif result is None and native:
        # A package object's method that returns ``None``: its stand-in returns
        # ``None`` too, not the empty output a reply without a result reads as.
        state["result_none"] = True
    if isinstance(decoder, _Codecs):
        state["report"] = decoder.report()
    return state


def _send(out: IO[bytes], tag: int, arg: int = 0, payload: bytes = b"") -> None:
    out.write(FRAME.pack(tag, arg, len(payload)))
    if payload:
        out.write(payload)
    out.flush()


def _reply(
    out: IO[bytes],
    codec: str,
    decoder: object,
    result: object = None,
    data: bytes | None = None,
) -> None:
    state = marshal.dumps(_state(codec, decoder, result, data))
    output = result if isinstance(result, bytes) else b""
    out.write(FRAME.pack(OK, len(state), len(state) + len(output)))
    out.write(state)
    if output:
        out.write(output)
    out.flush()


def _serve(stdin: IO[bytes], stdout: IO[bytes]) -> None:
    """Answer the parent's requests until it closes stdin (protocol in the module
    docstring). Every exception goes back to the parent as an ``ERR`` reply."""
    codec = ""
    decoder: object = None
    while True:
        header = read_exact_or_none(stdin, FRAME.size)
        if header is None:
            return
        tag, arg, size = FRAME.unpack(header)
        payload = read_exact_or_none(stdin, size, step=None) if size else b""
        if payload is None:
            return
        try:
            if tag == OPEN:
                decoder = None
                codec, args, kwargs = marshal.loads(payload)
                if codec.startswith(NATIVE_PREFIX):
                    build = _load_native(codec[len(NATIVE_PREFIX) :])
                else:
                    build = LOADERS[codec]()
                _reply(stdout, codec, None)
                # A package's object is guarded as a kernel is: a Rust panic comes
                # back as ``KernelPanic``, which the parent raises as corruption.
                decoder = (
                    _kernel_call(build, args, kwargs)
                    if codec.startswith(NATIVE_PREFIX)
                    else build(*args, **kwargs)
                )
                # A package codec's object: its public methods, so the parent's
                # stand-in has exactly those (``native_codec.ChildNative``).
                _reply(
                    stdout,
                    codec,
                    decoder,
                    _methods(decoder) if codec.startswith(NATIVE_PREFIX) else None,
                )
            elif tag == CALL:
                method, args, kwargs, has_data = marshal.loads(payload[:arg])
                function = getattr(decoder, method)
                data = payload[arg:] if has_data else None
                if data is not None:
                    args = (data, *args)
                if codec.startswith(NATIVE_PREFIX):
                    result = _kernel_call(function, args, kwargs)
                else:
                    result = function(*args, **kwargs)
                _reply(stdout, codec, decoder, result, data)
            elif tag == GET:
                value = getattr(decoder, payload.decode("ascii"), b"")
                _reply(stdout, codec, decoder, bytes(value or b""))
            elif tag == CLOSE:
                codec, decoder = "", None
            else:
                raise ValueError(f"bad tag {tag}")
        except Exception as exc:  # noqa: BLE001 - reported to the parent, which raises
            _send(stdout, ERR, 0, error_payload(exc))


def main() -> None:
    import os

    rapidgzip = sys.argv[1:2] == [RAPIDGZIP_ARG]
    refs = None
    if rapidgzip and sys.platform.startswith("linux"):
        # For ``rapidgzip_worker._reset_peak``. Opened before ``prepare_child``, which
        # makes this process not dumpable: ``/proc/self`` files then belong to root,
        # and a worker that is not root can no longer open this one (measured:
        # EACCES). A descriptor opened before still writes.
        try:
            refs = os.open("/proc/self/clear_refs", os.O_WRONLY | os.O_CLOEXEC)
        except OSError:
            pass
    prepare_child()
    if rapidgzip:
        # Loaded by path: this script's directory is not on sys.path (-P), and
        # importing it through ``archivey`` would import the whole package.
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "rapidgzip_worker.py"
        )
        spec = importlib.util.spec_from_file_location("rapidgzip_worker", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.run(sys.argv[2:], refs)
        return
    stdin, stdout = _protocol_files()
    _serve(stdin, stdout)


def _protocol_files() -> tuple[IO[bytes], IO[bytes]]:
    """The protocol's two pipes, on new descriptors, with 0 and 1 (and ``sys.stdin``
    and ``sys.stdout``) on the null device: a package's native decoder runs in this
    process and may print, and a byte it wrote to descriptor 1 would land in a reply
    frame."""
    import os

    sys.stdout.flush()
    stdin = os.fdopen(os.dup(0), "rb")
    stdout = os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    os.close(null)
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115 - lives as long as the process
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    return stdin, stdout


if __name__ == "__main__":
    main()
