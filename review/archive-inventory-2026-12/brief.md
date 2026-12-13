# Evaluation Brief: `archive-inventory` on Archivey 0.6.0

## Objective

Evaluate Archivey's public API before 1.0 by building a real, standalone CLI application (`archive-inventory`) strictly as an external consumer using `archivey==0.6.0` from PyPI, then stress-testing it against independent oracles and workloads, and finally comparing our independent findings against PR #2055 and PR #2053.

## Methodology & Phases

1. **Isolated consumer setup**: Created `examples/archive-inventory/` with its own `pyproject.toml` and `.venv` installing `archivey==0.6.0` from PyPI. Read only public signatures, docstrings, and type annotations (`inspect`). Did not read Archivey's source, internal tests, `openspec/`, `dev-docs/`, or `review/`.
2. **First working implementation snapshot**: Implemented `schema.py`, `scanner.py`, `compare.py`, `render.py`, `cli.py`, and 7 ordinary tests (`test_ordinary.py`), verified with `pytest`, `mypy --strict`, and `ruff`, and committed as snapshot `97546d6` before writing any unusual fixtures.
3. **Demanding correctness evaluation**: Wrote 24 adversarial tests (`test_demanding.py`) comparing `archive-inventory` against independent oracles (`zip`, `tar`, `7z`, local directories, raw USTAR headers, data-descriptor pipes, truncated archives, corrupted CRCs, encrypted archives, multi-level nesting). Recorded every failure and silent bug before fixing.
4. **Performance evaluation**: Benchmarked 6 workloads (100 files, 10k small files, 64 MiB large files, solid 7z 500 files, 1k ZIP seekable vs pipe, nested 10×50) against stdlib `zipfile`, `tarfile`, and direct `hashlib.sha256`, separating Archivey cost from application JSON cost.
5. **Post-implementation comparison with PR #2055 and PR #2053**: Only after completing phases 1–4 did we read PR #2055 (`SUMMARY.md`, `streaming.md`, `pipe-api.md`, `integrity.md`, `nested.md`) and PR #2053. This immediately surfaced two additional silent bugs in our own `scanner.py` (piped ZIP symlink hashing and cleanly-cut TAR missing EOF marker), which we reproduced, fixed, and tested.
6. **Experimental API adapters**: Built executable lightweight adapters in `examples/archive-inventory/examples/api_prototypes.py` to test `open_pipe()` + `ProvisionalMember`, `IntegrityAssessment`, and `open_nested()` directly against our failure cases.

## Evidence classification

Throughout this report:
- **Reproduced**: Demonstrated with an executable test or script in this repo.
- **Measured**: Timed or memory-profiled with `benchmarks/bench.py` on this machine (Linux, CPython 3.11.18, `archivey==0.6.0`).
- **Observation**: Direct fact from public signatures, docstrings, or test runs.
- **Hypothesis / Recommendation**: Design conclusion inferred from the reproduced evidence.
