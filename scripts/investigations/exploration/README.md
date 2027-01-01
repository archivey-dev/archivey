# Exploration scripts

## Alternative RAR decompressors

`rar_decompressor_matrix.py` compares `unar` / `7z` / `bsdtar` / `unrar-free` against
RARLAB `unrar p` on the committed RAR fixtures. Evidence for
`dev-docs/investigations/alternative-rar-decompressors.md`.

Stdlib-only. Missing tools are skipped. Subprocesses use `stdin=DEVNULL`, a
timeout, and a stdout byte cap (`bsdtar --to-stdout` on stored nonsolid is a
normal row: `output cap exceeded`, not a skip).

```bash
python3 scripts/investigations/exploration/rar_decompressor_matrix.py
python3 scripts/investigations/exploration/rar_decompressor_matrix.py --json /tmp/matrix.json
```

## Brotli content probe — field survey

`brotli_probe_field_survey.py` collects the evidence
`dev-docs/investigations/brotli-content-probe-results.md` is thinnest on: PE/DOS header
shapes across real toolchains (especially the `e_lfanew` maximum), the WBITS values real
Brotli streams use, and how often the content probe claims ordinary files.

Stdlib-only and Python 3.8+, so it runs on a bare system interpreter — no venv, no
archivey, on whatever machine you point it at. Read-only; it writes one JSON report and
uploads nothing. Names are basenames by default (`--no-names` / `--full-paths` to change
that).

```bash
python3 scripts/investigations/exploration/brotli_probe_field_survey.py --self-test
python3 scripts/investigations/exploration/brotli_probe_field_survey.py            # system roots
python3 scripts/investigations/exploration/brotli_probe_field_survey.py ~/Downloads --out report.json
```

Windows and macOS runs are the valuable ones — the results doc was measured entirely on
one Linux container.

## Capability declaration vs behaviour

`capability_declaration_sweep.py` observes whether each corpus format delivers
what it declares (`member_streams`, `CostReceipt` vs `io_stats()`, `ArchiveInfo`,
stream lifetime). Evidence for
`dev-docs/investigations/capability-declaration-vs-behaviour.md`.

It imports the real corpus (`CORPUS` / `corpus_archive_path` /
`skip_unless_runnable`) rather than a third fixture list. Skips are
`UNTESTED`, never `OK`. `--compare` diffs verdicts against the committed
JSON snapshot; seek-count drift is printed, not a failure. Encrypted and
packed RAR rows, and zip-aes, are required to run (exit 3 if skipped) so
a stored-only RAR matrix cannot look green. Holes are not xfailed.

```bash
uv run --no-sync python scripts/investigations/exploration/capability_declaration_sweep.py
uv run --no-sync python scripts/investigations/exploration/capability_declaration_sweep.py --compare
uv run --no-sync python scripts/investigations/exploration/capability_declaration_sweep.py --write-snapshot
```

## Writer timestamp slots — ZIP and 7z creation times

`probe_writer_timestamps.py` archives one file with every ZIP/7z writer it finds
(7-Zip, p7zip, Info-ZIP, libarchive `bsdtar`, `ditto`, `Compress-Archive`, the Explorer
shell) and labels each stored time as the source file's birth, ctime, mtime or atime.
Evidence for `dev-docs/investigations/writer-timestamp-slots.md`. Needs archivey
importable (for the 7z header parser); missing writers are reported as skipped.

```bash
uv run python scripts/investigations/exploration/probe_writer_timestamps.py
uv run python scripts/investigations/exploration/probe_writer_timestamps.py --out /tmp/archives --json /tmp/probe.json
```

The Linux/macOS/Windows matrix runs in CI: the `Writer timestamp probe` workflow
(`.github/workflows/writer-timestamps.yml`), on demand from the Actions tab only;
dispatch it on your branch after changing the probe.

## rapidgzip on this platform

`rapidgzip_platform_probe.py` measures rapidgzip against zlib in process (from a path and
from a `BytesIO`, at several `parallelization` values, with the index point count), then a
full read through archivey with `use_rapidgzip` OFF, ON and AUTO. Evidence for where
`AUTO` takes a sequential read (`dev-docs/formats/gzip.md` §2.3, which has the Windows
run). Needs the dev environment; read-only apart from a temporary directory.

```bash
uv run python scripts/investigations/exploration/rapidgzip_platform_probe.py --json probe.json
```
