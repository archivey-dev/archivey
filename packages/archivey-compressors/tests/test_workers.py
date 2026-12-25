"""The native decoder objects a decoder child loads (``CodecHandler.native``)."""

from __future__ import annotations

import subprocess
import sys

import archivey_compressors

from archivey.internal.codec_adapter import PackagedCodec, _native_target
from archivey.internal.registry import get_registry
from archivey.internal.streams.codecs import decoder_child
from archivey.internal.streams.codecs.registry import _BY_CODEC

_PROBE = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("worker", {worker!r})
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
for target in {targets!r}:
    assert callable(worker._load_native(target)), target
print(",".join(m for m in sys.modules if m.split(".")[0].startswith("archivey")))
"""


def test_a_decoder_child_loads_the_workers_without_archivey() -> None:
    """Importing ``archivey_compressors`` imports archivey, which costs more than
    decoding a small member, so a child runs the one file, and that file imports no
    ``archivey`` module either."""
    get_registry()
    package = archivey_compressors.__name__
    targets = set()
    for codec in _BY_CODEC.values():
        if not isinstance(codec, PackagedCodec) or codec.entry is None:
            continue
        native = _native_target(type(codec.handler))
        if native is not None and native.path.startswith(f"{package}."):
            assert native.origin is not None, native.path
            targets.add(native.child_path)
    modules = {target.partition(":")[0].rpartition(".")[2] for target in targets}
    assert modules == {
        "brotli_worker",
        "lz4_worker",
        "lzop_worker",
        "mozlz4_worker",
        "snappy_worker",
    }
    probe = _PROBE.format(worker=str(decoder_child.WORKER), targets=sorted(targets))
    proc = subprocess.run(
        [sys.executable, "-P", "-c", probe],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    loaded = set(proc.stdout.strip().split(","))
    assert loaded == {f"{package}.{module}" for module in modules}
