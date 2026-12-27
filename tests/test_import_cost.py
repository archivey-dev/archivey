"""``import archivey`` imports no reader module (plugin plan step 1, task 1.6).

The registry registers core's format table on its first use, so a program that only
imports archivey, or reads its types, pays for no reader. Each check runs in a fresh
interpreter, since this test process has imported every reader long before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest

from archivey.internal.backends.rar.backend import RarReadBackend
from archivey.internal.backends.rar.headers import RAR5_ID, RAR_ID
from archivey.internal.format_table import CORE_FORMATS, HandlerEntry
from tests.conftest import requires
from tests.iso_minimal import minimal_iso


def _reader_modules() -> set[str]:
    """The module each entry of core's table names."""
    return {
        (entry.handler if isinstance(entry, HandlerEntry) else entry.backend).partition(
            ":"
        )[0]
        for entry in CORE_FORMATS
    }


def _modules_after(code: str) -> set[str]:
    """The ``archivey`` modules a fresh interpreter has loaded after running ``code``."""
    script = (
        f"{code}\nimport json, sys\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('archivey'))))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    ).stdout
    return set(json.loads(out.splitlines()[-1]))


def test_import_archivey_loads_no_reader_module() -> None:
    loaded = _modules_after("import archivey, archivey.formats")
    assert loaded & _reader_modules() == set()


def _handler_modules() -> set[str]:
    """The modules of the formats written against ``archivey.formats``."""
    return {
        entry.handler.partition(":")[0]
        for entry in CORE_FORMATS
        if isinstance(entry, HandlerEntry)
    }


_BACKENDS = "archivey.internal.backends"
#: The readers that take a while to import, which only an open of their format does.
_READERS = {f"{_BACKENDS}.{name}" for name in ("rar", "sevenzip", "tar", "zip")}


def _readers_loaded(loaded: set[str]) -> set[str]:
    """The formats of ``_READERS`` whose modules are loaded, but for the declarations
    (``backend``) and what detection of a ZIP behind a stub reads (``zip.detect``)."""
    light = {*_reader_modules(), f"{_BACKENDS}.zip.detect"}
    return {
        package
        for package in _READERS
        if any(m.startswith(f"{package}.") and m not in light for m in loaded)
    }


def test_the_rar_signatures_are_the_header_parsers() -> None:
    """``rar.backend`` writes them out, so that it does not import that module."""
    signatures = [magic.magic for magic in RarReadBackend.MAGIC]
    assert signatures == [RAR5_ID, RAR_ID]


def test_opening_a_zip_imports_the_zip_reader_only(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("a", b"hello")
    loaded = _modules_after(
        "from archivey import open_archive\n"
        f"with open_archive({str(path)!r}) as reader:\n"
        "    reader.read('a')\n"
    )
    assert _readers_loaded(loaded) == {f"{_BACKENDS}.zip"}


def test_the_registry_loads_no_reader_on_first_use() -> None:
    """The first use imports what core's formats declare (the ``backend`` modules), and
    neither the readers of ZIP, TAR, 7z and RAR nor a module of a format written against
    ``archivey.formats``."""
    loaded = _modules_after(
        "from archivey.internal.registry import get_registry\nget_registry()"
    )
    assert _readers_loaded(loaded) == set()
    assert _reader_modules() - _handler_modules() <= loaded
    assert loaded & _handler_modules() == set()


@requires("archivey_disk_images")
def test_opening_an_iso_imports_the_iso_reader_only(tmp_path: Path) -> None:
    path = tmp_path / "a.iso"
    path.write_bytes(minimal_iso())
    loaded = _modules_after(
        "from archivey import open_archive\n"
        f"with open_archive({str(path)!r}) as reader:\n"
        "    reader.members()\n"
    )
    assert loaded & _handler_modules() == set()
    package = {m for m in loaded if m.startswith("archivey_")}
    assert "archivey_disk_images.iso" in package
    assert "archivey_disk_images.squashfs" not in package
    assert {m.partition(".")[0] for m in package} == {"archivey_disk_images"}


def test_a_pair_spelling_loads_the_registry() -> None:
    """``ar.gz`` is spelled only once ar registers; asking for it loads the registry."""
    script = (
        "from archivey.internal.format_args import coerce_archive_format\n"
        "print(coerce_archive_format('ar.gz', call='t').display_name)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    ).stdout
    assert out.strip()


def test_threads_that_use_the_registry_first_see_all_of_core() -> None:
    """A thread that asks while another registers waits, so no caller lists part of
    core's formats."""
    script = (
        "import threading\n"
        "from archivey.core import list_supported_formats\n"
        "barrier = threading.Barrier(8)\n"
        "counts = []\n"
        "def run():\n"
        "    barrier.wait()\n"
        "    counts.append(len(list_supported_formats()))\n"
        "threads = [threading.Thread(target=run) for _ in range(8)]\n"
        "for t in threads: t.start()\n"
        "for t in threads: t.join()\n"
        "print(len(set(counts)), len(counts))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert out.split() == ["1", "8"]


def test_an_interrupted_first_registration_starts_over() -> None:
    """Ctrl-C during the first open must not break every later one: the next use
    registers again from the start, after ar, cpio and deb added their pair spellings
    (``ar.gz``) the first time."""
    script = (
        "from archivey.internal import format_table\n"
        "from archivey.core import list_supported_formats\n"
        "real = format_table.load\n"
        "def load(path):\n"
        "    if path.endswith(':ZipReadBackend') and not hits:\n"
        "        hits.append(path)\n"
        "        raise KeyboardInterrupt\n"
        "    return real(path)\n"
        "hits = []\n"
        "format_table.load = load\n"
        "try:\n"
        "    list_supported_formats()\n"
        "except KeyboardInterrupt:\n"
        "    print('interrupted')\n"
        "formats = list_supported_formats()\n"
        "print(len(formats) == len(set(formats)), len(formats) > 0)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    ).stdout
    assert out.split() == ["interrupted", "True", "True"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_fork_during_registration_gives_the_child_every_format() -> None:
    """A fork while another thread registers waits for it, so the child's first open
    neither hangs on the copied lock nor sees part of the table."""
    # The thread only registers. Asking which formats are supported would then look for
    # their libraries, and a fork during an import leaves the child waiting for that
    # module's lock forever, which is Python's own limit (``backports/__init__.py`` of
    # backports.zstd 1.0.0 runs there).
    script = (
        "import os, threading, time\n"
        "from archivey.internal import format_table\n"
        "from archivey.core import list_supported_formats\n"
        "from archivey.internal.registry import get_registry\n"
        "real = format_table.load\n"
        "def load(path):\n"
        "    time.sleep(0.01)\n"
        "    return real(path)\n"
        "format_table.load = load\n"
        "t = threading.Thread(target=get_registry)\n"
        "t.start()\n"
        "time.sleep(0.05)\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.write(1, str(len(list_supported_formats())).encode() + b'\\n')\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n"
        "t.join()\n"
        "print(len(list_supported_formats()))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    child, parent = out.split()
    assert child == parent


def test_an_interrupt_before_the_tables_change_leaves_nothing_half_loaded() -> None:
    """An interrupt between marking registration under way and starting it must not
    leave the mark behind: the next use registers every format."""
    script = (
        "from archivey.internal import registry\n"
        "from archivey.core import list_supported_formats\n"
        "real = registry.BackendRegistry.save_builtin_state\n"
        "def save(self):\n"
        "    registry.BackendRegistry.save_builtin_state = real\n"
        "    raise KeyboardInterrupt\n"
        "registry.BackendRegistry.save_builtin_state = save\n"
        "try:\n"
        "    list_supported_formats()\n"
        "except KeyboardInterrupt:\n"
        "    print('interrupted')\n"
        "print(len(list_supported_formats()) > 0)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    ).stdout
    assert out.split() == ["interrupted", "True"]


def test_a_second_interrupt_during_the_undo_still_lets_a_retry_start_clean() -> None:
    """A Ctrl-C during registration, then another while it is undone: the next use
    starts from the state before the first attempt, so it registers every format."""
    script = (
        "from archivey.internal import format_table, registry\n"
        "from archivey.core import list_supported_formats\n"
        "real_load = format_table.load\n"
        "calls = []\n"
        "def load(path):\n"
        "    calls.append(path)\n"
        "    if len(calls) == 6:\n"
        "        raise KeyboardInterrupt\n"
        "    return real_load(path)\n"
        "real_save = registry.BackendRegistry.save_builtin_state\n"
        "def save(self):\n"
        "    restore = real_save(self)\n"
        "    cut = []\n"
        "    def cut_short():\n"
        "        if not cut:\n"
        "            cut.append(1)\n"
        "            raise KeyboardInterrupt\n"
        "        restore()\n"
        "    return cut_short\n"
        "format_table.load = load\n"
        "registry.BackendRegistry.save_builtin_state = save\n"
        "try:\n"
        "    list_supported_formats()\n"
        "except KeyboardInterrupt:\n"
        "    print('interrupted')\n"
        "formats = list_supported_formats()\n"
        "print(len(formats) == len(set(formats)), len(formats) > 0)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], check=True, capture_output=True, text=True
    ).stdout
    assert out.split() == ["interrupted", "True", "True"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_ctrl_c_while_a_fork_waits_for_registration_does_not_hang_the_child() -> None:
    """``os.fork()`` ignores an interrupt raised in its ``before`` hook and forks
    anyway, so the hook must still take the lock.

    Registration goes on only once the interrupt has arrived, so it always finds the
    hook waiting for the lock, on a loaded machine too."""
    script = (
        "import os, signal, sys, threading, time\n"
        "from archivey.internal import format_table\n"
        "from archivey.core import list_supported_formats\n"
        "from archivey.internal.registry import get_registry\n"
        "loading, interrupted = threading.Event(), threading.Event()\n"
        "real = format_table.load\n"
        "def load(path):\n"
        "    loading.set()\n"
        "    assert interrupted.wait(30)\n"
        "    return real(path)\n"
        "format_table.load = load\n"
        "def interrupt(signum, frame):\n"
        "    interrupted.set()\n"
        "    raise KeyboardInterrupt\n"
        "signal.signal(signal.SIGINT, interrupt)\n"
        "main = threading.get_ident()\n"
        "def interrupt_the_hook():\n"
        "    names = ()\n"
        "    while '_hold_core_lock_for_fork' not in names:\n"
        "        time.sleep(0.01)\n"
        "        frame, names = sys._current_frames()[main], []\n"
        "        while frame is not None:\n"
        "            names.append(frame.f_code.co_name)\n"
        "            frame = frame.f_back\n"
        "    time.sleep(0.05)\n"
        "    os.kill(os.getpid(), signal.SIGINT)\n"
        "t = threading.Thread(target=get_registry)\n"
        "t.start()\n"
        "loading.wait()\n"
        "threading.Thread(target=interrupt_the_hook, daemon=True).start()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    signal.alarm(20)\n"
        "    os.write(1, str(len(list_supported_formats())).encode() + b'\\n')\n"
        "    os._exit(0)\n"
        "_, status = os.waitpid(pid, 0)\n"
        "t.join()\n"
        "print(status, len(list_supported_formats()))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.split()
    child, status, parent = out
    assert (status, child) == ("0", parent)


def test_the_fork_hook_takes_the_lock_once_when_an_interrupt_follows_acquire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupt that lands just after ``acquire()`` took the lock must not make the
    hook take it again: ``after_in_parent`` releases once, and a lock still held
    would hang every later fork."""
    from archivey.internal import registry

    class _Interrupted:
        """``acquire()`` that takes the lock, then raises as a pending signal would."""

        def __init__(self) -> None:
            self.lock = threading.RLock()
            self.raised = False

        def acquire(self) -> bool:
            self.lock.acquire()
            if not self.raised:
                self.raised = True
                raise KeyboardInterrupt
            return True

        def release(self) -> None:
            self.lock.release()

        def _recursion_count(self) -> int:
            return cast("Any", self.lock)._recursion_count()

    fake = _Interrupted()
    monkeypatch.setattr(registry, "_core_lock", fake)
    registry._hold_core_lock_for_fork()
    fake.release()
    assert cast("Any", fake.lock)._is_owned() is False


def test_the_fork_hook_takes_the_lock_when_an_interrupt_comes_before_acquire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from archivey.internal import registry

    lock = threading.RLock()
    counts: list[int] = []

    def holds() -> int:
        counts.append(0)
        if len(counts) == 1:
            raise KeyboardInterrupt
        return cast("Any", lock)._recursion_count()

    monkeypatch.setattr(registry, "_core_lock", lock)
    monkeypatch.setattr(registry, "_core_lock_holds", holds)
    registry._hold_core_lock_for_fork()
    lock.release()
    assert cast("Any", lock)._is_owned() is False


def test_core_registers_only_in_the_shared_registry() -> None:
    """The compressed-pair spellings are process-wide, so core's table goes only to the
    shared registry: another registry is refused before anything registers."""
    script = (
        "from archivey.internal import registry\n"
        "from archivey.internal.format_table import register_core_backends\n"
        "fresh = registry.BackendRegistry()\n"
        "try:\n"
        "    register_core_backends(fresh)\n"
        "except AssertionError:\n"
        "    print('refused')\n"
        "print(registry._core_state == registry._CORE_NOT_LOADED)\n"
        "print(len(fresh.list_known_formats()))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert out.split() == ["refused", "True", "0"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_fork_while_another_thread_registers_leaves_the_child_able_to() -> None:
    """The child has no thread that would release a registration lock it copied held."""
    script = (
        "import os, signal, threading\n"
        "from archivey.formats import disable_autoload\n"
        "from archivey.internal import autoload\n"
        "inside, release = threading.Event(), threading.Event()\n"
        "def slow():\n"
        "    inside.set()\n"
        "    assert release.wait(30)\n"
        "autoload.disable = slow\n"
        "t = threading.Thread(target=disable_autoload)\n"
        "t.start()\n"
        "inside.wait()\n"
        "threading.Timer(0.3, release.set).start()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    signal.alarm(10)\n"
        "    autoload.disable = lambda: None\n"
        "    disable_autoload()\n"
        "    os._exit(0)\n"
        "_, status = os.waitpid(pid, 0)\n"
        "t.join()\n"
        "print(status)"
    )
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    assert out.split() == ["0"]
