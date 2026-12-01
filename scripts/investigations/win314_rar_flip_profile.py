"""Throwaway: profile the tinyvol_cut flip loop on Windows 3.14 (issue #1872)."""

import cProfile
import contextlib
import io
import pstats
import runpy
import sys
import time
from pathlib import Path

here = Path(__file__).with_name("win314_rar_flip_crash.py")
sys.argv = [str(here), "tinyvol_cut"]
prof = cProfile.Profile()
start = time.perf_counter()
with contextlib.redirect_stdout(io.StringIO()):
    prof.runcall(runpy.run_path, str(here), run_name="__main__")
print(f"wall {time.perf_counter() - start:.1f} s")
stats = pstats.Stats(prof)
stats.sort_stats("cumulative").print_stats(45)
stats.sort_stats("tottime").print_stats(25)
