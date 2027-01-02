"""Probe-only pytest plugin: per-test memory on PyPy core-only (never merge)."""
import os, time

def _kb(path, key):
    try:
        with open(path) as f:
            for line in f:
                if line.startswith(key):
                    return int(line.split()[1])
    except OSError:
        pass
    return -1

def _children_rss(pid):
    total = n = 0
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                ppid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if ppid == pid:
            n += 1
            total += max(_kb(f"/proc/{d}/status", "VmRSS:"), 0)
    return n, total

_out = None
_last = 0
_t0 = {}

def pytest_runtest_logstart(nodeid, location):
    _t0[nodeid] = time.monotonic()

def pytest_runtest_logfinish(nodeid, location):
    global _out
    if _out is None:
        wid = os.environ.get("PYTEST_XDIST_WORKER", "main")
        os.makedirs("rss", exist_ok=True)
        _out = open(f"rss/{wid}.tsv", "w", buffering=1)
    pid = os.getpid()
    global _last
    now = _kb("/proc/self/status", "VmRSS:")
    if now - _last > 100_000:
        with open("jumps.log", "a") as f:
            f.write(f"JUMP {os.environ.get('PYTEST_XDIST_WORKER')} {_last >> 10} -> {now >> 10} MB {nodeid}\n")
    _last = max(_last, now)
    n, crss = _children_rss(pid)
    _out.write("\t".join(map(str, [
        nodeid, round(time.monotonic() - _t0.pop(nodeid, time.monotonic()), 2),
        _kb("/proc/self/status", "VmRSS:"), _kb("/proc/self/status", "VmHWM:"),
        n, crss, _kb("/proc/meminfo", "MemAvailable:"),
        len(os.listdir("/proc/self/fd")),
    ])) + "\n")
